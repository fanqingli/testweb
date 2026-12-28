"""测试项目场次调用估算、project run-session CLI 与 Web 场次运行接口（全离线，0 模型调用）。"""
from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from mirosim.cli import main as cli_main
from mirosim.project.runner import estimate_session_calls, execute_project_session
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.server import create_server

EXAMPLES_PERSONAS = Path(__file__).resolve().parents[1] / "examples" / "personas"


def _req(base: str, path: str, body: dict) -> tuple[int, dict]:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        base + path,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-MiroSim-Request": "1",
            "Origin": base,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode("utf-8"))


def test_estimate_session_calls_and_scale_advisory() -> None:
    est1 = estimate_session_calls(stage_type="discussion", participant_count=6, rounds=2, moderator_mode="ai_moderator")
    assert est1["participant_calls"] == 12
    assert est1["moderator_calls"] == 2
    assert est1["estimated_calls"] == 14
    assert est1["scale_advisory"] is None

    est2 = estimate_session_calls(stage_type="discussion", participant_count=15, rounds=2, moderator_mode="scripted")
    assert est2["estimated_calls"] == 30
    assert est2["scale_advisory"] is not None

    est3 = estimate_session_calls(stage_type="breakout", participant_count=8, rounds=2, moderator_mode="ai_moderator", groups_count=3)
    assert est3["participant_calls"] == 16
    assert est3["moderator_calls"] == 6
    assert est3["estimated_calls"] == 22


def test_cli_project_run_session_full_offline_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = tmp_path / "proj_cli"
    assert cli_main([
        "project", "init",
        "--dir", str(proj),
        "--id", "proj_cli",
        "--title", "配送申诉机制听证",
        "--proposal", "方案v0：免除超时罚款",
        "--personas", str(EXAMPLES_PERSONAS),
    ]) == 0
    capsys.readouterr()

    assert cli_main([
        "project", "invite",
        "--dir", str(proj),
        "--personas", str(EXAMPLES_PERSONAS),
        "--target-n", "3",
    ]) == 0
    capsys.readouterr()

    # 1. dry-run 仅估算不写入事件
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--stage-type", "discussion",
        "--rounds", "2",
        "--moderator-mode", "ai_moderator",
        "--dry-run",
    ]) == 0
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["dry_run"] is True
    assert dry_out["estimate"]["estimated_calls"] == 8  # 3*2 + 2

    # 2. 实际 mock 运行 discussion（带 ai_moderator）
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_disc_01",
        "--stage-type", "discussion",
        "--rounds", "2",
        "--moderator-mode", "ai_moderator",
        "--backend", "mock",
    ]) == 0
    run_out = json.loads(capsys.readouterr().out)
    assert run_out["dry_run"] is False
    assert run_out["recorded_calls"] == 8
    assert run_out["summary"]["session_id"] == "s_disc_01"
    assert run_out["summary"]["outcome"]["private_outcome"]["speech_count"] >= 3
    assert sum(run_out["summary"]["outcome"]["private_outcome"]["private_attitude"].values()) == 3

    # 3. 纪要回传 + breakout 衔接
    assert cli_main([
        "project", "briefing",
        "--dir", str(proj),
        "--session-id", "s_brf_01",
        "--from-session", "s_disc_01",
    ]) == 0
    capsys.readouterr()

    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_brk_01",
        "--stage-type", "breakout",
        "--groups", "2",
        "--rounds", "1",
        "--briefing-session", "s_brf_01",
        "--backend", "mock",
    ]) == 0
    brk_out = json.loads(capsys.readouterr().out)
    assert brk_out["summary"]["stage_type"] == "breakout"

    # 4. caucus 私下串联
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_cau_01",
        "--stage-type", "caucus",
        "--rounds", "1",
        "--backend", "mock",
    ]) == 0
    cau_out = json.loads(capsys.readouterr().out)
    assert cau_out["summary"]["stage_type"] == "caucus"

    # 5. 超预算返回退出码 1，录制保留已完成的 2 次调用
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_budget_fail",
        "--stage-type", "discussion",
        "--rounds", "2",
        "--max-calls", "2",
        "--backend", "mock",
    ]) == 1
    rec_file = proj / "sessions" / "s_budget_fail" / "recording.main.jsonl"
    assert rec_file.is_file()
    assert len([line for line in rec_file.read_text(encoding="utf-8").splitlines() if line.strip()]) == 2

    # 6. --replay 缺少 --session-id 报错，重复执行已存在的同场次同轮次报错
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--stage-type", "discussion",
        "--backend", "mock",
        "--replay",
    ]) == 2
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_disc_01",
        "--stage-type", "discussion",
        "--rounds", "1",
        "--start-round", "1",
        "--backend", "mock",
    ]) == 2

    # 7. 干净分支上的 --replay 零新增调用回放验证
    proj_rep = tmp_path / "proj_rep"
    assert cli_main([
        "project", "init",
        "--dir", str(proj_rep),
        "--id", "proj_rep",
        "--title", "回放验证",
        "--proposal", "方案v0",
        "--personas", str(EXAMPLES_PERSONAS),
    ]) == 0
    assert cli_main([
        "project", "invite",
        "--dir", str(proj_rep),
        "--personas", str(EXAMPLES_PERSONAS),
        "--target-n", "3",
    ]) == 0
    events_file = proj_rep / "events.jsonl"
    init_events = events_file.read_text(encoding="utf-8")
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj_rep),
        "--session-id", "s_rep_01",
        "--stage-type", "discussion",
        "--rounds", "1",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()
    # 恢复到场次开跑前的事件快照（保留录制），用 --replay 零调用完整重现
    events_file.write_text(init_events, encoding="utf-8")
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj_rep),
        "--session-id", "s_rep_01",
        "--stage-type", "discussion",
        "--rounds", "1",
        "--backend", "mock",
        "--replay",
    ]) == 0
    rep_out = json.loads(capsys.readouterr().out)
    assert rep_out["recorded_calls"] == 3

    # 先向未开跑的第 2 轮注入干预事件，随后继续跑第 2 轮不得被误拦
    assert cli_main([
        "project", "inject",
        "--dir", str(proj_rep),
        "--session-id", "s_rep_01",
        "--round", "2",
        "--kind", "news",
        "--content", "会中补充了试点补贴细则",
    ]) == 0
    capsys.readouterr()
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj_rep),
        "--session-id", "s_rep_01",
        "--stage-type", "discussion",
        "--start-round", "2",
        "--rounds", "1",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()

    # breakout 始终从第 1 轮跑，即使传 --start-round 2 也必须拦截重复执行
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj_rep),
        "--session-id", "s_brk_dup",
        "--stage-type", "breakout",
        "--rounds", "1",
        "--groups", "2",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj_rep),
        "--session-id", "s_brk_dup",
        "--stage-type", "breakout",
        "--start-round", "2",
        "--rounds", "1",
        "--groups", "2",
        "--backend", "mock",
    ]) == 2
    capsys.readouterr()


