"""通用态度规范（docs/08 §2）。

支持四种态度形态，替代原先写死的 4 档政策立场：
- stance_enum: 离散立场枚举（默认 support / conditional / oppose / indifferent）
- choice_among_options: 多选一（如产品概念、候选名称）
- numeric_threshold: 数值阈值（如最高可接受价位、愿意分摊金额）
- likert_scale: 整数有序量表（如 1..5 或 -2..2）
"""
from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field
from statistics import median
from typing import Any

DEFAULT_STANCE_OPTIONS = ("support", "conditional", "oppose", "indifferent")
DEFAULT_STANCE_LABELS = {
    "support": "支持",
    "conditional": "有条件支持",
    "oppose": "反对",
    "indifferent": "无所谓/观望",
}
DEFAULT_STANCE_SCORES = {
    "oppose": -2.0,
    "indifferent": 0.0,
    "conditional": 0.7,
    "support": 2.0,
}

ATTITUDE_KINDS = ("stance_enum", "choice_among_options", "numeric_threshold", "likert_scale")


@dataclass(frozen=True)
class AttitudeSpec:
    kind: str = "stance_enum"
    options: tuple[str, ...] = DEFAULT_STANCE_OPTIONS
    labels: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_STANCE_LABELS))
    scores: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_STANCE_SCORES))
    min_value: float | None = None
    max_value: float | None = None
    unit: str = ""
    condition_options: tuple[str, ...] = ("conditional",)

    @classmethod
    def default_policy(cls) -> AttitudeSpec:
        return cls()

    @classmethod
    def from_config(cls, cfg: dict[str, Any] | None) -> AttitudeSpec:
        if not cfg:
            return cls.default_policy()
        kind = str(cfg.get("kind") or "stance_enum")
        if kind not in ATTITUDE_KINDS:
            raise ValueError(f"不支持的态度类型：{kind}（可选：{', '.join(ATTITUDE_KINDS)}）")

        if kind in ("stance_enum", "choice_among_options"):
            raw_opts = cfg.get("options")
            if not isinstance(raw_opts, list) or len(raw_opts) < 2:
                raise ValueError(f"{kind} 必须提供至少 2 个 options")
            options = tuple(str(o) for o in raw_opts)
            if len(set(options)) != len(options):
                raise ValueError(f"{kind} 的 options 不能重复")
            raw_labels = cfg.get("labels") or {}
            labels = {o: str(raw_labels.get(o, o)) for o in options}
            raw_scores = cfg.get("scores") or {}
            scores: dict[str, float] = {}
            for k, v in raw_scores.items():
                if k in options:
                    scores[k] = float(v)
            raw_cond = cfg.get("condition_options")
            if raw_cond is None:
                cond_opts = ("conditional",) if "conditional" in options else ()
            else:
                cond_opts = tuple(str(c) for c in raw_cond if str(c) in options)
            return cls(
                kind=kind,
                options=options,
                labels=labels,
                scores=scores,
                condition_options=cond_opts,
            )

        min_v = cfg.get("min")
        max_v = cfg.get("max")
        if min_v is None or max_v is None:
            raise ValueError(f"{kind} 必须提供 min 和 max")
        min_f, max_f = float(min_v), float(max_v)
        if not (math.isfinite(min_f) and math.isfinite(max_f)) or min_f >= max_f:
            raise ValueError(f"{kind} 的 min 必须小于 max（收到 min={min_v}, max={max_v}）")
        if kind == "likert_scale" and (int(min_f) != min_f or int(max_f) != max_f):
            raise ValueError("likert_scale 的 min 和 max 必须为整数")
        raw_labels = {str(k): str(v) for k, v in (cfg.get("labels") or {}).items()}
        return cls(
            kind=kind,
            options=(),
            labels=raw_labels,
            scores={},
            min_value=min_f,
            max_value=max_f,
            unit=str(cfg.get("unit") or ""),
            condition_options=(),
        )

    @property
    def is_discrete(self) -> bool:
        return self.kind in ("stance_enum", "choice_among_options")

    def validate(self, value: Any) -> tuple[Any, str | None]:
        if self.is_discrete:
            if not isinstance(value, str) or value not in self.options:
                return None, f"非法态度值: {value!r}（允许：{', '.join(self.options)}）"
            return value, None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None, f"态度值必须为数值：{value!r}"
        val_f = float(value)
        if not math.isfinite(val_f):
            return None, f"态度值必须为有限数值：{value!r}"
        assert self.min_value is not None and self.max_value is not None
        if val_f < self.min_value or val_f > self.max_value:
            return None, f"态度值 {value} 超出范围 [{self.min_value}, {self.max_value}]"
        if self.kind == "likert_scale":
            if int(val_f) != val_f:
                return None, f"likert_scale 态度值必须为整数：{value!r}"
            return int(val_f), None
        return round(val_f, 4), None

    def label_of(self, value: Any) -> str:
        return self.labels.get(str(value), str(value))

    def prompt_format(self) -> str:
        if self.is_discrete:
            return " | ".join(self.options)
        assert self.min_value is not None and self.max_value is not None
        if self.kind == "likert_scale":
            return f"{int(self.min_value)}..{int(self.max_value)} 的整数"
        unit_suffix = f"（单位：{self.unit}）" if self.unit else ""
        return f"{self.min_value}..{self.max_value} 的数值{unit_suffix}"

    def condition_hint(self) -> str:
        if self.condition_options == ("conditional",):
            return "如果是 conditional，条件是什么"
        if self.condition_options:
            joined = " 或 ".join(self.condition_options)
            return f"如果是 {joined}，条件是什么"
        return "如果有附加条件请写明，否则填 null"

    def distance(self, prev_val: Any, curr_val: Any) -> float:
        """计算两轮态度变动幅度，归一到与原有 0..4 量纲可比的尺度。"""
        if prev_val == curr_val:
            return 0.0
        if self.is_discrete:
            if prev_val in self.scores and curr_val in self.scores:
                return abs(self.scores[curr_val] - self.scores[prev_val])
            # 无序多选一时，改变选择记为 2.0 步长
            return 2.0
        assert self.min_value is not None and self.max_value is not None
        span = self.max_value - self.min_value
        if span <= 0:
            return 0.0
        return abs(float(curr_val) - float(prev_val)) / span * 4.0

    def is_different(self, public_val: Any, private_val: Any) -> bool:
        if self.kind == "numeric_threshold":
            assert self.min_value is not None and self.max_value is not None
            tol = max(1e-6, (self.max_value - self.min_value) * 0.02)
            return abs(float(public_val) - float(private_val)) > tol
        return public_val != private_val

    def normalized_entropy(self, values: list[Any]) -> float:
        if len(values) <= 1:
            return 0.0
        if self.is_discrete:
            counts = Counter(values)
            total = len(values)
            h = -sum((c / total) * math.log(c / total) for c in counts.values() if c > 0)
            max_h = math.log(len(self.options))
            val = round(h / max_h, 4) if max_h > 0 else 0.0
            return 0.0 if val == 0 else val
        assert self.min_value is not None and self.max_value is not None
        span = self.max_value - self.min_value
        if span <= 0:
            return 0.0
        nums = [float(v) for v in values]
        mean_v = sum(nums) / len(nums)
        std_v = math.sqrt(sum((x - mean_v) ** 2 for x in nums) / len(nums))
        # 以最大可能标准差 span/2 归一化到 [0, 1]
        val = round(min(1.0, std_v / (span / 2.0)), 4)
        return 0.0 if val == 0 else val

    def majority_hint(self, public_values: list[Any]) -> str | None:
        if not public_values:
            return None
        if self.is_discrete:
            counts = Counter(public_values)
            top_val, top_n = counts.most_common(1)[0]
            if top_n * 2 > len(public_values):
                return f"听下来，场上多数人目前倾向于「{self.label_of(top_val)}」。"
            return "听下来，场上看法比较分散，还没有形成明显多数。"
        nums = [float(v) for v in public_values]
        med = round(median(nums), 2)
        unit_suffix = self.unit
        return f"听下来，场上已表态的人给出的中位值大约在 {med}{unit_suffix} 左右。"

    def room_hint(self, public_values: list[Any], attendees: int, earlier: list[Any] = ()) -> str | None:
        """在场多少人、几人表过态、各持什么立场；每人只取一次，earlier 为只对旧版方案表过态的人。"""
        def tally(values: list[Any]) -> str:
            if self.is_discrete:
                return "，".join(f"{self.label_of(v)} {n} 人" for v, n in Counter(values).most_common())
            return f"中位值约 {round(median(float(v) for v in values), 2)}{self.unit}"

        if not public_values and not earlier:
            return None
        if not earlier:
            return f"在场 {attendees} 人，{len(public_values)} 人当众表过态：{tally(public_values)}。"
        now = f"{len(public_values)} 人对现行方案当众表过态：{tally(public_values)}" if public_values else "还没有人对现行方案当众表态"
        return f"在场 {attendees} 人，{now}；另有 {len(earlier)} 人只对修订前的方案表过态：{tally(earlier)}。"

    def summarize(self, values: list[Any]) -> dict[str, Any]:
        if not values:
            return {}
        if self.is_discrete:
            return dict(sorted(Counter(str(v) for v in values).items()))
        nums = [float(v) for v in values]
        return {
            "count": len(nums),
            "mean": round(sum(nums) / len(nums), 4),
            "median": round(median(nums), 4),
            "min": round(min(nums), 4),
            "max": round(max(nums), 4),
        }

    def default_mock_value(self, leaning: str) -> Any:
        if self.kind == "stance_enum" and set(self.options) == set(DEFAULT_STANCE_OPTIONS):
            return {
                "supportive": "support",
                "skeptical": "oppose",
                "neutral": "conditional",
                "indifferent": "indifferent",
            }.get(leaning, "conditional")
        if self.is_discrete:
            idx_map = {
                "supportive": 0,
                "neutral": min(1, len(self.options) - 1),
                "skeptical": len(self.options) - 1,
                "indifferent": len(self.options) - 1,
            }
            return self.options[idx_map.get(leaning, 0)]
        assert self.min_value is not None and self.max_value is not None
        frac = {"supportive": 0.8, "neutral": 0.5, "skeptical": 0.2, "indifferent": 0.5}.get(leaning, 0.5)
        raw = self.min_value + (self.max_value - self.min_value) * frac
        return int(round(raw)) if self.kind == "likert_scale" else round(raw, 2)


