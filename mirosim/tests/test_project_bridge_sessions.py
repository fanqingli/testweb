"""测试 P0-2：panel 与 diffusion 桥接进项目统一事件时间线及 Web 观察台加载（全离线）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from mirosim.cli import main as cli_main
from mirosim.project.runner import estimate_session_calls
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import load_target_detail

EXAMPLES_PERSONAS = Path(__file__).resolve().parents[1] / "examples" / "personas"


def test_estimate_panel_and_diffusion() -> None:
    est_p = estimate_session_calls(stage_type="panel", participant_count=10)
    assert est_p["estimated_calls"] == 10
    assert est_p["moderator_calls"] == 0
    assert est_p["rounds"] == 1

    est_d = estimate_session_calls(stage_type="diffusion", participant_count=10, steps=3, fanout=2)
    assert est_d["estimated_calls"] == 30
    assert est_d["rounds"] == 3
    assert est_d["scale_advisory"] is not None


def test_full_pipeline_panel_discussion_briefing_diffusion_decide(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = tmp_path / "proj_full"
    assert cli_main([
        "project", "init",
        "--dir", str(proj),
        "--id", "proj_full",
        "--title", "全流程桥接验证",
        "--proposal", "方案v0：建立透明申诉与补贴池",
        "--personas", str(EXAMPLES_PERSONAS),
    ]) == 0
    assert cli_main([
        "project", "invite",
        "--dir", str(proj),
        "--personas", str(EXAMPLES_PERSONAS),
        "--target-n", "3",
    ]) == 0
    capsys.readouterr()

    # 1. panel 匿名独立摸底
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_panel_01",
        "--stage-type", "panel",
        "--backend", "mock",
    ]) == 0
    p_out = json.loads(capsys.readouterr().out)
    assert p_out["recorded_calls"] == 3
    assert p_out["summary"]["stage_type"] == "panel"
    assert p_out["summary"]["valid_responses"] == 3

    # 验证 panel_response 为 private，不会泄露进公开可见事件
    ws = ProjectWorkspace.open(proj)
    pub_events = ws.visible_public_events("main")
    assert all(ev.get("event_type") != "panel_response" for ev in pub_events)

    # 2. discussion 同场讨论
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_disc_01",
        "--stage-type", "discussion",
        "--rounds", "1",
        "--backend", "mock",
    ]) == 0
    capsys.readouterr()

    # 3. briefing 公开纪要回传
    assert cli_main([
        "project", "briefing",
        "--dir", str(proj),
        "--session-id", "s_brf_01",
        "--from-session", "s_disc_01",
    ]) == 0
    capsys.readouterr()

    # 4. diffusion 基于纪要多步传播
    assert cli_main([
        "project", "run-session",
        "--dir", str(proj),
        "--session-id", "s_diff_01",
        "--stage-type", "diffusion",
        "--steps", "3",
        "--fanout", "2",
        "--briefing-session", "s_brf_01",
        "--backend", "mock",
    ]) == 0
    d_out = json.loads(capsys.readouterr().out)
    sm = d_out["summary"]
    assert sm["stage_type"] == "diffusion"
    assert sm["steps_executed"] == 3
    assert sm["total_participants"] == 3
    assert sm["reached_count"] >= 1
    assert "s_diff_01_s1" in sm["mindshare_funnel_by_step"]
    # 第 1 步仅 1 名 seed 被触达，其余 2 人处于 unaware
    assert sm["mindshare_funnel_by_step"]["s_diff_01_s1"].get("unaware") == 2

    # 5. decide 三层最终结果
    assert cli_main([
        "project", "decide",
        "--dir", str(proj),
        "--session-id", "s_dec_01",
        "--resolution", "vote",
    ]) == 0
    dec_out = json.loads(capsys.readouterr().out)
    assert sum(dec_out["outcome"]["private_outcome"]["private_attitude"].values()) == 3

    # 6. Web loader 直接加载项目内 diffusion 漏斗与轨迹
    detail = load_target_detail(proj, "project")
    assert detail["kind"] == "project"
    assert "s_diff_01_s1" in detail["diffusion"]["stage_counts"]
    assert isinstance(detail["diffusion"]["edges"], list)
    assert len(detail["trajectories"]) == 3