def test_web_estimate_and_run_session_api(tmp_path: Path) -> None:
    root = tmp_path / "ws_root"
    root.mkdir()
    proj = root / "web_proj"
    ws = ProjectWorkspace.init(
        proj,
        project_id="web_proj",
        title="品牌方案共创",
        initial_proposal="v0：主打省时与透明",
        attitude_spec={"kind": "choice_among_options", "options": ["方案A", "方案B"]},
        personas_dir=str(EXAMPLES_PERSONAS),
    )
    assert ws.project_id == "web_proj"

    server = create_server(root, personas_dir=EXAMPLES_PERSONAS, host="127.0.0.1", port=0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{port}"
    try:
        # 先邀请 3 人
        st, inv = _req(base, "/api/project/invite", {"path": "web_proj", "target_n": 3})
        assert st == 200 and len(inv["roster"]["members"]) == 3

        # 估算调用量与 CLI 命令
        st, est = _req(base, "/api/project/estimate", {
            "path": "web_proj",
            "stage_type": "discussion",
            "rounds": 2,
            "moderator_mode": "ai_moderator",
        })
        assert st == 200
        assert est["estimate"]["estimated_calls"] == 8
        assert "python -m mirosim.cli project run-session" in est["cli_command"]
        assert "--max-calls" in est["cli_command"]

        # Web 拒绝直接调 openai 防止误烧额度
        st, err = _req(base, "/api/project/run-session", {
            "path": "web_proj",
            "stage_type": "discussion",
            "backend": "openai",
        })
        assert st == 403
        assert "mock" in err["error"]

        # Web 离线 mock 试跑并写入时间线
        st, run_res = _req(base, "/api/project/run-session", {
            "path": "web_proj",
            "stage_type": "discussion",
            "rounds": 1,
            "moderator_mode": "scripted",
            "backend": "mock",
        })
        assert st == 200
        assert run_res["recorded_calls"] == 3
        assert run_res["summary"]["stage_type"] == "discussion"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=2)


