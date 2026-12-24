import json

import pytest

from mirosim import ROOT
from mirosim.core.gateway import BudgetExceeded
from mirosim.engines.panel import load_personas
from mirosim.project.continuity import session_recall
from mirosim.project.report import project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail


@pytest.fixture
def project(tmp_path):
    lib = ROOT / "examples/personas"
    ws = ProjectWorkspace.init(tmp_path, project_id="b", title="新品", template="brand", personas_dir=lib)
    return ws, [p["persona_id"] for p in load_personas(lib)[:2]]


@pytest.mark.parametrize("stage", ["discussion", "breakout", "caucus", "diffusion", "panel"])
def test_recall_only_reaches_its_owner(project, stage):
    ws, (a, b) = project
    source = ws.append_event(
        branch_id="main", session_id="first", stage_type="caucus", round_num=1, proposal_version="v0",
        actor_id=a, actor_role="stakeholder", source="model", event_type="speech", visibility=f"private:{a},c",
        public_payload={"speech": "我答应下周试用", "condition": "须可退货"},
        private_payload={"private_attitude": "B", "action_intent": "try", "private_note": "担心包装漏液"},
    )
    ws.fork_branch("alt")
    execute_project_session(ws, session_id="main_only", stage_type="panel", participant_ids=[a])
    ws.add_proposal("alt", title="调整", content="加厚包装")
    execute_project_session(ws, session_id="next", branch_id="alt", stage_type=stage, rounds=2,
                            participant_ids=[a, b], seed_persona_ids=[a, b], steps=1, moderator_mode="ai_moderator")
    recording = ws.sessions_dir / "next" / "recording.alt.jsonl"
    calls = [json.loads(line) for line in recording.read_text().splitlines()]
    assert {call["run_id"].split(":")[-1] for call in calls} >= {a, b}
    if stage in ("discussion", "breakout"):
        assert any(c["purpose"] == "session_moderator" for c in calls)
    for call in calls:
        user = call["request"]["user"]
        owner = call["run_id"].endswith(":" + a)
        for text in ("担心包装漏液", "我答应下周试用", "须可退货", '"行动意向": "try"', '"版本": "v0"'):
            assert (text in user) == owner
        assert "main_only" not in user
    detail = load_target_detail(ws.root, "project", branch_id="alt")
    steps = next(t["steps"] for t in detail["trajectories"] if t["actor_id"] == a)
    assert steps[-1]["recalled_event_ids"] == [source["event_id"]]
    assert "担心包装漏液" not in project_report(ws, "alt")


def test_recent_sessions_keep_last_speech_across_silence(project):
    ws, (a, _) = project
    for i, kind in enumerate(["speech"] * 4 + ["observer_update", "invalid_turn"]):
        ws.append_event(
            branch_id="main", session_id=f"s{min(i, 3)}", stage_type="discussion", round_num=max(1, i - 2),
            actor_id=a, actor_role="stakeholder", proposal_version="v0", source="model", event_type=kind,
            public_payload={"speech": "我会参加"} if kind == "speech" else {},
            private_payload={"private_attitude": "A", "private_note": str(i) * 300, "action_intent": "unknown"},
        )
    rows = session_recall(ws, "main", "next")[a]
    assert [r["场次"] for r in rows] == ["s1", "s2", "s3", "s3"]
    assert rows[-2]["本人发言"] == "我会参加" and "当时想法" not in rows[-2]
    assert rows[-1]["当时想法"] == "4" * 160 + "…"
    assert "行动意向" not in rows[-1]


