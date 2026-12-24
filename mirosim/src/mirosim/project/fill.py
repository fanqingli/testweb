"""按抽样框分群补库：默认只规划；生成与名单替换分别授权。"""
from __future__ import annotations

import hashlib
import json
import tempfile
from datetime import date
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from mirosim import NOTICE, ROOT
from mirosim.core.gateway import Gateway
from mirosim.core.openai_backend import from_tier
from mirosim.core.rng import u01
from mirosim.engines.panel import load_personas
from mirosim.experiment.invitation import build_roster
from mirosim.experiment.model_pool import assign_models, paused_personas
from mirosim.experiment.sampling import draw_sample
from mirosim.persona.factory import draw_skeletons, write_personas
from mirosim.project.archive import prior_history
from mirosim.project.workspace import ProjectWorkspace


def _targets(sample: dict, limit: int | None) -> dict:
    if limit is None or limit >= sample["shortfall"]:
        return {s["segment_id"]: s["n_target"] for s in sample["segments"]}
    targets = {s["segment_id"]: s["n_sampled"] for s in sample["segments"]}
    remaining = limit
    while remaining:
        active = [s for s in sample["segments"] if targets[s["segment_id"]] < s["n_target"]]
        quota = max(1, remaining // len(active))
        for s in active:
            sid = s["segment_id"]
            added = min(quota, remaining, s["n_target"] - targets[sid])
            targets[sid] += added
            remaining -= added
    return targets


def _write_json(path: Path, data: dict, *, replace: bool = False):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        json.dump(data, f, ensure_ascii=False, indent=2)
    try:
        if replace:
            tmp.replace(path)
        else:
            path.hardlink_to(tmp)
    finally:
        tmp.unlink(missing_ok=True)


def fill_gaps(ws: ProjectWorkspace, library: Path, frame: dict, *, apply: bool = False,
              refresh: bool = False, limit: int | None = None, seed: int = 42,
              tier: str | None = None, max_calls: int | None = None,
              models: Path = ROOT / "config/model_tiers.yaml") -> dict:
    if limit is not None and limit < 1:
        raise ValueError("--limit 必须为正整数")
    if not library.is_dir():
        raise ValueError("请先创建或指定已有的人物库目录")
    schema = json.loads((ROOT / "schemas/population_frame.schema.json").read_text(encoding="utf-8"))
    # 补人也支持单分群的局部框架，不要求整体抽样报告的元数据。
    schema["required"] = ["frame_id", "segments"]
    segments = schema["properties"]["segments"]
    segments["minItems"] = 1
    segments["items"]["required"].remove("label")
    segments["items"]["properties"]["n"]["minimum"] = 0
    schema["properties"]["mbti_prior"]["required"] = ["mode"]
    error = next(Draft202012Validator(schema).iter_errors(frame), None)
    if error:
        raise ValueError(f"人群框架 {error.json_path} 无效：{error.message}")
    if any(type(s["n"]) is not int or not s["segment_id"].strip() for s in frame["segments"]):
        raise ValueError("分群编号不能为空，且 n 必须为非负整数")
    if not any(s["n"] for s in frame["segments"]):
        raise ValueError("人群框架至少需要一个正配额分群")
    try:
        people = load_personas(library)
    except FileNotFoundError:
        people = []
    assignment_path = library / "model_assignment.json"
    previous = {}
    has_pool = assignment_path.is_file()
    if has_pool:
        doc = json.loads(assignment_path.read_text(encoding="utf-8"))
        if doc.get("version") != 1 or not isinstance(doc.get("assignments"), dict):
            raise ValueError("model_assignment.json 格式无效")
        previous = doc["assignments"]
    paused = paused_personas(previous, models)
    sample = draw_sample(frame, [p for p in people if p["persona_id"] not in paused], seed)
    targets = _targets(sample, limit)
    count = sum(targets.values()) - sample["n_sampled"]
    result = dict(notice=NOTICE, frame_id=frame["frame_id"], dry_run=not apply,
                  segments=sample["segments"], shortfall=sample["shortfall"], planned=count,
                  call_upper_bound=2 * count, live_calls=0, roster_refreshed=False)
    for s in sample["segments"]:
        s["planned"] = targets[s["segment_id"]] - s["n_sampled"]
    if not apply:
        return result
    if count and (not tier or not max_calls or max_calls < count * 2):
        raise ValueError(f"补人需明确 --tier 和 --max-calls 至少 {2 * count}（含一次重试），可降低 --limit")
    history = prior_history(ws)
    if count:
        config = yaml.safe_load(models.read_text(encoding="utf-8"))
        if has_pool:
            pool = config.get("persona_pool") or []
            members = [m["member"] for m in pool]
            weights = {m["member"]: m.get("weight", 1) for m in pool}
            if not members:
                raise ValueError("请提供与现有人物模型分配一致的 persona_pool")
            assign_models([], frame, members, previous, seed, weights=weights)
        batch = dict(frame, segments=[dict(s, n=targets[s["segment_id"]]) for s in frame["segments"]])
        behavior = yaml.safe_load((ROOT / "config/mbti_behavior_map.yaml").read_text(encoding="utf-8"))
        shifts = yaml.safe_load((ROOT / "config/region_trait_shift.yaml").read_text(encoding="utf-8"))
        # 分批从第零号骨架开始抽，已入库人数变化后要换一组确定性抽签。
        batch_seed = int(u01(seed, "fill", frame["frame_id"], sample["n_sampled"]) * 2**53)
        skeletons = draw_skeletons(batch, people, behavior, batch_seed,
                                   region_shifts=shifts.get("shifts", []), paused_ids=paused)
        # Only the writer's second attempt is budgeted, not transport retries.
        backend = from_tier(config, tier, max_retries=0)
        params = getattr(backend, "key_params", {})
        batch_key = [frame, skeletons, tier, backend.model_id, params]
        batch_id = hashlib.sha256(json.dumps(batch_key, sort_keys=True).encode()).hexdigest()[:20]
        gateway = Gateway(backend, ws.root / "fill" / batch_id / "recording.jsonl",
                          params=params, max_calls=max_calls)
        cards, failures = write_personas(skeletons, gateway, library=people, frame=frame,
                                         created_at=date.today().isoformat(), concurrency=1)
        for card in cards:
            _write_json(library / f"{card['persona_id']}.json", card)
        people.extend(cards)
        if cards and has_pool:
            previous.update(assign_models(people, frame, members, previous, seed, weights=weights))
            _write_json(assignment_path, doc, replace=True)
        result.update(accepted=len(cards), failures=failures, live_calls=gateway.live_calls)
    result["remaining"] = draw_sample(frame, [p for p in people if p["persona_id"] not in paused], seed)["shortfall"]
    if refresh and not result["remaining"]:
        roster = build_roster(people, topic=ws.title, frame=frame, seed=seed, personas_dir=library,
                              history_paths=history, model_assignments=previous, paused_ids=paused)
        ws.save_roster(roster)
        result["roster_refreshed"] = True
    return result
