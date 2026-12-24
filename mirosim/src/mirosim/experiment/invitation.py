"""人员标签筛选、推荐补位与名单构成体检（docs/08 §6.2–6.4）。

支持四种邀请方式自由组合（0 模型调用，确定性可复现）：
1. pin: 点名锁定
2. filters: 按标签条件筛选
3. recommend: 围绕议题关键词与多样性贪心补位，输出推荐理由
4. frame_sample: 按人群框架分层抽样（复用 draw_sample）
"""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any

import yaml

from mirosim import NOTICE, ROOT
from mirosim.analysis.drift import _leaning_bucket
from mirosim.core.rng import u01
from mirosim.experiment.sampling import draw_sample
from mirosim.persona.behavior import hard_params
from mirosim.persona.tags import build_tag_index, estimate_power


def topic_relevance(persona: dict[str, Any], keywords: list[str] | None) -> tuple[float, list[str]]:
    """离线关键词匹配计算人物与议题的相关度（0 模型调用）。"""
    clean_kw = [str(k).strip() for k in (keywords or []) if str(k).strip()]
    if not clean_kw:
        return 0.0, []

    ident = persona.get("identity") or {}
    sit = persona.get("situation") or {}
    occ_title = str((ident.get("occupation") or {}).get("title") or "")
    stakes = [str(x) for x in (sit.get("stakes") or [])]
    constraints = [str(x) for x in (sit.get("constraints") or [])]
    cons_cats = [str(x) for x in ((sit.get("consumption") or {}).get("categories") or [])]
    knows = [str(x) for x in ((sit.get("knowledge_bounds") or {}).get("knows") or [])]

    hits: list[str] = []
    score = 0.0
    for kw in clean_kw:
        matched_field = None
        weight = 0.0
        if kw in occ_title:
            matched_field, weight = f"职业「{occ_title}」", 3.0
        elif any(kw in s for s in stakes):
            hit_s = next(s for s in stakes if kw in s)
            matched_field, weight = f"利害「{hit_s}」", 2.5
        elif any(kw in c for c in constraints):
            hit_c = next(c for c in constraints if kw in c)
            matched_field, weight = f"约束「{hit_c}」", 1.8
        elif any(kw in c for c in cons_cats):
            matched_field, weight = f"消费品类含「{kw}」", 1.5
        elif any(kw in k for k in knows):
            matched_field, weight = f"了解「{kw}」相关情况", 1.0
        if matched_field is not None:
            score += weight
            hits.append(f"命中关键词「{kw}」（{matched_field}）")

    norm_score = round(min(1.0, score / (len(clean_kw) * 2.5)), 4)
    return norm_score, hits


def matches_tag_filter(
    persona_tags: set[str],
    *,
    require: list[str] | None = None,
    any_of: list[str] | None = None,
    exclude: list[str] | None = None,
) -> bool:
    req = [str(t).strip() for t in (require or []) if str(t).strip()]
    any_list = [str(t).strip() for t in (any_of or []) if str(t).strip()]
    exc = [str(t).strip() for t in (exclude or []) if str(t).strip()]

    if req and not all(t in persona_tags for t in req):
        return False
    if any_list and not any(t in persona_tags for t in any_list):
        return False
    if exc and any(t in persona_tags for t in exc):
        return False
    return True


def _persona_summary(persona: dict[str, Any]) -> dict[str, Any]:
    ident = persona.get("identity") or {}
    occ = ident.get("occupation") or {}
    return {
        "persona_id": persona["persona_id"],
        "name": ident.get("name") or persona["persona_id"],
        "occupation": occ.get("title") or "",
        "region": ident.get("residence_region") or ident.get("region") or "",
        "region_tier": ident.get("region_tier") or "",
        "leaning": _leaning_bucket(persona),
        "power": estimate_power(persona),
    }


