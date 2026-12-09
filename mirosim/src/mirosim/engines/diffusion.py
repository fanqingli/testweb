"""传播模式与因果心智推演引擎（docs/03 §4）。

支持：
- 多步传播：Step 0 首轮曝光，Step 1..N 沿关系图与同渠道推定转述（接收者看到转述原话而非原文）。
- 因果心智沉淀：每步在独立分支世界更新人物对目标对象的心智阶段、熟悉度、信任度、印象与因果前因。
- 波次/触发事件（triggers）：可在指定步注入促销、政策落地、危机发酵等触发节点，
  检验前期心智沉淀对最终转化或行为的因果作用（并按触发前心智阶段拆分转化率）。
- 确定性与回放：全部抽签使用 u01，产物与录制回放逐字节一致。
"""
from __future__ import annotations

import json
import shutil
from collections import Counter, defaultdict
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from mirosim import NOTICE, ROOT
from mirosim.core import manifest
from mirosim.core.attitude import resolve_pack_measures
from mirosim.core.gateway import Gateway, Stopped
from mirosim.core.rng import u01
from mirosim.engines.panel import (
    K_EXPOSURE,
    MAX_ATTEMPTS,
    applicable_spec,
    exposure,
    load_personas,
    measure_spec,
    user_prompt,
    validate_payload,
)
from mirosim.experiment.sampling import draw_sample
from mirosim.persona.behavior import hard_params
from mirosim.persona.memory import (
    BASE_WORLD,
    MINDSHARE_STAGES,
    MemoryStore,
    object_key_for_pack,
    render_mindshare_context,
    render_prior_attitude,
)
from mirosim.persona.render import load_template, system_prompt

SOCIAL_CHANNELS = frozenset({
    "group_chat",
    "social_feed",
    "word_of_mouth",
    "lifestyle_community",
    "microblog",
    "short_video",
})
_POSITIVE_BEHAVIORS = frozenset({"buy_now", "try_or_keep", "comply"})
_ADVOCATE_BEHAVIORS = frozenset({"recommend"})
_CONSIDER_BEHAVIORS = frozenset({"learn_more", "wait_deal", "watch", "wait"})
_RESIST_BEHAVIORS = frozenset({"switch_away", "badmouth", "exit", "voice", "workaround", "pass_on"})


def _behavior_stage_sets(spec: dict | None) -> tuple[set[str], set[str], set[str], set[str]]:
    adv = set(_ADVOCATE_BEHAVIORS)
    pos = set(_POSITIVE_BEHAVIORS)
    res = set(_RESIST_BEHAVIORS)
    con = set(_CONSIDER_BEHAVIORS)
    for beh, st in ((spec or {}).get("behavior_stage_map") or {}).items():
        adv.discard(beh)
        pos.discard(beh)
        res.discard(beh)
        con.discard(beh)
        if st == "advocate":
            adv.add(beh)
        elif st == "converted":
            pos.add(beh)
        elif st == "resistant":
            res.add(beh)
        elif st == "consideration":
            con.add(beh)
    return adv, pos, res, con
_RTYPE_KEYWORDS = {
    "family": ("家人", "老婆", "丈夫", "父母", "爸妈", "亲戚", "家里"),
    "employ": ("同事", "同行", "站长", "骑手", "老板", "领导", "工友", "群友"),
    "colleague": ("同事", "同行", "工友", "群友"),
    "friend": ("朋友", "闺蜜", "哥们", "熟人", "同学"),
}


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _trigger_exposure(seed: int, persona: dict, replicate: int, step: int, trigger: dict, seen_before: bool) -> dict:
    mode = trigger.get("exposure", "all")
    if mode == "all":
        return {"exposed": True, "channel": trigger.get("channel"), "draw": 0.0}
    if mode == "aware_only":
        return {"exposed": seen_before, "channel": trigger.get("channel") if seen_before else None, "draw": 0.0}
    plan = trigger.get("channel_plan") or []
    if not plan:
        return {"exposed": True, "channel": trigger.get("channel"), "draw": 0.0}
    share = {d["channel"]: d["share"] for d in persona["situation"]["media_diet"]}
    contrib = [(c["channel"], min(1.0, c["reach"] * share.get(c["channel"], 0.0) * K_EXPOSURE)) for c in plan]
    miss = 1.0
    for _, prob in contrib:
        miss *= 1 - prob
    pid = persona["persona_id"]
    draw = u01(seed, "trigger_exposure", trigger["trigger_id"], pid, replicate, step)
    if draw >= 1 - miss:
        return {"exposed": False, "channel": None, "draw": draw}
    target, acc = u01(seed, "trigger_channel", trigger["trigger_id"], pid, replicate, step) * sum(p for _, p in contrib), 0.0
    ch = contrib[-1][0]
    for name, prob in contrib:
        acc += prob
        if target < acc:
            ch = name
            break
    return {"exposed": True, "channel": ch, "draw": draw}


def _infer_signal(answers: dict, spec: dict) -> float:
    """把当步回答压缩为 [-1, 1] 的态度信号，供确定性心智演化使用。"""
    vals: list[float] = []
    for mid, m in spec["measures"].items():
        v = answers.get(mid)
        if v is None or v == "dk":
            continue
        if "min" in m and isinstance(v, (int, float)):
            lo, hi = float(m["min"]), float(m["max"])
            if hi > lo:
                vals.append(2.0 * (float(v) - lo) / (hi - lo) - 1.0)
        elif mid == "pol_stance" and isinstance(v, str):
            vals.append({"support": 1.0, "conditional": 0.2, "indifferent": 0.0, "oppose": -1.0}.get(v, 0.0))
    return sum(vals) / len(vals) if vals else 0.0


