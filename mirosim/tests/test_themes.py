import json

import yaml

from mirosim import ROOT
from mirosim.analysis.report import render_markdown_report
from mirosim.analysis.themes import (
    assess_propagation_drift,
    code_responses,
    code_texts_offline,
    cohens_kappa,
    get_codebook,
    validate_external_coding,
    verify_evidence,
)
from mirosim.cli import main as cli_main

EX = ROOT / "examples"


def test_offline_coding_and_evidence_substring():
    cb = get_codebook("policy")
    items = [
        {"item_id": "r1", "persona_id": "p1", "variant_id": "A", "text": "暴雨天超时被罚款，到手收入直接少了两百块。"},
        {"item_id": "r2", "persona_id": "p2", "variant_id": "A", "text": "先观望看看执行细则，平台算法到底公不公平。"},
        {"item_id": "r3", "persona_id": "p3", "variant_id": "A", "text": "中午吃了碗牛肉面，没什么想说的。"},
    ]
    res = code_texts_offline(items, cb)
    assert res["n_items"] == 3
    assert res["rejected_evidence_count"] == 0
    # 每一条非空 evidence 都是原文精确子串
    text_by_id = {it["item_id"]: it["text"] for it in items}
    for row in res["items"]:
        for h in row["themes"]:
            if h["theme_id"] != "none":
                assert verify_evidence(text_by_id[row["item_id"]], h["evidence"])
    # other 占比 = 1/3 = 33.3% > 15% 触发告警
    assert res["other_rate"] > 0.15
    assert any("15%" in w for w in res["warnings"])


def test_validate_external_coding_rejects_fabricated_evidence():
    cb = get_codebook("policy")
    items = [{"item_id": "r1", "text": "担心暴雨天超时罚款太多"}]
    raw = [
        {
            "item_id": "r1",
            "themes": [
                {"theme_id": "income_cost", "evidence": "超时罚款太多"},       # 合法子串
                {"theme_id": "fairness_exec", "evidence": "平台暗箱操作"},     # 编造证据
                {"theme_id": "unknown_theme", "evidence": "暴雨天"},          # 未知主题
            ],
        }
    ]
    checked = validate_external_coding(items, raw, cb)
    assert checked["rejected_count"] == 2
    assert len(checked["accepted"][0]["themes"]) == 1
    assert checked["accepted"][0]["themes"][0]["theme_id"] == "income_cost"


def test_cohens_kappa_stability_threshold():
    a = [
        {"item_id": f"r{i}", "themes": [{"theme_id": "income_cost" if i < 5 else "other"}]}
        for i in range(10)
    ]
    b_same = list(a)
    b_flip = [
        {"item_id": f"r{i}", "themes": [{"theme_id": "income_cost" if i % 2 == 0 else "other"}]}
        for i in range(10)
    ]
    k_high = cohens_kappa(a, b_same, "income_cost")
    k_low = cohens_kappa(a, b_flip, "income_cost")
    assert k_high["kappa"] == 1.0 and k_high["unstable"] is False
    assert k_low["kappa"] < 0.6 and k_low["unstable"] is True


def test_assess_propagation_drift_detects_exaggeration_and_low_overlap():
    stimulus = {
        "variants": [
            {"variant_id": "A", "content": "平台拟设置六个月过渡期，公示送达时限测算办法，暴雨等恶劣天气免罚。"}
        ]
    }
    events = [
        {
            "event_id": "e1", "event_type": "share_edge", "variant_id": "A", "step": 1,
            "from_persona_id": "p1", "to_persona_id": "p2",
            "share_text": "听说平台设了六个月过渡期，暴雨天气可以免罚。",
        },
        {
            "event_id": "e2", "event_type": "share_edge", "variant_id": "A", "step": 2,
            "from_persona_id": "p2", "to_persona_id": "p3",
            "share_text": "群里传以后超时要全罚，还要取消补贴，彻底坑人！",
        },
    ]
    drift = assess_propagation_drift(stimulus, events)
    v = drift["by_variant"]["A"]
    assert v["total_shares"] == 2
    assert v["steps"][0]["drift_rate"] == 0.0
    assert v["steps"][1]["drift_rate"] == 1.0
    assert v["steps"][1]["examples"][0]["event_id"] == "e2"