def audit_roster(
    invited: list[dict[str, Any]],
    library: list[dict[str, Any]],
    *,
    keywords: list[str] | None = None,
    model_assignments: dict[str, str] | None = None,
    behavior_cfg: dict[str, Any] | None = None,
    sampling_basis: str = "targeted_invite",
) -> dict[str, Any]:
    """对邀请名单执行 5 项构成体检（docs/08 §6.3）。"""
    if behavior_cfg is None:
        behavior_cfg = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))

    warnings: list[dict[str, Any]] = []
    n = len(invited)
    invited_ids = {p["persona_id"] for p in invited}

    # 1. 弱势受影响方缺席
    relevant_low_power_in_lib = [
        p for p in library
        if estimate_power(p) < 0.35
        and (not keywords or topic_relevance(p, keywords)[0] > 0.0)
    ]
    low_power_in_roster = [
        p for p in invited
        if estimate_power(p) < 0.35
    ]
    relevant_low_power_in_roster = [
        p for p in low_power_in_roster
        if not keywords or topic_relevance(p, keywords)[0] > 0.0
    ]
    if relevant_low_power_in_lib and not relevant_low_power_in_roster:
        warnings.append({
            "code": "low_power_absent",
            "message": f"库中有 {len(relevant_low_power_in_lib)} 位低话语权相关人物（power < 0.35），但当前名单无人入选。",
        })

    # 2. 健谈者扎堆
    talkative_n = sum(
        1 for p in invited
        if hard_params(p, behavior_cfg)["speak_propensity"] >= 0.65
    )
    talkative_ratio = round(talkative_n / n, 4) if n else 0.0
    if n >= 3 and talkative_ratio > 0.7:
        warnings.append({
            "code": "talkative_skew",
            "message": f"高发言倾向人物占比 {talkative_ratio:.0%}（{talkative_n}/{n}），讨论易被健谈者主导。",
        })

    # 3. 立场一边倒
    leaning_counts = Counter(_leaning_bucket(p) for p in invited)
    if n >= 4 and leaning_counts:
        top_lean, top_n = leaning_counts.most_common(1)[0]
        if top_n / n >= 0.75:
            warnings.append({
                "code": "leaning_imbalance",
                "message": f"初始倾向过于集中：{top_lean} 占 {top_n}/{n}（{top_n / n:.0%}）。",
            })

    # 4. 模型家族单一
    model_counts: dict[str, int] = {}
    if model_assignments:
        mc = Counter(model_assignments[pid] for pid in invited_ids if pid in model_assignments)
        model_counts = dict(sorted(mc.items()))
        if n >= 4 and mc:
            top_m, top_mn = mc.most_common(1)[0]
            if top_mn / n > 0.7:
                warnings.append({
                    "code": "single_model_dominance",
                    "message": f"模型家族过于集中：{top_m} 扮演了 {top_mn}/{n}（{top_mn / n:.0%}）的人物。",
                })

    # 5. 样本代表性声明
    basis_note = {
        "frame_sample": "按人群框架比例抽样，可做加权汇总（受限于有效样本量与效度等级）。",
        "targeted_invite": "定向标签邀请，仅代表受邀人物反应，不可解读为总体人群比例。",
        "mixed": "混合了按比例抽样与定向邀请，汇报整体比例时请仅对 frame_sample 子集加权。",
    }.get(sampling_basis, "定向邀请，仅代表受邀人物反应。")

    return {
        "total_invited": n,
        "sampling_basis": sampling_basis,
        "sampling_basis_note": basis_note,
        "leaning_distribution": dict(sorted(leaning_counts.items())),
        "talkative_ratio": talkative_ratio,
        "low_power_count": len(low_power_in_roster),
        "model_distribution": model_counts,
        "warnings": warnings,
    }


