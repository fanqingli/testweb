import json

import pytest

from mirosim import ROOT
from mirosim.cli import main
from mirosim.engines.panel import load_personas
from mirosim.project.report import project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.session_engine import run_decision_session
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail


@pytest.mark.parametrize("template,kind,stage", [
    ("brand", "choice_among_options", "breakout"),
    ("crisis", "likert_scale", "diffusion"),
    ("policy", "stance_enum", "discussion"),
])
def test_template_cli_roundtrip(tmp_path, template, kind, stage):
    directory = ["--dir", str(tmp_path)]
    people = ["--personas", str(ROOT / "examples/personas")]
    assert main(["project", "init", *directory, *people, "--id", "demo", "--title", "试验",
                 "--template", template, "--proposal", "覆盖预填值", "--resolution", "vote"]) == 0
    ws = ProjectWorkspace.open(tmp_path)
    assert ws.attitude_spec.kind == kind and ws.config["resolution"] == "vote"
    assert stage in ws.config["suggested_stages"] and ws.latest_proposal()["content"] == "覆盖预填值"
    assert main(["project", "invite", *directory, *people, "--target-n", "3"]) == 0
    for step in ("panel", stage):
        assert main(["project", "run-session", *directory, "--stage-type", step, "--session-id", step]) == 0
        events = [e for e in ws.branch_events() if e["stage_type"] == step]
        assert events and not any(e["event_type"] == "invalid_turn" for e in events)
    assert main(["project", "report", *directory, "--out", str(tmp_path / "audit.md")]) == 0
    assert "未经现实数据校准" in (tmp_path / "audit.md").read_text()


def test_crisis_after_public_news(tmp_path, monkeypatch):
    lib = ROOT / "examples/personas"
    ws = ProjectWorkspace.init(tmp_path, project_id="c", title="危机", template="crisis", personas_dir=str(lib))
    ws.inject_intervention("main", kind="news", content="公开说明")
    ws.inject_intervention("main", kind="news", content="不可见", visibility="self")
    prompts = []
    original = SessionMockBackend.complete

    def capture(self, system, user, **kwargs):
        prompts.append(user)
        return original(self, system, user, **kwargs)

    monkeypatch.setattr(SessionMockBackend, "complete", capture)
    for stage in ("diffusion", "panel"):
        execute_project_session(ws, stage_type=stage, steps=1,
                                participant_ids=[load_personas(lib)[0]["persona_id"]])
    assert len(prompts) == 2 and all("公开说明" in p and "不可见" not in p for p in prompts)


def test_decision_on_initial_fork(tmp_path):
    ws = ProjectWorkspace.init(tmp_path, project_id="fork", title="初始", template="policy")
    ws.fork_branch("alt", at_seq=0)
    run_decision_session(ws, session_id="end", branch_id="alt", resolution="vote")
    detail = load_target_detail(tmp_path, "project", branch_id="alt")
    assert detail["outcome"]["public_outcome"]["resolution"]["mode"] == "vote"


def test_brand_decision_keeps_purchase_intent_private(tmp_path):
    ws = ProjectWorkspace.init(tmp_path, project_id="b", title="新品", template="brand")
    ws.append_event(branch_id="main", session_id="test", stage_type="panel", round_num=1,
                    proposal_version="v0", actor_id="a", actor_role="stakeholder", source="model",
                    event_type="panel_response", visibility="private",
                    private_payload={"private_attitude": "A", "action_intent": "skip"})
    summary = run_decision_session(ws, session_id="end", source_session_id="test")
    assert summary["outcome"]["action_outcome"]["individual_choices"] == {"skip": 1}
    public = ws.branch_events()[-1]["public_payload"]
    assert "skip" not in str(public) and "choice_distribution" not in public["resolution"]
    ws.append_event(branch_id="main", session_id="other", stage_type="panel", round_num=1,
                    proposal_version="v0", actor_id="b", actor_role="stakeholder", source="model",
                    event_type="panel_response", visibility="private",
                    private_payload={"private_attitude": "B", "action_intent": "try"})
    detail = load_target_detail(tmp_path, "project")
    assert detail["outcome"] == summary["outcome"]
    assert detail["decision_choices"] == {"skip": 1}
    assert detail["current_outcome"]["action_outcome"]["individual_choices"] == {"skip": 1, "try": 1}
    assert detail["current_outcome"]["coverage"]["action_n"] == 2
    ws.fork_branch("original")
    ws.add_proposal("main", title="新版", content="调整定价")
    ws.append_event(branch_id="main", session_id="again", stage_type="panel", round_num=1,
                    proposal_version="v1", actor_id="a", actor_role="stakeholder", source="model",
                    event_type="panel_response", visibility="private",
                    private_payload={"private_attitude": "A", "action_intent": "buy"})
    detail = load_target_detail(tmp_path, "project")
    assert detail["decision_choices"] is None
    current = detail["outcome"]
    assert current["proposal_version"] == "v1"
    assert current["action_outcome"]["individual_choices"] == {"buy": 1}
    comparison = ws.compare_branches("original", "main")
    assert comparison["branch_a"]["action_distribution"] == {"skip": 1, "try": 1}
    assert comparison["branch_b"]["action_distribution"] == {"buy": 1}
    assert comparison["branch_b"]["private_attitude"] == {"A": 1}
    assert "行动（1 人）" in project_report(ws)


@pytest.mark.parametrize("stage", ["panel", "diffusion", "discussion"])
@pytest.mark.parametrize("malformed", [False, True])
def test_bad_replies_do_not_become_purchases(tmp_path, monkeypatch, stage, malformed):
    lib = ROOT / "examples/personas"
    ws = ProjectWorkspace.init(tmp_path, project_id="b", title="新品", template="brand", personas_dir=str(lib))
    pid = load_personas(lib)[0]["persona_id"]
    ws.fork_branch("before")
    raw = "invalid" if malformed else json.dumps({
        "attitude": "A", "private_attitude": "A", "public_attitude": "A",
        "speech": "喜欢 A", "mindshare_stage": "aware", "action_intent": "unknown",
    })
    monkeypatch.setattr(SessionMockBackend, "complete", lambda *a, **kw: raw)
    execute_project_session(ws, stage_type=stage, participant_ids=[pid], steps=1, rounds=1)
    result = ws.compare_branches("before", "main")["branch_b"]
    assert result["coverage"]["invalid_turns"] == int(malformed)
    assert result["coverage"]["invalid_actions"] == int(not malformed)
    assert result["private_attitude"] == ({} if malformed else {"A": 1})
    assert not result["action_distribution"]
    assert "行动（0 人）" in project_report(ws)
