"""开放题主题编码、证据回查与传播说法变形追踪（prompts/theme_coding.md、docs/03 §4）。

核心约束：
- 证据回查：每条主题归类必须附带 evidence，且必须是原始文本的精确子串，否则作废剔除。
- 编码一致性：提供按主题计算的 Cohen's kappa；kappa < 0.6 标为「编码不稳」。
- other 占比 > 15% 时给出补充主题表告警。
- 说法变形：对照刺激物原文要点，统计传播链上每步转述原话的变形率与主要变形方向，绑定原始事件证据。
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

DEFAULT_CODEBOOKS: dict[str, list[dict]] = {
    "policy": [
        {
            "theme_id": "income_cost",
            "label": "收入与成本压力",
            "definition": "关注到手收入、单价、罚款、社保成本或成本转嫁。",
            "keywords": ["收入", "赚钱", "扣钱", "罚款", "成本", "单量", "到手", "社保", "补贴", "涨价", "吃亏"],
        },
        {
            "theme_id": "fairness_exec",
            "label": "公平性与执行落差",
            "definition": "质疑规定是否公平、平台是否真按规定执行、规则透明度。",
            "keywords": ["公平", "执行", "落地", "透明", "算法", "测算", "公示", "糊弄", "真能", "偏袒", "平台"],
        },
        {
            "theme_id": "safety_time",
            "label": "安全与配送时限",
            "definition": "关注送达时间、超时、交通安全、恶劣天气免责。",
            "keywords": ["超时", "时限", "安全", "事故", "赶时间", "暴雨", "天气", "慢", "时间"],
        },
        {
            "theme_id": "appeal_protection",
            "label": "申诉与保障机制",
            "definition": "关注申诉渠道、过渡期、保险或权益保障。",
            "keywords": ["申诉", "过渡期", "保障", "权益", "保险", "投诉", "通道", "保护"],
        },
        {
            "theme_id": "wait_workaround",
            "label": "观望与变通规避",
            "definition": "打算先观望执行力度或寻找变通做法。",
            "keywords": ["观望", "看看", "变通", "细则", "再说", "试水", "先看", "查得严"],
        },
    ],
    "marketing": [
        {
            "theme_id": "price_value",
            "label": "价格与性价比",
            "definition": "关注售价、折扣、值不值或等活动。",
            "keywords": ["贵", "便宜", "价钱", "价格", "性价比", "划算", "打折", "优惠", "活动", "降价"],
        },
        {
            "theme_id": "fit_need",
            "label": "实用性与自身需求",
            "definition": "关注自己用不用得上、是否符合日常习惯。",
            "keywords": ["用得上", "需要", "实用", "习惯", "适合", "刚需", "用不上", "鸡肋"],
        },
        {
            "theme_id": "trust_claim",
            "label": "宣传可信度与口碑",
            "definition": "怀疑广告夸大、看重熟人或真实用户评价。",
            "keywords": ["信", "套路", "夸大", "广告", "口碑", "评价", "真实", "骗", "忽悠"],
        },
        {
            "theme_id": "differentiation",
            "label": "差异化与替代品",
            "definition": "与现有产品对比，关注有没有新意或换用成本。",
            "keywords": ["同类", "一样", "区别", "特色", "现用", "替换", "换", "新意"],
        },
    ],
    "brand": [
        {
            "theme_id": "sincerity_trust",
            "label": "诚意与信任感",
            "definition": "评价品牌回应是否有诚意、是否值得继续信任。",
            "keywords": ["诚意", "信任", "敷衍", "公关", "道歉", "套话", "真诚", "负责", "担当"],
        },
        {
            "theme_id": "blame_responsibility",
            "label": "责任归属与甩锅",
            "definition": "讨论责任在品牌、加盟商还是个人，是否推诿。",
            "keywords": ["责任", "甩锅", "加盟", "推诿", "品牌方", "管理", "监管"],
        },
        {
            "theme_id": "quality_safety",
            "label": "品质与安全底线",
            "definition": "关注原料、卫生、品控和消费安全。",
            "keywords": ["原料", "卫生", "质量", "安全", "品质", "放心", "新鲜", "品控"],
        },
        {
            "theme_id": "loyalty_action",
            "label": "复购与口碑倾向",
            "definition": "决定继续买、换别家还是跟身边人吐槽或推荐。",
            "keywords": ["再买", "换别家", "拉黑", "推荐", "吐槽", "支持", "抵制", "观望"],
        },
    ],
}

_NEGATIVE_DRIFT_CUES = ("取消", "全罚", "彻底", "骗局", "跑路", "肯定涨价", "全停", "倒闭", "必亏", "坑人")
_POLARITY_REVERSALS = (
    ("免罚", ("罚款", "必罚", "照罚", "照样罚", "扣钱", "罚钱")),
    ("不罚", ("罚款", "必罚", "照罚", "罚钱")),
    ("不扣", ("扣钱", "照扣", "照样扣")),
    ("不涨价", ("涨价", "加价")),
    ("免费", ("收费", "加钱")),
    ("过渡期", ("立刻执行", "马上执行", "直接罚")),
)
_ENUM_ANSWER_VALUES = frozenset({"support", "conditional", "oppose", "indifferent", "dk", "yes", "no", "none"})
_STOP_RE = re.compile(r"[\s,，。、；;：:？?！!（）()「」\"'【】\[\]\-—…]+")


DEFAULT_GENERIC_CODEBOOK: list[dict] = [
    {"theme_id": "cost_and_benefit", "label": "成本与收益", "polarity": "neutral",
     "keywords": ["成本", "钱", "费用", "划算", "收益", "分摊", "补贴", "价钱", "预算"]},
    {"theme_id": "fairness_and_rights", "label": "公平与权责", "polarity": "neutral",
     "keywords": ["公平", "合理", "责任", "权利", "利益", "兜底", "保障", "透明"]},
    {"theme_id": "execution_feasibility", "label": "落地与可行性", "polarity": "neutral",
     "keywords": ["落地", "执行", "细则", "可行", "流程", "周期", "风险", "效果"]},
    {"theme_id": "trust_and_skepticism", "label": "信任与顾虑", "polarity": "negative",
     "keywords": ["不信", "担心", "顾虑", "怕", "怀疑", "套路", "画饼", "走过场"]},
]


def get_codebook(pack: str, custom_codebook: list[dict] | None = None) -> list[dict]:
    if custom_codebook is not None:
        return list(custom_codebook)
    return list(DEFAULT_CODEBOOKS.get(pack, DEFAULT_GENERIC_CODEBOOK))


def verify_evidence(text: str, evidence: str | None) -> bool:
    """严格证据回查：evidence 必须是非空且为原文的精确子串。"""
    if not text or not evidence:
        return False
    ev = str(evidence).strip()
    return bool(ev) and (ev in text)


def _extract_response_segments(
    rec: dict,
    fields: tuple[str, ...] = ("reasons", "quote", "takeaway", "open_answers"),
) -> list[str]:
    """按原始字段独立提取文本片段，避免证据摘录跨字段拼接。"""
    pl = rec.get("payload") or {}
    segs: list[str] = []
    for f in fields:
        if f == "reasons":
            for r in pl.get("reasons") or []:
                s = str(r).strip()
                if s:
                    segs.append(s)
        elif f == "open_answers":
            for val in (pl.get("answers") or {}).values():
                if isinstance(val, str):
                    s = val.strip()
                    if s and s.lower() not in _ENUM_ANSWER_VALUES:
                        segs.append(s)
        elif f in ("quote", "takeaway", "inner_reaction"):
            s = str(pl.get(f) or "").strip()
            if s:
                segs.append(s)
        else:
            val = (pl.get("answers") or {}).get(f)
            if isinstance(val, str):
                s = val.strip()
                if s and s.lower() not in _ENUM_ANSWER_VALUES:
                    segs.append(s)
    return segs


def _snippet_around(text: str, kw: str, radius: int = 12) -> str:
    idx = text.find(kw)
    if idx < 0:
        return ""
    lo = max(0, idx - radius)
    hi = min(len(text), idx + len(kw) + radius)
    return text[lo:hi]


def code_texts_offline(
    items: list[dict],
    codebook: list[dict],
    *,
    max_themes_per_item: int = 2,
) -> dict:
    """离线关键词主题编码，每条命中强制附带可回查的原文子串 evidence。

    items: [{"item_id": str, "text": str, "persona_id": str, "variant_id": str, ...}]
    """
    valid_ids = {c["theme_id"] for c in codebook} | {"other", "none"}
    labels = {c["theme_id"]: c["label"] for c in codebook}
    labels["other"] = "其他"
    labels["none"] = "无实质内容"

    coded_items: list[dict] = []
    theme_counts: Counter[str] = Counter()
    theme_evidences: dict[str, list[dict]] = defaultdict(list)
    rejected_evidence = 0

    for item in items:
        raw_segs = item.get("segments")
        if raw_segs is not None:
            segs = [str(s).strip() for s in raw_segs if str(s).strip()]
        else:
            t = str(item.get("text") or "").strip()
            segs = [t] if t else []

        hits: list[dict] = []
        if not segs:
            hits.append({"theme_id": "none", "evidence": ""})
        else:
            scored: list[tuple[int, str, str]] = []
            for entry in codebook:
                tid = entry["theme_id"]
                kws = [k for k in (entry.get("keywords") or []) if k]
                matched_kws: set[str] = set()
                first_ev = ""
                for seg in segs:
                    for k in kws:
                        if k in seg:
                            matched_kws.add(k)
                            if not first_ev:
                                cand = _snippet_around(seg, k)
                                if verify_evidence(seg, cand):
                                    first_ev = cand
                                else:
                                    rejected_evidence += 1
                if matched_kws and first_ev:
                    scored.append((len(matched_kws), tid, first_ev))
            scored.sort(key=lambda t: (-t[0], t[1]))
            for _, tid, ev in scored[:max_themes_per_item]:
                if tid in valid_ids:
                    hits.append({"theme_id": tid, "evidence": ev})
            if not hits:
                ev = segs[0][:24]
                hits.append({"theme_id": "other", "evidence": ev})

        for h in hits:
            tid = h["theme_id"]
            theme_counts[tid] += 1
            if h["evidence"]:
                theme_evidences[tid].append({
                    "item_id": item["item_id"],
                    "persona_id": item.get("persona_id"),
                    "variant_id": item.get("variant_id"),
                    "evidence": h["evidence"],
                })
        coded_items.append({
            "item_id": item["item_id"],
            "persona_id": item.get("persona_id"),
            "variant_id": item.get("variant_id"),
            "themes": hits,
        })

    n_items = len(items)
    non_empty = sum(1 for it in coded_items if not any(h["theme_id"] == "none" for h in it["themes"]))
    other_n = theme_counts.get("other", 0)
    other_rate = round(other_n / non_empty, 4) if non_empty else 0.0
    warnings: list[str] = []
    if non_empty > 0 and other_rate > 0.15:
        warnings.append(f"other 占比达 {other_rate * 100:.1f}%（超过 15% 阈值），建议补充主题表。")

    themes_summary = []
    for tid, cnt in sorted(theme_counts.items(), key=lambda kv: (-kv[1], kv[0])):
        themes_summary.append({
            "theme_id": tid,
            "label": labels.get(tid, tid),
            "count": cnt,
            "rate": round(cnt / n_items, 4) if n_items else 0.0,
            "evidences": theme_evidences.get(tid, [])[:5],
        })

    return {
        "n_items": n_items,
        "non_empty_items": non_empty,
        "other_rate": other_rate,
        "rejected_evidence_count": rejected_evidence,
        "warnings": warnings,
        "themes": themes_summary,
        "items": coded_items,
    }


def validate_external_coding(
    items: list[dict],
    raw_codings: list[dict],
    codebook: list[dict],
) -> dict:
    """对外部/模型产出的编码做严格证据回查，剔除 evidence 非原文子串或未知 theme_id 的条目。"""
    text_by_id = {it["item_id"]: str(it.get("text") or "") for it in items}
    valid_ids = {c["theme_id"] for c in codebook} | {"other", "none"}
    accepted: list[dict] = []
    rejected: list[dict] = []

    for row in raw_codings:
        iid = row.get("item_id")
        src = text_by_id.get(iid, "")
        kept_themes = []
        for h in row.get("themes") or []:
            tid = h.get("theme_id")
            ev = h.get("evidence")
            if tid not in valid_ids:
                rejected.append({"item_id": iid, "theme_id": tid, "reason": "未知主题编号"})
                continue
            if tid != "none" and not verify_evidence(src, ev):
                rejected.append({"item_id": iid, "theme_id": tid, "reason": "evidence 不是原文子串"})
                continue
            kept_themes.append({"theme_id": tid, "evidence": ev or ""})
        accepted.append({"item_id": iid, "themes": kept_themes})

    return {
        "accepted": accepted,
        "rejected": rejected,
        "rejected_count": len(rejected),
    }


def cohens_kappa(codings_a: list[dict], codings_b: list[dict], theme_id: str) -> dict:
    """按单个主题计算两位编码者（或两个模型族）的 Cohen's kappa。"""
    map_a = {r["item_id"]: any(h["theme_id"] == theme_id for h in r.get("themes") or []) for r in codings_a}
    map_b = {r["item_id"]: any(h["theme_id"] == theme_id for h in r.get("themes") or []) for r in codings_b}
    shared = sorted(set(map_a) & set(map_b))
    n = len(shared)
    if n == 0:
        return {"theme_id": theme_id, "n": 0, "kappa": None, "unstable": True}

    tp = sum(1 for k in shared if map_a[k] and map_b[k])
    tn = sum(1 for k in shared if not map_a[k] and not map_b[k])
    fp = sum(1 for k in shared if map_a[k] and not map_b[k])
    fn = sum(1 for k in shared if not map_a[k] and map_b[k])
    p_o = (tp + tn) / n
    p_yes = ((tp + fp) / n) * ((tp + fn) / n)
    p_no = ((tn + fn) / n) * ((tn + fp) / n)
    p_e = p_yes + p_no
    if abs(1.0 - p_e) < 1e-12:
        kappa = 1.0 if abs(p_o - 1.0) < 1e-12 else 0.0
    else:
        kappa = (p_o - p_e) / (1.0 - p_e)
    kappa = round(kappa, 4)
    return {
        "theme_id": theme_id,
        "n": n,
        "agreement": round(p_o, 4),
        "kappa": kappa,
        "unstable": kappa < 0.6,
    }


