import json
import shutil
import threading
import urllib.request
from pathlib import Path

import pytest
import yaml

from mirosim import ROOT
from mirosim.engines.panel import load_personas
from mirosim.experiment.invitation import build_roster
from mirosim.experiment.model_pool import paused_personas
from mirosim.project import participation
from mirosim.project.report import project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.session_engine import _build_turn_order_and_speakers
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.server import create_server

CFG = yaml.safe_load((ROOT / "config/mbti_behavior_map.yaml").read_text())
MODELS = ROOT / "config/model_tiers.yaml"


@pytest.fixture
def project(tmp_path):
    lib = shutil.copytree(ROOT / "examples/personas", tmp_path / "lib")
    ids = [p["persona_id"] for p in load_personas(lib)]
    ws = ProjectWorkspace.init(tmp_path / "p", project_id="p", title="听证", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": pid} for pid in ids]})
    return ws, ids, lib


def answers(monkeypatch, choose):
    """choose(system) 返回参与意愿；其余字段沿用 Mock。"""
    real, sent = SessionMockBackend.complete, []

    def complete(self, system, user, **kwargs):
        sent.append((system, user))
        reply = json.loads(real(self, system, user, **kwargs))
        reply["participation"] = choose(system)
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    return sent


def name_of(lib, pid):
    return next(p["identity"]["name"] for p in load_personas(lib) if p["persona_id"] == pid)


def actors(ws, sid, rnd=None):
    return {e["actor_id"] for e in ws.branch_events("main") if e["session_id"] == sid
            and e["event_type"] in ("speech", "observer_update", "panel_response")
            and (rnd is None or e["round"] == rnd)}


def test_willingness_changes_speaking_odds_not_forced_calls():
    people = load_personas(ROOT / "examples/personas")
    pid = max(people, key=lambda p: p["psyche"]["mbti"]["axes"]["ei"])["persona_id"]

    def spoke(will, called=()):
        return sum(pid in _build_turn_order_and_speakers(
            people, behavior_cfg=CFG, seed=s, session_id="s", round_num=1, call_on_ids=set(called),
            chair_id=None, willingness={pid: will})[1] for s in range(400))

    assert spoke("speak") > spoke(None) > spoke("if_asked") > spoke("listen")
    assert spoke("listen", [pid]) == 400


def test_leaver_is_not_called_again_until_reinvited(project, monkeypatch):
    ws, ids, lib = project
    gone, name = ids[0], name_of(lib, ids[0])
    answers(monkeypatch, lambda system: "leave" if name in system else "speak")
    execute_project_session(ws, stage_type="discussion", session_id="d", rounds=2)
    assert actors(ws, "d", 1) == set(ids)
    assert actors(ws, "d", 2) == set(ids) - {gone}
    execute_project_session(ws, stage_type="panel", session_id="after")
    assert actors(ws, "after") == set(ids) - {gone}
    assert "主动离开" in project_report(ws)

    ws.inject_intervention(branch_id="main", session_id="x", kind="add_participant", content=gone)
    assert participation.left(ws.branch_events("main")) == []
    execute_project_session(ws, stage_type="panel", session_id="back")
    assert actors(ws, "back") == set(ids)


def test_leaving_midway_through_panel_keeps_that_panel_whole(project, monkeypatch):
    ws, ids, _ = project
    answers(monkeypatch, lambda system: "leave")
    execute_project_session(ws, stage_type="panel", session_id="p")
    assert actors(ws, "p") == set(ids)
    with pytest.raises(ValueError, match="离场"):
        execute_project_session(ws, stage_type="discussion", session_id="d")


def test_everyone_leaving_stops_the_discussion_without_more_calls(project, monkeypatch):
    ws, ids, _ = project
    sent = answers(monkeypatch, lambda system: "leave")
    result = execute_project_session(ws, stage_type="discussion", session_id="d", rounds=3,
                                     moderator_mode="ai_moderator")
    assert len(sent) == len(ids) + 1
    assert result["summary"]["rounds_executed"] == 1


def test_choice_is_private_and_bad_answers_are_not_filled(project, monkeypatch):
    ws, ids, _ = project
    answers(monkeypatch, lambda system: "whatever")
    execute_project_session(ws, stage_type="discussion", session_id="d", rounds=1)
    replies = [e for e in ws.branch_events("main") if e["actor_id"] in ids]
    assert all(e["private_payload"]["participation"] is None for e in replies)
    assert not any("participation" in e["public_payload"] for e in replies)


def test_old_projects_keep_their_prompts(project, monkeypatch):
    ws, _, _ = project
    config = {k: v for k, v in ws.config.items() if k != "participation"}
    ws.config_path.write_text(yaml.safe_dump(config, allow_unicode=True))
    ws = ProjectWorkspace.open(ws.root)
    sent = answers(monkeypatch, lambda system: "leave")
    execute_project_session(ws, stage_type="discussion", session_id="d", rounds=2)
    assert not any("participation" in user for _, user in sent)
    assert actors(ws, "d", 2) == actors(ws, "d", 1)


def test_retired_model_pauses_its_people(project):
    ws, ids, lib = project
    assignments = dict.fromkeys(ids, "kimi") | {ids[0]: "retired"}
    paused = paused_personas(assignments, MODELS)
    assert paused == {ids[0]}
    people = load_personas(lib)
    roster = build_roster(people, topic="t", recommend_target_n=len(ids),
                          model_assignments=assignments, paused_ids=paused)
    assert {m["persona_id"] for m in roster["members"]} == set(ids[1:])
    assert roster["paused"] == [ids[0]] and roster["shortfall"] == 1
    with pytest.raises(ValueError, match="停用"):
        build_roster(people, topic="t", pin=[ids[0]], model_assignments=assignments, paused_ids=paused)

    path = lib / "model_assignment.json"
    for bad, message in ((assignments, "暂停参会"), (dict.fromkeys(ids[1:], "kimi"), "尚未分配模型")):
        path.write_text(json.dumps({"version": 1, "assignments": bad}))
        with pytest.raises(ValueError, match=message):
            execute_project_session(ws, stage_type="panel", backend="openai", use_pool=True, max_calls=9)


def test_empty_pool_pauses_everyone_but_missing_pool_does_not(tmp_path):
    models = tmp_path / "models.yaml"
    models.write_text("persona_pool: []")
    assert paused_personas({"a": "kimi"}, models) == {"a"}
    models.write_text("tiers: {}")
    assert paused_personas({"a": "kimi"}, models) == set()


def test_web_invite_uses_the_library_models_config(project, tmp_path, monkeypatch):
    ws, ids, lib = project
    (lib / "model_assignment.json").write_text(json.dumps({"version": 1, "assignments": dict.fromkeys(ids, "local")}))
    models = tmp_path / "models.yaml"
    models.write_text("persona_pool: [{member: local, tier: x}]")
    monkeypatch.chdir(tmp_path)
    server = create_server(tmp_path, personas_dir=lib, port=0, models_path=Path("models.yaml"))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/api/project/"

        def post(name, **body):
            request = urllib.request.Request(url + name, json.dumps({"path": "p", **body}).encode(),
                                             {"Content-Type": "application/json", "X-MiroSim-Request": "1"})
            return json.load(urllib.request.urlopen(request))

        assert len(post("invite", target_n=len(ids))["roster"]["members"]) == len(ids)
        assert str(models.resolve()) in post("estimate", stage_type="panel")["cli_command"]
    finally:
        server.shutdown()
        server.server_close()