def test_report_includes_themes_and_drift_and_cli_themes(tmp_path):
    exp = yaml.safe_load((EX / "experiment.policy.yaml").read_text(encoding="utf-8"))
    stim = yaml.safe_load((EX / "stimulus.policy.yaml").read_text(encoding="utf-8"))
    measures_cfg = yaml.safe_load((ROOT / "config" / "measures.yaml").read_text(encoding="utf-8"))

    responses = [
        {
            "response_id": "r1", "run_id": "run1", "persona_id": "p_0a31f7", "persona_version": 2,
            "variant_id": "A", "replicate": 1, "exposure": {"exposed": True, "channel": "group_chat", "draw": 0.1},
            "valid": True, "invalid_reason": None,
            "payload": {
                "noticed": True, "takeaway": "过渡期六个月", "inner_reaction": "怕罚款",
                "answers": {"pol_fair": 3, "pol_stance": "conditional"},
                "behavior": "wait", "reasons": ["担心暴雨超时罚款"],
                "share": {"would_share": True, "to_whom": "同行", "what": "听说要全罚了"},
                "quote": "希望申诉通道真有用。",
            },
        }
    ]
    members = [{"persona_id": "p_0a31f7", "segment_id": "frontline_delivery", "weight": 1.0}]
    causal = [
        {
            "event_id": "ce1", "event_type": "share_edge", "variant_id": "A", "step": 1,
            "from_persona_id": "p_0a31f7", "to_persona_id": "p_7c20de",
            "share_text": "听说以后超时要全罚，彻底没法跑了",
        }
    ]
    md, _ = render_markdown_report(
        exp, stim, {"model_id": "mock-v1"}, responses, members, measures_cfg,
        primary_measure="pol_fair", validity_level="L0", causal_events=causal,
    )
    assert "主要理由与主题分布（带证据回查）" in md
    assert "传播说法变形摘要" in md
    assert "p_0a31f7" in md

    run_dir = tmp_path / "run_demo"
    run_dir.mkdir()
    (run_dir / "responses.jsonl").write_text(json.dumps(responses[0], ensure_ascii=False) + "\n", encoding="utf-8")
    (run_dir / "causal_graph.jsonl").write_text(json.dumps(causal[0], ensure_ascii=False) + "\n", encoding="utf-8")
    out_json = tmp_path / "themes.json"
    rc = cli_main([
        "themes", "--run", str(run_dir), "--experiment", str(EX / "experiment.policy.yaml"), "--out", str(out_json),
    ])
    assert rc == 0
    doc = json.loads(out_json.read_text(encoding="utf-8"))
    assert doc["themes"]["overall"]["n_items"] == 1
    assert doc["propagation_drift"]["total_share_edges"] == 1


def test_open_answers_included_and_evidence_never_splices_fields():
    """开放题 answers（如 pol_worry）被编码，且 evidence 严格来自单一原始字段不跨字段拼接。"""
    rec = {
        "response_id": "r_open", "persona_id": "p1", "variant_id": "A", "valid": True,
        "payload": {
            "noticed": True,
            "takeaway": "新规草案",
            "reasons": ["先看看"],
            "quote": "没太大感觉",
            "answers": {
                "pol_stance": "conditional",
                "pol_worry": "最担心社保和扣钱落到自己头上",
            },
        },
    }
    res = code_responses([rec], "policy")
    hits = res["overall"]["items"][0]["themes"]
    tids = {h["theme_id"] for h in hits}
    assert "income_cost" in tids
    orig_fields = ["新规草案", "先看看", "没太大感觉", "最担心社保和扣钱落到自己头上"]
    for h in hits:
        assert any(h["evidence"] in f for f in orig_fields)


def test_polarity_reversal_detected_even_with_high_bigram_overlap():
    stimulus = {
        "variants": [
            {"variant_id": "A", "content": "平台拟设置六个月过渡期，暴雨等恶劣天气免罚。"}
        ]
    }
    events = [
        {
            "event_id": "e_rev", "event_type": "share_edge", "variant_id": "A", "step": 1,
            "from_persona_id": "p1", "to_persona_id": "p2",
            "share_text": "平台拟设置六个月过渡期，暴雨等恶劣天气照样罚款。",
        }
    ]
    drift = assess_propagation_drift(stimulus, events)
    st = drift["by_variant"]["A"]["steps"][0]
    assert st["drift_rate"] == 1.0
    assert st["examples"][0]["drift_cue"].startswith("polarity_reversal:")


def test_cli_report_accepts_diffusion_summary_json(tmp_path):
    run_dir = tmp_path / "diff_run"
    run_dir.mkdir()
    rec = {
        "response_id": "r1", "run_id": "run1", "persona_id": "p_0a31f7", "persona_version": 2,
        "variant_id": "A", "replicate": 1, "exposure": {"exposed": True, "channel": "group_chat", "draw": 0.1},
        "valid": True, "invalid_reason": None,
        "payload": {
            "noticed": True, "takeaway": "过渡期", "inner_reaction": "怕扣钱",
            "answers": {"pol_fair": 3, "pol_stance": "conditional"},
            "behavior": "wait", "reasons": ["担心罚款"],
            "share": {"would_share": False, "to_whom": "", "what": ""},
            "quote": "先观望。",
        },
    }
    (run_dir / "responses.jsonl").write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")
    (run_dir / "sample.jsonl").write_text(
        json.dumps({"persona_id": "p_0a31f7", "segment_id": "frontline_delivery", "weight": 1.0}) + "\n",
        encoding="utf-8",
    )
    (run_dir / "diffusion_summary.json").write_text(json.dumps({"model_id": "mock-v1"}), encoding="utf-8")
    out_md = tmp_path / "diff_report.md"
    rc = cli_main([
        "report", "--run", str(run_dir), "--experiment", str(EX / "experiment.policy.yaml"),
        "--measure", "pol_fair", "--out", str(out_md),
    ])
    assert rc == 0
    assert out_md.is_file()
