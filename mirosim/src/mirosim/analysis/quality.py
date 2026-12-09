"""群体反应质检与对照闸门（docs/05 §1–§2、§5）。

从反应表与样本表计算：
- 各分母下的曝光率、注意到比例、有效率、超长截断率与 dk 率；
- 分类题与行为选择的分布集中度（最大占比与归一化香农熵），用于发现立场雷同；
- 分群有效样本量 n_eff（< 30 标为仅作定性描述）；
- 安慰剂噪声底闸门与负对照闸门；
- 重复间排序稳定性与多模型排序一致性。
"""
from __future__ import annotations

import math
from collections import Counter

from mirosim.analysis.contrast import contrast_table, paired_contrast
from mirosim.experiment.sampling import n_eff

CONCENTRATION_MIN_N = 5
CONCENTRATION_SHARE_THRESHOLD = 0.75
MIN_SEGMENT_NEFF = 30.0


def _ratio(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def _concentration(values: list[str], n_options: int) -> dict:
    n = len(values)
    if not n:
        return {"n": 0, "top_value": None, "top_share": None, "entropy_norm": None, "flagged": False, "counts": {}}
    counts = Counter(values)
    top_value, top_count = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0]
    top_share = top_count / n
    k = max(n_options, len(counts))
    if k <= 1:
        entropy_norm = 0.0
    else:
        entropy = -sum((c / n) * math.log(c / n) for c in counts.values())
        entropy_norm = entropy / math.log(k)
    return {
        "n": n,
        "top_value": top_value,
        "top_share": round(top_share, 4),
        "entropy_norm": round(entropy_norm, 4),
        "flagged": n >= CONCENTRATION_MIN_N and top_share >= CONCENTRATION_SHARE_THRESHOLD,
        "counts": dict(sorted(counts.items())),
    }


def _pick_metric(entry: dict) -> tuple[float | None, list[float] | None]:
    weighted = entry.get("weighted")
    if weighted and weighted.get("mean_diff") is not None:
        return weighted["mean_diff"], weighted["ci95"]
    return entry.get("mean_diff"), entry.get("ci95")


def _ranking(tbl: dict, candidate_ids: set[str]) -> list[str]:
    scored = []
    for e in tbl["effects"]:
        if e["variant"] not in candidate_ids:
            continue
        diff, _ = _pick_metric(e)
        if diff is not None:
            scored.append((e["variant"], diff))
    baseline = tbl.get("baseline")
    if baseline in candidate_ids and scored:
        scored.append((baseline, 0.0))
    return [vid for vid, _ in sorted(scored, key=lambda kv: (-kv[1], kv[0]))]