def test_changed_choice_and_legacy_replay(project, monkeypatch):
    ws, (a, _) = project
    args = dict(participant_ids=[a], rounds=1, stage_type="discussion", session_id="meet")
    execute_project_session(ws, stage_type="panel", session_id="first", participant_ids=[a])
    before = ws.events_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("mirosim.project.session_engine.session_recall", lambda *_: {})
        execute_project_session(ws, **args)
    ws.events_path.write_bytes(before)
    execute_project_session(ws, replay=True, **args)
    assert not ws.branch_events()[-1]["private_payload"]["recalled_event_ids"]

    def answer(self, system, user, **kwargs):
        assert "当时内心态度" in user
        return json.dumps({"attitude": "C", "action_intent": "buy", "private_thought": "现在放心了"})

    monkeypatch.setattr(SessionMockBackend, "complete", answer)
    execute_project_session(ws, stage_type="panel", session_id="again", participant_ids=[a])
    last = session_recall(ws, "main", "later")[a][-1]
    assert (last["当时内心态度"], last["行动意向"], last["当时想法"]) == ("C", "buy", "现在放心了")
    assert len(session_recall(ws, "main", "meet")[a]) == 1


@pytest.mark.parametrize("stage", ["panel", "discussion", "diffusion"])
def test_missing_actions_are_not_recalled_as_first_option(project, monkeypatch, stage):
    ws, (a, _) = project
    ws.append_event(branch_id="main", session_id="legacy", stage_type="panel", round_num=1,
                    proposal_version="v0", actor_id=a, actor_role="stakeholder", source="model",
                    event_type="panel_response", visibility="private",
                    private_payload={"private_attitude": "A", "action_intent": "buy"})
    monkeypatch.setattr(SessionMockBackend, "complete", lambda *a, **kw: '{"attitude":"B","private_attitude":"B"}')
    execute_project_session(ws, stage_type=stage, session_id="missing", participant_ids=[a], steps=1, rounds=1)
    history = session_recall(ws, "main", "next")[a]
    assert [r["当时内心态度"] for r in history] == ["A", "B"]
    assert all("行动意向" not in r for r in history)


def test_legacy_diffusion_resume_keeps_recorded_path(project, monkeypatch):
    ws, (a, b) = project
    ws.config.pop("participation")
    execute_project_session(ws, stage_type="panel", session_id="first", participant_ids=[a, b])
    args = dict(stage_type="diffusion", session_id="spread", participant_ids=[a, b], steps=2, fanout=1)
    with monkeypatch.context() as patch:
        patch.setattr("mirosim.project.bridge_sessions.session_recall", lambda *_: {})
        patch.setattr(SessionMockBackend, "complete", lambda *a, **kw: json.dumps({
            "attitude": "A", "share": True, "share_text": "原始转述", "action_intent": "try",
        }))
        with pytest.raises(BudgetExceeded):
            execute_project_session(ws, **args, max_calls=1)
    events = ws.all_events()
    for e in events:
        if e["event_type"] == "diffusion_step":
            del e["private_payload"]["recalled_event_ids"]
    ws.events_path.write_text("".join(json.dumps(e) + "\n" for e in events))
    result = execute_project_session(ws, **args, max_calls=2)
    assert result["recorded_calls"] == result["summary"]["reached_count"] == 2


def test_resume_after_invalid_first_panel_reply(project, monkeypatch):
    ws, people = project
    args = dict(stage_type="panel", session_id="interrupted", participant_ids=people)
    with monkeypatch.context() as patch:
        patch.setattr(SessionMockBackend, "complete", lambda *a, **kw: "{}")
        with pytest.raises(BudgetExceeded):
            execute_project_session(ws, **args, max_calls=1)
    ws.fork_branch("after_failure")
    with pytest.raises(ValueError, match="已继承祖先分支"):
        execute_project_session(ws, **args, branch_id="after_failure")
    execute_project_session(ws, stage_type="panel", session_id="later", participant_ids=people)
    result = execute_project_session(ws, **args, max_calls=2)
    assert result["summary"]["valid_responses"] == 1
    assert len(result["summary"]["errors"]) == 1
    assert not ws.branch_events()[-1]["private_payload"]["recalled_event_ids"]
