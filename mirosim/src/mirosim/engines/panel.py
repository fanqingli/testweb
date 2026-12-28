"""群体反应模式（骨架）。

已有：按人群框架取人与权重、公共随机数曝光、录制与回放、反应校验与一次重试、调用预算。
提示词由 prompts/persona_system.md 与 prompts/panel_reaction.md 渲染；引语字数上限由代码执行。
未做：记忆读取、原有态度、同伴信号、多模型族。
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait

import yaml
from jsonschema import Draft202012Validator

from mirosim import NOTICE, ROOT
from mirosim.core import manifest
from mirosim.core.attitude import resolve_pack_measures
from mirosim.core.gateway import Gateway, Stopped
from mirosim.core.rng import u01
from mirosim.experiment.sampling import draw_sample
from mirosim.persona.behavior import hard_params
from mirosim.persona.memory import BASE_WORLD, MemoryStore, object_key_for_pack, render_prior_attitude
from mirosim.persona.render import load_template, system_prompt

K_EXPOSURE = 2.0   # docs/03 §3 的归一化系数
MAX_ATTEMPTS = 2   # 首次调用 + 至多一次重试


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def measure_spec(pack_cfg: dict, scales: dict, measure_ids: list[str]) -> dict:
    """写进提示词、也用于校验的题目定义。"""
    measures = {}
    for mid in measure_ids:
        m = pack_cfg["measures"][mid]
        item = {"q": m["q"], "allow_dk": bool(m.get("allow_dk"))}
        if m["type"] in scales:
            item.update(scales[m["type"]])
        elif m["type"] == "enum":
            item["options"] = m["options"]
        else:
            item["max_chars"] = m.get("max_chars", 60)
            if "count" in m:
                item["count"] = m["count"]
        if "ask_if" in m:
            item["ask_if"] = m["ask_if"]
        measures[mid] = item
    options = pack_cfg["behavior"]["options"]
    out = {"measures": measures, "behavior_options": list(options), "behavior_labels": dict(options)}
    stage_map = pack_cfg["behavior"].get("stage_map")
    if stage_map:
        out["behavior_stage_map"] = dict(stage_map)
    return out


def format_hint(m: dict) -> str:
    if "min" in m:
        labels = "，".join(f"{k}={v}" for k, v in m.get("labels", {}).items())
        hint = f"（填 {m['min']} 到 {m['max']} 的整数" + (f"：{labels}）" if labels else "）")
    elif "options" in m:
        hint = f"（从 {'、'.join(m['options'])} 里选一个）"
    elif "count" in m:
        hint = f"（{m['count']} 个词，用顿号隔开）"
    else:
        hint = f"（一句话，不超过 {m['max_chars']} 个字）"
    on_answer = _ON_ANSWER.match(m.get("ask_if", ""))
    if on_answer:
        hint += f"（只在 {on_answer[1]} 选了 {' 或 '.join(v.strip() for v in on_answer[2].split(','))} 时回答）"
    return hint


_ON_ANSWER = re.compile(r"^(\w+) in \[(.+)\]$")          # 取决于另一道题的答案：照问，由人物自己判断，不必答
_ON_ATTRIBUTE = re.compile(r"^variant\.attributes\.(\w+) exists$")
_ON_KIND = re.compile(r"^stimulus\.kind == (\w+)$")


def applicable_spec(spec: dict, stimulus: dict, variant: dict) -> dict:
    """按 ask_if 去掉对这个刺激物、这个版本不适用的题。条件由代码判断，条件表达式本身不进提示词。"""
    measures = {}
    for mid, m in spec["measures"].items():
        cond = m.get("ask_if")
        if cond is None or _ON_ANSWER.match(cond):
            keep = True
        elif _ON_ATTRIBUTE.match(cond):
            keep = _ON_ATTRIBUTE.match(cond)[1] in (variant.get("attributes") or {})
        elif _ON_KIND.match(cond):
            keep = stimulus.get("kind") == _ON_KIND.match(cond)[1]
        else:
            raise ValueError(f"{mid} 的 ask_if 写法不认识：{cond}")
        if keep:
            measures[mid] = m
    return {**spec, "measures": measures}


def exposure(seed: int, persona: dict, replicate: int, mode: str, plan: list[dict]) -> dict:
    """抽签的键里没有 variant_id：同一人物在同一次重复的各个版本里，看到与否、从哪看到都相同。"""
    if mode == "forced":
        return {"exposed": True, "channel": None, "draw": 0.0}
    share = {d["channel"]: d["share"] for d in persona["situation"]["media_diet"]}
    contrib = [(c["channel"], min(1.0, c["reach"] * share.get(c["channel"], 0.0) * K_EXPOSURE)) for c in plan]
    miss = 1.0
    for _, p in contrib:
        miss *= 1 - p
    pid = persona["persona_id"]
    draw = u01(seed, "exposure", pid, replicate)
    if draw >= 1 - miss:
        return {"exposed": False, "channel": None, "draw": draw}
    target, acc = u01(seed, "channel", pid, replicate) * sum(p for _, p in contrib), 0.0
    channel = contrib[-1][0]
    for ch, p in contrib:
        acc += p
        if target < acc:
            channel = ch
            break
    return {"exposed": True, "channel": channel, "draw": draw}


def user_prompt(template, stimulus: dict, variant: dict, channel: str | None, channel_cfg: dict, spec: dict,
                max_chars: int, *, memories: list[dict] | None = None, prior_attitude: dict | None = None,
                peer_signal: str | None = None, variant_override: str | None = None,
                channel_phrase_override: str | None = None) -> str:
    """版本的编号、标签、角色不进提示词：安慰剂的提示词必须与其对应版本逐字相同。"""
    if variant_override is not None:
        content = variant_override
    else:
        content = (variant.get("renderings") or {}).get(channel, variant["content"]) if channel else variant["content"]
    # 刺激物原文在收拾完模板空行之后才填入：原文里的空行是刺激物的一部分，不能动
    slots = {"\x00background\x00": stimulus["context"]["background"].strip(), "\x00variant\x00": content.strip()}
    if peer_signal is not None:
        slots["\x00peer\x00"] = peer_signal.strip()
    channel_phrase = (
        channel_phrase_override
        if channel_phrase_override is not None
        else (f"在「{channel_cfg.get(channel, channel)}」" if channel else "")
    )
    text = template.render(
        as_of_date=str(stimulus["context"]["as_of_date"]),
        memories=memories or [], prior_attitude=prior_attitude,
        peer_signal="\x00peer\x00" if peer_signal is not None else None,
        background="\x00background\x00",
        channel_phrase=channel_phrase,
        variant_content="\x00variant\x00",
        measures=[{"id": mid, "q": m["q"], "format_hint": format_hint(m)} for mid, m in spec["measures"].items()],
        behavior_options=spec["behavior_labels"],
        max_chars=max_chars,
    )
    text = re.sub(r"\n{3,}", "\n\n", text)  # 没接入的段落留下的空行
    for slot, original in slots.items():
        text = text.replace(slot, original)
    return text


def _first_json_object(text: str) -> dict:
    start = text.find("{")
    if start == -1:
        return json.loads(text[text.find("{"):text.rfind("}") + 1])
    decoder, first_error = json.JSONDecoder(), None
    while start != -1:
        if text[:start].count("{") == text[:start].count("}"):
            try:
                payload, _ = decoder.raw_decode(text, start)
            except json.JSONDecodeError as e:
                if first_error is None:
                    first_error = e
            else:
                if isinstance(payload, dict):
                    return payload
        start = text.find("{", start + 1)
    if first_error is not None:
        raise first_error
    raise json.JSONDecodeError("Expecting value", text, text.find("{"))


_TEXT_FIELD = re.compile(
    r'("[A-Za-z_]+"\s*:\s*")(.*?)("(?=\s*(?:,\s*"[A-Za-z_]+"\s*:|\}\s*(?:`|$))))', re.S
)


def _escape_inner_quotes(raw: str) -> str:
    """给文字内容里没转义的英文引号补上转义。"""
    def fix(m: re.Match) -> str:
        if re.search(r'"[A-Za-z_]+"\s*:', m[2]):  # 吞进了下一个字段，不能猜
            return m[0]
        return m[1] + re.sub(r'(?<!\\)"', r'\\"', m[2]) + m[3]

    return _TEXT_FIELD.sub(fix, raw)


_OPEN_LINE = re.compile(r'^(\s*"[A-Za-z_]+"\s*:\s*")(.*?)(,?)\s*$')
_NEXT_FIELD = re.compile(r'^\s*"[A-Za-z_]+"\s*:')


def _close_quotes(raw: str) -> str:
    """补上漏写或写成别的符号的收尾引号。每个字段独占一行，且后面确有下一个字段或收尾的 }，才算写完；否则不动。"""
    lines = raw.rstrip().removesuffix("```").rstrip().split("\n")
    if lines[-1].strip() != "}":
        return raw
    for i, line in enumerate(lines[:-1]):
        m, last = _OPEN_LINE.match(line), i == len(lines) - 2
        if not m or not m[2] or re.search(r'(?<!\\)"$', m[2]) or re.search(r'"[A-Za-z_]+"\s*:', m[2]):
            continue
        if bool(m[3]) == last or not (last or _NEXT_FIELD.match(lines[i + 1])):
            continue
        text = m[2]
        for left, right in ("“”", "‘’", "''"):
            unpaired = text.count(right) % 2 if left == right else text.count(right) > text.count(left)
            if text.endswith(right) and unpaired:
                text = text[:-1]
                break
        lines[i] = f'{m[1]}{text}"{m[3]}'
    return "\n".join(lines)


def _parse_reply(raw: str) -> dict | None:
    closed = _close_quotes(raw)
    for text in (raw, _escape_inner_quotes(raw), closed, _escape_inner_quotes(closed)):
        try:
            return _first_json_object(text)
        except json.JSONDecodeError:
            continue
    return None


# 正好断在引号后时，分不清是收尾引号还是正文里的引号：句末有标点或是选项代号才算写完
_LOOKS_DONE = re.compile(r"[。！？!?.…”’」』）)]\s*$|^[A-Za-z_]+$")


def _finished_fields(raw: str) -> dict:
    """回答写到输出上限被切断时，取出已经写完的字段；没写完的那个丢弃，不猜。"""
    decoder, done = json.JSONDecoder(), {}
    pos = raw.find("{") + 1
    while pos and (m := re.compile(r'\s*"([A-Za-z_]+)"\s*:\s*').match(raw, pos)):
        try:
            value, end = decoder.raw_decode(raw, m.end())
        except json.JSONDecodeError:
            break
        after = re.compile(r'\s*,(?=\s*(?:"[A-Za-z_]*(?:"\s*(?::|$)|$)|$))').match(raw, end)
        if not after and not raw[end:].strip() and isinstance(value, str) and _LOOKS_DONE.search(value):
            done[m[1]] = value
        if not after:  # 后面不是下一个字段，多半停在没转义的引号上
            break
        done[m[1]] = value
        pos = after.end()
    return done


def parse_cut_reply(raw: str) -> dict:
    return max((_finished_fields(text) for text in (raw, _escape_inner_quotes(raw))), key=len)


def validate_payload(text: str, spec: dict, payload_schema: dict, max_chars: int | None = None) -> tuple[dict | None, str | None, bool]:
    """合格则返回 (payload, None, 引语是否被截断)，否则 (None, 原因, False)。

    模型常在 JSON 外面包一层代码块或多写一句话，所以只取第一个完整的 JSON 对象；
    带推理过程的模型写在开头 <think> 里的内容先去掉（只认开头那一段，答案正文里出现的不动）。
    引语超过 max_chars 时截断，不算不合格。
    没在意（noticed=false）是有效的反应：答案清空、行为记为 none，不重试。
    """
    text = re.sub(r"^\s*<think>.*?</think>", "", text, count=1, flags=re.S)
    try:
        payload = _first_json_object(text)
    except json.JSONDecodeError as e:
        return None, f"不是合法的 JSON：{e.msg}", False
    if not isinstance(payload, dict):
        return None, "不是 JSON 对象", False
    truncated = max_chars is not None and isinstance(payload.get("quote"), str) and len(payload["quote"]) > max_chars
    if truncated:
        payload["quote"] = payload["quote"][:max_chars]
    if payload.get("noticed") is False:
        if isinstance(payload.get("answers"), dict):
            payload["answers"] = {}
    elif isinstance(payload.get("answers"), dict):
        # 依赖前题答案的条件题（_ON_ANSWER）与开放题（max_chars）在未触发/未作答时，
        # 部分模型会输出 null 或空串，先剔除再校验；已命中的属性/危机类必填题不剔除
        cleaned = {}
        for mid, val in payload["answers"].items():
            m = spec["measures"].get(mid)
            if m is not None and ("max_chars" in m or _ON_ANSWER.match(m.get("ask_if", ""))) and (val is None or val == ""):
                continue
            cleaned[mid] = val
        payload["answers"] = cleaned
    for e in Draft202012Validator(payload_schema).iter_errors(payload):
        return None, f"{'/'.join(map(str, e.absolute_path))}: {e.message}", False
    if not payload["noticed"]:
        payload["answers"], payload["behavior"] = {}, "none"
        return payload, None, truncated
    if payload["behavior"] not in spec["behavior_options"]:
        return None, f"behavior={payload['behavior']} 不在选项内", False
    for mid, value in payload["answers"].items():
        m = spec["measures"].get(mid)
        if m is None:
            return None, f"answers 含未问的题目 {mid}", False
        if value == "dk" and m["allow_dk"]:
            continue
        if "min" in m:
            ok = isinstance(value, int) and not isinstance(value, bool) and m["min"] <= value <= m["max"]
        elif "options" in m:
            ok = value in m["options"]
        else:
            ok = isinstance(value, str) and len(value) <= m["max_chars"]
        if not ok:
            return None, f"{mid}={value!r} 不合题目定义", False
    missing = [mid for mid, m in spec["measures"].items() if "max_chars" not in m and "ask_if" not in m and mid not in payload["answers"]]
    if missing:
        return None, f"缺少题目 {missing}", False
    return payload, None, truncated


def load_personas(directory: Path) -> list[dict]:
    directory = Path(directory)
    personas = [
        document
        for path in sorted(directory.glob("*.json"))
        if path.name != "model_assignment.json"
        and isinstance((document := json.loads(path.read_text(encoding="utf-8"))), dict)
        and str(document.get("persona_id", "")).startswith("p_")
    ]
    if not personas:
        raise FileNotFoundError(f"{directory} 下没有人物卡")
    seen = Counter(p["persona_id"] for p in personas)
    duplicated = sorted(pid for pid, n in seen.items() if n > 1)
    if duplicated:
        raise ValueError(f"{directory} 下有重复的 persona_id：{duplicated}")
    return sorted(personas, key=lambda p: p["persona_id"])


def in_order(work, items: list, concurrency: int, on_fail=None) -> list:
    """对每一项做 work，结果按 items 的顺序返回。有一项失败时，还没开始的不再开始，
    已经发出去的等它做完（它的调用已经计费，结果会留在录制里），然后抛出第一个失败。"""
    if concurrency <= 1:
        return [work(item) for item in items]
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        futures = [pool.submit(work, item) for item in items]
        try:
            done, _ = wait(futures, return_when=FIRST_EXCEPTION)
        except BaseException:
            if on_fail is not None:
                on_fail()
            for f in futures:
                f.cancel()
            raise
        errors = [f.exception() for f in done if not f.cancelled() and f.exception() is not None]
        if errors:
            if on_fail is not None:
                on_fail()
            for f in futures:  # 对已开始或已完成的没有影响
                f.cancel()
            errors = [f.exception() for f in futures if f.done() and not f.cancelled() and f.exception() is not None]
            failure = next((error for error in errors if not isinstance(error, Stopped)), errors[0])
            raise failure
        return [f.result() for f in futures]


def run_panel(experiment_path: Path, personas_dir: Path, out_dir: Path, gateway: Gateway, root: Path = ROOT,
              concurrency: int = 1, memory_dir: Path | None = None) -> dict:
    experiment_path, out_dir = Path(experiment_path), Path(out_dir)
    x = _yaml(experiment_path)
    if x["design"]["mode"] != "panel":
        raise ValueError(f"只实现了 panel 模式，实验是 {x['design']['mode']}")
    stimulus_path = root / x["stimulus"]
    if not stimulus_path.is_file():
        raise FileNotFoundError(f"骨架只支持用文件路径引用刺激物：{x['stimulus']}")
    s = _yaml(stimulus_path)
    config_paths = {name: root / "config" / f"{name}.yaml" for name in ("measures", "mbti_behavior_map", "channels", "persona_text")}
    config_paths["response_schema"] = root / "schemas" / "response.schema.json"
    measures_cfg, behavior_cfg, text_cfg = (_yaml(config_paths[name]) for name in ("measures", "mbti_behavior_map", "persona_text"))
    channel_cfg = _yaml(config_paths["channels"])["channels"]
    response_schema = json.loads(config_paths["response_schema"].read_text(encoding="utf-8"))
    templates = {name: load_template(root, name) for name in ("persona_system", "panel_reaction")}
    spec = measure_spec(resolve_pack_measures(measures_cfg, x), measures_cfg["scales"], x["measures"])
    frame_path = root / x["population"]["frame"]
    if not frame_path.is_file():
        raise FileNotFoundError(f"骨架只支持用文件路径引用人群框架：{x['population']['frame']}")
    library = load_personas(personas_dir)
    sample = draw_sample(_yaml(frame_path), library, x["design"]["seed"])
    if not sample["members"]:
        raise ValueError(f"{personas_dir} 下没有人物符合人群框架 {sample['frame_id']} 的任何分群")
    in_sample = {m["persona_id"] for m in sample["members"]}
    personas = [p for p in library if p["persona_id"] in in_sample]
    pool_members = x["models"].get("persona_pool")
    assignments = {}
    if pool_members is not None:
        assignment_path = Path(personas_dir) / "model_assignment.json"
        if not assignment_path.is_file():
            raise ValueError(f"{assignment_path} 不存在；请先运行 mirosim assign-models")
        assignment_doc = json.loads(assignment_path.read_text(encoding="utf-8"))
        if (not isinstance(assignment_doc, dict) or assignment_doc.get("version") != 1
                or not isinstance(assignment_doc.get("assignments"), dict)):
            raise ValueError(f"{assignment_path} 格式无效；请先运行 mirosim assign-models")
        assignments = assignment_doc["assignments"]
        missing = [p["persona_id"] for p in personas if p["persona_id"] not in assignments]
        invalid = [p["persona_id"] for p in personas if assignments.get(p["persona_id"]) not in pool_members]
        if missing or invalid:
            details = []
            if missing:
                details.append(f"缺少分配：{', '.join(sorted(missing))}")
            if invalid:
                details.append(f"member 不在实验池中：{', '.join(sorted(invalid))}")
            raise ValueError(f"{'；'.join(details)}；请先运行 mirosim assign-models")
        available_backends = getattr(gateway, "backends", None)
        if available_backends is None or any(member not in available_backends for member in pool_members):
            raise ValueError("Gateway 后端与实验 persona_pool 不匹配")
    by_id = {v["variant_id"]: v for v in s["variants"]}
    # 安慰剂按其对应版本的属性决定问哪些题，否则两者的提示词会不同，噪声底就不再是噪声
    specs = {vid: applicable_spec(spec, s, by_id.get(v.get("placebo_of"), v) if v["role"] == "placebo" else v)
             for vid, v in by_id.items()}
    variant_ids = x["design"].get("variants") or list(by_id)
    seed, d = x["design"]["seed"], x["design"]

    statuses = {f"run_{x['experiment_id']}_{vid}_r{replicate}_fam1": (vid, replicate, "pending")
                for replicate in range(1, d["replicates"] + 1) for vid in variant_ids}
    lock = manifest.population_lock(personas)

    locked = manifest.locked_sections(experiment=x, root=root, stimulus_path=stimulus_path, frame_path=frame_path, lock=lock,
                                      config_paths=config_paths, prompt_ids=list(templates), gateway=gateway)
    if pool_members is not None:
        locked["inputs"]["persona_model_assignment_hash"] = manifest.sha_json(
            {p["persona_id"]: assignments[p["persona_id"]] for p in personas})

    persona_memories: dict[str, list[dict]] = {}
    persona_priors: dict[str, dict | None] = {}
    if memory_dir is not None and x.get("memory", {}).get("read"):
        store = MemoryStore(memory_dir, root=root)
        base_world = x["population"].get("base_world", BASE_WORLD)
        # 续跑或回放时沿用原清单记录的 fork_seq，保证基准世界之后新增的记忆不破坏旧运行复现
        existing_manifest = out_dir / "manifest.json"
        prior_seq = None
        if existing_manifest.is_file():
            prev_inputs = json.loads(existing_manifest.read_text(encoding="utf-8")).get("inputs", {})
            if prev_inputs.get("memory_base_world") == base_world and isinstance(prev_inputs.get("memory_fork_seq"), int):
                prior_seq = prev_inputs["memory_fork_seq"]
        fork_seq = prior_seq if prior_seq is not None else store.current_seq()
        as_of = str(s["context"]["as_of_date"])
        top_k = int(x["memory"].get("top_k", 5))
        primary_obj = object_key_for_pack(x["pack"], s["stimulus_id"])
        query_objects = [primary_obj]
        for p in personas:
            pid = p["persona_id"]
            persona_memories[pid] = store.retrieve(
                pid, base_world, as_of_date=as_of, query_objects=query_objects,
                query_text=s["title"], top_k=top_k, at_seq=fork_seq,
            )
            att = store.get_attitude(pid, base_world, primary_obj, as_of_date=as_of, at_seq=fork_seq)
            persona_priors[pid] = render_prior_attitude(att)
        locked["inputs"]["memory_base_world"] = base_world
        locked["inputs"]["memory_fork_seq"] = fork_seq
        locked["inputs"]["memory_snapshot_hash"] = manifest.sha_json({
            "memories": {
                pid: [(m["memory_id"], m["occurred_on"], m["content"]) for m in ms]
                for pid, ms in sorted(persona_memories.items())
            },
            "priors": {pid: pr for pid, pr in sorted(persona_priors.items())},
        })

    def write_manifest(created_at: str) -> None:
        m = manifest.build(locked=locked, experiment=x, root=root, gateway=gateway, statuses=statuses, created_at=created_at)
        (out_dir / "manifest.json").write_text(manifest.dump(m), encoding="utf-8")

    # 发任何调用、写任何产物之前先比对：目录里已有的运行若用的是另一套输入，就此停下
    recorded_at = manifest.check_lock(out_dir / "manifest.json", locked)
    created_at = recorded_at or manifest.now()
    # 回放只是用录制重算产物，不发调用：目录里已有的清单是当初那次运行的记录，回放成不成功都不动它
    keep_manifest = gateway.replay and recorded_at is not None
    out_dir.mkdir(parents=True, exist_ok=True)
    if not gateway.replay:
        (out_dir / "personas.lock.json").write_text(manifest.dump(lock), encoding="utf-8")
        write_manifest(created_at)
    def react(run_id: str, vid: str, replicate: int, p: dict) -> dict:
        pid = p["persona_id"]
        exp = exposure(seed, p, replicate, d.get("exposure", "forced"), s["context"].get("channel_plan", []))
        rec = {
            "response_id": f"r_{x['experiment_id']}_{vid}_{replicate}_{pid}", "run_id": run_id,
            "persona_id": pid, "persona_version": p["version"], "variant_id": vid, "replicate": replicate,
            "exposure": exp, "call_id": None, "valid": True, "invalid_reason": None,
        }
        member = assignments.get(pid) if pool_members is not None else None
        if member is not None:
            rec["model_member"] = member
            rec["model_id"] = gateway.backends[member].model_id
        if exp["exposed"]:
            max_chars = hard_params(p, behavior_cfg)["max_chars"]
            system = system_prompt(templates["persona_system"], p, behavior_cfg, text_cfg, s["context"]["as_of_date"])
            user = user_prompt(
                templates["panel_reaction"], s, by_id[vid], exp["channel"], channel_cfg, specs[vid], max_chars,
                memories=persona_memories.get(pid), prior_attitude=persona_priors.get(pid),
            )
            reason = None
            for attempt in range(MAX_ATTEMPTS):
                retry = f"\n\n你上一次的输出不合格：{reason}。请重新只输出一个 JSON 对象。" if attempt else ""
                call_kwargs = dict(
                    system=system, user=user + retry, purpose="persona", run_id=run_id, ordinal=attempt,
                    seed=int(u01(seed, "call", run_id, pid, attempt) * 2**32), spec=specs[vid])
                if member is not None:
                    call_kwargs["member"] = member
                result = gateway.call(**call_kwargs)
                payload, reason, truncated = validate_payload(result.text, specs[vid], response_schema["properties"]["payload"], max_chars)
                rec["call_id"] = "c_" + result.call_key[:16]
                if payload is not None:
                    break
            rec["valid"], rec["invalid_reason"] = payload is not None, reason
            if payload is not None:
                rec["payload"] = payload
                if truncated:
                    rec["truncated"] = True
        return rec

    responses = []
    try:
        for run_id, (vid, replicate, _) in list(statuses.items()):
            statuses[run_id] = (vid, replicate, "running")
            # 一格之内各人并发；结果按人物顺序收，产物与串行时逐字节相同
            responses += in_order(lambda p: react(run_id, vid, replicate, p), personas, concurrency, on_fail=gateway.stop)
            statuses[run_id] = (vid, replicate, "done")
    except BaseException:  # 中断时把跑到一半的那一格记成 partial，再把异常交回去
        statuses.update({k: (v[0], v[1], "partial") for k, v in statuses.items() if v[2] == "running"})
        if not gateway.replay:
            write_manifest(created_at)
        raise

    with (out_dir / "responses.jsonl").open("w", encoding="utf-8") as f:
        for rec in responses:
            f.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
    with (out_dir / "sample.jsonl").open("w", encoding="utf-8") as f:
        for m in sample["members"]:
            f.write(json.dumps(m, ensure_ascii=False, sort_keys=True) + "\n")
    summary = {
        "notice": NOTICE,
        "experiment_id": x["experiment_id"],
        **({"model_id": gateway.backend.model_id} if pool_members is None else {}),
        "seed": seed,
        # 与清单同一份、运行开头算出的 hash：两个文件对“用了哪一版输入”不会有两种说法
        "inputs": {**locked["inputs"], "prompts": {p["id"]: p["hash"] for p in locked["prompts"]}},
        "personas": {p["persona_id"]: p["version"] for p in personas},
        "variants": variant_ids,
        "replicates": d["replicates"],
        "model_families_run": 1,
        "sample": {k: v for k, v in sample.items() if k != "members"},
        "responses": len(responses),
        "exposed": sum(r["exposure"]["exposed"] for r in responses),
        "invalid": sum(not r["valid"] for r in responses),
        "truncated": sum(r.get("truncated", False) for r in responses),
    }
    if pool_members is not None:
        member_counts = Counter(assignments[p["persona_id"]] for p in personas)
        summary["models"] = {
            member: {
                "model_id": gateway.backends[member].model_id,
                "personas": member_counts[member],
            }
            for member in sorted(member_counts)
        }
        summary["model_families_run"] = len(member_counts)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    if not keep_manifest:  # 回放到一个只有录制的目录：成功后补写清单
        (out_dir / "personas.lock.json").write_text(manifest.dump(lock), encoding="utf-8")
        write_manifest(created_at)
    return summary