def code_responses(
    responses: list[dict],
    pack: str,
    *,
    codebook: list[dict] | None = None,
    fields: tuple[str, ...] = ("reasons", "quote", "takeaway", "open_answers"),
) -> dict:
    """对 panel/diffusion 的有效反应做主题编码，返回整体与分版本汇总。"""
    cb = get_codebook(pack, codebook)
    items: list[dict] = []
    for r in responses:
        if not (r.get("valid") and (r.get("payload") or {}).get("noticed")):
            continue
        segs = _extract_response_segments(r, fields=fields)
        items.append({
            "item_id": r["response_id"],
            "persona_id": r["persona_id"],
            "variant_id": r["variant_id"],
            "segments": segs,
            "text": "；".join(segs),
        })
    overall = code_texts_offline(items, cb)
    by_variant: dict[str, dict] = {}
    vids = sorted({it["variant_id"] for it in items})
    for vid in vids:
        sub = [it for it in items if it["variant_id"] == vid]
        by_variant[vid] = code_texts_offline(sub, cb)
    return {
        "pack": pack,
        "codebook_size": len(cb),
        "overall": overall,
        "by_variant": by_variant,
    }


def _bigrams(text: str) -> set[str]:
    clean = _STOP_RE.sub("", text)
    if len(clean) < 2:
        return {clean} if clean else set()
    return {clean[i:i + 2] for i in range(len(clean) - 1)}


