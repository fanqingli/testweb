import json
import yaml

from mirosim import NOTICE, ROOT
from mirosim.analysis.quality import assess_panel
from mirosim.analysis.report import CI_NOTE, NON_PREDICTIVE_NOTE, render_markdown_report
from mirosim.cli import main

EX = ROOT / "examples"
MEASURES = yaml.safe_load((ROOT / "config" / "measures.yaml").read_text(encoding="utf-8"))
POLICY_EXP = yaml.safe_load((EX / "experiment.policy.yaml").read_text(encoding="utf-8"))
POLICY_STIM = yaml.safe_load((EX / "stimulus.policy.yaml").read_text(encoding="utf-8"))
MKT_STIM = yaml.safe_load((EX / "stimulus.marketing.yaml").read_text(encoding="utf-8"))


def _resp(pid, vid, *, rep=1, fair=3, stance="conditional", behavior="wait", quote="说两句",
          exposed=True, valid=True, noticed=True, truncated=False, model_member=None):
    row = {
        "response_id": f"r_{pid}_{vid}_{rep}",
        "run_id": "run_test",
        "persona_id": pid,
        "persona_version": 1,
        "variant_id": vid,
        "replicate": rep,
        "exposure": {"exposed": exposed, "channel": None, "draw": 0.0},
        "call_id": "c_1" if exposed else None,
        "valid": valid,
        "invalid_reason": None if valid else "格式错",
        "truncated": truncated,
    }
    if model_member is not None:
        row["model_member"] = model_member
    if valid and exposed:
        row["payload"] = {
            "noticed": noticed,
            "takeaway": "摘要",
            "inner_reaction": "心里话",
            "answers": {"pol_fair": fair, "pol_stance": stance} if noticed else {},
            "behavior": behavior if noticed else "none",
            "reasons": ["原因"],
            "share": {"would_share": False, "to_whom": None, "what": None},
            "quote": quote,
        }
    return row


def test_quality_flags_stance_concentration_and_computes_denominators():
    members = [{"persona_id": f"p_{i:06d}", "segment_id": "rider", "weight": 1.0} for i in range(10)]
    rows = []
    for i, m in enumerate(members):
        pid = m["persona_id"]
        stance = "conditional" if i < 9 else "oppose"
        rows.append(_resp(pid, "S0", fair=2, stance=stance, truncated=(i == 0)))
        rows.append(_resp(pid, "A", fair=4, stance=stance, noticed=(i != 9)))
    rows.append(_resp("p_000000", "B", exposed=False, valid=True))
    rows.append(_resp("p_000001", "B", exposed=True, valid=False))

    q = assess_panel(rows, POLICY_STIM, members, MEASURES, pack="policy", primary_measure="pol_fair", seed=7, n_boot=200)
    assert q["counts"] == {"total": 22, "exposed": 21, "valid": 20, "invalid": 1, "noticed": 19, "truncated": 1}
    assert q["rates"]["exposure_rate"] == round(21 / 22, 4)
    assert q["rates"]["valid_rate"] == round(20 / 21, 4)
    assert q["rates"]["notice_rate"] == round(19 / 21, 4)
    assert q["rates"]["truncation_rate"] == round(1 / 20, 4)
    assert q["concentration"]["pol_stance"]["flagged"] is True
    assert q["concentration"]["pol_stance"]["top_value"] == "conditional"
    assert any("立场雷同" in w for w in q["warnings"])
    assert q["segment_n_eff"]["rider"]["low_sample"] is True
    assert any("n_eff < 30" in w for w in q["warnings"])


def test_placebo_and_negative_control_gates():
    members = [{"persona_id": f"p_{i:06d}", "segment_id": "rider", "weight": 1.0} for i in range(12)]
    rows = []
    for i, m in enumerate(members):
        pid = m["persona_id"]
        rows.append(_resp(pid, "S0", fair=2))
        rows.append(_resp(pid, "A", fair=5))
        rows.append(_resp(pid, "B", fair=3))
        rows.append(_resp(pid, "B_PLACEBO", fair=3 if i < 10 else 4))  # 轻微噪声
    q = assess_panel(rows, POLICY_STIM, members, MEASURES, pack="policy", primary_measure="pol_fair", seed=11, n_boot=300)
    by_v = {e["variant"]: e for e in q["placebo_gate"]["effects"]}
    assert q["placebo_gate"]["noise_bound"] is not None
    assert by_v["A"]["distinguishable"] is True
    assert q["negative_control_gate"] is None

    # 营销包负对照闸门
    mkt_rows = []
    for m in members:
        pid = m["persona_id"]
        for vid, score in (("A", 4), ("B", 3), ("NEG", 1)):
            r = _resp(pid, vid, fair=score)
            r["payload"]["answers"] = {"mkt_appeal": score}
            r["payload"]["behavior"] = "learn_more"
            mkt_rows.append(r)
    qm = assess_panel(mkt_rows, MKT_STIM, members, MEASURES, pack="marketing", primary_measure="mkt_appeal", seed=11, n_boot=200)
    assert qm["negative_control_gate"]["passed"] is True

    # 仅部分候选胜过负对照也应失败（必须所有候选都胜过负对照）
    for r in mkt_rows:
        if r["variant_id"] == "B":
            r["payload"]["answers"]["mkt_appeal"] = 1
    qm_partial = assess_panel(mkt_rows, MKT_STIM, members, MEASURES, pack="marketing", primary_measure="mkt_appeal", seed=11, n_boot=200)
    assert qm_partial["negative_control_gate"]["passed"] is False
    assert any("负对照闸门未通过" in w for w in qm_partial["warnings"])
    # 负对照闸门未通过时，即使请求 L1 也不发布排序表
    mkt_exp = yaml.safe_load((EX / "experiment.marketing.yaml").read_text(encoding="utf-8"))
    md_blocked, _ = render_markdown_report(
        mkt_exp, MKT_STIM, {"model_id": "test"}, mkt_rows, members, MEASURES,
        primary_measure="mkt_appeal", validity_level="L1", n_boot=200,
    )
    assert "质检闸门未通过" in md_blocked and "| 版本 | 标签 | 配对差（vs 基线） |" not in md_blocked


