"""按效度等级裁剪的 Markdown 报告生成器（docs/05 §5、docs/07 §6）。

合规与裁剪硬规则：
- 首尾固定包含 SIMULATION_NOTICE_v1；
- 首页列出当前 validity_level 与实验配置中的 forbidden_claims；
- L0 不输出版本排序表，只输出质检结果、分布与代表性原话；
- L1 及以下所有对比数值旁注明「仅供版本比较，非现实预测值」，区间旁注明「反映人物抽样与模型采样波动，不是对真实人群的推断区间」；
- 每条引语均带人物编号与「模拟人物」标记。
"""
from __future__ import annotations

from mirosim import NOTICE
from mirosim.analysis.quality import assess_panel
from mirosim.analysis.themes import assess_propagation_drift, code_responses
from mirosim.core.attitude import resolve_pack_measures

VALIDITY_LEVELS = ("L0", "L1", "L2", "L3")
CI_NOTE = "区间反映人物抽样与模型采样带来的波动，不是对真实人群的推断区间。"
NON_PREDICTIVE_NOTE = "仅供版本比较，非现实预测值。"


def _fmt_pct(val: float | None) -> str:
    return "—" if val is None else f"{val * 100:.1f}%"


def _fmt_ci(ci: list[float] | None) -> str:
    return "—" if ci is None else f"[{ci[0]:+.4f}, {ci[1]:+.4f}]"


def _fmt_diff(diff: float | None) -> str:
    return "—" if diff is None else f"{diff:+.4f}"


def _pick_quotes(responses: list[dict], variant_id: str, seg_by_pid: dict[str, str], limit: int) -> list[dict]:
    """每个版本优先从不同分群各取一条有效非空原话，顺序确定。"""
    eligible = [
        r for r in responses
        if r["variant_id"] == variant_id and r.get("valid") and r.get("payload", {}).get("noticed")
        and (r.get("payload", {}).get("quote") or "").strip()
    ]
    eligible.sort(key=lambda r: (r["replicate"], r["persona_id"]))
    picked: list[dict] = []
    seen_seg: set[str] = set()
    seen_pid: set[str] = set()
    for r in eligible:
        seg = seg_by_pid.get(r["persona_id"], "unknown")
        if seg not in seen_seg and r["persona_id"] not in seen_pid:
            picked.append(r)
            seen_seg.add(seg)
            seen_pid.add(r["persona_id"])
            if len(picked) >= limit:
                return picked
    for r in eligible:
        if r["persona_id"] not in seen_pid:
            picked.append(r)
            seen_pid.add(r["persona_id"])
            if len(picked) >= limit:
                break
    return picked


