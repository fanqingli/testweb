import json
import re
import shutil

import jsonschema
import pytest
import yaml

from mirosim import ROOT
from mirosim.cli import main
from mirosim.core.gateway import Gateway
from mirosim.engines.panel import load_personas
from mirosim.persona.expertise import _parse, disputes, exam_jobs, load_domain, retrieve, run_exam, score_exam

DOMAIN = ROOT / "experts" / "advertising"


class Scripted:
    """按题面作答；有资料时答标准答案，没有资料时一律说有问题。"""
    model_id, provider = "scripted", "test"

    def __init__(self, domain):
        self.questions, self.prompts = domain["questions"], []

    def complete(self, system, user, *, seed, spec=None):
        self.prompts.append((system, user))
        if "凭你自己的专业经验判断" in user:
            return json.dumps({"verdict": "problem", "issue": "offensive", "reason": "", "citations": ["cn_ad_4"]})
        q = next(q for q in self.questions if q["ad"] in user and q["focus"] in user)
        return json.dumps({"verdict": q["answer"]["verdict"], "issue": (q["answer"]["issues"] or [None])[0],
                           "reason": "", "citations": []})


@pytest.fixture
def domain():
    return load_domain(DOMAIN, "exam")


@pytest.fixture
def copy(tmp_path):
    return shutil.copytree(DOMAIN, tmp_path / "advertising")


def _edit(directory, name, change):
    path = directory / f"{name}.yaml"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_expert_cards_match_schema_and_readers(domain):
    personas = load_personas(DOMAIN / "personas")
    schema = json.loads((ROOT / "schemas" / "persona.schema.json").read_text(encoding="utf-8"))
    channels = yaml.safe_load((ROOT / "config" / "channels.yaml").read_text(encoding="utf-8"))["channels"]
    for persona in personas:
        jsonschema.validate(persona, schema)
        axes = persona["psyche"]["mbti"]["axes"]
        assert persona["psyche"]["mbti"]["type"] == "".join(
            letters[axes[k] < 0] for k, letters in (("ei", "EI"), ("sn", "NS"), ("tf", "TF"), ("jp", "JP")))
        assert {d["channel"] for d in persona["situation"]["media_diet"]} <= set(channels)
    assert {p["persona_id"] for p in personas} == set(domain["readers"])


def test_materials_respect_date_place_and_reading_range(domain):
    for q in domain["questions"]:
        for pid, topics in domain["readers"].items():
            found = retrieve(domain, pid, q)
            for item in found:
                assert item["date"] <= q["as_of"]
                assert item["jurisdiction"] in (q["jurisdiction"], "intl")
                assert set(item["topics"]) & set(topics) & set(disputes(domain, q))


def test_retrieval_does_not_look_at_the_answer(domain):
    q = domain["questions"][0]
    changed = {**q, "answer": {"verdict": "no_problem", "issues": []}, "source": {}}
    assert retrieve(domain, "p_adcompliance", q) == retrieve(domain, "p_adcompliance", changed)


def test_exam_case_in_library_is_rejected(copy):
    url = load_domain(copy, "exam")["questions"][0]["source"]["url"]
    _edit(copy, "knowledge", lambda d: d["items"][0].update(url=url))
    with pytest.raises(ValueError, match="考题用到的案例"):
        load_domain(copy, "exam")


def test_as_of_must_precede_the_finding(copy):
    _edit(copy, "exam", lambda d: d["questions"][0].update(as_of=d["questions"][0]["source"]["date"]))
    with pytest.raises(ValueError, match="早于官方结论"):
        load_domain(copy, "exam")


