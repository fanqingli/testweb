"""项目内部审计：只引用全场公开发言，私下状态仅汇总。"""
from __future__ import annotations

import json
import re
from collections import Counter, defaultdict

from mirosim import NOTICE
from mirosim.project.encounter import EVENT as ENCOUNTER, REACTIONS, STAGE as ENCOUNTER_STAGE
from mirosim.project.experts import load_experts, source_note
from mirosim.project.participation import left
from mirosim.project.provenance import SOURCE_LABELS, event_source
from mirosim.project.roles import role_summary
from mirosim.project.session_engine import compute_three_layer_outcome, is_open_speech
from mirosim.project.workspace import ProjectWorkspace


def _text(value) -> str:
    return re.sub(r"([\\`*\[\]<>|!~#])", r"\\\1", " ".join(str(value).splitlines()))


def _summary(data: dict) -> str:
    return _text(json.dumps(data, ensure_ascii=False)) if data else "暂无记录"


def _left_line(events, names) -> list[str]:
    pids = left(events)
    return [f"- 主动离开（之后不再调用）：{_text('、'.join(names.get(p) or p for p in pids))}。"] if pids else []


def _roles(ws, branch, names) -> list[str]:
    data = role_summary(ws, branch)

    def who(pid):
        return _text(names.get(pid) or pid)

    rows = []
    for sid, s in data["sessions"].items():
        for kind, label in (("question", "最先提问"), ("amendment", "最先提修订")):
            if kind in s["first"]:
                pid, event_id = s["first"][kind]
                rows.append(f"| 发起者 | {who(pid)} | {_text(sid)} {label}，{_text(event_id)} |")
        if s["silent"]:
            rows.append(f"| 沉默者 | {'、'.join(map(who, s['silent']))} | {_text(sid)} 全场未公开发言 |")
    for e in data["representatives"]:
        for gid, g in e["public_payload"]["groups"].items():
            pid = g["representative"]
            rows.append(f"| 代表 | {who(pid) if pid else '无人愿意代表'} | "
                        f"{_text(e['session_id'])}，代表 {_text(gid)} 组，{_text(e['event_id'])} |")
    for pid, m in sorted(data["messengers"].items(), key=lambda x: -len(x[1]["events"])):
        rows.append(f"| 传话人 | {who(pid)} | 转发 {len(m['events'])} 次，触达 {len(m['reached'])} 人，"
                    f"首次 {_text(m['events'][0])} |")
    lines = ["", "## 角色分工", "", "按本分支实际行为得出，一人可有多种角色，换一场可能不同。人数不代表现实比例。", ""]
    lines += ["| 角色 | 人物 | 依据 |", "|---|---|---|", *rows] if rows else ["暂无记录。"]
    if data["sessions"]:
        summarize = ws.attitude_spec.summarize
        lines += ["", "### 台上和台下", "", "每人取该场末次表态，只计该场最后讨论的方案版本。沉默者只有 1 人时不单列其私下态度。", "",
                  "| 场次 | 版本 | 发言者公开立场 | 全体私下立场 | 其中沉默者私下 |", "|---|---|---|---|---|"]
        for sid, s in data["sessions"].items():
            cells = [f"{_summary(summarize(v))}（{len(v)} 人）" if v else "暂无记录" for v in (s["public"], s["private"])]
            quiet = s["silent_private"]
            cells.append(f"{_summary(summarize(quiet))}（{len(quiet)} 人）" if len(quiet) > 1 else "不单列" if quiet else "无")
            lines.append(f"| {_text(sid)} | {_text(s['version'])} | " + " | ".join(cells) + " |")
        lines += ["", "### 谁可能带动了沉默者", "",
                  "沉默者听到发言后，私下态度向发言者的公开立场靠近，就计一次；同时听到几个人，各计一次。"
                  "这只是先后关系，不能当作因果。只统计沉默者至少 2 人的场次，不点名。", "",
                  f"沉默者私下改口 {data['silent_shifts']} 次，其中 {data['unexplained_shifts']} 次没有听到同方向的发言。"]
        if data["followed"]:
            lines += ["", "| 发言者 | 靠近其立场 | 对应发言 |", "|---|---:|---|"]
            for pid, f in sorted(data["followed"].items(), key=lambda x: (-x[1]["n"], x[0])):
                lines.append(f"| {who(pid)} | {f['n']} 次 | {_text('、'.join(sorted(f['events'])))} |")
    return lines


def _moderation(events, names) -> list[str]:
    """AI 主持人逐轮原话和点名分布，供人工核对有没有偏向或编造。"""
    hosted = [e for e in events if e["event_type"] == "moderator" and e["actor_id"] == "ai_moderator"
              and (e["visibility"] == "public" or str(e["visibility"]).startswith("group:"))]
    if not hosted:
        return []
    sessions = {e["session_id"] for e in hosted}
    called, spoke, stances = Counter(), Counter(), {}
    for e in hosted:
        call_on = e["public_payload"].get("call_on")
        if not isinstance(call_on, list):  # 旧记录只点一人，存姓名或编号
            call_on = [pid for pid, name in names.items() if call_on and call_on in (pid, name)]
        called.update(call_on)
    for e in events:
        if e["session_id"] in sessions and is_open_speech(e) and e["public_payload"].get("speech"):
            spoke[e["actor_id"]] += 1
            if e["public_payload"].get("public_attitude") is not None:
                stances[e["actor_id"]] = e["public_payload"]["public_attitude"]
    lines = ["", "## 主持人控场", "",
             "请人工核对：点名是否偏向某一方，主持词有没有编造或评价立场。点名包含程序为未发言者补上的人，"
             "所以次数不均不等于偏向。", "",
             "| 人物 | 最后公开立场 | 被点名 | 公开发言 |", "|---|---|---:|---:|"]
    for pid in sorted(called.keys() | spoke.keys(), key=lambda p: (-called[p], p)):
        stance = _text(stances[pid]) if pid in stances else "未表态"
        lines.append(f"| {_text(names.get(pid) or pid)} | {stance} | {called[pid]} | {spoke[pid]} |")
    lines += ["", *(f"- {_text(e['event_id'])} · {_text(e['session_id'])} 第 {e['round']} 轮"
                    f"{'（固定主持词）' if e['source'] == 'scripted' else ''}：{_text(e['public_payload'].get('prompt') or '')}"
                    for e in hosted)]
    return lines