def test_dry_run_returns_identity_name_and_speech_is_not_cut(tmp_path):
    """P0-3 扫雷回归：dry-run 返回人物 identity.name，且长发言默认不截断，只有指定上限（旧录制）时才切。"""
    from mirosim.engines.panel import load_personas
    from mirosim.project.session_engine import _validate_participant_payload

    proj = tmp_path / "name_check"
    ws = ProjectWorkspace.init(
        proj,
        project_id="name_check",
        title="姓名检查项目",
        initial_proposal="方案内容",
        personas_dir=EXAMPLES_PERSONAS,
    )
    pids = [p["persona_id"] for p in load_personas(EXAMPLES_PERSONAS)[:2]]
    out = execute_project_session(
        ws,
        personas_dir=EXAMPLES_PERSONAS,
        participant_ids=pids,
        stage_type="discussion",
        rounds=1,
        dry_run=True,
    )
    names = [p["name"] for p in out["participants"]]
    assert names and all(n != p["persona_id"] for n, p in zip(names, out["participants"]))

    spec = ws.attitude_spec
    raw_260 = json.dumps({
        "private_attitude": "conditional",
        "private_note": "先看细则",
        "emotion_tension": 0.4,
        "speech_act": "statement",
        "speech": "我" * 260,
        "public_attitude": "conditional",
        "action_intent": "watch",
    }, ensure_ascii=False)
    parsed, err = _validate_participant_payload(raw_260, spec=spec, spoke_this_round=True, action_options=["watch"])
    assert err is None and parsed is not None
    assert parsed["speech_truncated"] is False
    assert len(parsed["speech"]) == 260

    raw_1500 = json.dumps({
        "private_attitude": "conditional",
        "private_note": "先看细则",
        "emotion_tension": 0.4,
        "speech_act": "statement",
        "speech": "我" * 1500,
        "public_attitude": "conditional",
        "action_intent": "watch",
    }, ensure_ascii=False)
    parsed2, err2 = _validate_participant_payload(raw_1500, spec=spec, spoke_this_round=True, action_options=["watch"])
    assert err2 is None and parsed2 is not None
    assert parsed2["speech_truncated"] is False and len(parsed2["speech"]) == 1500
    cut, _ = _validate_participant_payload(raw_1500, spec=spec, spoke_this_round=True, action_options=["watch"], max_chars=400)
    assert cut["speech_truncated"] is True and len(cut["speech"]) == 400


def test_legacy_200_char_recording_replays_cleanly_after_default_raise(tmp_path):
    """旧版 max_chars=200 录制的长发言场次，在默认放宽到 400 后仍能零误差 replay。"""
    from mirosim.core.gateway import Gateway
    from mirosim.engines.panel import load_personas
    from mirosim.project.session_engine import run_discussion_session

    class _LongSpeechBackend:
        model_id = "mock:session-stub-v1"
        key_params = {}

        def complete(self, system: str, user: str, *, seed: int, spec: dict | None = None) -> str:
            return json.dumps({
                "private_attitude": "conditional",
                "private_note": "先看执行细则",
                "emotion_tension": 0.4,
                "speech_act": "statement",
                "speech": "长" * 260,
                "public_attitude": "conditional",
                "action_intent": "watch",
            }, ensure_ascii=False)

    proj = tmp_path / "legacy_replay"
    ws = ProjectWorkspace.init(
        proj,
        project_id="legacy_replay",
        title="旧版录制回放兼容",
        initial_proposal="方案内容",
        personas_dir=EXAMPLES_PERSONAS,
    )
    personas = load_personas(EXAMPLES_PERSONAS)[:2]
    pids = [p["persona_id"] for p in personas]

    # 1. 保存会前 events.jsonl 快照，用于稍后在同一分支执行 replay
    events_before = ws.events_path.read_text(encoding="utf-8")

    # 2. 在 main 上按旧版 max_chars=200 录制（第 1 人 260 字被截断为 200 字后进入第 2 人 prompt）
    sid = "s_legacy_200"
    rec_path = ws.sessions_dir / sid / "recording.main.jsonl"
    rec_path.parent.mkdir(parents=True, exist_ok=True)
    gw = Gateway(_LongSpeechBackend(), rec_path, max_calls=10, replay=False)
    run_discussion_session(
        ws,
        session_id=sid,
        participants=personas,
        gateway=gw,
        branch_id="main",
        rounds=1,
        moderator_mode="scripted",
        max_chars=200,
        seed=42,
    )
    # 模拟旧版 summary（没有 max_chars 字段），并还原会前 events.jsonl 以执行同分支 replay
    sum_path = ws.sessions_dir / sid / "summary.main.json"
    doc = json.loads(sum_path.read_text(encoding="utf-8"))
    doc.pop("max_chars", None)
    sum_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    ws.events_path.write_text(events_before, encoding="utf-8")

    # 3. 执行 replay=True，应自动回退 max_chars=200 并命中全部录制键（含第 2 人的 prompt 哈希）
    out = execute_project_session(
        ws,
        stage_type="discussion",
        session_id=sid,
        branch_id="main",
        personas_dir=EXAMPLES_PERSONAS,
        participant_ids=pids,
        rounds=1,
        moderator_mode="scripted",
        backend="mock",
        replay=True,
        seed=42,
    )
    assert out["summary"]["max_chars"] == 200
    speeches = [
        ev["public_payload"]["speech"]
        for ev in ws.branch_events("main")
        if ev.get("session_id") == sid and ev.get("event_type") == "speech"
    ]
    assert len(speeches) >= 1 and all(len(s) == 200 for s in speeches)


