"""项目内部审计：只引用全场公开发言，私下状态仅汇总。"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from mirosim import NOTICE
from mirosim.project.participation import left
from mirosim.project.provenance import SOURCE_LABELS, event_source
from mirosim.project.session_engine import compute_three_layer_outcome, is_open_speech
from mirosim.project.workspace import ProjectWorkspace


def _text(value) -> str:
    return re.sub(r"([\\`*\[\]<>|!~#])", r"\\\1", " ".join(str(value).splitlines()))


def _summary(data: dict) -> str:
    return _text(json.dumps(data, ensure_ascii=False)) if data else "暂无记录"


def _left_line(events, names) -> list[str]:
    pids = left(events)
    return [f"- 主动离开（之后不再调用）：{_text('、'.join(names.get(p) or p for p in pids))}。"] if pids else []


def project_report(ws: ProjectWorkspace, branch: str = "main") -> str:
    events = ws.branch_events(branch)
    result = compute_three_layer_outcome(ws, branch_id=branch)
    private, action = result["private_outcome"], result["action_outcome"]
    version = result["proposal_version"]
    coverage = result["coverage"]
    prov = result["provenance"]
    sources = "、".join(f"{SOURCE_LABELS[k]} {n} 条" for k, n in prov["sources"].items())
    roster = ws.load_roster() or {}
    audit = roster.get("audit") or {}
    names = {m["persona_id"]: m.get("name") for m in roster.get("members", [])}
    groups = defaultdict(Counter)
    evidence = []
    decisions = []
    for e in events:
        payload = e.get("public_payload") or {}
        if e["event_type"] == "decision" and e["visibility"] == "public":
            decisions.append(f"- {_text(e['event_id'])} · {_text(e['proposal_version'])}："
                             f"{_summary(payload.get('resolution'))}")
        if not is_open_speech(e) or not payload.get("speech"):
            continue
        pid = e["actor_id"]
        groups[e["session_id"], e["round"], e["proposal_version"]][payload.get("speech_act")] += 1
        flag = "（录制已截断）" if payload.get("speech_truncated") else ""
        evidence.append(
            f"- {_text(e['event_id'])} · {_text(e['session_id'])} 第 {e['round']} 轮 · "
            f"{_text(e['proposal_version'])} · {_text(names.get(pid) or pid)}（{_text(pid)}）"
            f" · {SOURCE_LABELS[event_source(e)]}：{_text(payload['speech'])}{flag}"
        )

    lines = [
        f"# {_text(ws.title)}｜内部推演审计", "",
        f"> {NOTICE} · 未经现实数据校准。仅用于定性探索与过程对比，不代表现实支持率、"
        "销量或政策效果。Mock 数据仅用于验证流程。含私下汇总，请勿对外发布。", "",
        f"项目：{_text(ws.project_id)} · 分支：{_text(branch)} · 事件：{len(events)} 条 · "
        f"无效回合：{sum(e['event_type'] == 'invalid_turn' for e in events)}", "",
        f"当前邀请名单（非历史快照，不作统计分母）：{_text(audit.get('sampling_basis_note') or '未标明抽样依据')} "
        f"人数：{roster.get('invited_n', '未知')}。",
        *[f"- {_text(w['message'])}" for w in audit.get("warnings", [])],
        "", "## 数据来源", "",
        f"本分支人物回答和 AI 主持人：{sources or '暂无'}。" + (f"模型：{_summary(prov['models'])}。" if prov["models"] else ""),
        *(["- **来源不一致：Mock、真实模型或未标明来源的回答混在一起，下方汇总不能当作同一次推演解读。**"]
          if prov["mixed_sources"] else []),
        *([f"- **人物卡中途改过：{_text('、'.join(prov['changed_personas']))}，前后回答不是同一版人物。**"]
          if prov["changed_personas"] else []),
        "", "## 方案版本", "",
        *[f"- {_text(p['version'])}：{_text(p['content'])}" for p in ws.proposals_for_branch(branch)],
        "", "## 三层结果", "",
        f"仅统计 {_text(version)}，每人取本版末次记录，未加权。无效回合 {coverage['invalid_turns']} 条，"
        f"缺失或无效行动 {coverage['invalid_actions']} 条（不推定为任何选项）。",
        f"- 公开（{coverage['public_n']} 人）：{_summary(result['public_outcome']['public_attitude'])}",
        f"- 内心（{coverage['private_n']} 人）：{_summary(private['private_attitude'])}；"
        f"首末态度变化 {len(private['attitude_shifts'])} 人。",
        f"- 行动（{coverage['action_n']} 人）：{_summary(action['action_distribution'])}；"
        + ("知行背离：未设判断口径。" if action["say_do_gap_count"] is None
           else f"知行背离 {action['say_do_gap_count']} / {coverage['paired_n']} 人。"),
        f"- 表面服从（按当众发言计）：{private['surface_compliance_count']} / "
        f"{private['speech_count']} 条。",
        *_left_line(events, names), "",
        "## 已记录的决定（按原场次口径）", "", *(decisions or ["尚未形成决定。"]),
        "", "## 公开冲突演化", "", "| 场次 | 轮 | 版本 | 反驳或施压 / 发言 |",
        "|---|---:|---|---:|",
    ]
    for (session, rnd, ver), counts in groups.items():
        conflict = counts["challenge"] + counts["pressure"]
        lines.append(f"| {_text(session)} | {rnd} | {_text(ver)} | {conflict} / {counts.total()} |")
    lines.extend(["", "## 公开原话（按事件编号回查）", "", *(evidence or ["暂无公开发言。"]), ""])
    if "individual_choices" in action:
        lines.extend(["## 当前版本购买选择（私下意向）", "", _summary(action["individual_choices"]), ""])
    return "\n".join(lines)