def advance_mindshare(
    prev: dict | None,
    rec: dict,
    spec: dict,
    *,
    shift_cap: float,
    cause: dict,
) -> dict:
    """根据当步反应确定性推进人物的心智阶段、熟悉度、信任度与印象。"""
    prev_stage = prev["stage"] if prev else "unaware"
    prev_fam = float(prev["familiarity"]) if prev else 0.0
    prev_trust = float(prev["trust"]) if prev else 0.0
    prev_imps = list(prev.get("impressions") or []) if prev else []

    payload = rec.get("payload") or {}
    if not rec.get("valid") or not rec.get("exposure", {}).get("exposed") or not payload:
        return {
            "stage": prev_stage,
            "familiarity": prev_fam,
            "trust": prev_trust,
            "impressions": prev_imps,
            "causes": [cause],
        }

    if not payload.get("noticed"):
        return {
            "stage": prev_stage,
            "familiarity": round(min(1.0, prev_fam + 0.05), 4),
            "trust": prev_trust,
            "impressions": prev_imps,
            "causes": [cause],
        }

    signal = _infer_signal(payload.get("answers") or {}, spec)
    fam = round(min(1.0, prev_fam + (0.35 if prev_fam == 0.0 else 0.20)), 4)
    delta_trust = max(-shift_cap * 0.5, min(shift_cap * 0.5, 0.4 * signal))
    trust = round(max(-1.0, min(1.0, prev_trust + delta_trust)), 4)

    behavior = payload.get("behavior") or "none"
    takeaway = (payload.get("takeaway") or "").strip()
    reasons = [str(r).strip() for r in (payload.get("reasons") or []) if str(r).strip()]
    new_imps = list(prev_imps)
    if takeaway:
        new_imps.append(takeaway[:30])
    elif reasons:
        new_imps.append(reasons[0][:30])

    adv_set, pos_set, res_set, con_set = _behavior_stage_sets(spec)
    if behavior in adv_set:
        stage = "advocate"
    elif behavior in pos_set:
        stage = "converted"
    elif behavior in res_set:
        stage = "resistant"
    elif behavior in con_set:
        stage = prev_stage if prev_stage in ("converted", "advocate") else "consideration"
    else:
        if prev_stage == "unaware":
            stage = "mindshare" if (fam >= 0.35 and (takeaway or abs(signal) >= 0.3)) else "aware"
        elif prev_stage == "aware":
            stage = "mindshare" if (fam >= 0.45 or takeaway) else "aware"
        else:
            stage = prev_stage

    return {
        "stage": stage,
        "familiarity": fam,
        "trust": trust,
        "impressions": new_imps,
        "causes": [cause],
    }


def _social_channels(persona: dict) -> set[str]:
    return {
        d["channel"]
        for d in persona["situation"].get("media_diet", [])
        if d.get("channel") in SOCIAL_CHANNELS and float(d.get("share", 0)) > 0
    }


def _to_whom_match(rtype: str, to_whom: str) -> bool:
    if not to_whom:
        return False
    return any(kw in to_whom for kw in _RTYPE_KEYWORDS.get(rtype, ()))


def select_targets(
    sender: dict,
    personas: list[dict],
    seg_by_pid: dict[str, str],
    *,
    seed: int,
    replicate: int,
    step: int,
    fanout: int,
    to_whom: str = "",
) -> list[dict]:
    """按 docs/03 §4 为转述人抽取最多 fanout 个接收者（显式关系优先，其次同分群同社交渠道推定）。"""
    sid = sender["persona_id"]
    in_sample = {p["persona_id"]: p for p in personas if p["persona_id"] != sid}
    if not in_sample or fanout <= 0:
        return []

    candidates: dict[str, dict] = {}
    for rel in sender.get("relations") or []:
        tid = rel.get("to")
        if tid in in_sample:
            w = max(0.05, float(rel.get("strength", 0.5)))
            if _to_whom_match(str(rel.get("rtype", "")), to_whom):
                w *= 1.5
            candidates[tid] = {"to": tid, "weight": w, "inferred": False, "rtype": rel.get("rtype", "relation")}

    s_seg = seg_by_pid.get(sid)
    s_ch = _social_channels(sender)
    for tid, p in sorted(in_sample.items()):
        if tid in candidates:
            continue
        shared = s_ch & _social_channels(p)
        if shared and seg_by_pid.get(tid) == s_seg:
            candidates[tid] = {"to": tid, "weight": 0.1, "inferred": True, "rtype": "same_segment_channel"}

    if not candidates and s_ch:
        for tid, p in sorted(in_sample.items()):
            if s_ch & _social_channels(p):
                candidates[tid] = {"to": tid, "weight": 0.05, "inferred": True, "rtype": "same_channel"}

    if not candidates:
        return []

    pool = [candidates[k] for k in sorted(candidates)]
    chosen: list[dict] = []
    for k in range(min(fanout, len(pool))):
        total = sum(c["weight"] for c in pool)
        draw = u01(seed, "target", sid, replicate, step, k) * total
        acc, idx = 0.0, len(pool) - 1
        for i, c in enumerate(pool):
            acc += c["weight"]
            if draw < acc:
                idx = i
                break
        chosen.append(pool.pop(idx))
    return chosen