def assess_panel(
    responses: list[dict],
    stimulus: dict,
    sample_members: list[dict],
    measures_cfg: dict,
    *,
    pack: str,
    primary_measure: str,
    seed: int,
    n_boot: int = 1000,
    pack_cfg: dict | None = None,
) -> dict:
    """对一次群体反应运行产出结构化质检报告，不发模型调用。"""
    pack_cfg = pack_cfg if pack_cfg is not None else measures_cfg[pack]
    total = len(responses)
    exposed_rows = [r for r in responses if r.get("exposure", {}).get("exposed")]
    valid_rows = [r for r in exposed_rows if r.get("valid")]
    noticed_rows = [r for r in valid_rows if r.get("payload", {}).get("noticed")]
    truncated_rows = [r for r in valid_rows if r.get("truncated")]

    counts = {
        "total": total,
        "exposed": len(exposed_rows),
        "valid": len(valid_rows),
        "invalid": len(exposed_rows) - len(valid_rows),
        "noticed": len(noticed_rows),
        "truncated": len(truncated_rows),
    }
    rates = {
        "exposure_rate": _ratio(counts["exposed"], counts["total"]),
        "valid_rate": _ratio(counts["valid"], counts["exposed"]),
        "notice_rate": _ratio(counts["noticed"], counts["exposed"]),
        "truncation_rate": _ratio(counts["truncated"], counts["valid"]),
    }

    dk_rates: dict[str, float | None] = {}
    for mid, mdef in pack_cfg["measures"].items():
        if not mdef.get("allow_dk"):
            continue
        asked = [r["payload"]["answers"][mid] for r in noticed_rows if mid in r["payload"].get("answers", {})]
        if asked:
            dk_rates[mid] = _ratio(sum(1 for v in asked if v == "dk"), len(asked))

    concentration: dict[str, dict] = {}
    for mid, mdef in pack_cfg["measures"].items():
        if mdef.get("type") != "enum":
            continue
        vals = [
            str(r["payload"]["answers"][mid])
            for r in noticed_rows
            if mid in r["payload"].get("answers", {}) and r["payload"]["answers"][mid] != "dk"
        ]
        if vals:
            concentration[mid] = _concentration(vals, len(mdef["options"]))
    behaviors = [str(r["payload"]["behavior"]) for r in noticed_rows if r["payload"].get("behavior")]
    if behaviors:
        concentration["behavior"] = _concentration(behaviors, len(pack_cfg["behavior"]["options"]))

    by_seg: dict[str, list[float]] = {}
    weights: dict[str, float] = {}
    for m in sample_members:
        weights[m["persona_id"]] = m["weight"]
        by_seg.setdefault(m["segment_id"], []).append(m["weight"])
    segment_n_eff = {
        sid: {"n": len(ws), "n_eff": n_eff(ws), "low_sample": n_eff(ws) < MIN_SEGMENT_NEFF}
        for sid, ws in sorted(by_seg.items())
    }
    overall_n_eff = n_eff(list(weights.values())) if weights else 0.0

    contrast = (
        contrast_table(responses, stimulus, primary_measure, seed=seed, n_boot=n_boot, weights=weights or None)
        if responses else {"measure": primary_measure, "baseline": None, "weighted": bool(weights), "effects": [], "noise_floor": []}
    )
    has_placebo = bool(contrast["noise_floor"])
    noise_bound = None
    for nf in contrast["noise_floor"]:
        _, ci = _pick_metric(nf)
        if ci is not None:
            bound = max(abs(ci[0]), abs(ci[1]))
            noise_bound = bound if noise_bound is None else max(noise_bound, bound)

    effect_gates = []
    for e in contrast["effects"]:
        diff, ci = _pick_metric(e)
        ci_ok = bool(ci is not None and (ci[0] > 0 or ci[1] < 0))
        if not has_placebo:
            above_noise = True
        elif noise_bound is None:
            above_noise = False
        else:
            above_noise = bool(diff is not None and abs(diff) > noise_bound)
        effect_gates.append({
            "variant": e["variant"],
            "baseline": e["baseline"],
            "mean_diff": diff,
            "ci95": ci,
            "ci_excludes_zero": ci_ok,
            "above_noise_floor": above_noise,
            "distinguishable": ci_ok and above_noise,
        })
    placebo_gate = {
        "has_placebo": has_placebo,
        "noise_bound": round(noise_bound, 4) if noise_bound is not None else None,
        "missing_noise_floor": has_placebo and noise_bound is None,
        "effects": effect_gates,
    }

    present = {r["variant_id"] for r in responses}
    neg_variants = [v["variant_id"] for v in stimulus["variants"] if v.get("role") == "negative_control" and v["variant_id"] in present]
    candidates = [v["variant_id"] for v in stimulus["variants"] if v.get("role") == "candidate" and v["variant_id"] in present]
    candidate_set = set(candidates)
    negative_control_gate = None
    if neg_variants and candidates:
        checks = []
        for neg in neg_variants:
            for cand in candidates:
                c = paired_contrast(responses, primary_measure, cand, neg, seed=seed, n_boot=n_boot, weights=weights or None)
                diff, ci = _pick_metric(c)
                beat = bool(diff is not None and diff > 0 and ci is not None and ci[0] > 0)
                checks.append({"candidate": cand, "negative_control": neg, "mean_diff": diff, "ci95": ci, "beats_negative": beat})
        negative_control_gate = {"passed": all(x["beats_negative"] for x in checks), "checks": checks}

    replicates = sorted({r["replicate"] for r in responses})
    replicate_stability = None
    if len(replicates) >= 2:
        rep_rankings: dict[int, list[str]] = {}
        for rep in replicates:
            sub = [r for r in responses if r["replicate"] == rep]
            tbl = contrast_table(sub, stimulus, primary_measure, seed=seed, n_boot=min(n_boot, 200), weights=weights or None)
            rep_rankings[rep] = _ranking(tbl, candidate_set)
        unique_ranks = {tuple(rk) for rk in rep_rankings.values() if rk}
        replicate_stability = {
            "replicates": len(replicates),
            "rankings": {str(k): v for k, v in rep_rankings.items()},
            "rank_consistent": len(unique_ranks) <= 1,
        }

    model_members = sorted({r["model_member"] for r in responses if r.get("model_member")})
    model_agreement = None
    if len(model_members) >= 2:
        by_model_rank: dict[str, list[str]] = {}
        by_model_contrast: dict[str, dict] = {}
        for mm in model_members:
            sub = [r for r in responses if r.get("model_member") == mm]
            pids = {r["persona_id"] for r in sub}
            mw = {pid: w for pid, w in weights.items() if pid in pids} or None
            tbl = contrast_table(sub, stimulus, primary_measure, seed=seed, n_boot=n_boot, weights=mw)
            by_model_contrast[mm] = tbl
            by_model_rank[mm] = _ranking(tbl, candidate_set)
        non_empty = {tuple(rk) for rk in by_model_rank.values() if rk}
        model_agreement = {
            "models": model_members,
            "rankings": by_model_rank,
            "consistent": len(non_empty) <= 1,
            "by_model": by_model_contrast,
        }

    warnings: list[str] = []
    if rates["valid_rate"] is not None and rates["valid_rate"] < 0.9:
        warnings.append(f"有效率偏低（{rates['valid_rate']:.1%}），检查模型输出格式或提示词。")
    if rates["truncation_rate"] is not None and rates["truncation_rate"] > 0.2:
        warnings.append(f"引语超长截断率偏高（{rates['truncation_rate']:.1%}）。")
    for field, info in concentration.items():
        if info["flagged"]:
            warnings.append(f"「{field}」分布过度集中：{info['top_value']} 占 {info['top_share']:.1%}（n={info['n']}），存在立场雷同风险。")
    low_segs = [sid for sid, info in segment_n_eff.items() if info["low_sample"]]
    if low_segs:
        warnings.append(f"以下分群有效样本量 n_eff < 30，只作定性描述、不报比例：{', '.join(low_segs)}。")
    if placebo_gate["missing_noise_floor"]:
        warnings.append("安慰剂版本无有效配对，无法测定噪声底，所有版本差异暂判为无法区分。")
    if negative_control_gate is not None and not negative_control_gate["passed"]:
        warnings.append("负对照闸门未通过：存在候选版本未显著高于负对照。")
    if replicate_stability is not None and not replicate_stability["rank_consistent"]:
        warnings.append("重复间排序不一致，结论稳定性不足。")
    if model_agreement is not None and not model_agreement["consistent"]:
        warnings.append("结论依赖于模型：不同模型的版本排序不一致。")

    return {
        "primary_measure": primary_measure,
        "counts": counts,
        "rates": rates,
        "dk_rates": dk_rates,
        "concentration": concentration,
        "overall_n_eff": overall_n_eff,
        "segment_n_eff": segment_n_eff,
        "contrast": contrast,
        "placebo_gate": placebo_gate,
        "negative_control_gate": negative_control_gate,
        "replicate_stability": replicate_stability,
        "model_agreement": model_agreement,
        "warnings": warnings,
    }
