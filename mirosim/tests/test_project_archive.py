import json

import pytest

from mirosim import ROOT
from mirosim.cli import main
from mirosim.engines.panel import load_personas
from mirosim.persona.memory import MemoryStore, BASE_WORLD
from mirosim.project.archive import archive_project, inherit_project, prior_context
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.workspace import ProjectWorkspace


def test_archive_fork_and_inherit(tmp_path, monkeypatch):
    lib = ROOT / "examples/personas"
    a, b = [p["persona_id"] for p in load_personas(lib)[:2]]
    ws = ProjectWorkspace.init(tmp_path / "old", project_id="old", title="听证")

    def turn(pid, val):
        ws.append_event(branch_id="main", session_id="meet", stage_type="discussion", round_num=1,
                        proposal_version="v0", actor_id=pid, actor_role="stakeholder", source="model",
                        event_type="speech", public_payload={"speech_act": "challenge", "speech": "我质疑"},
                        private_payload={"private_note": "不可复述", "private_attitude": val})

    turn(a, "独有态度")
    ws.fork_branch("alt")
    turn(b, "分叉后")
    snap = tmp_path / "snap"
    assert main(["project", "archive", "--dir", str(ws.root), "--branch", "alt", "--out", str(snap)]) == 0
    assert json.loads((snap / "tags.json").read_text()) == {a: ["hist:active_debater", "hist:joined:old"]}
    assert not MemoryStore(snap).visible_memories(a, BASE_WORLD)
    with pytest.raises(ValueError, match="已存在"):
        archive_project(ws, "alt", snap)
    earlier = ProjectWorkspace.init(tmp_path / "back", project_id="back", title="回测", as_of_date="2025-01-01")
    with pytest.raises(ValueError, match="未来"):
        inherit_project(earlier, snap)

    new = ProjectWorkspace.init(tmp_path / "new", project_id="new", title="复盘", personas_dir=str(lib))
    assert main(["project", "inherit", "--dir", str(new.root), "--from-archive", str(snap)]) == 0
    assert main(["project", "invite", "--dir", str(new.root), "--personas", str(lib),
                 "--require", "hist:active_debater"]) == 0
    assert [m["persona_id"] for m in new.load_roster()["members"]] == [a]
    assert not prior_context(new, b)
    calls = []
    original = SessionMockBackend.complete

    def capture(self, system, user, **kwargs):
        calls.append(user)
        return original(self, system, user, **kwargs)

    monkeypatch.setattr(SessionMockBackend, "complete", capture)
    execute_project_session(new, participant_ids=[a, b], rounds=1, moderator_mode="ai_moderator")
    assert len(calls) == 3 and "独有态度" not in calls[0]
    assert sum("独有态度" in prompt for prompt in calls) == 1
    assert all("不可复述" not in prompt and "分叉后" not in prompt for prompt in calls)
    next_snap = tmp_path / "again"
    meta = archive_project(new, "main", next_snap)
    assert len(MemoryStore(next_snap).visible_memories(a, meta["world"])) == 2


def test_silent_passes_are_not_speeches(tmp_path):
    ws = ProjectWorkspace.init(tmp_path / "old", project_id="old", title="讨论")
    for n in (1, 2):
        ws.append_event(branch_id="main", session_id="meet", stage_type="discussion", round_num=n,
                        proposal_version="v0", actor_id="p_a", actor_role="stakeholder", source="model",
                        event_type="speech", public_payload={"speech_act": "pass", "speech": ""})
    snap = tmp_path / "snapshot"
    archive_project(ws, "main", snap)
    assert json.loads((snap / "tags.json").read_text())["p_a"] == ["hist:joined:old", "hist:silent_observer"]