def build_roster(
    personas: list[dict[str, Any]],
    *,
    topic: str = "",
    keywords: list[str] | None = None,
    pin: list[str] | None = None,
    filters: list[dict[str, Any]] | None = None,
    recommend_target_n: int | None = None,
    recommend_role: str = "participant",
    frame: dict[str, Any] | None = None,
    seed: int = 42,
    personas_dir: Path | None = None,
    history_paths: list[Path] | None = None,
    model_assignments: dict[str, str] | None = None,
    paused_ids: set[str] | None = None,
    behavior_cfg: dict[str, Any] | None = None,
    as_of_year: int = 2026,
) -> dict[str, Any]:
    """组合点名、标签筛选、推荐补位与按比例抽样，生成带推荐理由与体检报告的邀请名单。"""
    paused = sorted({p["persona_id"] for p in personas} & (paused_ids or set()))
    blocked = sorted(set(pin or []) & set(paused))
    if blocked:
        raise ValueError(f"点名人物所用模型已停用，暂停受邀：{', '.join(blocked)}")
    personas = [p for p in personas if p["persona_id"] not in paused]
    by_pid = {p["persona_id"]: p for p in personas}
    tag_index = build_tag_index(
        personas,
        personas_dir=personas_dir,
        history_paths=history_paths,
        as_of_year=as_of_year,
    )

    invited_entries: list[dict[str, Any]] = []
    invited_ids: set[str] = set()
    used_targeted = False
    used_frame = False

    def _add(pid: str, *, source: str, role: str, locked: bool, reasons: list[str]) -> None:
        if pid in invited_ids or pid not in by_pid:
            return
        p = by_pid[pid]
        rel_score, rel_reasons = topic_relevance(p, keywords)
        merged_reasons = list(reasons)
        for rr in rel_reasons:
            if rr not in merged_reasons:
                merged_reasons.append(rr)
        entry = {
            **_persona_summary(p),
            "role": role,
            "invite_source": source,
            "locked": locked,
            "relevance_score": rel_score,
            "reasons": merged_reasons,
            "tags": tag_index[pid]["all"],
        }
        if model_assignments and pid in model_assignments:
            entry["model_member"] = model_assignments[pid]
        invited_entries.append(entry)
        invited_ids.add(pid)

    # 1. 点名锁定（pin）
    for pid in pin or []:
        if pid not in by_pid:
            raise ValueError(f"点名人物 {pid} 不在人物库中")
        used_targeted = True
        _add(pid, source="pin", role="participant", locked=True, reasons=["用户点名锁定"])

    # 2. 按人群框架比例抽样（frame_sample）
    frame_sample_meta: dict[str, Any] | None = None
    if frame is not None:
        used_frame = True
        sample = draw_sample(frame, personas, seed)
        frame_sample_meta = {k: v for k, v in sample.items() if k != "members"}
        entry_by_pid = {e["persona_id"]: e for e in invited_entries}
        for m in sample["members"]:
            pid = m["persona_id"]
            if pid not in invited_ids:
                _add(
                    pid,
                    source="frame_sample",
                    role="participant",
                    locked=False,
                    reasons=[f"按人群框架分群 {m['segment_id']} 抽样入选"],
                )
                entry_by_pid[pid] = invited_entries[-1]
            else:
                entry_by_pid[pid]["reasons"].append(f"同时命中人群框架分群 {m['segment_id']} 抽样")
            entry_by_pid[pid]["in_frame_sample"] = True
            entry_by_pid[pid]["frame_segment_id"] = m["segment_id"]
            entry_by_pid[pid]["frame_weight"] = m["weight"]

    # 3. 条件筛选（filters）
    for idx, flt in enumerate(filters or []):
        used_targeted = True
        req = flt.get("require") or []
        any_of = flt.get("any_of") or []
        exc = flt.get("exclude") or []
        limit = flt.get("limit")
        role = str(flt.get("role") or "participant")

        candidates = [
            p for p in personas
            if p["persona_id"] not in invited_ids
            and matches_tag_filter(set(tag_index[p["persona_id"]]["all"]), require=req, any_of=any_of, exclude=exc)
        ]
        # 优先按议题相关度降序 + 确定性随机排序
        candidates.sort(
            key=lambda p: (
                -topic_relevance(p, keywords)[0],
                u01(seed, f"filter_{idx}", p["persona_id"]),
                p["persona_id"],
            )
        )
        if isinstance(limit, int) and limit >= 0:
            candidates = candidates[:limit]
        desc_parts = []
        if req:
            desc_parts.append("必须含 " + ",".join(req))
        if any_of:
            desc_parts.append("任一含 " + ",".join(any_of))
        if exc:
            desc_parts.append("排除 " + ",".join(exc))
        flt_reason = "满足标签条件（" + "；".join(desc_parts) + "）" if desc_parts else "条件筛选入选"
        for p in candidates:
            _add(p["persona_id"], source="filter", role=role, locked=False, reasons=[flt_reason])

    # 4. 推荐补位（recommend）：贪心最大化（议题相关度 + 立场/职业/模型/话语权多样性）
    if recommend_target_n is not None and len(invited_entries) < recommend_target_n:
        used_targeted = True
        remaining = [p for p in personas if p["persona_id"] not in invited_ids]
        while len(invited_entries) < recommend_target_n and remaining:
            lean_cnt = Counter(e["leaning"] for e in invited_entries)
            occ_cnt = Counter(e["occupation"] for e in invited_entries)
            model_cnt = Counter(e.get("model_member", "") for e in invited_entries if e.get("model_member"))
            has_low_power = any(e["power"] < 0.35 for e in invited_entries)

            best_p = None
            best_key = None
            best_reasons: list[str] = []
            for p in remaining:
                pid = p["persona_id"]
                rel, rel_hits = topic_relevance(p, keywords)
                lean = _leaning_bucket(p)
                occ = str(((p.get("identity") or {}).get("occupation") or {}).get("title") or "")
                power = estimate_power(p)
                model_m = (model_assignments or {}).get(pid)

                bonus = 0.0
                why: list[str] = []
                if rel_hits:
                    why.extend(rel_hits[:2])
                if lean_cnt[lean] == 0:
                    bonus += 0.45
                    why.append(f"补齐「{lean}」立场视角")
                if occ and occ_cnt[occ] == 0:
                    bonus += 0.30
                    why.append(f"补齐「{occ}」身份代表")
                if not has_low_power and power < 0.35:
                    bonus += 0.35
                    why.append("补齐低话语权群体声音")
                if model_m and model_cnt[model_m] == 0:
                    bonus += 0.25
                    why.append(f"补齐模型家族 {model_m}")
                if not why:
                    why.append("综合相关度与多样性推荐补位")

                total_score = rel * 1.5 + bonus
                # Python 排序取最大 total_score，平手时用确定性随机打破
                key = (round(total_score, 6), -u01(seed, "recommend", pid, len(invited_entries)), pid)
                if best_key is None or key > best_key:
                    best_key = key
                    best_p = p
                    best_reasons = why

            assert best_p is not None
            _add(best_p["persona_id"], source="recommend", role=recommend_role, locked=False, reasons=best_reasons)
            remaining = [p for p in remaining if p["persona_id"] != best_p["persona_id"]]

    if used_frame and used_targeted:
        basis = "mixed"
    elif used_frame:
        basis = "frame_sample"
    else:
        basis = "targeted_invite"

    invited_personas = [by_pid[e["persona_id"]] for e in invited_entries]
    audit = audit_roster(
        invited_personas,
        personas,
        keywords=keywords,
        model_assignments=model_assignments,
        behavior_cfg=behavior_cfg,
        sampling_basis=basis,
    )
    shortfall = max(0, (recommend_target_n or 0) - len(invited_entries)) if recommend_target_n is not None else 0

    out = {
        "notice": NOTICE,
        "topic": topic,
        "keywords": list(keywords or []),
        "seed": seed,
        "invited_n": len(invited_entries),
        "shortfall": shortfall,
        "members": invited_entries,
        "audit": audit,
    }
    if paused:
        out["paused"] = paused
        audit["warnings"].append({"code": "model_retired",
                                  "message": f"{len(paused)} 人所用模型已停用，暂停受邀，档案保留。"})
    if frame_sample_meta is not None:
        out["frame_sample"] = frame_sample_meta
        gap = frame_sample_meta["shortfall"]
        if gap:
            audit["warnings"].append({"code": "frame_shortfall",
                                      "message": f"框架分群尚缺 {gap} 人，可用 project fill 估算补人预算。"})
    return out
