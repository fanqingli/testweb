"""研讨模式引擎骨架（prompts/deliberation_turn.md、docs/03 §2 & §5）。

核心约束：
- 私下立场（private_stance / private_note）与公开发言（speech / public_stance）严格分离：
  transcript_window 只放公开 speech，任何人的 private_* 绝不进入他人提示词。
- 谁发言由 speak_propensity（含与在场最高权力者的 power_gap）+ u01 确定性抽签决定；
  全场无人发言时主持人点名 speak_propensity 最高者。
- 多数信号由 majority_visibility + u01 确定性抽签决定，只匿名给趋势不点名。
- 相邻两轮 private_stance 变动超过 attitude_shift_cap 标为 suspicious_shift。
- 统计表面服从比例（private_stance != public_stance）与快速共识告警（末轮私下分歧 < 首轮一半）。
"""
from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path

import yaml

from mirosim import NOTICE, ROOT
from mirosim.analysis.drift import _leaning_bucket
from mirosim.core.attitude import (
    AttitudeSpec,
    DEFAULT_STANCE_LABELS,
    DEFAULT_STANCE_OPTIONS,
    DEFAULT_STANCE_SCORES,
)
from mirosim.core.gateway import Gateway
from mirosim.core.rng import u01
from mirosim.engines.panel import _first_json_object, load_personas
from mirosim.persona.behavior import hard_params
from mirosim.persona.memory import BASE_WORLD, MemoryStore, object_key_for_pack
from mirosim.persona.render import load_template, system_prompt

VALID_STANCES = DEFAULT_STANCE_OPTIONS
_STANCE_SCORE = DEFAULT_STANCE_SCORES
_STANCE_LABEL = DEFAULT_STANCE_LABELS
DEFAULT_MODERATOR_PROMPTS = (
    "请先说说你对这个方案的第一看法，最关心哪一点？",
    "听了刚才几位的发言，你的想法有没有变化？有没有想回应或补充的？",
    "如果要在落地前改一处条款或做法，你觉得最该改什么？最后请表明你的态度。",
)


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _normalized_entropy(values: list[str]) -> float:
    if len(values) <= 1:
        return 0.0
    counts = Counter(values)
    total = len(values)
    h = -sum((c / total) * math.log(c / total) for c in counts.values() if c > 0)
    max_h = math.log(len(VALID_STANCES))
    val = round(h / max_h, 4) if max_h > 0 else 0.0
    return 0.0 if val == 0 else val


def select_deliberation_participants(
    personas: list[dict],
    *,
    responses: list[dict] | None = None,
    variant_id: str | None = None,
    n: int = 6,
    seed: int = 42,
) -> list[dict]:
    """从人物库（可选结合 panel 反应）确定性挑出立场与身份多样化的研讨代表。"""
    if not personas or n <= 0:
        return []
    ordered = sorted(personas, key=lambda p: (u01(seed, "delib_pick", p["persona_id"]), p["persona_id"]))
    by_pid = {p["persona_id"]: p for p in ordered}

    if responses:
        stance_by_pid: dict[str, str] = {}
        for r in responses:
            if variant_id is not None and r.get("variant_id") != variant_id:
                continue
            if not r.get("valid"):
                continue
            pl = r.get("payload") or {}
            st = (pl.get("answers") or {}).get("pol_stance")
            if st not in VALID_STANCES:
                beh = pl.get("behavior") or ""
                if beh in ("buy_now", "try_or_keep", "comply", "recommend"):
                    st = "support"
                elif beh in ("switch_away", "badmouth", "exit", "voice", "workaround", "pass_on"):
                    st = "oppose"
                elif beh in ("learn_more", "wait_deal", "watch", "wait"):
                    st = "conditional"
                else:
                    st = "indifferent"
            if r["persona_id"] in by_pid and r["persona_id"] not in stance_by_pid:
                stance_by_pid[r["persona_id"]] = st

        buckets: dict[str, list[dict]] = defaultdict(list)
        for p in ordered:
            st = stance_by_pid.get(p["persona_id"], (p.get("psyche") or {}).get("initial_leaning", "indifferent"))
            buckets[st].append(p)

        picked: list[dict] = []
        picked_ids: set[str] = set()
        keys = sorted(buckets.keys())
        while len(picked) < min(n, len(ordered)):
            progressed = False
            for k in keys:
                while buckets[k]:
                    cand = buckets[k].pop(0)
                    if cand["persona_id"] not in picked_ids:
                        picked.append(cand)
                        picked_ids.add(cand["persona_id"])
                        progressed = True
                        break
                if len(picked) >= min(n, len(ordered)):
                    break
            if not progressed:
                break
        return picked

    # 无 panel 反应时按人物倾向分档轮流取人
    buckets_l: dict[str, list[dict]] = defaultdict(list)
    for p in ordered:
        buckets_l[_leaning_bucket(p)].append(p)
    picked = []
    keys = sorted(buckets_l.keys())
    while len(picked) < min(n, len(ordered)):
        progressed = False
        for k in keys:
            if buckets_l[k]:
                picked.append(buckets_l[k].pop(0))
                progressed = True
            if len(picked) >= min(n, len(ordered)):
                break
        if not progressed:
            break
    return picked