def assess_propagation_drift(
    stimulus: dict,
    causal_events: list[dict],
    *,
    fidelity_threshold: float = 0.15,
) -> dict:
    """评估传播链上转述原话相对刺激物原文的说法变形（docs/03 §4）。"""
    content_by_vid = {v["variant_id"]: str(v.get("content") or "") for v in stimulus.get("variants", [])}
    share_edges = [e for e in causal_events if e.get("event_type") == "share_edge" and (e.get("share_text") or "").strip()]

    by_variant: dict[str, dict] = {}
    for vid in sorted({e["variant_id"] for e in share_edges}):
        src_text = content_by_vid.get(vid, "")
        src_bg = _bigrams(src_text)
        edges = [e for e in share_edges if e["variant_id"] == vid]
        step_buckets: dict[int, list[dict]] = defaultdict(list)
        for e in edges:
            step_buckets[int(e["step"])].append(e)

        steps_out = []
        total_drifted = 0
        total_n = 0
        for st in sorted(step_buckets):
            st_edges = step_buckets[st]
            drifted_examples = []
            drifted_n = 0
            fidelities = []
            for e in st_edges:
                sh = str(e["share_text"]).strip()
                sh_bg = _bigrams(sh)
                overlap = len(src_bg & sh_bg) / len(sh_bg) if (src_bg and sh_bg) else 0.0
                fidelities.append(overlap)
                neg_cue = next((cue for cue in _NEGATIVE_DRIFT_CUES if cue in sh and cue not in src_text), None)
                rev_cue = None
                for pos_phrase, neg_phrases in _POLARITY_REVERSALS:
                    if pos_phrase in src_text and pos_phrase not in sh:
                        hit = next((np for np in neg_phrases if np in sh), None)
                        if hit:
                            rev_cue = f"polarity_reversal:{pos_phrase}->{hit}"
                            break
                is_drifted = (overlap < fidelity_threshold) or (neg_cue is not None) or (rev_cue is not None)
                if is_drifted:
                    drifted_n += 1
                    drifted_examples.append({
                        "event_id": e["event_id"],
                        "from_persona_id": e["from_persona_id"],
                        "to_persona_id": e["to_persona_id"],
                        "share_text": sh,
                        "fidelity": round(overlap, 4),
                        "drift_cue": rev_cue or neg_cue or "low_overlap",
                    })
            total_drifted += drifted_n
            total_n += len(st_edges)
            steps_out.append({
                "step": st,
                "share_count": len(st_edges),
                "drifted_count": drifted_n,
                "drift_rate": round(drifted_n / len(st_edges), 4) if st_edges else 0.0,
                "mean_fidelity": round(sum(fidelities) / len(fidelities), 4) if fidelities else 0.0,
                "examples": drifted_examples[:3],
            })
        by_variant[vid] = {
            "total_shares": total_n,
            "total_drifted": total_drifted,
            "overall_drift_rate": round(total_drifted / total_n, 4) if total_n else 0.0,
            "steps": steps_out,
        }

    return {
        "fidelity_threshold": fidelity_threshold,
        "total_share_edges": len(share_edges),
        "by_variant": by_variant,
    }