def _merge_prior_context(prior_att: dict | None, ms: dict | None, obj_label: str) -> dict | None:
    ms_text = render_mindshare_context(ms)
    if prior_att is None and ms_text is None:
        return None
    if prior_att is None:
        return {"object_label": obj_label, "text": ms_text}
    if ms_text is None:
        return prior_att
    return {
        "object_label": prior_att["object_label"],
        "text": f"{prior_att['text']} {ms_text}",
    }


def _call_one(
    *,
    gateway: Gateway,
    run_id: str,
    pid: str,
    seed: int,
    member: str | None,
    sys_msg: str,
    usr_msg: str,
    spec: dict,
    payload_schema: dict,
    max_chars: int,
) -> tuple[dict | None, str | None, bool, str]:
    reason, payload, truncated, call_id = None, None, False, ""
    for attempt in range(MAX_ATTEMPTS):
        retry = f"\n\n你上一次的输出不合格：{reason}。请重新只输出一个 JSON 对象。" if attempt else ""
        call_kwargs = dict(
            system=sys_msg,
            user=usr_msg + retry,
            purpose="diffusion",
            run_id=run_id,
            ordinal=attempt,
            seed=int(u01(seed, "call", run_id, pid, attempt) * 2**32),
            spec=spec,
        )
        if member is not None:
            call_kwargs["member"] = member
        res = gateway.call(**call_kwargs)
        call_id = "c_" + res.call_key[:16]
        payload, reason, truncated = validate_payload(res.text, spec, payload_schema, max_chars=max_chars)
        if payload is not None:
            return payload, None, truncated, call_id
    return None, reason, False, call_id


def _summarize_diffusion(
    rows: list[dict],
    causal_events: list[dict],
    *,
    variant_ids: list[str],
    replicates: int,
    steps: int,
    total_personas: int,
    primary_measure: str,
    triggers_by_step: dict[int, dict],
    spec: dict | None = None,
) -> dict:
    """计算每步触达、再传播系数、直接 vs 转述分化、心智漏斗与触发转化率。"""
    adv_set, pos_set, _, _ = _behavior_stage_sets(spec)
    converted_behaviors = pos_set | adv_set
    cells: list[dict] = []
    for vid in variant_ids:
        for rep in range(1, replicates + 1):
            cell_rows = [r for r in rows if r["variant_id"] == vid and r["replicate"] == rep]
            cell_events = [e for e in causal_events if e["variant_id"] == vid and e["replicate"] == rep]
            seen_direct: set[str] = set()
            seen_peer: set[str] = set()
            seen_any: set[str] = set()
            stage_by_pid: dict[str, str] = {}
            step_stats: list[dict] = []
            inferred_edges = 0
            total_edges = 0

            for st in range(steps):
                st_rows = [r for r in cell_rows if r["step"] == st]
                st_edges = [e for e in cell_events if e["step"] == st and e["event_type"] == "share_edge"]
                inferred_edges += sum(1 for e in st_edges if e.get("inferred"))
                total_edges += len(st_edges)

                new_exposed = 0
                new_exposed_peer = 0
                for r in st_rows:
                    pid = r["persona_id"]
                    if r["exposure"]["exposed"]:
                        if pid not in seen_any:
                            seen_any.add(pid)
                            new_exposed += 1
                            if r.get("source_kind") in ("peer", "trigger_and_peer"):
                                new_exposed_peer += 1
                        if r.get("source_kind") == "direct":
                            seen_direct.add(pid)
                        if r.get("source_kind") in ("peer", "trigger_and_peer"):
                            seen_peer.add(pid)
                    if r.get("post_stage"):
                        stage_by_pid[pid] = r["post_stage"]

                actual_sharers = len({e["from_persona_id"] for e in st_edges})
                repro = round(new_exposed_peer / actual_sharers, 4) if (st > 0 and actual_sharers > 0) else None

                direct_vals, peer_vals = [], []
                for r in st_rows:
                    pl = r.get("payload") or {}
                    if not (r.get("valid") and pl.get("noticed")):
                        continue
                    v = (pl.get("answers") or {}).get(primary_measure)
                    if isinstance(v, (int, float)):
                        if r["persona_id"] in seen_direct:
                            direct_vals.append(float(v))
                        elif r["persona_id"] in seen_peer:
                            peer_vals.append(float(v))

                funnel_counts = Counter(stage_by_pid.values())
                unaware_n = max(0, total_personas - len(stage_by_pid))
                if unaware_n:
                    funnel_counts["unaware"] += unaware_n
                funnel = {
                    s: {"n": funnel_counts.get(s, 0), "rate": round(funnel_counts.get(s, 0) / total_personas, 4)}
                    for s in MINDSHARE_STAGES
                }

                entry: dict = {
                    "step": st,
                    "cumulative_reach_n": len(seen_any),
                    "cumulative_reach_rate": round(len(seen_any) / total_personas, 4) if total_personas else 0.0,
                    "new_exposed_n": new_exposed,
                    "actual_sharers_n": actual_sharers,
                    "reproduction_number": repro,
                    "direct_mean": round(sum(direct_vals) / len(direct_vals), 4) if direct_vals else None,
                    "peer_only_mean": round(sum(peer_vals) / len(peer_vals), 4) if peer_vals else None,
                    "mindshare_funnel": funnel,
                }
                if st in triggers_by_step:
                    trig_id = triggers_by_step[st]["trigger_id"]
                    by_prior: dict[str, dict[str, int]] = defaultdict(lambda: {"n": 0, "converted": 0})
                    for r in st_rows:
                        if not (r.get("valid") and r["exposure"]["exposed"]):
                            continue
                        if r.get("trigger_id") != trig_id:
                            continue
                        ps = r.get("prior_stage") or "unaware"
                        pl = r.get("payload") or {}
                        by_prior[ps]["n"] += 1
                        if (
                            ps not in ("converted", "advocate")
                            and pl.get("noticed")
                            and pl.get("behavior") in converted_behaviors
                        ):
                            by_prior[ps]["converted"] += 1
                    entry["trigger_id"] = trig_id
                    entry["conversion_by_prior_stage"] = {
                        k: {
                            "n": v["n"],
                            "converted_n": v["converted"],
                            "rate": round(v["converted"] / v["n"], 4) if v["n"] else 0.0,
                        }
                        for k, v in sorted(by_prior.items())
                    }
                step_stats.append(entry)

            sparse_ratio = round(inferred_edges / total_edges, 4) if total_edges else None
            cells.append({
                "variant_id": vid,
                "replicate": rep,
                "steps": step_stats,
                "total_share_edges": total_edges,
                "inferred_edge_ratio": sparse_ratio,
                "sparse_graph_warning": (
                    "候选主要来自同渠道推定，而非人物间的既有关系"
                    if (sparse_ratio is not None and sparse_ratio >= 0.5)
                    else None
                ),
            })

    return {
        "notice": NOTICE,
        "primary_measure": primary_measure,
        "total_personas": total_personas,
        "steps": steps,
        "cells": cells,
    }


