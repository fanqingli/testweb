"""人物库漂移/脸谱化检查与反应拟真度检查（docs/03 §5、docs/02 §6）。"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

from mirosim.experiment.sampling import segment_of

_STOP_RE = re.compile(r"[\s,，。、；;：:？?！!（）()「」\"'【】\[\]\-—…]+")
_OVER_RATIONAL_CUES = ("首先", "其次", "综上", "总体来看", "第一，", "第二，", "一方面", "另一方面")
_MODEL_SPEAK_CUES = ("作为一名", "作为一个", "这是一个复杂", "总体而言", "综上所述", "值得注意的是", "我们需要辩证")


def _bigrams(text: str) -> set[str]:
    clean = _STOP_RE.sub("", text or "")
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def _jaccard(a: set[str], b: set[str]) -> float:
    if not a and not b:
        return 0.0
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def _percentile(vals: list[float], q: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    idx = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return s[idx]


def _leaning_bucket(p: dict) -> str:
    """人物卡不含骨架期 initial_leaning 时，按 institutional_trust 分档避免全落 unknown。"""
    psyche = p.get("psyche") or {}
    explicit = psyche.get("initial_leaning")
    if explicit:
        return str(explicit)
    trust = (psyche.get("traits") or {}).get("institutional_trust")
    if isinstance(trust, (int, float)):
        if trust < 0.35:
            return "skeptical"
        if trust > 0.65:
            return "supportive"
        return "neutral"
    return "unknown"


def _persona_text(p: dict) -> str:
    ident = p.get("identity") or {}
    occ = ident.get("occupation") or {}
    psyche = p.get("psyche") or {}
    expr = psyche.get("expression") or {}
    sit = p.get("situation") or {}
    parts = [
        str(ident.get("name") or ""),
        str(occ.get("title") or ""),
        str(expr.get("language_style") or ""),
        str(expr.get("catchphrase") or ""),
    ]
    parts.extend(str(x) for x in (sit.get("stakes") or []))
    parts.extend(str(x) for x in (sit.get("constraints") or []))
    return " ".join(x for x in parts if x)


def check_library_drift(
    personas: list[dict],
    frame: dict | None = None,
    *,
    stereotype_cap: int = 3,
    sim_threshold: float = 0.80,
) -> dict:
    """检查人物库的分群覆盖、脸谱化组合、倾向多样性与同分群两两相似度。"""
    warnings: list[str] = []
    seg_groups: dict[str, list[dict]] = defaultdict(list)
    coverage: list[dict] = []

    if frame is not None:
        for p in personas:
            sid = segment_of(p, frame)
            seg_groups[sid or "_unmatched"].append(p)
        for seg in frame.get("segments", []):
            sid = seg["segment_id"]
            matched = seg_groups.get(sid, [])
            target_n = int(seg.get("n", seg.get("target_n", 0)))
            shortfall = max(0, target_n - len(matched))
            coverage.append({
                "segment_id": sid,
                "label": seg.get("label", sid),
                "available": len(matched),
                "target_n": target_n,
                "shortfall": shortfall,
            })
            if shortfall > 0:
                warnings.append(f"分群 {sid} 缺少 {shortfall} 人（现有 {len(matched)}/{target_n}）。")
    else:
        seg_groups["_all"] = list(personas)

    segment_reports: dict[str, dict] = {}
    for sid, group in sorted(seg_groups.items()):
        if not group:
            segment_reports[sid] = {
                "n": 0,
                "leanings": {},
                "stereotype_violations": [],
                "p90_similarity": 0.0,
                "top_similar_pairs": [],
            }
            continue

        leanings = Counter(_leaning_bucket(p) for p in group)
        if len(group) >= 3 and len(leanings) < 2:
            warnings.append(f"分群 {sid} 的倾向分布只有 1 档（{dict(leanings)}），存在立场同质化风险。")

        combos = Counter(
            (
                (p.get("identity") or {}).get("region_tier", ""),
                _leaning_bucket(p),
                (p.get("psyche") or {}).get("motive_type", ""),
            )
            for p in group
        )
        violations = [
            {"combo": list(k), "count": v}
            for k, v in sorted(combos.items())
            if v > stereotype_cap
        ]
        if violations:
            warnings.append(f"分群 {sid} 出现 {len(violations)} 组超过上限（{stereotype_cap}）的脸谱化组合。")

        bgs = [(p["persona_id"], _bigrams(_persona_text(p))) for p in group]
        pair_sims: list[tuple[float, str, str]] = []
        for i in range(len(bgs)):
            for j in range(i + 1, len(bgs)):
                sim = _jaccard(bgs[i][1], bgs[j][1])
                pair_sims.append((sim, bgs[i][0], bgs[j][0]))
        p90 = round(_percentile([x[0] for x in pair_sims], 0.90), 4) if pair_sims else 0.0
        pair_sims.sort(key=lambda x: (-x[0], x[1], x[2]))
        if pair_sims and p90 >= sim_threshold:
            warnings.append(f"分群 {sid} 人物文本两两相似度 90 分位达 {p90:.3f}（阈值 {sim_threshold}），存在雷同风险。")

        segment_reports[sid] = {
            "n": len(group),
            "leanings": dict(sorted(leanings.items())),
            "stereotype_violations": violations,
            "p90_similarity": p90,
            "top_similar_pairs": [
                {"a": a, "b": b, "similarity": round(s, 4)}
                for s, a, b in pair_sims[:3]
            ],
        }

    return {
        "total_personas": len(personas),
        "coverage": coverage,
        "segments": segment_reports,
        "warnings": warnings,
        "passed": len(warnings) == 0,
    }


def check_response_realism(
    responses: list[dict],
    sample_members: list[dict] | None = None,
    *,
    over_rational_cap: float = 0.05,
    model_speak_cap: float = 0.02,
    quote_sim_cap: float = 0.80,
) -> dict:
    """检查反应文本中的过度理性、模型口吻黑名单与同分群原话雷同（docs/03 §5）。"""
    seg_by_pid = {m["persona_id"]: m.get("segment_id", "_all") for m in (sample_members or [])}
    quotes: list[tuple[str, str, str]] = []
    for r in responses:
        if not r.get("valid"):
            continue
        pl = r.get("payload") or {}
        if not pl.get("noticed"):
            continue
        q = str(pl.get("quote") or "").strip()
        if q:
            quotes.append((r["response_id"], seg_by_pid.get(r["persona_id"], "_all"), q))

    n = len(quotes)
    over_rational_hits = [rid for rid, _, q in quotes if any(c in q for c in _OVER_RATIONAL_CUES)]
    model_speak_hits = [rid for rid, _, q in quotes if any(c in q for c in _MODEL_SPEAK_CUES)]
    over_rational_rate = round(len(over_rational_hits) / n, 4) if n else 0.0
    model_speak_rate = round(len(model_speak_hits) / n, 4) if n else 0.0

    by_seg: dict[str, list[tuple[str, set[str]]]] = defaultdict(list)
    for rid, seg, q in quotes:
        by_seg[seg].append((rid, _bigrams(q)))

    seg_quote_p90: dict[str, float] = {}
    warnings: list[str] = []
    for seg, items in sorted(by_seg.items()):
        sims = [
            _jaccard(items[i][1], items[j][1])
            for i in range(len(items))
            for j in range(i + 1, len(items))
        ]
        p90 = round(_percentile(sims, 0.90), 4) if sims else 0.0
        seg_quote_p90[seg] = p90
        if sims and p90 >= quote_sim_cap:
            warnings.append(f"分群 {seg} 原话相似度 90 分位达 {p90:.3f}（>= {quote_sim_cap}），存在脸谱化失真。")

    if n > 0 and over_rational_rate >= over_rational_cap:
        warnings.append(f"过度理性结构词命中率 {over_rational_rate * 100:.1f}%（>= {over_rational_cap * 100:.0f}%）。")
    if n > 0 and model_speak_rate >= model_speak_cap:
        warnings.append(f"模型口吻黑名单命中率 {model_speak_rate * 100:.1f}%（>= {model_speak_cap * 100:.0f}%）。")

    return {
        "n_quotes": n,
        "over_rational_rate": over_rational_rate,
        "over_rational_hits": over_rational_hits[:10],
        "model_speak_rate": model_speak_rate,
        "model_speak_hits": model_speak_hits[:10],
        "segment_quote_p90": seg_quote_p90,
        "warnings": warnings,
        "passed": len(warnings) == 0,
    }
