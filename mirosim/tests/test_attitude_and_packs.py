"""测试通用态度规范（AttitudeSpec）与自定义场景包解耦（docs/08 §2）。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from mirosim import ROOT
from mirosim.analysis.report import render_markdown_report
from mirosim.analysis.themes import DEFAULT_GENERIC_CODEBOOK, code_responses, get_codebook
from mirosim.core.attitude import AttitudeSpec, resolve_pack_measures
from mirosim.core.gateway import Gateway, MockBackend
from mirosim.engines.deliberation import run_deliberation
from mirosim.engines.diffusion import advance_mindshare
from mirosim.engines.panel import measure_spec, run_panel

EX = ROOT / "examples"


def test_attitude_spec_four_kinds_validate_and_summarize():
    # 1. 默认政策立场
    pol = AttitudeSpec.from_config(None)
    assert pol.kind == "stance_enum"
    assert pol.validate("support") == ("support", None)
    assert pol.validate("bad")[1] is not None
    assert pol.distance("oppose", "support") == 4.0

    # 2. 多选一（如品牌新品概念共创）
    choice = AttitudeSpec.from_config({
        "kind": "choice_among_options",
        "options": ["concept_a", "concept_b", "concept_c", "none"],
        "labels": {"concept_a": "概念A", "concept_b": "概念B", "concept_c": "概念C", "none": "都不选"},
    })
    assert choice.validate("concept_b") == ("concept_b", None)
    assert choice.validate("support")[1] is not None
    assert choice.distance("concept_a", "concept_b") == 2.0
    assert choice.is_different("concept_a", "concept_b") is True
    assert "概念A" in (choice.majority_hint(["concept_a", "concept_a", "concept_b"]) or "")
    assert choice.summarize(["concept_a", "concept_b", "concept_a"]) == {"concept_a": 2, "concept_b": 1}

    # 3. 数值阈值（如加装电梯愿出费用）
    num = AttitudeSpec.from_config({
        "kind": "numeric_threshold",
        "min": 0,
        "max": 50000,
        "unit": "元",
    })
    assert num.validate(12000) == (12000.0, None)
    assert num.validate(-100)[1] is not None
    assert num.validate(True)[1] is not None
    assert num.distance(0, 25000) == pytest.approx(2.0)
    assert num.is_different(10000, 10500) is False  # 2% 容差内（1000）不算表面服从
    assert num.is_different(10000, 20000) is True
    assert "元" in (num.majority_hint([10000, 20000, 30000]) or "")
    assert num.summarize([10000, 20000, 30000])["median"] == 20000.0

    # 4. 有序量表
    lik = AttitudeSpec.from_config({"kind": "likert_scale", "min": 1, "max": 5})
    assert lik.validate(4) == (4, None)
    assert lik.validate(3.5)[1] is not None
    assert lik.validate(6)[1] is not None
    assert lik.distance(1, 5) == pytest.approx(4.0)


def test_attitude_spec_rejects_bad_config():
    with pytest.raises(ValueError):
        AttitudeSpec.from_config({"kind": "unknown_kind"})
    with pytest.raises(ValueError):
        AttitudeSpec.from_config({"kind": "choice_among_options", "options": ["only_one"]})
    with pytest.raises(ValueError):
        AttitudeSpec.from_config({"kind": "numeric_threshold", "min": 100, "max": 50})
    with pytest.raises(ValueError):
        AttitudeSpec.from_config({"kind": "likert_scale", "min": 1.5, "max": 5})


def test_custom_pack_schema_panel_and_generic_themes(tmp_path):
    stim = {
        "stimulus_id": "s_community_elevator",
        "pack": "community_governance",
        "title": "老旧小区加装电梯方案",
        "context": {"background": "六层无电梯老小区讨论加装电梯。", "as_of_date": "2026-12-01"},
        "variants": [
            {"variant_id": "S0", "label": "现状", "role": "status_quo", "content": "不加装电梯。"},
            {"variant_id": "A", "label": "按楼层分摊", "role": "candidate", "content": "1-2层免出资，3-6层按系数分摊。"},
        ],
    }
    stim_path = tmp_path / "stimulus.community.yaml"
    stim_path.write_text(yaml.safe_dump(stim, allow_unicode=True), encoding="utf-8")

    exp = {
        "experiment_id": "x_community_elevator",
        "pack": "community_governance",
        "question": "按楼层分摊方案能否提高居民接受度？",
        "success_criteria": ["高楼层支持度高于现状"],
        "stimulus": str(stim_path),
        "population": {"frame": "examples/frame.delivery_policy.yaml", "size": 3},
        "design": {"mode": "panel", "exposure": "forced", "replicates": 1, "seed": 11},
        "measures": ["gov_accept", "gov_worry"],
        "custom_measures": {
            "measures": {
                "gov_accept": {"q": "你有多愿意接受这个分摊方案？", "type": "likert5"},
                "gov_worry": {"q": "你最担心什么？", "type": "text", "max_chars": 60},
            },
            "behavior": {
                "options": {
                    "sign": "签字同意",
                    "object": "公开反对",
                    "wait": "观望",
                    "none": "不表态",
                }
            },
        },
        "models": {"persona_tier": "tier-economy", "analysis_tier": "tier-reason"},
        "memory": {"read": False, "commit_policy": "none"},
        "budget": {"max_calls": 20},
        "notice": "SIMULATION_NOTICE_v1",
    }
    exp_path = tmp_path / "experiment.community.yaml"
    exp_path.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")

    exp_schema = json.loads((ROOT / "schemas" / "experiment.schema.json").read_text(encoding="utf-8"))
    stim_schema = json.loads((ROOT / "schemas" / "stimulus.schema.json").read_text(encoding="utf-8"))
    assert not list(Draft202012Validator(stim_schema, format_checker=FormatChecker()).iter_errors(stim))
    assert not list(Draft202012Validator(exp_schema, format_checker=FormatChecker()).iter_errors(exp))

    # resolve_pack_measures 对未知且无 custom_measures 的 pack 报错
    measures_cfg = yaml.safe_load((ROOT / "config" / "measures.yaml").read_text(encoding="utf-8"))
    with pytest.raises(ValueError, match="未知场景包"):
        resolve_pack_measures(measures_cfg, {"pack": "unknown_pack"})

    # 未知场景包主题词典回退到通用词典，而不是外卖政策词典
    assert get_codebook("community_governance") == DEFAULT_GENERIC_CODEBOOK

    personas_dir = tmp_path / "personas"
    shutil.copytree(EX / "personas", personas_dir)
    out_dir = tmp_path / "panel_out"
    gw = Gateway(recording=out_dir / "recording.jsonl", backend=MockBackend(), max_calls=20)
    summary = run_panel(exp_path, personas_dir, out_dir, gw, root=ROOT)
    assert summary["responses"] > 0
    assert summary["invalid"] == 0

    # 通用主题编码与报告渲染对自定义 pack 均不崩溃
    responses = [json.loads(line) for line in (out_dir / "responses.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    members = [json.loads(line) for line in (out_dir / "sample.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    coded = code_responses(responses, "community_governance")
    assert coded["pack"] == "community_governance"
    md, _ = render_markdown_report(exp, stim, summary, responses, members, measures_cfg, primary_measure="gov_accept")
    assert "老旧小区加装电梯方案" in md

    # 自定义行为通过 stage_map 参与传播心智转化
    exp["custom_measures"]["behavior"]["stage_map"] = {"sign": "converted", "object": "resistant"}
    spec_custom = measure_spec(resolve_pack_measures(measures_cfg, exp), measures_cfg["scales"], exp["measures"])
    rec = {
        "valid": True,
        "exposure": {"exposed": True},
        "payload": {"noticed": True, "takeaway": "按楼层分摊", "answers": {"gov_accept": 5}, "behavior": "sign", "reasons": []},
    }
    st = advance_mindshare(None, rec, spec_custom, shift_cap=1.0, cause={"step": 0})
    assert st["stage"] == "converted"


def test_deliberation_with_choice_and_numeric_attitude_specs(tmp_path):
    personas_dir = tmp_path / "personas"
    shutil.copytree(EX / "personas", personas_dir)
    exp = yaml.safe_load((EX / "experiment.brand.yaml").read_text(encoding="utf-8"))
    exp["attitude_spec"] = {
        "kind": "choice_among_options",
        "options": ["concept_a", "concept_b", "concept_c", "none"],
        "labels": {"concept_a": "概念A", "concept_b": "概念B", "concept_c": "概念C", "none": "都不选"},
    }
    exp_path = tmp_path / "exp_choice.yaml"
    exp_path.write_text(yaml.safe_dump(exp, allow_unicode=True), encoding="utf-8")

    out_choice = tmp_path / "delib_choice"
    gw1 = Gateway(recording=out_choice / "recording.jsonl", backend=MockBackend(), max_calls=30)
    s1 = run_deliberation(exp_path, personas_dir, out_choice, gw1, rounds=2, participants_n=3)
    assert s1["attitude_kind"] == "choice_among_options"
    assert s1["valid_turns"] == 6
    assert set(s1["final_private_stances"]).issubset({"concept_a", "concept_b", "concept_c", "none"})

    # 数值阈值研讨
    out_num = tmp_path / "delib_num"
    gw2 = Gateway(recording=out_num / "recording.jsonl", backend=MockBackend(), max_calls=30)
    s2 = run_deliberation(
        exp_path,
        personas_dir,
        out_num,
        gw2,
        rounds=2,
        participants_n=3,
        attitude_spec={"kind": "numeric_threshold", "min": 0, "max": 1000, "unit": "元"},
    )
    assert s2["attitude_kind"] == "numeric_threshold"
    assert s2["valid_turns"] == 6
    assert "median" in s2["final_private_stances"]

    # 旧版不含模型字段的锁，面对自定义 attitude_spec 应拒绝覆盖
    legacy_dir = tmp_path / "legacy_delib"
    legacy_dir.mkdir()
    legacy_lock = {
        "experiment_id": exp["experiment_id"],
        "variant_id": s1["variant_id"],
        "rounds": 2,
        "participants": [p["persona_id"] for p in s1["participants"]],
    }
    (legacy_dir / "deliberation_lock.json").write_text(json.dumps(legacy_lock), encoding="utf-8")
    gw3 = Gateway(recording=legacy_dir / "recording.jsonl", backend=MockBackend(), max_calls=30)
    with pytest.raises(ValueError, match="不同研讨配置"):
        run_deliberation(exp_path, personas_dir, legacy_dir, gw3, rounds=2, participants_n=3)