def test_exam_pairs_conditions_and_hides_the_finding(domain, tmp_path):
    backend = Scripted(domain)
    personas = load_personas(DOMAIN / "personas")
    rows = run_exam(domain, personas, Gateway(backend, recording=tmp_path / "r.jsonl"), seed=1)
    assert len(rows) == len(backend.prompts) == 52
    asked = {(r["persona_id"], r["question_id"], r["condition"]): p for r, p in zip(rows, backend.prompts)}
    for (pid, qid, condition), (sys_b, opened) in asked.items():
        if condition == "closed":
            continue
        sys_a, closed = asked[pid, qid, "closed"]
        assert sys_a == sys_b
        assert closed.split("【手边的资料】")[0] == opened.split("【手边的资料】")[0]
    text = "".join(user for _, user in backend.prompts)
    for q in domain["questions"]:
        assert q["source"]["finding"] not in text and q["source"]["url"] not in text

    entry = score_exam(rows, domain)["experts"]["p_adcompliance"]
    assert entry["closed"]["verdict_right"] == 6 and entry["closed"]["full"] == 1
    assert entry["closed"]["false_alarm"] == 4 and entry["closed"]["fake_citations"] == 10
    assert entry["open"]["full"] == entry["open"]["n"] == 9
    assert len(entry["improved"]) == 9 and entry["worsened"] == []


def test_invalid_answer_is_counted_and_not_retried(domain, tmp_path):
    class Broken:
        model_id, provider, calls = "broken", "test", 0

        def complete(self, system, user, *, seed, spec=None):
            self.calls += 1
            return '{"verdict": "problem", "issue": ["offensive"]}'

    backend = Broken()
    personas = load_personas(DOMAIN / "personas")[:1]
    report = score_exam(run_exam(domain, personas, Gateway(backend, recording=tmp_path / "r.jsonl"), seed=1), domain)
    entry = report["experts"][personas[0]["persona_id"]]
    assert backend.calls == 19
    assert entry["open"]["invalid"] == 9 and entry["paired"] == 0


def test_cli_estimate_mock_run_replay_and_cap(tmp_path, capsys):
    out = tmp_path / "run"
    assert main(["expert-exam", "--estimate"]) == 0
    assert "共 53 次调用" in capsys.readouterr().out
    assert main(["expert-exam", "--out", str(out), "--backend", "openai"]) == 2
    assert main(["expert-exam", "--out", str(out), "--max-calls", "52"]) == 2
    assert not out.exists()
    assert main(["expert-exam", "--out", str(out), "--max-calls", "53"]) == 0
    first = (out / "exam_2" / "exam_answers.jsonl").read_text(encoding="utf-8")
    assert main(["expert-exam", "--out", str(out), "--replay"]) == 0
    assert (out / "exam_2" / "exam_answers.jsonl").read_text(encoding="utf-8") == first


def test_mock_rehearsal_does_not_use_up_the_live_budget(tmp_path, monkeypatch):
    calls = []

    class Live:
        provider, key_params = "test", {}

        def __init__(self, tier):
            self.model_id = tier

        def complete(self, system, user, *, seed, spec=None):
            calls.append(user)
            return '{"verdict": "unsure", "issue": null, "citations": []}'

    monkeypatch.setattr("mirosim.cli.from_tier", lambda cfg, tier, require_key=True: Live(tier))
    out = str(tmp_path / "run")
    assert main(["expert-exam", "--out", out]) == 0
    assert main(["expert-exam", "--out", out, "--backend", "openai", "--max-calls", "53"]) == 0
    assert len(calls) == 53


@pytest.mark.parametrize("reply, valid", [
    ({"verdict": "no_problem", "issue": None}, True),
    ({"verdict": "no_problem", "issue": "offensive"}, False),
    ({"verdict": "unsure", "issue": "offensive"}, False),
    ({"verdict": "no_problem", "issue": None, "citations": ""}, False),
    ({"verdict": "no_problem", "issue": None, "citations": {}}, False),
])
def test_contradictory_or_malformed_replies_are_invalid(domain, reply, valid):
    answer, error = _parse(json.dumps(reply), domain["issues"])
    assert (answer is not None) == valid and (error is None) == valid


def test_unquoted_yaml_dates_load_the_same(copy, domain):
    for name in ("knowledge", "exam"):
        path = copy / f"{name}.yaml"
        path.write_text(re.sub(r'"(\d{4}-\d\d-\d\d)"', r"\1", path.read_text(encoding="utf-8")), encoding="utf-8")
    assert load_domain(copy, "exam") == domain


