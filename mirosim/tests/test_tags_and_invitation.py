"""测试四类人物标签提取、四种邀请方式、推荐理由与 5 项名单体检（docs/08 §6）。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml

from mirosim import ROOT
from mirosim.cli import main as cli_main
from mirosim.engines.panel import load_personas
from mirosim.experiment.invitation import audit_roster, build_roster, topic_relevance
from mirosim.persona.tags import build_tag_index, extract_history_tags, update_manual_tags

EX = ROOT / "examples"


def test_four_tag_sources_and_manual_persistence(tmp_path):
    personas_dir = tmp_path / "personas"
    shutil.copytree(EX / "personas", personas_dir)
    personas = load_personas(personas_dir)
    pid = personas[0]["persona_id"]

    # 造一份过往 transcript.jsonl 测试履历标签
    hist_path = tmp_path / "transcript.jsonl"
    hist_rows = [
        {"persona_id": pid, "valid": True, "spoke": True, "surface_compliance": True, "payload": {"addressed_to": "张三"}},
        {"persona_id": pid, "valid": True, "spoke": True, "surface_compliance": False, "payload": {"addressed_to": None}},
    ]
    hist_path.write_text("\n".join(json.dumps(r, ensure_ascii=False) for r in hist_rows) + "\n", encoding="utf-8")

    # 手工标签增删持久化
    added = update_manual_tags(personas_dir, pid, add=["核心代表", "重点观察"])
    assert added == ["核心代表", "重点观察"]
    after_rm = update_manual_tags(personas_dir, pid, remove=["重点观察"])
    assert after_rm == ["核心代表"]

    idx = build_tag_index(personas, personas_dir=personas_dir, history_paths=[hist_path])
    entry = idx[pid]
    assert entry["profile"]
    assert entry["trait"]
    assert "hist:high_speaker" in entry["history"]
    assert "hist:often_surface_comply" in entry["history"]
    assert "hist:active_debater" in entry["history"]
    assert entry["manual"] == ["核心代表"]
    assert "核心代表" in entry["all"]
    assert "hist:high_speaker" in entry["all"]


def test_build_roster_pin_filter_recommend_and_audit(tmp_path):
    personas_dir = tmp_path / "personas"
    shutil.copytree(EX / "personas", personas_dir)
    personas = load_personas(personas_dir)
    pids = [p["persona_id"] for p in personas]

    # 点名 + 推荐补位到 3 人，带模型分配
    assignments = {pids[0]: "kimi", pids[1]: "ds_flash", pids[2]: "minimax"}
    roster = build_roster(
        personas,
        topic="外卖超时罚款调整",
        keywords=["罚款", "配送", "骑手", "成本"],
        pin=[pids[0]],
        recommend_target_n=3,
        seed=42,
        personas_dir=personas_dir,
        model_assignments=assignments,
    )
    assert roster["invited_n"] == 3
    assert roster["shortfall"] == 0
    assert roster["members"][0]["persona_id"] == pids[0]
    assert roster["members"][0]["locked"] is True
    assert roster["members"][0]["invite_source"] == "pin"
    assert all(m["reasons"] for m in roster["members"])
    assert roster["audit"]["sampling_basis"] == "targeted_invite"

    # 点名不存在的人物直接报错
    with pytest.raises(ValueError, match="不在人物库中"):
        build_roster(personas, pin=["p_not_exist"])


def test_audit_roster_detects_single_model_and_low_power_absent():
    personas = load_personas(EX / "personas")
    # 制造 4 个人物：1 个低话语权相关人物未入选，4 个入选人物全由同一模型扮演
    low_p = json.loads(json.dumps(personas[0]))
    low_p["persona_id"] = "p_low"
    low_p["situation"]["power"] = 0.2
    low_p["situation"]["stakes"] = ["外卖罚款"]

    invited = []
    for i in range(4):
        c = json.loads(json.dumps(personas[0]))
        c["persona_id"] = f"p_hi_{i}"
        c["situation"]["power"] = 0.8
        invited.append(c)

    library = invited + [low_p]
    assignments = {p["persona_id"]: "kimi" for p in invited}
    audit = audit_roster(
        invited,
        library,
        keywords=["罚款"],
        model_assignments=assignments,
        sampling_basis="targeted_invite",
    )
    codes = {w["code"] for w in audit["warnings"]}
    assert "low_power_absent" in codes
    assert "single_model_dominance" in codes
    assert "leaning_imbalance" in codes


def test_cli_tags_and_invite_end_to_end(tmp_path):
    personas_dir = tmp_path / "personas"
    shutil.copytree(EX / "personas", personas_dir)
    personas = load_personas(personas_dir)
    pid = personas[0]["persona_id"]

    # CLI 打手工标签
    rc = cli_main(["tags", "--personas", str(personas_dir), "--persona-id", pid, "--add", "重点观察"])
    assert rc == 0
    assert json.loads((personas_dir / "tags.json").read_text(encoding="utf-8"))[pid] == ["重点观察"]

    # CLI 邀请推荐输出文件
    out_roster = tmp_path / "roster.json"
    rc2 = cli_main([
        "invite",
        "--personas", str(personas_dir),
        "--topic", "外卖超时免罚",
        "--keywords", "罚款,骑手,成本",
        "--require", "重点观察",
        "--target-n", "3",
        "--out", str(out_roster),
    ])
    assert rc2 == 0
    doc = json.loads(out_roster.read_text(encoding="utf-8"))
    assert doc["invited_n"] == 3
    assert doc["members"][0]["persona_id"] == pid
    assert doc["members"][0]["invite_source"] == "filter"