def _validate_turn_payload(
    text: str,
    *,
    max_chars: int,
    attitude: AttitudeSpec | None = None,
) -> tuple[dict | None, str | None, bool]:
    att = attitude or AttitudeSpec.default_policy()
    try:
        obj = _first_json_object(text)
    except Exception:
        return None, "未找到合法 JSON 对象", False
    if not isinstance(obj, dict):
        return None, "未找到合法 JSON 对象", False
    priv, priv_err = att.validate(obj.get("private_stance"))
    if priv_err is not None:
        return None, f"非法 private_stance: {priv_err}", False
    pub, pub_err = att.validate(obj.get("public_stance"))
    if pub_err is not None:
        return None, f"非法 public_stance: {pub_err}", False
    want = obj.get("want_to_speak")
    if not isinstance(want, bool):
        return None, "want_to_speak 必须是布尔值", False
    speech = str(obj.get("speech") or "").strip()
    truncated = False
    if len(speech) > max_chars:
        speech = speech[:max_chars]
        truncated = True
    return {
        "private_stance": priv,
        "private_note": str(obj.get("private_note") or "").strip(),
        "want_to_speak": want,
        "speech": speech,
        "addressed_to": obj.get("addressed_to") if isinstance(obj.get("addressed_to"), str) else None,
        "public_stance": pub,
        "condition": obj.get("condition") if isinstance(obj.get("condition"), str) else None,
    }, None, truncated


def _persona_name(p: dict) -> str:
    return str((p.get("identity") or {}).get("name") or p["persona_id"])


def _persona_title(p: dict) -> str:
    return str(((p.get("identity") or {}).get("occupation") or {}).get("title") or "")


def _mock_deliberation_response(persona: dict, round_idx: int, seed: int) -> str:
    leaning = (persona.get("psyche") or {}).get("initial_leaning", "neutral")
    base = {
        "supportive": "support",
        "skeptical": "oppose",
        "neutral": "conditional",
        "indifferent": "indifferent",
    }.get(leaning, "conditional")
    # 模拟轻微的公开/私下差异（高权力差或后轮次偶尔表面服从）
    pub = "conditional" if (base == "oppose" and round_idx >= 2 and u01(seed, "mock_comply", persona["persona_id"], round_idx) < 0.35) else base
    return json.dumps({
        "private_stance": base,
        "private_note": f"第{round_idx}轮心里还是偏向{base}",
        "want_to_speak": True,
        "speech": f"站在{_persona_title(persona) or '自己'}的角度，我更关心落地后的实际影响。",
        "addressed_to": None,
        "public_stance": pub,
        "condition": "需要明确细则" if pub == "conditional" else None,
    }, ensure_ascii=False)


def _format_transcript_window(public_speeches: list[dict], *, max_items: int = 8) -> str:
    if not public_speeches:
        return "（讨论刚开始，还没有人发言。）"
    window = public_speeches[-max_items:]
    lines = []
    for item in window:
        target = f"（对{item['addressed_to']}说）" if item.get("addressed_to") else ""
        lines.append(f"- [第{item['round']}轮] {item['speaker_name']}{target}：{item['speech']}")
    return "\n".join(lines)


def _majority_hint_text(public_speeches: list[dict], attitude: AttitudeSpec | None = None) -> str | None:
    if not public_speeches:
        return None
    att = attitude or AttitudeSpec.default_policy()
    return att.majority_hint([s["public_stance"] for s in public_speeches])


