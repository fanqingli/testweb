"""人物四类标签提取与管理（docs/08 §6.1）。

标签来源：
- profile: 从人物卡档案字段直接派生（0 模型调用）
- trait: 由 MBTI 连续轴、五项补充特质、动机、价值观与倾向派生
- history: 从过往 transcript.jsonl / events.jsonl 履历自动沉淀
- manual: 用户手工标注，持久化于 <personas_dir>/tags.json
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

from mirosim.analysis.drift import _leaning_bucket

_TRAIT_THRESHOLDS = (
    ("risk_tolerance", 0.65, 0.35, "high_risk_tolerance", "low_risk_tolerance"),
    ("institutional_trust", 0.65, 0.35, "high_inst_trust", "low_inst_trust"),
    ("conformity", 0.65, 0.35, "high_conformity", "low_conformity"),
    ("price_sensitivity", 0.65, 0.35, "price_sensitive", "price_insensitive"),
    ("emotional_stability", 0.65, 0.35, "high_emo_stability", "low_emo_stability"),
)

_MBTI_AXIS_TAGS = (
    ("ei", 0.2, -0.2, "extravert", "introvert"),
    ("sn", 0.2, -0.2, "intuitive", "sensing"),
    ("tf", 0.2, -0.2, "thinking", "feeling"),
    ("jp", 0.2, -0.2, "judging", "perceiving"),
)


def _age_band(birth_year: int | None, as_of_year: int) -> str | None:
    if not isinstance(birth_year, int):
        return None
    age = as_of_year - birth_year
    if age < 30:
        return "age:18-29"
    if age < 40:
        return "age:30-39"
    if age < 50:
        return "age:40-49"
    if age < 60:
        return "age:50-59"
    return "age:60+"


def estimate_power(persona: dict[str, Any]) -> float:
    """估算人物在公共讨论中的相对话语权 [0, 1]。

    若人物卡显式含 situation.power 则直接采用；否则基于 schema 合法字段确定性估算，
    使零工/低收入/仅使用者与业主/管理/监管者在体检和推荐中可区分。
    """
    sit = persona.get("situation") or {}
    if isinstance(sit.get("power"), (int, float)):
        return round(max(0.0, min(1.0, float(sit["power"]))), 3)

    ident = persona.get("identity") or {}
    occ = ident.get("occupation") or {}
    emp = occ.get("employment_type") or ""
    inc = ident.get("income_band") or ""
    cat = ident.get("category") or ""
    role = (sit.get("consumption") or {}).get("decision_role") or ""

    score = 0.5
    if emp == "owner":
        score += 0.2
    elif emp == "gig":
        score -= 0.2
    elif emp in ("unemployed", "student", "retired"):
        score -= 0.15

    if cat in ("regulator", "executive", "official", "entrepreneur"):
        score += 0.15
    elif cat in ("frontline", "worker"):
        score -= 0.1

    if inc in ("gt_500k", "500k_plus", "500k_1m", "over_1m"):
        score += 0.15
    elif inc in ("200k_500k",):
        score += 0.08
    elif inc in ("lt_50k", "under_30k", "30k_50k", "below_50k"):
        score -= 0.15

    if role == "user_only":
        score -= 0.1
    return round(max(0.0, min(1.0, score)), 3)


def extract_profile_tags(persona: dict[str, Any], *, as_of_year: int = 2026) -> list[str]:
    ident = persona.get("identity") or {}
    sit = persona.get("situation") or {}
    tags: list[str] = []

    res_reg = ident.get("residence_region") or ident.get("region")
    if res_reg:
        tags.append(f"region:{res_reg}")
    home_reg = ident.get("home_region")
    if home_reg:
        tags.append(f"home:{home_reg}")
    if ident.get("region_tier"):
        tags.append(f"tier:{ident['region_tier']}")
    if ident.get("gender"):
        tags.append(f"gender:{ident['gender']}")
    ab = _age_band(ident.get("birth_year"), as_of_year)
    if ab:
        tags.append(ab)
    if ident.get("education"):
        tags.append(f"edu:{ident['education']}")
    if ident.get("income_band"):
        tags.append(f"income:{ident['income_band']}")
    if ident.get("category"):
        tags.append(f"cat:{ident['category']}")

    occ = ident.get("occupation") or {}
    if occ.get("title"):
        tags.append(f"occ:{occ['title']}")
    if occ.get("employment_type"):
        tags.append(f"emp:{occ['employment_type']}")
    if occ.get("job_family"):
        tags.append(f"job_family:{occ['job_family']}")

    hh = ident.get("household") or {}
    if hh.get("marital"):
        tags.append(f"marital:{hh['marital']}")
    children = hh.get("children")
    if isinstance(children, int):
        tags.append("has_children" if children > 0 else "no_children")

    cons = sit.get("consumption") or {}
    if cons.get("decision_role"):
        tags.append(f"decision_role:{cons['decision_role']}")
    for ch in sit.get("media_diet") or []:
        if float(ch.get("share", 0.0)) >= 0.2 and ch.get("channel"):
            tags.append(f"channel:{ch['channel']}")

    power = estimate_power(persona)
    if power < 0.35:
        tags.append("low_power")
    elif power >= 0.7:
        tags.append("high_power")

    return sorted(set(tags))


def extract_trait_tags(persona: dict[str, Any]) -> list[str]:
    psy = persona.get("psyche") or {}
    tags: list[str] = []

    axes = (psy.get("mbti") or {}).get("axes") or {}
    for axis, hi, lo, hi_tag, lo_tag in _MBTI_AXIS_TAGS:
        v = axes.get(axis)
        if isinstance(v, (int, float)):
            if float(v) >= hi:
                tags.append(hi_tag)
            elif float(v) <= lo:
                tags.append(lo_tag)

    mbti_t = (psy.get("mbti") or {}).get("type")
    if mbti_t:
        tags.append(f"mbti:{mbti_t}")

    traits = psy.get("traits") or {}
    for key, hi, lo, hi_tag, lo_tag in _TRAIT_THRESHOLDS:
        v = traits.get(key)
        if isinstance(v, (int, float)):
            if float(v) >= hi:
                tags.append(hi_tag)
            elif float(v) <= lo:
                tags.append(lo_tag)

    if psy.get("motive_type"):
        tags.append(f"motive:{psy['motive_type']}")
    for val in psy.get("values_top3") or []:
        if val:
            tags.append(f"value:{val}")
    tags.append(f"leaning:{_leaning_bucket(persona)}")
    return sorted(set(tags))


def extract_history_tags(history_paths: list[Path] | None) -> dict[str, list[str]]:
    """从过往 transcript.jsonl / events.jsonl 沉淀履历标签。"""
    if not history_paths:
        return {}

    stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"turns": 0, "spoke": 0, "surface_comply": 0, "challenged": 0}
    )
    archived = defaultdict(set)
    for path in history_paths:
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            # 兼容既有 deliberation transcript.jsonl 与新版统一 events.jsonl
            pid = rec.get("persona_id") or rec.get("actor_id")
            if not pid:
                continue
            if "valid" in rec and not rec.get("valid"):
                continue
            if str(rec.get("history_tag", "")).startswith("hist:joined:"):
                archived[pid].add(rec["history_tag"])
                continue
            st = stats[pid]
            st["turns"] += 1
            spoke = bool(rec.get("spoke") or (rec.get("event_type") == "speech"))
            if spoke:
                st["spoke"] += 1
            priv_pl = rec.get("private_payload") or {}
            if rec.get("surface_compliance") or priv_pl.get("surface_compliance"):
                st["surface_comply"] += 1
            pub_pl = rec.get("public_payload") or rec.get("payload") or {}
            if spoke and (pub_pl.get("addressed_to") or pub_pl.get("speech_act") in ("challenge", "pressure")):
                st["challenged"] += 1

    out = {pid: sorted(tags) for pid, tags in archived.items()}
    for pid, st in stats.items():
        t = list(archived[pid])
        turns = st["turns"]
        if turns >= 2:
            if st["surface_comply"] / turns >= 0.4:
                t.append("hist:often_surface_comply")
            if st["spoke"] / turns >= 0.7:
                t.append("hist:high_speaker")
            elif st["spoke"] == 0:
                t.append("hist:silent_observer")
        if st["challenged"] > 0:
            t.append("hist:active_debater")
        if t:
            out[pid] = sorted(t)
    return out


def load_manual_tags(personas_dir: Path | None) -> dict[str, list[str]]:
    if personas_dir is None:
        return {}
    path = Path(personas_dir) / "tags.json"
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    out: dict[str, list[str]] = {}
    for pid, vals in raw.items():
        if isinstance(vals, list):
            cleaned = sorted({str(v).strip() for v in vals if str(v).strip()})
            if cleaned:
                out[str(pid)] = cleaned
    return out


def save_manual_tags(personas_dir: Path, manual_tags: dict[str, list[str]]) -> Path:
    path = Path(personas_dir) / "tags.json"
    cleaned = {
        pid: sorted({str(v).strip() for v in vals if str(v).strip()})
        for pid, vals in sorted(manual_tags.items())
        if vals
    }
    path.write_text(json.dumps(cleaned, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def update_manual_tags(
    personas_dir: Path,
    persona_id: str,
    *,
    add: list[str] | None = None,
    remove: list[str] | None = None,
) -> list[str]:
    all_tags = load_manual_tags(personas_dir)
    curr = set(all_tags.get(persona_id, []))
    for tag in add or []:
        t = str(tag).strip()
        if t:
            curr.add(t)
    for tag in remove or []:
        curr.discard(str(tag).strip())
    if curr:
        all_tags[persona_id] = sorted(curr)
    else:
        all_tags.pop(persona_id, None)
    save_manual_tags(personas_dir, all_tags)
    return sorted(curr)


def build_tag_index(
    personas: list[dict[str, Any]],
    *,
    personas_dir: Path | None = None,
    history_paths: list[Path] | None = None,
    as_of_year: int = 2026,
) -> dict[str, dict[str, list[str]]]:
    """为人物列表生成四类分组标签与合并去重总集。"""
    hist_map = extract_history_tags(history_paths)
    manual_map = load_manual_tags(personas_dir)
    index: dict[str, dict[str, list[str]]] = {}
    for p in personas:
        pid = p["persona_id"]
        prof = extract_profile_tags(p, as_of_year=as_of_year)
        trait = extract_trait_tags(p)
        hist = hist_map.get(pid, [])
        man = manual_map.get(pid, [])
        index[pid] = {
            "profile": prof,
            "trait": trait,
            "history": hist,
            "manual": man,
            "all": sorted(set(prof) | set(trait) | set(hist) | set(man)),
        }
    return index