def run_diffusion(
    experiment_path: Path,
    personas_dir: Path,
    out_dir: Path,
    gateway: Gateway,
    root: Path = ROOT,
    *,
    concurrency: int = 1,
    memory_dir: Path | None = None,
    steps_override: int | None = None,
    fanout_override: int | None = None,
    triggers_override: list[dict] | None = None,
) -> dict:
    """运行多步传播与因果心智推演，写出反应表、因果图、传播汇总与运行清单。"""
    if concurrency < 1:
        raise ValueError("concurrency 至少为 1")

    x = _yaml(experiment_path)
    stimulus_path = root / x["stimulus"] if not Path(x["stimulus"]).is_absolute() else Path(x["stimulus"])
    frame_path = root / x["population"]["frame"] if not Path(x["population"]["frame"]).is_absolute() else Path(x["population"]["frame"])
    s, frame = _yaml(stimulus_path), _yaml(frame_path)
    config_paths = {
        name: root / "config" / f"{name}.yaml"
        for name in ("measures", "mbti_behavior_map", "channels", "persona_text")
    }
    config_paths["response_schema"] = root / "schemas" / "response.schema.json"

    measures_cfg = _yaml(config_paths["measures"])
    behavior_cfg = _yaml(config_paths["mbti_behavior_map"])
    channel_cfg = _yaml(config_paths["channels"])["channels"]
    persona_text = _yaml(config_paths["persona_text"])
    payload_schema = json.loads(config_paths["response_schema"].read_text(encoding="utf-8"))["properties"]["payload"]
    templates = {
        "persona_system": load_template(root, "persona_system"),
        "panel_reaction": load_template(root, "panel_reaction"),
    }

    spec = measure_spec(resolve_pack_measures(measures_cfg, x), measures_cfg["scales"], x["measures"])
    library = load_personas(personas_dir)
    sample = draw_sample(frame, library, x["design"]["seed"])
    if not sample["members"]:
        raise ValueError(f"{personas_dir} 下没有人物符合人群框架 {sample['frame_id']} 的任何分群")
    in_sample = {m["persona_id"] for m in sample["members"]}
    personas = [p for p in library if p["persona_id"] in in_sample]
    weights = {m["persona_id"]: m["weight"] for m in sample["members"]}
    seg_by_pid = {m["persona_id"]: m["segment_id"] for m in sample["members"]}

    pool_members = x["models"].get("persona_pool")
    assignments: dict[str, str] = {}
    if pool_members is not None:
        assign_path = personas_dir / "model_assignment.json"
        if not assign_path.is_file():
            raise ValueError(f"实验配置了 models.persona_pool，但缺少分配文件：{assign_path}")
        raw_assign = json.loads(assign_path.read_text(encoding="utf-8")).get("assignments", {})
        missing = [p["persona_id"] for p in personas if p["persona_id"] not in raw_assign]
        if missing:
            raise ValueError(f"model_assignment.json 缺少人物分配：{missing[:5]}")
        assignments = {p["persona_id"]: raw_assign[p["persona_id"]] for p in personas}
        used = set(assignments.values())
        if not used.issubset(set(pool_members)):
            raise ValueError(f"人物分配中包含未在 models.persona_pool 列出的成员：{sorted(used - set(pool_members))}")
        if not used.issubset(set(gateway.backends)):
            raise ValueError("Gateway 后端与实验 persona_pool 不匹配")

    by_id = {v["variant_id"]: v for v in s["variants"]}
    specs = {
        vid: applicable_spec(spec, s, by_id.get(v.get("placebo_of"), v) if v["role"] == "placebo" else v)
        for vid, v in by_id.items()
    }
    d = x["design"]
    variant_ids = d.get("variants") or list(by_id)
    seed = int(d["seed"])
    replicates = int(d["replicates"])
    steps = int(steps_override if steps_override is not None else d.get("steps", 3))
    fanout = int(fanout_override if fanout_override is not None else d.get("fanout", 3))
    triggers = list(triggers_override if triggers_override is not None else d.get("triggers", []))
    if steps < 1 or fanout < 1:
        raise ValueError("steps 与 fanout 至少为 1")
    triggers_by_step: dict[int, dict] = {}
    for tr in triggers:
        st = int(tr["step"])
        if st < 1 or st >= steps:
            raise ValueError(f"trigger {tr['trigger_id']} 的 step={st} 超出有效范围 [1, {steps - 1}]（steps={steps}）")
        if st in triggers_by_step:
            raise ValueError(f"第 {st} 步配置了重复的 trigger")
        triggers_by_step[st] = tr

    statuses = {
        f"run_{x['experiment_id']}_{vid}_r{rep}_fam1": (vid, rep, "pending")
        for rep in range(1, replicates + 1)
        for vid in variant_ids
    }
    lock = manifest.population_lock(personas)
    locked = manifest.locked_sections(
        experiment=x,
        root=root,
        stimulus_path=stimulus_path,
        frame_path=frame_path,
        lock=lock,
        config_paths=config_paths,
        prompt_ids=list(templates),
        gateway=gateway,
    )
    locked["inputs"]["diffusion_params"] = {
        "steps": steps,
        "fanout": fanout,
        "triggers": triggers,
    }
    if pool_members is not None:
        locked["inputs"]["persona_model_assignment_hash"] = manifest.sha_json(
            {p["persona_id"]: assignments[p["persona_id"]] for p in personas}
        )

    base_world = x["population"].get("base_world", BASE_WORLD)
    as_of = str(s["context"]["as_of_date"])
    top_k = int(x["memory"].get("top_k", 5))
    primary_obj = object_key_for_pack(x["pack"], s["stimulus_id"])
    obj_label = s["title"]

    sandbox_dir = out_dir / "sandbox_memory"
    if memory_dir is not None:
        mem_resolved = Path(memory_dir).resolve()
        sb_resolved = sandbox_dir.resolve()
        if mem_resolved == sb_resolved or sb_resolved in mem_resolved.parents or mem_resolved in sb_resolved.parents:
            raise ValueError(f"memory_dir ({memory_dir}) 不能与沙盒目录 ({sandbox_dir}) 重叠")

    base_memories: dict[str, list[dict]] = {p["persona_id"]: [] for p in personas}
    base_attitudes: dict[str, dict | None] = {p["persona_id"]: None for p in personas}
    base_mindshare: dict[str, dict | None] = {p["persona_id"]: None for p in personas}
    if memory_dir is not None and x.get("memory", {}).get("read"):
        src_store = MemoryStore(memory_dir, root=root)
        existing_manifest = out_dir / "manifest.json"
        prior_seq = None
        if existing_manifest.is_file():
            prev_inputs = json.loads(existing_manifest.read_text(encoding="utf-8")).get("inputs", {})
            if prev_inputs.get("memory_base_world") == base_world and isinstance(prev_inputs.get("memory_fork_seq"), int):
                prior_seq = prev_inputs["memory_fork_seq"]
        fork_seq = prior_seq if prior_seq is not None else src_store.current_seq()
        for p in personas:
            pid = p["persona_id"]
            base_memories[pid] = src_store.visible_memories(pid, base_world, as_of_date=as_of, at_seq=fork_seq)
            base_attitudes[pid] = src_store.get_attitude(pid, base_world, primary_obj, as_of_date=as_of, at_seq=fork_seq)
            base_mindshare[pid] = src_store.get_mindshare(pid, base_world, primary_obj, as_of_date=as_of, at_seq=fork_seq)
        locked["inputs"]["memory_base_world"] = base_world
        locked["inputs"]["memory_fork_seq"] = fork_seq
        locked["inputs"]["memory_snapshot_hash"] = manifest.sha_json({
            "memories": {
                pid: [(m["memory_id"], m["occurred_on"], m["content"]) for m in ms]
                for pid, ms in sorted(base_memories.items())
            },
            "attitudes": {
                pid: (a["valence"], a["confidence"], a.get("summary", "")) if a else None
                for pid, a in sorted(base_attitudes.items())
            },
            "mindshare": {
                pid: (ms["stage"], ms["familiarity"], ms["trust"], ms.get("impressions", [])) if ms else None
                for pid, ms in sorted(base_mindshare.items())
            },
        })

    def write_manifest(created_at: str) -> None:
        m = manifest.build(locked=locked, experiment=x, root=root, gateway=gateway, statuses=statuses, created_at=created_at)
        (out_dir / "manifest.json").write_text(manifest.dump(m), encoding="utf-8")

    recorded_at = manifest.check_lock(out_dir / "manifest.json", locked)
    created_at = recorded_at or manifest.now()
    keep_manifest = gateway.replay and recorded_at is not None
    out_dir.mkdir(parents=True, exist_ok=True)
    if not gateway.replay:
        (out_dir / "personas.lock.json").write_text(manifest.dump(lock), encoding="utf-8")
        write_manifest(created_at)

    # 沙盒记忆目录：每次运行从锁定基线确定性重建，保证回放逐字节一致且不污染外部 memory_dir
    if sandbox_dir.exists():
        shutil.rmtree(sandbox_dir)
    sandbox = MemoryStore(sandbox_dir, root=root)
    for p in personas:
        pid = p["persona_id"]
        for m in base_memories[pid]:
            sandbox.append_memory(
                persona_id=pid,
                world_id=BASE_WORLD,
                kind=m["kind"],
                occurred_on=m["occurred_on"],
                content=m["content"],
                valence=m["valence"],
                importance=m["importance"],
                objects=m.get("objects"),
                source=m.get("source"),
            )
        att = base_attitudes[pid]
        if att is not None:
            sandbox.record_attitude(
                persona_id=pid,
                world_id=BASE_WORLD,
                obj=primary_obj,
                object_label=att.get("object_label") or obj_label,
                valence=att["valence"],
                confidence=att["confidence"],
                occurred_on=att["occurred_on"],
                basis=att.get("basis"),
                summary=att.get("summary"),
            )
        ms = base_mindshare[pid]
        if ms is not None:
            sandbox.record_mindshare(
                persona_id=pid,
                world_id=BASE_WORLD,
                obj=primary_obj,
                object_label=ms.get("object_label") or obj_label,
                stage=ms["stage"],
                familiarity=ms["familiarity"],
                trust=ms["trust"],
                occurred_on=ms["occurred_on"],
                impressions=ms.get("impressions"),
                causes=ms.get("causes"),
                step=ms.get("step"),
            )

    persona_by_id = {p["persona_id"]: p for p in personas}
    hp_by_pid = {p["persona_id"]: hard_params(p, behavior_cfg) for p in personas}
    sys_by_pid = {
        p["persona_id"]: system_prompt(templates["persona_system"], p, behavior_cfg, persona_text, as_of)
        for p in personas
    }
    temp = x["models"].get("temperature")

    rows: list[dict] = []
    causal_events: list[dict] = []

    try:
        for rep in range(1, replicates + 1):
            for vid in variant_ids:
                run_id = f"run_{x['experiment_id']}_{vid}_r{rep}_fam1"
                branch_world = f"w_diff_{vid}_r{rep}"
                sandbox.fork_world(branch_world, parent=BASE_WORLD)
                vspec = specs[vid]
                variant = by_id[vid]
                seen_direct: set[str] = set()
                seen_any: set[str] = set()
                last_event_by_pid: dict[str, str] = {}
                cur_mindshare: dict[str, dict | None] = {pid: base_mindshare[pid] for pid in persona_by_id}
                prev_step_rows: list[dict] = []

                for st in range(steps):
                    step_run_id = f"{run_id}_s{st}"
                    trigger = triggers_by_step.get(st)
                    # 为本步收集来自上一步的同伴转述（Step >= 1）
                    incoming: dict[str, list[dict]] = defaultdict(list)
                    if st > 0:
                        for prev_r in prev_step_rows:
                            prev_pl = prev_r.get("payload") or {}
                            if not (prev_r.get("valid") and prev_pl.get("noticed")):
                                continue
                            share = prev_pl.get("share") or {}
                            if not share.get("would_share") or not share.get("what"):
                                continue
                            sid = prev_r["persona_id"]
                            if u01(seed, "share", sid, rep, st) >= hp_by_pid[sid]["share_propensity"]:
                                continue
                            targets = select_targets(
                                persona_by_id[sid],
                                personas,
                                seg_by_pid,
                                seed=seed,
                                replicate=rep,
                                step=st,
                                fanout=fanout,
                                to_whom=str(share.get("to_whom") or ""),
                            )
                            for tgt in targets:
                                edge_id = f"ce_{vid}_r{rep}_s{st}_{sid}_to_{tgt['to']}"
                                edge = {
                                    "event_id": edge_id,
                                    "event_type": "share_edge",
                                    "variant_id": vid,
                                    "replicate": rep,
                                    "step": st,
                                    "from_persona_id": sid,
                                    "to_persona_id": tgt["to"],
                                    "weight": tgt["weight"],
                                    "inferred": tgt["inferred"],
                                    "rtype": tgt["rtype"],
                                    "share_text": str(share["what"]).strip(),
                                    "parent_event_ids": [last_event_by_pid[sid]] if sid in last_event_by_pid else [],
                                }
                                causal_events.append(edge)
                                incoming[tgt["to"]].append(edge)

                    # 为本步每个人物准备任务
                    tasks: list[dict] = []
                    for p in personas:
                        pid = p["persona_id"]
                        prior_ms = cur_mindshare[pid]
                        prior_stage = prior_ms["stage"] if prior_ms else "unaware"

                        if st == 0:
                            exp = exposure(seed, p, rep, d.get("exposure", "forced"), s["context"].get("channel_plan", []))
                            tasks.append({
                                "persona": p,
                                "exp": exp,
                                "source_kind": "direct",
                                "trigger": None,
                                "peer_edges": [],
                                "prior_ms": prior_ms,
                                "prior_stage": prior_stage,
                            })
                        else:
                            peer_edges = sorted(incoming.get(pid, []), key=lambda e: (-e["weight"], e["event_id"]))[:3]
                            trig_exp = (
                                _trigger_exposure(seed, p, rep, st, trigger, pid in seen_any)
                                if trigger is not None
                                else {"exposed": False, "channel": None, "draw": 1.0}
                            )
                            if not peer_edges and not trig_exp["exposed"]:
                                continue
                            if trig_exp["exposed"] and peer_edges:
                                source_kind = "trigger_and_peer"
                                exp = trig_exp
                            elif trig_exp["exposed"]:
                                source_kind = "trigger"
                                exp = trig_exp
                            else:
                                source_kind = "peer"
                                exp = {"exposed": True, "channel": "word_of_mouth", "draw": 0.0}
                            tasks.append({
                                "persona": p,
                                "exp": exp,
                                "source_kind": source_kind,
                                "trigger": trigger if trig_exp["exposed"] else None,
                                "peer_edges": peer_edges,
                                "prior_ms": prior_ms,
                                "prior_stage": prior_stage,
                            })

                    def _run_task(task: dict) -> dict:
                        p = task["persona"]
                        pid = p["persona_id"]
                        exp = task["exp"]
                        source_kind = task["source_kind"]
                        tr = task["trigger"]
                        peer_edges = task["peer_edges"]
                        prior_ms = task["prior_ms"]
                        prior_stage = task["prior_stage"]
                        rec = {
                            "response_id": f"r_{x['experiment_id']}_{vid}_{rep}_s{st}_{pid}",
                            "run_id": step_run_id,
                            "persona_id": pid,
                            "persona_version": p["version"],
                            "variant_id": vid,
                            "replicate": rep,
                            "step": st,
                            "source_kind": source_kind,
                            "trigger_id": tr["trigger_id"] if tr else None,
                            "exposure": exp,
                            "prior_stage": prior_stage,
                            "post_stage": prior_stage,
                            "causal_parents": [e["event_id"] for e in peer_edges],
                            "call_id": None,
                            "valid": True,
                            "invalid_reason": None,
                        }
                        if pid in last_event_by_pid and last_event_by_pid[pid] not in rec["causal_parents"]:
                            rec["causal_parents"].insert(0, last_event_by_pid[pid])
                        member = assignments.get(pid) if pool_members is not None else None
                        if member is not None:
                            rec["model_member"] = member
                            rec["model_id"] = gateway.backends[member].model_id
                        if not exp["exposed"]:
                            return rec

                        mems = (
                            sandbox.retrieve(
                                pid,
                                branch_world,
                                as_of_date=as_of,
                                query_objects=[primary_obj],
                                query_text=s["title"],
                                top_k=top_k,
                            )
                            if x.get("memory", {}).get("read") or st > 0
                            else []
                        )
                        att = sandbox.get_attitude(pid, branch_world, primary_obj, as_of_date=as_of)
                        prior_ctx = _merge_prior_context(render_prior_attitude(att), prior_ms, obj_label)

                        peer_signal = None
                        variant_override = None
                        ch_override = None
                        if peer_edges:
                            lines = [f"- 有人跟你提到：「{e['share_text']}」" for e in peer_edges]
                            prefix = "这事你之前自己看到过。\n" if pid in seen_direct else ""
                            peer_signal = prefix + "\n".join(lines)
                        if tr is not None:
                            variant_override = tr["content"]
                            ch_override = (
                                f"在「{channel_cfg.get(exp['channel'], exp['channel'])}」"
                                if exp.get("channel")
                                else "遇到了这个情况"
                            )
                        elif peer_edges:
                            # 仅听转述时，不给刺激物原文，只给转述原话（docs/03 §4）
                            variant_override = "（你没有看到原文，只是听身边人提起这件事）"
                            ch_override = "听人说起"

                        usr_msg = user_prompt(
                            templates["panel_reaction"],
                            s,
                            variant,
                            exp["channel"],
                            channel_cfg,
                            vspec,
                            hp_by_pid[pid]["max_chars"],
                            memories=mems,
                            prior_attitude=prior_ctx,
                            peer_signal=peer_signal,
                            variant_override=variant_override,
                            channel_phrase_override=ch_override,
                        )
                        payload, reason, truncated, call_id = _call_one(
                            gateway=gateway,
                            run_id=step_run_id,
                            pid=pid,
                            seed=seed,
                            member=member,
                            sys_msg=sys_by_pid[pid],
                            usr_msg=usr_msg,
                            spec=vspec,
                            payload_schema=payload_schema,
                            max_chars=hp_by_pid[pid]["max_chars"],
                        )
                        rec["call_id"] = call_id
                        if payload is None:
                            rec["valid"], rec["invalid_reason"] = False, reason
                        else:
                            rec["payload"] = payload
                            if truncated:
                                rec["truncated"] = True
                        return rec

                    if concurrency == 1:
                        step_rows = [_run_task(t) for t in tasks]
                    else:
                        with ThreadPoolExecutor(max_workers=concurrency) as pool:
                            futs = [pool.submit(_run_task, t) for t in tasks]
                            done, pending = wait(futs, return_when=FIRST_EXCEPTION)
                            err = next((f.exception() for f in done if f.exception() is not None), None)
                            if err is not None:
                                gateway.stop()
                                for f in pending:
                                    f.cancel()
                                wait(pending)
                                raise err
                            step_rows = [f.result() for f in futs]

                    # 确定性按顺序写入分支记忆、心智状态与因果事件（避免并发乱序）
                    for task, rec in zip(tasks, step_rows):
                        pid = rec["persona_id"]
                        if rec["exposure"]["exposed"]:
                            seen_any.add(pid)
                            if rec["source_kind"] == "direct":
                                seen_direct.add(pid)
                        cause = {
                            "type": rec["source_kind"],
                            "step": st,
                            "channel": rec["exposure"].get("channel"),
                            "trigger_id": rec["trigger_id"],
                            "response_id": rec["response_id"],
                            "from_personas": [e["from_persona_id"] for e in task["peer_edges"]],
                        }
                        nxt = advance_mindshare(
                            task["prior_ms"],
                            rec,
                            vspec,
                            shift_cap=hp_by_pid[pid]["attitude_shift_cap"],
                            cause=cause,
                        )
                        rec["post_stage"] = nxt["stage"]
                        if rec["exposure"]["exposed"] and rec.get("valid") and rec.get("payload"):
                            pl = rec["payload"]
                            ms_row = sandbox.record_mindshare(
                                persona_id=pid,
                                world_id=branch_world,
                                obj=primary_obj,
                                object_label=obj_label,
                                stage=nxt["stage"],
                                familiarity=nxt["familiarity"],
                                trust=nxt["trust"],
                                occurred_on=as_of,
                                impressions=nxt["impressions"],
                                causes=nxt["causes"],
                                step=st,
                            )
                            cur_mindshare[pid] = ms_row
                            if pl.get("noticed"):
                                takeaway = (pl.get("takeaway") or pl.get("inner_reaction") or "").strip()
                                if takeaway:
                                    sandbox.append_memory(
                                        persona_id=pid,
                                        world_id=branch_world,
                                        kind="world_event",
                                        occurred_on=as_of,
                                        content=f"第{st}步（{rec['source_kind']}）：{takeaway[:120]}",
                                        valence=int(round(nxt["trust"] * 2)),
                                        importance=6 if rec["trigger_id"] else 5,
                                        objects=[primary_obj],
                                        source={
                                            "type": "committed_run",
                                            "run_id": step_run_id,
                                            "response_id": rec["response_id"],
                                        },
                                    )
                                sandbox.record_attitude(
                                    persona_id=pid,
                                    world_id=branch_world,
                                    obj=primary_obj,
                                    object_label=obj_label,
                                    valence=nxt["trust"] * 2.0,
                                    confidence=max(0.3, nxt["familiarity"]),
                                    occurred_on=as_of,
                                    basis=[rec["response_id"]],
                                    summary=takeaway[:60],
                                    shift_cap=hp_by_pid[pid]["attitude_shift_cap"],
                                )
                            ev_id = f"me_{vid}_r{rep}_s{st}_{pid}"
                            causal_events.append({
                                "event_id": ev_id,
                                "event_type": "mindshare_transition",
                                "variant_id": vid,
                                "replicate": rep,
                                "step": st,
                                "persona_id": pid,
                                "source_kind": rec["source_kind"],
                                "trigger_id": rec["trigger_id"],
                                "from_stage": rec["prior_stage"],
                                "to_stage": nxt["stage"],
                                "familiarity": nxt["familiarity"],
                                "trust": nxt["trust"],
                                "behavior": pl.get("behavior"),
                                "response_id": rec["response_id"],
                                "mindshare_seq": ms_row["seq"],
                                "parent_event_ids": list(rec["causal_parents"]),
                            })
                            last_event_by_pid[pid] = ev_id

                    rows.extend(step_rows)
                    prev_step_rows = step_rows

                sandbox.archive_world(branch_world)
                statuses[run_id] = (vid, rep, "done")
    except Stopped as err:
        for run_id, (vid, rep, st_val) in list(statuses.items()):
            if st_val == "pending":
                statuses[run_id] = (vid, rep, "stopped")
        if not keep_manifest:
            write_manifest(created_at)
        raise err

    (out_dir / "sample.jsonl").write_text(
        "\n".join(json.dumps(m, ensure_ascii=False) for m in sample["members"]) + ("\n" if sample["members"] else ""),
        encoding="utf-8",
    )
    (out_dir / "responses.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + ("\n" if rows else ""),
        encoding="utf-8",
    )
    (out_dir / "causal_graph.jsonl").write_text(
        "\n".join(json.dumps(e, ensure_ascii=False) for e in causal_events) + ("\n" if causal_events else ""),
        encoding="utf-8",
    )
    primary_measure = x["measures"][0]
    summary = _summarize_diffusion(
        rows,
        causal_events,
        variant_ids=variant_ids,
        replicates=replicates,
        steps=steps,
        total_personas=len(personas),
        primary_measure=primary_measure,
        triggers_by_step=triggers_by_step,
        spec=spec,
    )
    summary["sample"] = {k: v for k, v in sample.items() if k != "members"}
    if pool_members is None:
        summary["model_id"] = gateway.backend.model_id
    else:
        member_counts = Counter(assignments[p["persona_id"]] for p in personas)
        summary["models"] = {
            member: {"model_id": gateway.backends[member].model_id, "personas": member_counts[member]}
            for member in sorted(member_counts)
        }
    (out_dir / "diffusion_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    if not keep_manifest:
        write_manifest(created_at)
    return summary