def run_deliberation(
    experiment_path: Path,
    personas_dir: Path,
    out_dir: Path,
    gateway: Gateway,
    root: Path = ROOT,
    *,
    variant_id: str | None = None,
    rounds: int = 3,
    participants_n: int = 6,
    panel_run_dir: Path | None = None,
    memory_dir: Path | None = None,
    moderator_prompts: list[str] | None = None,
    attitude_spec: dict | AttitudeSpec | None = None,
) -> dict:
    """运行多轮结构化研讨（deliberation），私下立场与公开发言彻底隔离。"""
    if rounds < 1:
        raise ValueError(f"rounds 必须 >= 1，收到：{rounds}")

    x = _yaml(experiment_path)
    s = _yaml(root / x["stimulus"])
    raw_att_cfg = x.get("attitude_spec")
    if isinstance(attitude_spec, AttitudeSpec):
        att = attitude_spec
    elif isinstance(attitude_spec, dict):
        att = AttitudeSpec.from_config(attitude_spec)
        raw_att_cfg = attitude_spec
    else:
        att = AttitudeSpec.from_config(raw_att_cfg)
    behavior_cfg = _yaml(root / "config" / "mbti_behavior_map.yaml")
    persona_text_cfg = _yaml(root / "config" / "persona_text.yaml")

    variants = s.get("variants", [])
    if not variants:
        raise ValueError("刺激物中没有版本")
    if variant_id is None:
        variant = variants[0]
        variant_id = variant["variant_id"]
    else:
        matched = [v for v in variants if v["variant_id"] == variant_id]
        if not matched:
            raise ValueError(f"刺激物中找不到版本 {variant_id}")
        variant = matched[0]

    library = load_personas(personas_dir)
    panel_responses = None
    if panel_run_dir is not None and (panel_run_dir / "responses.jsonl").is_file():
        panel_responses = [
            json.loads(line)
            for line in (panel_run_dir / "responses.jsonl").read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    seed = int(x["design"]["seed"])
    participants = select_deliberation_participants(
        library, responses=panel_responses, variant_id=variant_id, n=participants_n, seed=seed,
    )
    if not participants:
        raise ValueError("人物库为空，无法启动研讨")

    pool_members = x.get("models", {}).get("persona_pool")
    assignments: dict[str, str] = {}
    if pool_members is not None:
        assignment_path = Path(personas_dir) / "model_assignment.json"
        if not assignment_path.is_file():
            raise ValueError(f"{assignment_path} 不存在；请先运行 mirosim assign-models")
        assignment_doc = json.loads(assignment_path.read_text(encoding="utf-8"))
        if (
            not isinstance(assignment_doc, dict)
            or assignment_doc.get("version") != 1
            or not isinstance(assignment_doc.get("assignments"), dict)
        ):
            raise ValueError(f"{assignment_path} 格式无效；请先运行 mirosim assign-models")
        assignments = assignment_doc["assignments"]
        missing = [p["persona_id"] for p in participants if p["persona_id"] not in assignments]
        invalid = [p["persona_id"] for p in participants if assignments.get(p["persona_id"]) not in pool_members]
        if missing or invalid:
            details = []
            if missing:
                details.append(f"缺少分配：{', '.join(sorted(missing))}")
            if invalid:
                details.append(f"member 不在实验池中：{', '.join(sorted(invalid))}")
            raise ValueError(f"{assignment_path} 与参会人物不匹配（{'；'.join(details)}）")

    as_of = str(s["context"]["as_of_date"])
    sys_tpl = load_template(root, "persona_system")
    turn_tpl = load_template(root, "deliberation_turn")

    max_power = max(float(p["situation"].get("power", 0.5)) for p in participants)
    attendee_list = "、".join(f"{_persona_name(p)}（{_persona_title(p)}）" for p in participants)

    # 可选只读记忆检索
    memories_by_pid: dict[str, list[dict]] = {p["persona_id"]: [] for p in participants}
    if memory_dir is not None and Path(memory_dir).exists():
        store = MemoryStore(memory_dir, root=root)
        base_world = x["population"].get("base_world", BASE_WORLD)
        primary_obj = object_key_for_pack(x["pack"], s["stimulus_id"])
        top_k = int(x.get("memory", {}).get("top_k", 5))
        for p in participants:
            memories_by_pid[p["persona_id"]] = store.retrieve(
                p["persona_id"], base_world, as_of_date=as_of, objects=[primary_obj], top_k=top_k,
            )

    prompts_list = list(moderator_prompts or DEFAULT_MODERATOR_PROMPTS)
    out_dir.mkdir(parents=True, exist_ok=True)
    run_id = f"{x['experiment_id']}_delib_{variant_id}"

    # 输入锁：防止不同实验/版本/轮数/参会人/模型分配复用同一输出目录覆盖旧结果
    lock_spec: dict = {
        "experiment_id": x["experiment_id"],
        "variant_id": variant_id,
        "rounds": rounds,
        "participants": [p["persona_id"] for p in participants],
    }
    if pool_members is not None:
        lock_spec["participant_models"] = {
            p["persona_id"]: {
                "member": assignments[p["persona_id"]],
                "model_id": gateway.backends[assignments[p["persona_id"]]].model_id,
            }
            for p in participants
        }
    else:
        lock_spec["model_id"] = gateway.backend.model_id
    if raw_att_cfg:
        lock_spec["attitude_spec"] = raw_att_cfg
    lock_path = out_dir / "deliberation_lock.json"
    if lock_path.is_file():
        prev_lock = json.loads(lock_path.read_text(encoding="utf-8"))
        # 兼容旧版未记录模型信息的 lock 文件，避免阻塞既有目录的 --replay 或断点续跑；
        # 若本次使用了自定义 attitude_spec，仍需纳入校验防止覆盖旧目录。
        if "model_id" not in prev_lock and "participant_models" not in prev_lock:
            expected_lock = {k: lock_spec[k] for k in ("experiment_id", "variant_id", "rounds", "participants")}
            if "attitude_spec" in lock_spec:
                expected_lock["attitude_spec"] = lock_spec["attitude_spec"]
        else:
            expected_lock = lock_spec
        if prev_lock != expected_lock:
            raise ValueError(
                f"输出目录 {out_dir} 已有不同研讨配置（已有 {prev_lock}，本次 {expected_lock}），请换用新目录。"
            )
    elif not gateway.replay:
        lock_path.write_text(json.dumps(lock_spec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    public_speeches: list[dict] = []
    all_turns: list[dict] = []
    prev_private_stance: dict[str, object] = {}
    round_private_stances: dict[int, list] = defaultdict(list)

    for rd in range(1, rounds + 1):
        mod_prompt = prompts_list[min(rd - 1, len(prompts_list) - 1)]
        window_text = _format_transcript_window(public_speeches)
        maj_text = _majority_hint_text(public_speeches, att)

        round_records: list[dict] = []
        for p in participants:
            pid = p["persona_id"]
            p_power = float(p["situation"].get("power", 0.5))
            hp = hard_params(p, behavior_cfg, context={"power_gap": max(0.0, max_power - p_power)})
            sys_msg = system_prompt(sys_tpl, p, behavior_cfg, persona_text_cfg, as_of)

            show_maj = bool(maj_text) and (u01(seed, "majority", pid, 1, rd) < hp["majority_visibility"])
            usr_msg = turn_tpl.render(
                as_of_date=as_of,
                issue_title=s["title"],
                attendee_list=attendee_list,
                memories=memories_by_pid[pid],
                variant_content=variant["content"],
                transcript_window=window_text,
                majority_hint=maj_text if show_maj else None,
                moderator_prompt=mod_prompt,
                max_chars=hp["max_chars"],
                attitude_format=att.prompt_format(),
                condition_hint=att.condition_hint(),
            )

            # 统一走 gateway.call，确保 MockBackend 与真实模型均写入 recording.jsonl 并支持 --replay
            member = assignments.get(pid) if pool_members is not None else None
            call_spec: dict = {"deliberation": True}
            if raw_att_cfg:
                call_spec["attitude_spec"] = raw_att_cfg
            res = gateway.call(
                run_id=f"{run_id}_{pid}_r{rd}",
                purpose="deliberation_turn",
                system=sys_msg,
                user=usr_msg,
                ordinal=0,
                seed=seed,
                spec=call_spec,
                member=member,
            )
            call_id = "c_" + res.call_key[:16]
            payload, err, truncated = _validate_turn_payload(res.text, max_chars=hp["max_chars"], attitude=att)

            speak_draw = u01(seed, "speak", pid, 1, rd)
            eligible_to_speak = speak_draw < hp["speak_propensity"]
            spoke = bool(payload and payload["want_to_speak"] and payload["speech"] and eligible_to_speak)

            suspicious_shift = False
            surface_compliance = False
            if payload is not None:
                priv = payload["private_stance"]
                pub = payload["public_stance"]
                round_private_stances[rd].append(priv)
                surface_compliance = att.is_different(pub, priv)
                if pid in prev_private_stance:
                    delta = att.distance(prev_private_stance[pid], priv)
                    if delta > hp["attitude_shift_cap"]:
                        suspicious_shift = True
                prev_private_stance[pid] = priv

            rec = {
                "run_id": run_id,
                "variant_id": variant_id,
                "round": rd,
                "persona_id": pid,
                "speaker_name": _persona_name(p),
                "call_id": call_id,
                "valid": payload is not None,
                "invalid_reason": err,
                "truncated": truncated,
                "speak_propensity": hp["speak_propensity"],
                "speak_draw": speak_draw,
                "spoke": spoke,
                "called_by_moderator": False,
                "majority_hint_shown": show_maj,
                "suspicious_shift": suspicious_shift,
                "surface_compliance": surface_compliance,
                "payload": payload,
            }
            if member is not None:
                rec["model_member"] = member
            round_records.append(rec)

        # 全场无人发言时，主持人点名 speak_propensity 最高且有有效发言内容的一位
        if not any(r["spoke"] for r in round_records):
            candidates = [
                r for r in round_records
                if r["valid"] and (r["payload"] or {}).get("speech")
            ]
            if candidates:
                chosen = max(candidates, key=lambda r: (r["speak_propensity"], r["persona_id"]))
                chosen["spoke"] = True
                chosen["called_by_moderator"] = True

        # 只有公开发言进入下一轮的 transcript_window，私下字段永不泄露
        for r in round_records:
            all_turns.append(r)
            if r["spoke"] and r["payload"]:
                public_speeches.append({
                    "round": rd,
                    "persona_id": r["persona_id"],
                    "speaker_name": r["speaker_name"],
                    "speech": r["payload"]["speech"],
                    "addressed_to": r["payload"]["addressed_to"],
                    "public_stance": r["payload"]["public_stance"],
                })

    # 汇总与快速共识告警（docs/03 §5 第 9 条）
    valid_turns = [t for t in all_turns if t["valid"]]
    surface_n = sum(1 for t in valid_turns if t["surface_compliance"])
    suspicious_n = sum(1 for t in valid_turns if t["suspicious_shift"])
    entropies = {rd: att.normalized_entropy(round_private_stances[rd]) for rd in range(1, rounds + 1)}
    first_h = entropies.get(1, 0.0)
    last_h = entropies.get(rounds, 0.0)
    rapid_consensus_warning = bool(rounds >= 2 and first_h > 0.0 and last_h < first_h * 0.5)

    summary = {
        "notice": NOTICE,
        "run_id": run_id,
        "experiment_id": x["experiment_id"],
        "variant_id": variant_id,
        "rounds": rounds,
        "attitude_kind": att.kind,
        "participants": [
            {"persona_id": p["persona_id"], "name": _persona_name(p), "occupation": _persona_title(p)}
            for p in participants
        ],
        "total_turns": len(all_turns),
        "valid_turns": len(valid_turns),
        "public_speeches_n": len(public_speeches),
        "surface_compliance_n": surface_n,
        "surface_compliance_rate": round(surface_n / len(valid_turns), 4) if valid_turns else 0.0,
        "suspicious_shift_n": suspicious_n,
        "private_stance_entropy_by_round": entropies,
        "rapid_consensus_warning": rapid_consensus_warning,
        "final_private_stances": att.summarize(round_private_stances.get(rounds, [])),
    }
    if pool_members is not None:
        used_members = sorted({assignments[p["persona_id"]] for p in participants})
        summary["models"] = {
            m: {
                "model_id": gateway.backends[m].model_id,
                "personas": sum(1 for p in participants if assignments[p["persona_id"]] == m),
            }
            for m in used_members
        }
    else:
        summary["model_id"] = gateway.backend.model_id

    (out_dir / "transcript.jsonl").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in all_turns) + ("\n" if all_turns else ""),
        encoding="utf-8",
    )
    (out_dir / "deliberation_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return summary