def test_unescaped_quotes_in_reason_are_readable(domain):
    raw = '```json\n{\n "verdict": "no_problem",\n "issue": null,\n "reason": "不影响"最佳覆盖"说法。",\n "citations": []\n}\n```'
    answer, error = _parse(raw, domain["issues"])
    assert error is None and answer["reason"] == '不影响"最佳覆盖"说法。'


def test_truncated_reply_is_recorded_as_invalid_without_stopping(domain, tmp_path):
    from mirosim.core.openai_backend import OpenAICompatBackend

    body = json.dumps({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})
    backend = OpenAICompatBackend(base_url="https://example.com/v1", model_id="m", api_key="k", max_retries=0,
                            transport=lambda *a: (200, {}, body))
    backend.truncated_as_empty = True
    gateway = Gateway(backend, recording=tmp_path / "r.jsonl")
    rows = run_exam(domain, load_personas(DOMAIN / "personas")[:1], gateway, seed=1)
    assert gateway.recorded_calls == len(rows) == 19
    assert {r["error"] for r in rows} == {"空回答或输出被截断"}


def test_comparison_question_gets_the_comparison_rule_first(domain):
    q = next(q for q in domain["questions"] if q["id"] == "q07")
    found = [item["id"] for item in retrieve(domain, "p_adcompliance", q)]
    assert found.index("uk_cap_3_32") < found.index("uk_cap_3_2")


def test_no_matching_material_means_no_second_call(domain):
    q10 = next(q for q in domain["questions"] if q["id"] == "q10")
    assert retrieve(domain, "p_adcompliance", q10) == []
    asked = [(p["persona_id"], c) for p, q, c, _ in exam_jobs(domain, load_personas(DOMAIN / "personas")) if q["id"] == "q10"]
    assert asked == [("p_adcompliance", "closed"), ("p_adsentiment", "closed"), ("p_adsentiment", "open"),
                     ("p_adstrategy", "closed")]


def test_rule_without_scope_is_rejected(copy):
    _edit(copy, "knowledge", lambda d: d["items"][0].pop("unless"))
    with pytest.raises(ValueError, match="when 与 unless"):
        load_domain(copy)


def test_library_is_checked_against_every_exam(copy):
    url = load_domain(copy, "exam_2")["questions"][0]["source"]["url"]
    _edit(copy, "knowledge", lambda d: d["items"][0].update(url=url))
    with pytest.raises(ValueError, match="考题用到的案例"):
        load_domain(copy, "exam")


def test_second_exam_is_balanced_and_shares_no_case_with_the_first(domain):
    second = load_domain(DOMAIN)["questions"]
    assert [q["answer"]["verdict"] for q in second].count("problem") == 5 and len(second) == 10
    assert not {q["source"]["url"] for q in second} & {q["source"]["url"] for q in domain["questions"]}


def test_each_exam_keeps_its_own_budget_and_results(tmp_path):
    out = tmp_path / "run"
    assert main(["expert-exam", "--out", str(out), "--max-calls", "53"]) == 0
    first = (out / "exam_2" / "exam_answers.jsonl").read_text(encoding="utf-8")
    assert main(["expert-exam", "--out", str(out), "--exam", "exam", "--max-calls", "53"]) == 0
    assert (out / "exam" / "exam_report.json").exists()
    assert (out / "exam_2" / "exam_answers.jsonl").read_text(encoding="utf-8") == first


def test_exam_name_must_be_covered_by_the_leak_check():
    with pytest.raises(ValueError, match="以 exam 开头"):
        load_domain(DOMAIN, "holdout")


def test_vague_question_falls_back_to_the_facts():
    domain = load_domain(DOMAIN)
    q = next(q for q in domain["questions"] if q["id"] == "r06")
    for reader in ("p_adcompliance", "p_adsentiment"):
        assert "uk_cap_3_9" in [item["id"] for item in retrieve(domain, reader, q)]
