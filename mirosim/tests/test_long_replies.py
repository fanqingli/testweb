"""长回答：输出上限可调且旧录制仍可回放；被切断但发言已写完的保留；主持人只摘念反对原话。"""
import json

import pytest

from mirosim.core.gateway import Gateway, ReplayMiss
from mirosim.core.openai_backend import OpenAICompatBackend
from mirosim.engines.panel import parse_cut_reply
from mirosim.project import facilitation
from mirosim.project.report import project_report
from mirosim.project.runner import SessionMockBackend, execute_project_session
from test_project_experts import prompts, ws  # noqa: F401


class _Stub:
    model_id = "m"

    def complete(self, system, user, *, seed, spec=None):
        return "答"


def _ask(gateway):
    return gateway.call(system="s", user="u", purpose="p", run_id="r")


def test_replay_survives_a_new_output_limit(tmp_path):
    rec = tmp_path / "r.jsonl"
    _ask(Gateway(_Stub(), rec, params={"max_tokens": 4000, "top_p": 1}))
    assert _ask(Gateway(_Stub(), rec, params={"max_tokens": 8000, "top_p": 1}, replay=True)).text == "答"
    with pytest.raises(ReplayMiss):
        _ask(Gateway(_Stub(), rec, params={"max_tokens": 8000, "top_p": 0.5}, replay=True))
    assert not _ask(Gateway(_Stub(), rec, params={"max_tokens": 8000, "top_p": 1})).from_recording


def test_cut_off_is_recorded_and_replayed(tmp_path):
    body = json.dumps({"choices": [{"message": {"content": "半"}, "finish_reason": "length"}]})
    backend = OpenAICompatBackend(model_id="m", base_url="https://x.test/v1", api_key="k", params={"max_tokens": 5},
                                  transport=lambda *a: (200, {}, body))
    rec = tmp_path / "r.jsonl"
    assert _ask(Gateway(backend, rec, params=backend.params)).cut_off
    assert _ask(Gateway(backend, rec, params=backend.params, replay=True)).cut_off


@pytest.mark.parametrize("raw,kept", [
    ('{"a": "x", "speech": "说完了", "condition": "没写', {"a": "x", "speech": "说完了"}),
    ('{"a": "x", "speech": "没说', {"a": "x"}),
    ('{"speech": "他说"不行", 然后走了", "b": "没', {"speech": '他说"不行", 然后走了'}),
    ('{"speech": "说完了", "b', {"speech": "说完了"}),
    ('{"speech": "说完了。"', {"speech": "说完了。"}),
    ('{"speech": "说完了", "public_attitude": "oppose"', {"speech": "说完了", "public_attitude": "oppose"}),
    ('{"a": "x", "speech": "他当时说"', {"a": "x"}),
    ('{"speech": "说完了", "emotion_tension": 0', {"speech": "说完了"}),
    ("没有内容", {}),
])
def test_only_finished_fields_are_kept(raw, kept):
    assert parse_cut_reply(raw) == kept


@pytest.mark.parametrize("last", ["speech", "public_attitude"])
def test_finished_speech_survives_a_cut_reply(ws, monkeypatch, last):  # noqa: F811
    real = SessionMockBackend.complete

    def complete(self, system, user, *, seed, spec=None):
        reply = json.loads(real(self, system, user, seed=seed, spec=spec))
        self.last_cut_off = "speech" in reply
        if not self.last_cut_off:
            return json.dumps(reply, ensure_ascii=False)
        head = {"private_attitude": "oppose", "speech": "关键结论"} | ({"public_attitude": "oppose"} if last != "speech" else {})
        return json.dumps(head, ensure_ascii=False)[:-1] + ', "proposed_amendment": "写到一半'

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    before = ws.events_path.read_bytes()
    for replay in (False, True):
        ws.events_path.write_bytes(before)
        execute_project_session(ws, session_id="s", rounds=1, replay=replay)
        said = [e["public_payload"] for e in ws.branch_events("main") if e["event_type"] == "speech"]
        assert said and all(p["speech"] == "关键结论" and p["reply_cut_off"] and p["proposed_amendment"] is None for p in said)
        assert {p["public_attitude"] for p in said} == {None if last == "speech" else "oppose"}
    assert "后面的内容缺失" in project_report(ws)


def test_long_dissent_is_excerpted_in_the_speakers_own_words():
    parts = ["我反对。", "先说背景" + "长" * 140 + "。", "价格没写全！", "写清楚我就同意。"]
    speech = "".join(parts)
    assert facilitation.numbered(speech).startswith("[1]我反对。[2]")
    assert facilitation.excerpt(speech, [4, 3, 1]) == "我反对。……价格没写全！写清楚我就同意。"
    for bad in (None, "3", [0, 99, True], [{}]):
        assert facilitation.excerpt(speech, bad) == "我反对。……写清楚我就同意。"
    event = {"proposal_version": "v0", "public_payload": {"speech": speech}}
    said = facilitation.announce("请说", ["a"], [], [], {"a": "甲"}, dissent={"a": event}, points={"甲": [3]})
    assert "原话节选是：「价格没写全！」" in said and "先说背景" not in said
    full = facilitation.announce("请说", ["a"], [], [], {"a": "甲"}, dissent={"a": event}, full_quote=True)
    assert speech in full
    short = {"proposal_version": "v0", "public_payload": {"speech": "太贵。不划算。"}}
    assert "原话是：「太贵。不划算。」" in facilitation.announce("请说", ["a"], [], [], {"a": "甲"}, dissent={"a": short})


def test_moderator_picks_sentences_and_session_replays(ws, monkeypatch):  # noqa: F811
    real, asked = SessionMockBackend.complete, []
    speech = "我反对。" + "背景" * 90 + "。价格没写全！"

    def complete(self, system, user, *, seed, spec=None):
        reply = json.loads(real(self, system, user, seed=seed, spec=spec))
        if "speech" in reply:
            reply |= {"speech": speech, "public_attitude": "oppose", "speech_act": "statement"}
        elif "dissent_points" in user:
            asked.append(user)
            names = [part.split("（针对")[0] for part in user.split("（原话）：")[1].split("\n")[0].split("；")]
            reply["dissent_points"] = {n: [3] for n in names}
        return json.dumps(reply, ensure_ascii=False)

    monkeypatch.setattr(SessionMockBackend, "complete", complete)
    before, seen = ws.events_path.read_bytes(), []
    for replay in (False, True):
        ws.events_path.write_bytes(before)
        execute_project_session(ws, session_id="s", rounds=2, moderator_mode="ai_moderator", replay=replay)
        seen.append([e["public_payload"] for e in ws.branch_events("main") if e["event_type"] == "moderator"])
    assert seen[0] == seen[1] and asked and "[1]我反对。" in asked[0]
    assert "原话节选是：「价格没写全！」" in seen[0][1]["prompt"] and "背景背景" not in seen[0][1]["prompt"]


@pytest.mark.parametrize("speech,parts", [
    ("I object. The price is 39.5 yuan. Fix it.", ["I object.", "The price is 39.5 yuan.", "Fix it."]),
    ("限速说明.pdf 没写清.我反对.", ["限速说明.pdf 没写清.", "我反对."]),
    ("我反对.价格没写全.", ["我反对.", "价格没写全."]),
    ("1. 限速没写清。2. 我说...不行！", ["1. 限速没写清。", "2. 我说...不行！"]),
])
def test_sentences_end_at_ascii_full_stops_too(speech, parts):
    assert facilitation._sentences(speech) == parts