def render_markdown_report(
    experiment: dict,
    stimulus: dict,
    summary: dict,
    responses: list[dict],
    sample_members: list[dict],
    measures_cfg: dict,
    *,
    primary_measure: str,
    validity_level: str = "L0",
    n_boot: int = 1000,
    quotes_per_variant: int = 2,
    codebook: list[dict] | None = None,
    causal_events: list[dict] | None = None,
) -> tuple[str, dict]:
    """返回 (markdown_text, quality_dict)。"""
    if validity_level not in VALIDITY_LEVELS:
        raise ValueError(f"validity_level 必须是 {VALIDITY_LEVELS} 之一，收到：{validity_level}")

    quality = assess_panel(
        responses,
        stimulus,
        sample_members,
        measures_cfg,
        pack=experiment["pack"],
        primary_measure=primary_measure,
        seed=experiment["design"]["seed"],
        n_boot=n_boot,
        pack_cfg=resolve_pack_measures(measures_cfg, experiment),
    )
    seg_by_pid = {m["persona_id"]: m["segment_id"] for m in sample_members}
    labels = {v["variant_id"]: v["label"] for v in stimulus["variants"]}

    lines: list[str] = [
        f"# 模拟推演报告：{stimulus['title']}",
        "",
        f"> **模拟声明**：{NOTICE}",
        "",
        f"- **实验编号**：`{experiment['experiment_id']}`（场景包：`{experiment['pack']}`）",
        f"- **评估问题**：{experiment['question']}",
        f"- **效度等级**：`{validity_level}`",
        f"- **主比较指标**：`{primary_measure}`",
        f"- **总体有效样本量（n_eff）**：{quality['overall_n_eff']:.1f}",
    ]
    if "model_id" in summary:
        lines.append(f"- **模型**：`{summary['model_id']}`")
    elif "models" in summary:
        model_list = "、".join(f"`{m}` ({info['model_id']})" for m, info in sorted(summary["models"].items()))
        lines.append(f"- **模型池**：{model_list}")

    forbidden = experiment.get("forbidden_claims") or []
    if forbidden:
        lines.extend(["", "## 禁止作出的宣称", ""])
        for claim in forbidden:
            lines.append(f"- {claim}")

    c, rt = quality["counts"], quality["rates"]
    lines.extend([
        "",
        "## 质检摘要",
        "",
        "| 指标 | 数值 | 分母 |",
        "|---|---:|---|",
        f"| 曝光率 | {_fmt_pct(rt['exposure_rate'])} ({c['exposed']}/{c['total']}) | 全体反应格 |",
        f"| 注意到比例 | {_fmt_pct(rt['notice_rate'])} ({c['noticed']}/{c['exposed']}) | 被曝光者 |",
        f"| 有效率 | {_fmt_pct(rt['valid_rate'])} ({c['valid']}/{c['exposed']}) | 被曝光者 |",
        f"| 引语截断率 | {_fmt_pct(rt['truncation_rate'])} ({c['truncated']}/{c['valid']}) | 有效反应 |",
    ])
    if quality["placebo_gate"]["noise_bound"] is not None:
        lines.append(f"| 安慰剂噪声底上界 | {quality['placebo_gate']['noise_bound']:.4f} | 配对人物（主指标） |")
    if quality["negative_control_gate"] is not None:
        status = "通过" if quality["negative_control_gate"]["passed"] else "未通过"
        lines.append(f"| 负对照闸门 | {status} | 候选 vs 负对照 |")

    if quality["warnings"]:
        lines.extend(["", "**质检警示**", ""])
        for w in quality["warnings"]:
            lines.append(f"- {w}")

    if quality["concentration"]:
        lines.extend([
            "",
            "## 立场与行为分布集中度",
            "",
            "| 字段 | 有效数 | 最高选项 | 最高占比 | 归一化熵 | 状态 |",
            "|---|---:|---|---:|---:|---|",
        ])
        for field, info in quality["concentration"].items():
            flag = "偏集中" if info["flagged"] else "正常"
            lines.append(
                f"| `{field}` | {info['n']} | `{info['top_value']}` | {_fmt_pct(info['top_share'])} | {info['entropy_norm']:.3f} | {flag} |"
            )

    gate_blockers: list[str] = []
    if quality["placebo_gate"]["missing_noise_floor"]:
        gate_blockers.append("安慰剂无有效配对，未能测出噪声底")
    if quality["negative_control_gate"] is not None and not quality["negative_control_gate"]["passed"]:
        gate_blockers.append("负对照闸门未通过")
    if quality["replicate_stability"] is not None and not quality["replicate_stability"]["rank_consistent"]:
        gate_blockers.append("重复间版本排序不一致")

    lines.extend(["", "## 版本比较", ""])
    if validity_level == "L0":
        lines.append("当前效度等级为 `L0`，按规范不输出版本排序表；仅用于定性排查理由、顾虑与质检问题。")
    elif gate_blockers:
        lines.append(f"质检闸门未通过（{'；'.join(gate_blockers)}），按规范不输出版本排序表，请先排查质检警示。")
    else:
        if validity_level == "L1":
            lines.append(f"说明：{NON_PREDICTIVE_NOTE}{CI_NOTE}")
        else:
            lines.append(f"说明：{CI_NOTE}")
        lines.extend([
            "",
            f"基线版本：`{quality['contrast']['baseline']}`（{labels.get(quality['contrast']['baseline'], '')}）",
            "",
            "| 版本 | 标签 | 配对差（vs 基线） | 95% 区间 | 判定 |",
            "|---|---|---:|---|---|",
        ])
        ordered = sorted(
            quality["placebo_gate"]["effects"],
            key=lambda e: (-(e["mean_diff"] if e["mean_diff"] is not None else -1e9), e["variant"]),
        )
        for e in ordered:
            verdict = "有差别" if e["distinguishable"] else "无法区分"
            lines.append(
                f"| `{e['variant']}` | {labels.get(e['variant'], '')} | {_fmt_diff(e['mean_diff'])} | {_fmt_ci(e['ci95'])} | {verdict} |"
            )

        ma = quality["model_agreement"]
        if ma is not None:
            lines.extend(["", "### 多模型对照", ""])
            if not ma["consistent"]:
                lines.append("> **结论依赖于模型**：不同模型给出的版本排序不一致，以下并列展示。")
                lines.append("")
            lines.extend(["| 模型成员 | 排序（高到低） |", "|---|---|"])
            for mm, rk in ma["rankings"].items():
                lines.append(f"| `{mm}` | {' > '.join(rk) if rk else '—'} |")

    themes_res = code_responses(responses, experiment["pack"], codebook=codebook)
    overall_themes = themes_res["overall"]
    if overall_themes["n_items"] > 0:
        lines.extend([
            "",
            "## 主要理由与主题分布（带证据回查）",
            "",
            "| 主题 | 命中数 | 占比 | 代表性原文证据 |",
            "|---|---:|---:|---|",
        ])
        for th in overall_themes["themes"][:8]:
            ev_txt = "—"
            if th["evidences"]:
                ev = th["evidences"][0]
                snippet = ev["evidence"].replace("\n", " ").replace("|", "/")
                ev_txt = f"[模拟人物 `{ev['persona_id']}` / `{ev['item_id']}`] 「{snippet}」"
            lines.append(f"| {th['label']} (`{th['theme_id']}`) | {th['count']} | {_fmt_pct(th['rate'])} | {ev_txt} |")
        for w in overall_themes["warnings"]:
            lines.append("")
            lines.append(f"- 主题编码警示：{w}")

    if causal_events:
        drift = assess_propagation_drift(stimulus, causal_events)
        if drift["total_share_edges"] > 0:
            lines.extend([
                "",
                "## 传播说法变形摘要",
                "",
                "| 版本 | 转述条数 | 变形条数 | 变形率 | 代表性变形原话 |",
                "|---|---:|---:|---:|---|",
            ])
            for vid, info in drift["by_variant"].items():
                ex_txt = "—"
                for st in info["steps"]:
                    if st["examples"]:
                        ex = st["examples"][0]
                        sh = ex["share_text"].replace("\n", " ").replace("|", "/")
                        ex_txt = f"[第{st['step']}步 模拟人物 `{ex['from_persona_id']}` / `{ex['event_id']}`] 「{sh}」"
                        break
                lines.append(
                    f"| `{vid}` | {info['total_shares']} | {info['total_drifted']} | {_fmt_pct(info['overall_drift_rate'])} | {ex_txt} |"
                )

    lines.extend(["", "## 代表性原话", ""])
    for v in stimulus["variants"]:
        vid = v["variant_id"]
        quotes = _pick_quotes(responses, vid, seg_by_pid, quotes_per_variant)
        if not quotes:
            continue
        lines.append(f"### `{vid}` — {v['label']}")
        lines.append("")
        for r in quotes:
            seg = seg_by_pid.get(r["persona_id"], "unknown")
            quote = r["payload"]["quote"].replace("\n", " ").strip()
            lines.append(f"- [模拟人物 `{r['persona_id']}` | 分群 `{seg}`] 「{quote}」")
        lines.append("")

    lines.extend(["---", "", f"**模拟声明**：{NOTICE}", ""])
    return "\n".join(lines), quality
