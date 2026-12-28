"""日常刷到广告：不当评审问，不提示具体条件，结果不混进态度统计（全离线）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mirosim.cli import main as cli_main
from mirosim.project.encounter import REACTIONS, _parse
from mirosim.project.report import project_report
from mirosim.project.runner import estimate_session_calls, execute_project_session
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail

PERSONAS = Path(__file__).resolve().parents[1] / "examples" / "personas"
AD = "39 元，全国流量不限量，随便刷！"


@pytest.fixture
def ws(tmp_path: Path) -> ProjectWorkspace:
    proj = tmp_path / "ad"
    assert cli_main(["project", "init", "--dir", str(proj), "--id", "ad", "--title", "新套餐投放评审",
                     "--background", "投放前请大家讨论宣传方案", "--proposal", AD, "--personas", str(PERSONAS)]) == 0
    assert cli_main(["project", "invite", "--dir", str(proj), "--personas", str(PERSONAS), "--target-n", "3"]) == 0
    return ProjectWorkspace(proj)


def _run(ws: ProjectWorkspace, sid: str = "e1", **kwargs):
    return execute_project_session(ws, session_id=sid, stage_type="encounter",
                                   personas_dir=PERSONAS, **{"backend": "mock", **kwargs})


def _prompts(ws: ProjectWorkspace, sid: str = "e1") -> list[str]:
    return [json.loads(line)["request"]["user"]
            for f in (ws.sessions_dir / sid).glob("*.jsonl")
            for line in f.read_text(encoding="utf-8").splitlines()]


def test_prompt_shows_only_the_ad(ws: ProjectWorkspace) -> None:
    ws.config["role_materials"] = {"expert": "满 100GB 降速，半年后 59 元"}
    out = _run(ws)
    prompts = _prompts(ws)
    assert len(prompts) == out["recorded_calls"] == 3
    for prompt in prompts:
        assert AD in prompt
        for hint in ("评审", "摸底", "讨论", "方案", "限速", "降速", "涨价", "合约", "100GB", "59"):
            assert hint not in prompt


def test_past_reviews_are_not_recalled(ws: ProjectWorkspace) -> None:
    _run(ws, sid="e0")
    execute_project_session(ws, session_id="p1", stage_type="panel", personas_dir=PERSONAS, backend="mock")
    _run(ws)
    assert _prompts(ws) == _prompts(ws, "e0")


def test_results_stay_out_of_attitudes(ws: ProjectWorkspace) -> None:
    summary = _run(ws)["summary"]
    assert summary["valid_responses"] == sum(summary["reaction_distribution"].values()) == 3
    events = [e for e in ws.branch_events() if e["event_type"] == "encounter_response"]
    assert len(events) == 3
    assert all(e["visibility"] == "private" and "understanding" not in e["public_payload"] for e in events)
    assert not any("private_attitude" in e["private_payload"] for e in events)

    report = project_report(ws)
    assert "## 刷到广告的反应" in report
    assert events[0]["private_payload"]["understanding"] in report
    assert events[0]["private_payload"]["private_note"] not in report

    steps = [s for t in load_target_detail(ws.root, "project")["trajectories"] for s in t["steps"]]
    assert {s["reaction"] for s in steps if s["event_type"] == "encounter_response"} <= set(REACTIONS)


def test_report_counts_invalid_answers(ws: ProjectWorkspace, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("mirosim.project.encounter._parse", lambda _: (None, "不是合法 JSON 对象"))
    assert _run(ws)["summary"]["valid_responses"] == 0
    report = project_report(ws)
    assert "| e1 | v0 | 0 | 0 | 0 | 0 | 3 |" in report
    assert "以为自己会得到什么、付出什么 |" not in report


def test_no_section_without_encounter(ws: ProjectWorkspace) -> None:
    execute_project_session(ws, session_id="p1", stage_type="panel", personas_dir=PERSONAS, backend="mock")
    assert "## 刷到广告的反应" not in project_report(ws)


def test_budget_resume_and_no_rerun(ws: ProjectWorkspace) -> None:
    with pytest.raises(Exception):
        _run(ws, max_calls=1)
    _run(ws, max_calls=3)
    assert len([e for e in ws.branch_events() if e["event_type"] == "encounter_response"]) == 3
    with pytest.raises(ValueError):
        _run(ws)


def test_replay(ws: ProjectWorkspace) -> None:
    before = ws.events_path.read_text(encoding="utf-8")
    first = _run(ws)["summary"]
    ws.events_path.write_text(before, encoding="utf-8")
    (ws.sessions_dir / "e1" / "summary.main.json").unlink()
    assert _run(ws, replay=True)["summary"] == first


def test_no_briefing(ws: ProjectWorkspace) -> None:
    with pytest.raises(ValueError, match="纪要"):
        _run(ws, briefing_session_id="p1")


def test_estimate() -> None:
    est = estimate_session_calls(stage_type="encounter", participant_count=15)
    assert (est["estimated_calls"], est["rounds"]) == (15, 1)


@pytest.mark.parametrize("change", [{"reaction": "watch"}, {"reaction": ["go_for_it"]}, {"understanding": " "}])
def test_parse_rejects_without_guessing(change: dict) -> None:
    good = {"moment": "等单", "first_thought": "便宜", "reaction": "go_for_it", "understanding": "每月 39 元随便用"}
    assert _parse(json.dumps(good, ensure_ascii=False))[1] is None
    assert _parse(json.dumps({**good, **change}, ensure_ascii=False))[0] is None