def test_missing_placebo_pairs_and_baseline_candidate_in_ranking():
    members = [{"persona_id": f"p_{i:06d}", "segment_id": "rider", "weight": 1.0} for i in range(8)]
    # 有安慰剂版本但全部无效 -> 不能判为 above_noise_floor
    rows = []
    for m in members:
        pid = m["persona_id"]
        rows.append(_resp(pid, "S0", fair=2))
        rows.append(_resp(pid, "A", fair=5))
        rows.append(_resp(pid, "B", fair=3))
        rows.append(_resp(pid, "B_PLACEBO", valid=False))
    q = assess_panel(rows, POLICY_STIM, members, MEASURES, pack="policy", primary_measure="pol_fair", seed=7, n_boot=200)
    assert q["placebo_gate"]["missing_noise_floor"] is True
    assert all(not e["distinguishable"] for e in q["placebo_gate"]["effects"])

    # 无 status_quo 的营销实验：A 作为基线候选，重复 1 中 A>B>C，重复 2 中 B>A>C，必须判为排序不一致
    mkt_rows = []
    for m in members:
        pid = m["persona_id"]
        for rep, scores in ((1, {"A": 5, "B": 3, "C": 1}), (2, {"A": 3, "B": 5, "C": 1})):
            for vid, sc in scores.items():
                r = _resp(pid, vid, rep=rep, fair=sc)
                r["payload"]["answers"] = {"mkt_appeal": sc}
                r["payload"]["behavior"] = "learn_more"
                mkt_rows.append(r)
    qm = assess_panel(mkt_rows, MKT_STIM, members, MEASURES, pack="marketing", primary_measure="mkt_appeal", seed=7, n_boot=200)
    assert qm["replicate_stability"]["rankings"]["1"] == ["A", "B", "C"]
    assert qm["replicate_stability"]["rankings"]["2"] == ["B", "A", "C"]
    assert qm["replicate_stability"]["rank_consistent"] is False


def test_report_trims_by_validity_level_and_flags_model_disagreement():
    members = [
        {"persona_id": f"p_{i:06d}", "segment_id": "rider" if i < 4 else "merchant", "weight": 1.0}
        for i in range(8)
    ]
    rows = []
    for i, m in enumerate(members):
        pid = m["persona_id"]
        mm = "ds_flash" if i < 4 else "kimi"
        # ds_flash 认为 A > B，kimi 认为 B > A -> 多模型排序冲突
        a_score, b_score = (5, 3) if mm == "ds_flash" else (3, 5)
        rows.append(_resp(pid, "S0", fair=2, quote=f"{pid}的现状原话", model_member=mm))
        rows.append(_resp(pid, "A", fair=a_score, quote=f"{pid}的A原话", model_member=mm))
        rows.append(_resp(pid, "B", fair=b_score, quote=f"{pid}的B原话", model_member=mm))

    summary = {"models": {"ds_flash": {"model_id": "deepseek-flash"}, "kimi": {"model_id": "kimi-k2.5"}}}

    md_l0, q0 = render_markdown_report(
        POLICY_EXP, POLICY_STIM, summary, rows, members, MEASURES,
        primary_measure="pol_fair", validity_level="L0", n_boot=200,
    )
    assert md_l0.count(NOTICE) == 2
    assert "把模拟比例当作真实支持率对外引用" in md_l0
    assert "按规范不输出版本排序表" in md_l0
    assert "| 版本 | 标签 | 配对差（vs 基线） |" not in md_l0
    assert "[模拟人物 `p_000000`" in md_l0
    assert q0["model_agreement"]["consistent"] is False

    md_l1, _ = render_markdown_report(
        POLICY_EXP, POLICY_STIM, summary, rows, members, MEASURES,
        primary_measure="pol_fair", validity_level="L1", n_boot=200,
    )
    assert "| 版本 | 标签 | 配对差（vs 基线） |" in md_l1
    assert NON_PREDICTIVE_NOTE in md_l1 and CI_NOTE in md_l1
    assert "结论依赖于模型" in md_l1


def test_cli_report_end_to_end_on_mock_panel(tmp_path, capsys):
    run_dir = tmp_path / "run"
    assert main(["run-panel", "--experiment", str(EX / "experiment.policy.yaml"),
                 "--personas", str(EX / "personas"), "--out", str(run_dir)]) == 0
    capsys.readouterr()

    out_md = tmp_path / "report.md"
    out_q = tmp_path / "quality.json"
    rc = main(["report", "--run", str(run_dir), "--experiment", str(EX / "experiment.policy.yaml"),
               "--measure", "pol_fair", "--validity", "L1", "--out", str(out_md), "--json-quality", str(out_q)])
    assert rc == 0
    err = capsys.readouterr().err
    assert "mock" in err
    md = out_md.read_text(encoding="utf-8")
    q = json.loads(out_q.read_text(encoding="utf-8"))
    assert NOTICE in md and q["notice"] == NOTICE
    assert q["counts"]["total"] > 0
