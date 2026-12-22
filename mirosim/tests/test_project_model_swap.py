import json
import random
import shutil

import pytest
import yaml

from mirosim import ROOT
from mirosim.cli import main
from mirosim.core.openai_backend import BackendError
from mirosim.engines.panel import load_personas
from mirosim.project.model_swap import compare, run_model_swap
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.workspace import ProjectWorkspace

MEMBERS = ["ds_flash", "kimi"]


@pytest.fixture
def project(tmp_path):
    lib = shutil.copytree(ROOT / "examples/personas", tmp_path / "lib")
    people = [p["persona_id"] for p in load_personas(lib)]
    ws = ProjectWorkspace.init(tmp_path / "source", project_id="p", title="新品",
                               template="brand", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": pid} for pid in people]})
    return ws, people, tmp_path / "result"


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_only_model_changes_and_old_answers_are_hidden(project):
    ws, people, out = project
    execute_project_session(ws, stage_type="panel", session_id="old")
    ws.inject_intervention(branch_id="main", session_id="x", kind="news", content="突发消息甲")
    before = ws.all_events()
    report = run_model_swap(ws, out=out, members=MEMBERS)
    assert ws.all_events() == before
    assert report == json.loads((out / "model_swap.json").read_text())
    calls = rows(out / "recording.jsonl")
    assert len(calls) == report["estimated_calls"] == len(people) * 2 * 2
    n = len(people)
    for i in range(n):
        same = [calls[i + n * k] for k in range(4)]
        assert all(c["request"] == same[0]["request"] for c in same)
        assert [(c["model_member"], c["seed"]) for c in same] == [
            ("ds_flash", 42), ("kimi", 42), ("ds_flash", 43), ("kimi", 43)]
    user = calls[0]["request"]["user"]
    assert "突发消息甲" in user and "离线占位" not in user
    assert {e["model_id"] for e in rows(out / "1_kimi.jsonl")} == {"mock:kimi"}


def test_interrupted_run_resumes_without_paying_twice(project, monkeypatch):
    ws, people, out = project
    real, sent = SessionMockBackend.complete, []

    def flaky(self, *args, **kwargs):
        sent.append(1)
        if len(sent) == 5:
            raise BackendError("断线")
        return real(self, *args, **kwargs)

    monkeypatch.setattr(SessionMockBackend, "complete", flaky)
    with pytest.raises(BackendError):
        run_model_swap(ws, out=out, members=MEMBERS)
    with pytest.raises(ValueError, match="设置不同"):
        run_model_swap(ws, out=out, members=MEMBERS, seed=1)
    report = run_model_swap(ws, out=out, members=MEMBERS)
    assert len(sent) == report["estimated_calls"] + 1
    with pytest.raises(ValueError, match="已完成"):
        run_model_swap(ws, out=out, members=MEMBERS)


def test_cli_dry_run_and_preflight(project, capsys):
    ws, people, out = project
    cmd = ["project", "model-swap", "--dir", str(ws.root), "--out", str(out)]
    pick = ["--members", "ds_flash,kimi", "--participants", ",".join(people[:2])]
    assert main(cmd + pick + ["--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["estimated_calls"] == 8
    for extra in ([], ["--members", "kimi"], ["--members", "kimi,nope"], pick + ["--repeats", "1"],
                  pick + ["--max-calls", "7"], pick + ["--backend", "openai"],
                  ["--members", "ds_flash,kimi", "--participants", people[0]],
                  ["--members", "ds_flash,kimi", "--participants", "p_none"]):
        assert main(cmd + extra) == 2
        assert not out.exists()
    assert main(cmd + pick) == 0
    assert "answers" not in json.loads(capsys.readouterr().out)


def test_uses_revised_proposal_after_last_intervention(project):
    ws, _, out = project
    ws.inject_intervention(branch_id="main", session_id="x", kind="news", content="突发消息甲")
    ws.add_proposal("main", title="修订", content="修订后的正文乙")
    report = run_model_swap(ws, out=out, members=MEMBERS)
    assert all("修订后的正文乙" in c["request"]["user"] for c in rows(out / "recording.jsonl"))
    assert {e["proposal_version"] for e in rows(out / "1_kimi.jsonl")} == {report["version"]}


def test_source_session_named_model_swap_keeps_its_news(project):
    ws, people, out = project
    ws.inject_intervention(branch_id="main", session_id="model_swap", kind="news", content="突发消息甲")
    report = run_model_swap(ws, out=out, members=MEMBERS)
    assert set(report["answers"]["kimi"]) == set(people)
    assert all("突发消息甲" in c["request"]["user"] for c in rows(out / "recording.jsonl"))


@pytest.mark.parametrize("change", ["temperature", "model_id", "background"])
def test_resume_rejects_changed_model_or_project_settings(project, tmp_path, monkeypatch, change):
    ws, _, out = project
    monkeypatch.setenv("DS_API_KEY", "x")
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    sent = []

    def fail(self, *args, **kwargs):
        sent.append(1)
        raise BackendError("断线")

    monkeypatch.setattr("mirosim.core.openai_backend.OpenAICompatBackend.complete", fail)
    models = tmp_path / "models.yaml"
    cfg = yaml.safe_load((ROOT / "config/model_tiers.yaml").read_text())
    models.write_text(yaml.safe_dump(cfg))
    run = dict(out=out, members=MEMBERS, backend="openai", models=models, max_calls=99)
    for _ in range(2):  # 设置不变时允许续跑
        with pytest.raises(BackendError):
            run_model_swap(ws, **run)
    if change == "background":
        project_cfg = yaml.safe_load(ws.config_path.read_text())
        ws.config_path.write_text(yaml.safe_dump({**project_cfg, "background": "新背景"}))
        ws = ProjectWorkspace.open(ws.root)
    else:
        tier = cfg["tiers"]["tier-kimi"]
        (tier["params"] if change == "temperature" else tier["primary"])[change] = 0.1 if change == "temperature" else "k3"
        models.write_text(yaml.safe_dump(cfg))
    with pytest.raises(ValueError, match="设置不同"):
        run_model_swap(ws, **run)
    assert len(sent) == 2


def _answers(pick, people=6, models=3, repeats=2):
    return {f"m{m}": {f"p{p}": [pick(m, p) for _ in range(repeats)] for p in range(people)} for m in range(models)}


def test_separates_person_and_model():
    person = compare(_answers(lambda m, p: "abc"[p % 3]))
    assert (person["person"]["verdict"], person["model"]["verdict"]) == ("detected", "not_detected")
    model = compare(_answers(lambda m, p: "abc"[m]))
    assert (model["person"]["verdict"], model["model"]["verdict"]) == ("not_detected", "detected")
    both = compare(_answers(lambda m, p: 10 * m + p))
    assert both["noise"] == 0 and both["person"]["verdict"] == both["model"]["verdict"] == "detected"
    assert both["model"]["distance"] > both["person"]["distance"]


def test_missing_answers_are_counted_not_filled():
    data = _answers(lambda m, p: "abc"[m])
    data["m0"] = {pid: [None, None] for pid in data["m0"]}
    result = compare(data)
    assert result["missing"] == {"m0": 12, "m1": 0, "m2": 0} and result["by_model"]["m0"] == {}
    assert result["model"]["verdict"] == "detected"
    assert compare(_answers(lambda m, p: None))["model"]["verdict"] == "insufficient"


def test_random_answers_rarely_look_like_an_effect(monkeypatch):
    monkeypatch.setattr("mirosim.project.model_swap.SHUFFLES", 199)
    rng = random.Random(7)
    results = [compare(_answers(lambda m, p: rng.choice("abc")), seed=i) for i in range(150)]
    for key in ("model", "person"):
        assert sum(r[key]["verdict"] == "detected" for r in results) / 150 < 0.1


def test_unquoted_project_date_is_accepted(project):
    ws, _, out = project
    text = ws.config_path.read_text()
    date = str(ws.config["as_of_date"])
    ws.config_path.write_text(text.replace(f"'{date}'", date))
    ws = ProjectWorkspace.open(ws.root)
    assert not isinstance(ws.config["as_of_date"], str)
    assert run_model_swap(ws, out=out, members=MEMBERS)["findings"]
