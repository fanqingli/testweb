import json
import shutil

import pytest
import yaml

from mirosim import ROOT
from mirosim.engines.panel import load_personas
from mirosim.project.report import project_report
from mirosim.project.roles import pick_representatives, role_summary
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.stability import run_stability
from mirosim.project.workspace import ProjectWorkspace


@pytest.fixture
def ws(tmp_path):
    lib = shutil.copytree(ROOT / "examples/personas", tmp_path / "lib")
    source = load_personas(lib)
    for i, name in enumerate(("丁一", "丁二", "丁三")):
        card = json.loads(json.dumps(source[i]))
        card["persona_id"] = f"p_extra_{i}"
        card["identity"]["name"] = name
        (lib / f"p_extra_{i}.json").write_text(json.dumps(card, ensure_ascii=False))
    ws = ProjectWorkspace.init(tmp_path / "p", project_id="p", title="听证", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": p["persona_id"]} for p in load_personas(lib)]})
    return ws


def ids(ws):
    return [m["persona_id"] for m in ws.load_roster()["members"]]


def say(ws, pid, *, public=None, private="support", will=None, sid="b__g1", stage="breakout", **pub):
    spoke = public is not None
    return ws.append_event(
        branch_id="main", session_id=sid, stage_type=stage, round_num=1, proposal_version="v0",
        actor_id=pid, actor_role="stakeholder", source="model",
        event_type="speech" if spoke else "observer_update",
        visibility=("group:" + sid.partition("__")[2] if stage == "breakout" else "public") if spoke else "self",
        public_payload={"speech": "原话", "speech_act": "statement", "public_attitude": public, **pub} if spoke else {},
        private_payload={"private_attitude": private, "participation": will},
    )


def rep(ws, gid="g1"):
    return pick_representatives(ws, branch_id="main", source="b", seed=1)["groups"][gid]["representative"]


def capture(monkeypatch):
    real, sent = SessionMockBackend.complete, []

    def complete(self, system, user, **kwargs):
        sent.append(user)
        return real(self, system, user, **kwargs)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    return sent


def test_representative_follows_public_majority_not_private_views(ws):
    a, b, c, d = ids(ws)[:4]
    say(ws, a, public="oppose", private="support", will="if_asked")
    say(ws, b, public="oppose", private="support", will="listen")
    say(ws, c, public="support", private="oppose", will="speak")
    assert rep(ws) == a
    say(ws, d, public="oppose", will="speak")
    assert rep(ws) == d
    ws.inject_intervention(branch_id="main", session_id="x", kind="remove_participant", content=d)
    assert rep(ws) == a


def test_nobody_willing_means_no_representative(ws):
    a, b, c = ids(ws)[:3]
    say(ws, a, public="oppose", will="listen")
    say(ws, b, will=None)
    assert rep(ws) is None
    with pytest.raises(ValueError, match="无人愿意"):
        execute_project_session(ws, session_id="reps", representatives_of="b")
    say(ws, c, sid="b__g2", will="speak")
    assert rep(ws, "g2") == c


def test_representatives_meeting_keeps_its_members_across_rounds(ws, monkeypatch):
    a, b, c, d = ids(ws)[:4]
    say(ws, a, public="oppose", will="speak")
    say(ws, b, public="oppose", will="listen")
    say(ws, c, sid="b__g2", public="support", will="speak")
    ws.inject_intervention(branch_id="main", session_id="x", kind="add_participant", content=d)
    plan = execute_project_session(ws, session_id="reps", representatives_of="b", rounds=1, dry_run=True)
    assert plan["estimate"]["estimated_calls"] == 2
    assert not any(e["session_id"] == "reps" for e in ws.branch_events("main"))
    sent = capture(monkeypatch)
    execute_project_session(ws, session_id="reps", representatives_of="b", rounds=1)
    assert all("代表会" in user and "g2 组" in user for user in sent)
    say(ws, a, public="support", will="listen")
    execute_project_session(ws, session_id="reps", rounds=1, start_round=2)
    turns = [e for e in ws.branch_events("main") if e["session_id"] == "reps"
             and e["event_type"] in ("speech", "observer_update")]
    assert {(e["round"], e["actor_id"]) for e in turns} == {(r, p) for r in (1, 2) for p in (a, c)}
    assert {e["actor_id"] for e in turns if e["round"] == 1 and e["event_type"] == "speech"} == {a, c}
    assert sum(e["event_type"] == "representatives" for e in ws.branch_events("main")) == 1
    assert "代表 g1 组" in project_report(ws)


def test_representatives_need_participation_and_a_breakout(ws):
    with pytest.raises(ValueError, match="没有分组讨论"):
        execute_project_session(ws, representatives_of="none")
    with pytest.raises(ValueError, match="只用于同场讨论"):
        execute_project_session(ws, stage_type="panel", representatives_of="b")
    ws.config_path.write_text(yaml.safe_dump(dict(ws.config, participation=False), allow_unicode=True))
    with pytest.raises(ValueError, match="participation"):
        execute_project_session(ProjectWorkspace.open(ws.root), representatives_of="b")


@pytest.mark.parametrize("enabled", [True, False])
def test_wanting_to_share_is_not_always_passing_on(ws, monkeypatch, enabled):
    ws.config_path.write_text(yaml.safe_dump(dict(ws.config, participation=enabled), allow_unicode=True))
    ws = ProjectWorkspace.open(ws.root)
    real = SessionMockBackend.complete

    def complete(self, *args, **kwargs):
        return json.dumps(json.loads(real(self, *args, **kwargs)) | {"share": True, "share_text": "听说了"}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    monkeypatch.setattr("mirosim.project.bridge_sessions.hard_params", lambda *a: {"share_propensity": 0.0})
    execute_project_session(ws, stage_type="diffusion", session_id="d", steps=2)
    events = ws.branch_events("main")
    assert any(e["event_type"] == "share_edge" for e in events) is not enabled
    step = next(e for e in events if e["event_type"] == "diffusion_step")
    last = [e["public_payload"] for e in events if e["event_type"] == "diffusion_step" and e["round"] == 2]
    assert not any(p["passed_on"] for p in last) and bool(last) is not enabled
    assert step["public_payload"]["share"] and step["public_payload"]["passed_on"] is not enabled


def test_report_counts_followers_without_naming_them(ws):
    a, b, c, d = ids(ws)[:4]
    for pid in (b, c):
        say(ws, pid, sid="p", stage="panel", private="support")
    loud = say(ws, a, sid="d", stage="discussion", public="oppose", speech_act="question")
    say(ws, d, sid="d", stage="discussion", public="support")
    say(ws, b, sid="d", stage="discussion", private="oppose")
    say(ws, c, sid="d", stage="discussion", private="indifferent")
    data = role_summary(ws)
    session = data["sessions"]["d"]
    assert session["silent"] == sorted((b, c)) and session["first"]["question"] == (a, loud["event_id"])
    assert data["silent_shifts"] == 2
    assert data["followed"][a]["events"] == {loud["event_id"]} and d not in data["followed"]
    report = project_report(ws)
    followed = report.split("谁可能带动了沉默者")[1].split("## 公开冲突演化")[0]
    names = {p["persona_id"]: p["identity"]["name"] for p in load_personas(ws.root.parent / "lib")}
    assert not any(names[pid] in followed or pid in followed for pid in (b, c))


def test_single_silent_person_is_not_exposed(ws):
    a, b = ids(ws)[:2]
    say(ws, b, sid="p", stage="panel", private="support")
    say(ws, a, sid="d", stage="discussion", public="oppose", private="oppose")
    say(ws, b, sid="d", stage="discussion", private="oppose")
    assert role_summary(ws)["silent_shifts"] == 0
    assert "| 不单列 |" in project_report(ws)


def test_without_person_compares_only_the_others(ws, tmp_path, monkeypatch):
    gone, *others = ids(ws)
    say(ws, gone, sid="d", stage="discussion", public="oppose")
    n, out = len(others), tmp_path / "out"
    assert run_stability(ws, without=gone, out=out, dry_run=True)["estimated_calls"] == 3 * (3 * n + 2)
    sent = capture(monkeypatch)
    report = run_stability(ws, without=gone, out=out)
    assert len(sent) == 3 * (3 * n + 2) and report["past_speeches"] == 1
    for pair in report["pairs"]:
        assert set(pair["B"]) == set(others) and set(pair["A"]) == set(pair["C"]) == {gone, *others}
    assert all(set(f["by_person"]) == set(others) and f["overall"]["n"] == n for f in report["findings"])
    for bad in ({"without": "nobody"}, {}, {"without": gone, "variant": "x"}):
        with pytest.raises(ValueError):
            run_stability(ws, out=tmp_path / "bad", **bad)