def _behaviour(events, names) -> list[str]:
    """同场讨论里每个人与其模型的实际表现，只数记录里有的，不打分。"""
    stats: dict[tuple, Counter] = defaultdict(Counter)
    asked = set()
    for e in events:
        if e["event_type"] not in ("speech", "observer_update") or not e.get("model_id"):
            continue
        pub, priv, key = e["public_payload"], e.get("private_payload") or {}, (e["actor_id"], e["model_id"])
        count = stats[key]
        count["asked"] += priv.get("participation") is not None
        count["eager"] += priv.get("participation") == "speak"
        if not is_open_speech(e):  # 私下沟通和旁听只计参与意愿
            continue
        count["spoke"] += bool(pub.get("speech")) and not pub.get("answers_for_proposal")
        count["chars"] += 0 if pub.get("answers_for_proposal") else len(pub.get("speech") or "")
        count["proposed"] += bool(pub.get("condition") or pub.get("proposed_amendment"))
        if "citations" in pub:
            asked.add(key)
            count["cited"] += len(pub["citations"])
            count["unknown"] += len(priv.get("unknown_citations") or [])
    if not stats:
        return []
    lines = ["", "## 各人表现（按人物和模型）", "",
             "只数记录里有的行为，不是评分，也不能据此断定是模型造成的。说法有没有新意、是否编造，要对照原话人工核对。"]
    if asked:
        lines.append("专家不参与表决，但他们的态度计入上面的三层结果。")
    lines += ["", "| 人物 | 模型 | 公开发言 | 平均字数 | 想主动发言 / 回答意愿 | 提出条件或修改 | 引用资料 | 出处对不上 |",
              "|---|---|---:|---:|---:|---:|---:|---:|"]
    for key, c in sorted(stats.items()):
        cited = f"{c['cited']} | {c['unknown']}" if key in asked else "— | —"
        lines.append(f"| {_text(names.get(key[0]) or key[0])} | {_text(key[1])} | {c['spoke']} | "
                     f"{round(c['chars'] / c['spoke']) if c['spoke'] else '—'} | "
                     f"{c['eager']} / {c['asked']} | {c['proposed']} | {cited} |")
    return lines


def _encounters(events, names) -> list[str]:
    """人物以为自己会得到什么，逐条列出供对照实情；当时的念头不导出。"""
    turns = [e for e in events if e["stage_type"] == ENCOUNTER_STAGE and e["event_type"] in (ENCOUNTER, "invalid_turn")]
    if not turns:
        return []
    groups = defaultdict(Counter)
    for e in turns:
        groups[e["session_id"], e["proposal_version"]][(e["private_payload"] or {}).get("reaction", "invalid")] += 1
    seen = [e for e in turns if e["event_type"] == ENCOUNTER]
    lines = ["", "## 刷到广告的反应", "",
             "人物不知道这是评审，每人只刷到一次。不计入三层结果。有没有误会，请拿他的理解对照实情人工判断。", "",
             "| 场次 | 版本 | " + " | ".join(REACTIONS.values()) + " | 无效回答 |",
             "|---|---|" + "---:|" * (len(REACTIONS) + 1)]
    lines += [f"| {_text(sid)} | {_text(ver)} | " + " | ".join(str(c[r]) for r in (*REACTIONS, "invalid")) + " |"
              for (sid, ver), c in groups.items()]
    if not seen:
        return lines
    lines += ["", "| 事件 | 场次 | 人物 | 模型 | 反应 | 以为自己会得到什么、付出什么 |", "|---|---|---|---|---|---|"]
    for e in seen:
        pid, priv = e["actor_id"], e["private_payload"]
        name = names.get(pid) or e["public_payload"].get("speaker_name") or pid
        lines.append(f"| {_text(e['event_id'])} | {_text(e['session_id'])} | {_text(name)} | {_text(e['model_id'])} | "
                     f"{REACTIONS[priv['reaction']]} | {_text(priv['understanding'])} |")
    return lines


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
    names.update({pid: p["identity"]["name"] for pid, p in load_experts(ws)[0].items()})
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
        flag = "（录制已截断）" if payload.get("speech_truncated") else (
            "（回答写到上限断掉，发言完整，后面的内容缺失）" if payload.get("reply_cut_off") else "")
        evidence.append(
            f"- {_text(e['event_id'])} · {_text(e['session_id'])} 第 {e['round']} 轮 · "
            f"{_text(e['proposal_version'])} · {_text(names.get(pid) or pid)}（{_text(pid)}）"
            f" · {SOURCE_LABELS[event_source(e)]}：{_text(payload['speech'])}{_text(source_note(payload.get('citations')))}{flag}"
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
        *(["", "只给部分角色看的材料：", *[f"- {_text(r)}：{_text(t)}" for r, t in ws.config["role_materials"].items()]]
          if ws.config.get("role_materials") else []),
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
        *_left_line(events, names),
        *_encounters(events, names), "",
        "## 已记录的决定（按原场次口径）", "", *(decisions or ["尚未形成决定。"]),
        *_roles(ws, branch, names),
        *_moderation(events, names),
        *_behaviour(events, names),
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
