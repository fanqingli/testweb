import json
import shutil
from types import SimpleNamespace

import pytest

from mirosim import ROOT
from mirosim.engines.panel import load_personas
from mirosim.project import facilitation, session_engine
from mirosim.project.runner import SessionMockBackend, execute_project_session
from mirosim.project.workspace import ProjectWorkspace

NAMES = {"a": "甲", "b": "乙", "c": "丙", "d": "丁"}
ALL = list(NAMES)


def speech(i, pid, rnd, act="statement", **kw):
    return {"event_id": f"ev_{i}", "event_type": "speech", "actor_id": pid, "round": rnd,
            "public_payload": {"speech": "话", "speech_act": act}, **kw}


def pick(state, asked, eligible=ALL, keep=()):
    return facilitation.choose(state, asked, NAMES, eligible, keep=set(keep), seed=1, session_id="s", round_num=3)


def test_quiet_people_are_invited_first_and_filled_in():
    state = facilitation.situation([speech(1, "a", 1)], NAMES, ALL, 2)
    assert state["quiet"] == ["b", "c", "d"]
    called, resting = pick(state, ["甲"])
    assert len(called) == 3 and called[-1] == "a" and not resting
    called, _ = pick(state, ["甲", "丙", "d", "乙"])
    assert called == ["c", "d", "b"]
    text = facilitation.announce("请说", called, ["丙", "d"], [], NAMES)
    assert "也请乙说说" in text and "丙" not in text
    assert "下一轮" not in facilitation.announce("请说", called, ["甲", "丙"], [], NAMES, {"a"})
    assert "甲可以留到下一轮" in facilitation.announce("请说", called, ["甲", "丙"], [], NAMES)


def test_mutual_rebuttals_rest_for_a_round_then_return():
    events = [speech(1, "a", 1, "challenge", addressed_to="乙"), speech(2, "b", 1, "pressure", reply_to="ev_1"),
              speech(3, "a", 2, "challenge", addressed_to="b"), speech(4, "c", 2, "challenge", addressed_to="甲")]
    assert facilitation.situation(events[:2], NAMES, ALL, 2)["loop"] == []
    state = facilitation.situation(events, NAMES, ALL, 3)
    assert state["loop"] == [("a", "b")]
    called, resting = pick(state, ["甲", "丙"])
    assert resting == ["a", "b"] and called == ["d", "c"]
    assert pick(state, [], keep=["a"])[1] == ["b"]
    assert pick(state, [], eligible=["a", "b"])[1] == []
    assert facilitation.situation(events, NAMES, ALL, 4)["loop"] == []
    without_b = {pid: name for pid, name in NAMES.items() if pid != "b"}
    assert facilitation.situation(events, without_b, list(without_b), 3)["loop"] == []


def test_one_sided_criticism_is_not_a_loop():
    events = [speech(i, "a", 1 + i // 2, "challenge", addressed_to="乙") for i in range(4)]
    assert facilitation.situation(events, NAMES, ALL, 3)["loop"] == []


@pytest.fixture
def ws(tmp_path):
    lib = ROOT / "examples/personas"
    ws = ProjectWorkspace.init(tmp_path / "p", project_id="p", title="听证", personas_dir=lib)
    ws.save_roster({"members": [{"persona_id": p["persona_id"]} for p in load_personas(lib)]})
    return ws


def test_everyone_gets_a_turn_and_loop_pair_rests(ws, monkeypatch):
    ids = [m["persona_id"] for m in ws.load_roster()["members"]]
    a, b, c = ids
    names = {p["persona_id"]: p["identity"]["name"] for p in load_personas(ROOT / "examples/personas")}
    real, sent = SessionMockBackend.complete, []

    def complete(self, system, user, **kwargs):
        if "讨论会主持人" in system:
            sent.append(user)
            return real(self, system, user, **kwargs)
        reply = json.loads(real(self, system, user, **kwargs))
        me = next(pid for pid in ids if names[pid] in system)
        return json.dumps(reply | {
            "speech": "公开的话", "public_attitude": "support", "private_note": "私密", "participation": "speak",
            "speech_act": "challenge" if me != c else "statement",
            "addressed_to": {a: names[b], b: names[a]}.get(me)}, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    monkeypatch.setattr("mirosim.project.participation.adjust", lambda *args: 1.0)
    execute_project_session(ws, session_id="d", rounds=3, moderator_mode="ai_moderator")
    events = [e for e in ws.branch_events("main") if e["session_id"] == "d"]

    def spoke(rnd):
        return {e["actor_id"] for e in events if e["event_type"] == "speech" and e["round"] == rnd}

    mods = [e["public_payload"] for e in events if e["event_type"] == "moderator"]
    assert len(mods[0]["call_on"]) == 2 and all(names[pid] in mods[0]["prompt"] for pid in mods[0]["call_on"])
    assert spoke(2) == set(ids) and spoke(3) == {c}
    assert mods[2]["resting"] == sorted((a, b)) and "本轮先听" in mods[2]["prompt"]
    assert {e["actor_id"] for e in events if e["round"] == 3 and e["event_type"] == "observer_update"} == {a, b}
    assert len(sent) == 3 and not any("私密" in user or "participation" in user for user in sent)


def test_old_moderator_recordings_still_replay(ws, tmp_path, monkeypatch):
    before = shutil.copytree(ws.root, tmp_path / "copy")
    real = session_engine.load_template
    with monkeypatch.context() as patch:
        # 模拟旧版：提示词不含控场信息，也不补点名。
        def old_template(root, name):
            template = real(root, name)
            if name != "session_moderator":
                return template
            return SimpleNamespace(render=lambda facilitate, quiet, loop, **kw: template.render(**kw, facilitate=False))

        patch.setattr(session_engine, "load_template", old_template)
        patch.setattr(facilitation, "choose", lambda *args, **kwargs: ([], []))
        execute_project_session(ws, session_id="d", rounds=2, moderator_mode="ai_moderator")
    shutil.copytree(ws.sessions_dir / "d", before / "sessions" / "d", dirs_exist_ok=True)
    replayed = ProjectWorkspace.open(before)
    execute_project_session(replayed, session_id="d", rounds=2, moderator_mode="ai_moderator", replay=True)

    mods = [e["public_payload"]["call_on"] for e in replayed.branch_events("main") if e["event_type"] == "moderator"]
    assert mods == ["[]", "[]"]

    def turns(project):
        return [(e["actor_id"], e["event_type"], e["private_payload"]) for e in project.branch_events("main")]

    assert turns(replayed) == turns(ws)


def test_template_without_facilitation_is_unchanged():
    from mirosim.persona.render import load_template

    template = load_template(ROOT, "session_moderator")
    base = dict(as_of_date="d", project_title="t", round=1, moderator_style="s", attendee_list="x",
                proposal_version="v0", proposal_content="c", transcript_window="w")
    old = template.render(**base, facilitate=False)
    assert old.endswith('【截至目前的公开发言记录】\nw\n\n你只能基于上述公开记录控场。请只输出一个 JSON 对象：\n{\n  "prompt": "",\n'
                        '  "call_on": null,\n  "focus_tension": "",\n  "proposed_compromise": null,\n  "recommend_decision": false\n}')
    assert "尚未发言：甲" in template.render(**base, facilitate=True, quiet="甲", loop="")