def resolve_pack_measures(measures_cfg: dict[str, Any], experiment_cfg: dict[str, Any]) -> dict[str, Any]:
    """解析实验所用场景包的量表与行为定义，支持内置模板与实验内 custom_measures。"""
    pack = experiment_cfg["pack"]
    base = measures_cfg.get(pack)
    custom = experiment_cfg.get("custom_measures")
    if base is None and custom is None:
        raise ValueError(f"未知场景包 {pack!r}：未在 config/measures.yaml 中定义，也未提供 custom_measures")
    if custom is None:
        return base
    merged_measures = dict((base or {}).get("measures") or {})
    merged_measures.update(custom.get("measures") or {})
    base_beh = dict(((base or {}).get("behavior") or {}).get("options") or {})
    custom_beh_cfg = custom.get("behavior") or {}
    custom_beh = dict(custom_beh_cfg.get("options") or {})
    merged_beh = {**base_beh, **custom_beh}
    if "none" not in merged_beh:
        merged_beh["none"] = "什么都不做"
    behavior_out: dict[str, Any] = {"options": merged_beh}
    stage_map = dict(((base or {}).get("behavior") or {}).get("stage_map") or {})
    stage_map.update(custom_beh_cfg.get("stage_map") or {})
    if stage_map:
        behavior_out["stage_map"] = stage_map
    return {"measures": merged_measures, "behavior": behavior_out}
