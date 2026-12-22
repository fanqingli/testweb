import json
import shutil

import pytest

from mirosim import ROOT
from mirosim.cli import main
from mirosim.engines.panel import load_personas
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.stability import _contrast, run_stability
from mirosim.project.workspace import ProjectWorkspace


@pytest.fixture
def project(tmp_path):
    lib = shutil.copytree(ROOT / "examples/personas", tmp_path / "lib")
    people = [p["persona_id"] for p in load_personas(lib)]
    ws = ProjectWorkspace.init(tmp_path / "source", project_id="p", title="新品",
                               template="brand", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": pid} for pid in people]})
    return ws, people, lib, tmp_path / "result"


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_same_history_and_prompts_except_variant(project):
    ws, people, lib, out = project
    assignments = dict(zip(people, ["m1", "m2", "m2"]))
    (lib / "model_assignment.json").write_text(json.dumps({"assignments": assignments}))
    execute_project_session(ws, stage_type="panel", session_id="stability")
    ws.fork_branch("alt")
    ws.add_proposal("main", title="未来", content="不可见")
    ws.add_proposal("alt", title="基准", content="原始正文")
    before = ws.all_events()
    result = run_stability(ws, variant="修订正文", out=out, branch="alt")
    assert ws.all_events() == before
    assert result == json.loads((out / "stability.json").read_text())
    assert result["members"] == assignments
    calls = rows(out / "recording.jsonl")
    assert len(calls) == result["estimated_calls"] == 27
    assert len(set(tuple(order) for order in result["orders"])) == 3
    for i, order in enumerate(result["orders"]):
        for arm in "ABC":
            events = rows(out / f"{i+1}_{arm}.jsonl")
            turns = [e for e in events if e["event_type"] == "speech"]
            assert [e["actor_id"] for e in turns] == order
            for e in turns:
                pid = e["actor_id"]
                assert e["model_member"] == assignments[pid]
                assert result["pairs"][i][arm][pid]["event_id"] == e["event_id"]
                assert e["private_payload"]["recalled_event_ids"] == [
                    old["event_id"] for old in before if old["actor_id"] == pid]
        a, b, c = [calls[9*i+j] for j in (0, 3, 6)]
        assert "不可见" not in a["request"]["user"] and "原始正文" in a["request"]["user"]
        assert a["request"]["system"] == b["request"]["system"]
        assert a["request"]["user"].replace("原始正文", "修订正文") == b["request"]["user"]
        assert a["request"] == c["request"] and (a["seed"], c["seed"]) == (42, 43)
    assert result["personas"][people[0]]["persona_hash"]
    assert result["models"] == {"m1": "mock:m1", "m2": "mock:m2"}


def test_cli_observers_and_missing_action(project, monkeypatch, capsys):
    ws, people, _, out = project
    roster = ws.load_roster()
    roster["members"][-1]["role"] = "observer"
    ws.save_roster(roster)
    monkeypatch.setattr(SessionMockBackend, "complete", lambda *a, **k: json.dumps({
        "private_attitude": "B", "public_attitude": "A", "speech": "选A", "action_intent": "invalid",
    }))
    cmd = ["project", "stability", "--dir", str(ws.root), "--variant", "新版", "--out", str(out)]
    assert main(cmd + ["--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["estimated_calls"] == 18
    assert not out.exists()
    assert main(cmd) == 0
    data = json.loads((out / "stability.json").read_text())
    assert len(data["orders"]) == 2
    assert all(people[-1] not in order for order in data["orders"])
    for item in data["findings"]:
        assert item["overall"]["verdict"] == "insufficient"
        assert item["overall"]["n"] == (2 if item["layer"] == "public" else 3)
        if item["layer"] == "action":
            assert item["overall"]["deltas"] == [None, None]
    assert main(cmd) == 2


def test_person_vs_model_vs_aggregate(project, monkeypatch):
    ws, people, lib, out = project
    assignments = dict(zip(people, ["m1", "m2", "m2"]))
    (lib / "model_assignment.json").write_text(json.dumps({"assignments": assignments}))
    orders = run_stability(ws, variant="新版", out=out, dry_run=True)["orders"]
    turns = iter((pid, side) for order in orders for side in "ABC" for pid in order)

    def reply(*args, **kwargs):
        pid, side = next(turns)
        side = "A" if side == "C" else side
        choice = side if pid == people[0] else ("A" if side == "B" else "B")
        return json.dumps({"private_attitude": choice, "speech": "", "action_intent": "skip"})

    monkeypatch.setattr(SessionMockBackend, "complete", reply)
    report = run_stability(ws, variant="新版", out=out)
    findings = {(x["layer"], x["option"]): x for x in report["findings"]}
    b = findings["private", "B"]
    assert b["overall"]["verdict"] == "stable_down"
    assert b["opposite_model_groups"]
    assert b["by_person"][people[0]]["verdict"] == "stable_up"
    assert findings["public", "B"]["overall"]["verdict"] == "insufficient"
    assert findings["action", "skip"]["overall"]["verdict"] == "flat"


@pytest.mark.parametrize("fields, public, private", [
    ({"private_attitude": "A"}, None, "A"),
    ({"private_attitude": "A", "public_attitude": "invalid"}, None, "A"),
    ({"public_attitude": "B"}, "B", None),
    ({"public_attitude": "B", "speech_act": "pass", "speech": "我暂不表态"}, None, None),
    ({"public_attitude": "A", "speech_act": "pass", "private_attitude": "B"}, None, "B"),
])
def test_partial_reply_only_affects_its_layer(project, monkeypatch, fields, public, private):
    ws, people, _, out = project
    monkeypatch.setattr(SessionMockBackend, "complete", lambda *a, **k: json.dumps({
        "speech": "还要再看看", **fields, "action_intent": "watch",
    }))
    report = run_stability(ws, variant="修订", out=out, orders=1)
    turn = report["pairs"][0]["A"][people[0]]
    assert (turn["public"], turn["private"], turn["action"]) == (public, private, "watch")
    assert rows(out / "1_A.jsonl")[3]["public_payload"]["public_attitude"] == public


@pytest.mark.parametrize("values, control, verdict", [
    ([4, 2, 3], 3, "reversal"), ([4, 2, None], 3, "reversal"), ([4, 4, None], 3, "insufficient"),
    ([4, 4, 3], 3, "insufficient"), ([4, 4, 5], 3, "stable_up"), ([4, 4, 5], None, "insufficient"),
    ([5, 5, 5], 4, "stable_up"), ([4, 4, 5], 4, "insufficient"), ([4, 3, 4], 4, "within_noise"),
    ([3, 3, 3], 5, "flat"),
])
def test_numeric_deltas_against_control(values, control, verdict):
    pairs = [{"A": {"p": {"private": 3}}, "B": {"p": {"private": b}}, "C": {"p": {"private": control}}}
             for b in values]
    assert _contrast(pairs, ["p"], "private", [None])[None]["verdict"] == verdict


def test_noise_floor_spans_options_of_same_layer():
    """原案重跑里换了选项，同层所有选项的差异都要超过这个波动才算稳定。"""
    pairs = [{"A": {p: {"private": "x"} for p in "abc"},
              "B": {"a": {"private": "y"}, "b": {"private": "y"}, "c": {"private": "x"}},
              "C": {"a": {"private": "x"}, "b": {"private": "x"}, "c": {"private": "z"}}} for _ in range(3)]
    result = _contrast(pairs, list("abc"), "private", ["x", "y", "z"])
    assert {k: v["noise_floor"] for k, v in result.items()} == {"x": 1, "y": 1, "z": 1}
    assert (result["x"]["verdict"], result["y"]["verdict"], result["z"]["verdict"]) == (
        "stable_down", "stable_up", "flat")


def test_identical_variant_rarely_reports_stable():
    """两案相同、每个回答 30% 随机重答时，误报稳定差异的比例应低于 5%。"""
    import random
    rng = random.Random(7)
    opts = ["a", "b", "c", "d"]
    hits = 0
    for _ in range(300):
        base = {p: rng.choice(opts) for p in range(15)}
        draw = lambda: {p: {"private": rng.choice(opts) if rng.random() < 0.3 else v} for p, v in base.items()}
        pairs = [{"A": draw(), "B": draw(), "C": draw()} for _ in range(3)]
        result = _contrast(pairs, list(range(15)), "private", opts)
        hits += any(r["verdict"].startswith("stable") for r in result.values())
    assert hits / 300 < 0.05


def test_preflight_failures_do_not_start_calls(project):
    ws, people, lib, out = project
    for limit in (None, 26):
        with pytest.raises(ValueError, match="至少 27"):
            run_stability(ws, out=out, variant="新版", backend="openai", max_calls=limit)
    with pytest.raises(ValueError, match="相同"):
        run_stability(ws, out=out, variant=ws.latest_proposal()["content"])
    (lib / "model_assignment.json").write_text(json.dumps({"assignments": {people[0]: "m1"}}))
    with pytest.raises(ValueError, match="模型分配"):
        run_stability(ws, out=out, variant="新版")
    assert not out.exists()


def test_budget_and_order_follow_active_roster(project, monkeypatch):
    ws, people, _, out = project
    ws.inject_intervention("main", kind="remove_participant", content=people[1])
    stub = SessionMockBackend(ws.attitude_spec, actions=ws.action_options)
    monkeypatch.setattr("mirosim.project.runner.from_tier", lambda *a, **kw: stub)
    report = run_stability(ws, variant="修订", out=out, backend="openai", max_calls=12)
    assert report["orders"] == [people[::2], people[::-2]]
    assert stub.max_retries == 0
    assert len(rows(out / "recording.jsonl")) == report["estimated_calls"] == 12
