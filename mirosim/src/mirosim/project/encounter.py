"""日常刷到广告时的反应：不请人物评价方案，只记他当时怎么做、以为自己会得到什么。"""
from __future__ import annotations

from collections import Counter
from typing import Any

import yaml

from mirosim import NOTICE, ROOT
from mirosim.core.gateway import Gateway
from mirosim.persona.render import load_template, system_prompt
from mirosim.project.archive import prior_context
from mirosim.project.bridge_sessions import _present, _public_news
from mirosim.project.continuity import call_participant, session_recall
from mirosim.project.provenance import origin
from mirosim.project.session_engine import _parse_reply, _resolve_member
from mirosim.project.workspace import ProjectWorkspace

STAGE = "encounter"
EVENT = "encounter_response"
REACTIONS = {
    "scroll_past": "直接划走",
    "look_closer": "点开多看几眼",
    "ask_around": "去问人或问清楚",
    "go_for_it": "当时就去办或去买",
}
_FIELDS = ("moment", "first_thought", "understanding")


def _parse(raw: str) -> tuple[dict[str, str] | None, str | None]:
    reply = _parse_reply(raw)
    if reply is None:
        return None, "不是合法 JSON 对象"
    if reply.get("reaction") not in list(REACTIONS):
        return None, f"reaction 无效：{reply.get('reaction')!r}（允许：{', '.join(REACTIONS)}）"
    texts = {k: reply[k].strip() if isinstance(reply.get(k), str) else "" for k in _FIELDS}
    if not texts["understanding"]:
        return None, "understanding 为空"
    return {**texts, "reaction": reply["reaction"]}, None


def run_encounter_session(
    ws: ProjectWorkspace,
    *,
    session_id: str,
    participants: list[dict[str, Any]],
    gateway: Gateway,
    branch_id: str = "main",
    roles_by_pid: dict[str, str] | None = None,
    model_assignments: dict[str, str] | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """每人各自刷到当前方案一次，互不可见。没有态度，不计入三层结果。"""
    ws.branch_meta(branch_id)
    participants = _present(ws, branch_id, session_id, participants)
    proposal = ws.latest_proposal(branch_id)
    as_of_date = str(ws.config.get("as_of_date") or "2026-12-01")
    news = _public_news(ws, branch_id, session_id).strip()
    template = load_template(ROOT, "session_encounter")
    sys_tpl = load_template(ROOT, "persona_system")
    behavior_cfg = yaml.safe_load((ROOT / "config" / "mbti_behavior_map.yaml").read_text(encoding="utf-8"))
    text_cfg = yaml.safe_load((ROOT / "config" / "persona_text.yaml").read_text(encoding="utf-8"))

    done = {e["actor_id"]: e for e in ws.branch_events(branch_id)
            if e["session_id"] == session_id and e["event_type"] in (EVENT, "invalid_turn")}
    if any(e["proposal_version"] != proposal["version"] for e in done.values()):
        raise ValueError(f"场次 {session_id} 已有其他方案版本的记录，请使用新的 --session-id。")
    recall = session_recall(ws, branch_id, session_id)

    for p in participants:
        pid = str(p["persona_id"])
        if pid in done:  # 预算中断后续跑
            continue
        role = (roles_by_pid or {}).get(pid, "stakeholder")
        member = _resolve_member(pid, gateway, model_assignments)
        res, recalled_ids = call_participant(
            gateway, recall.get(pid, []),
            system=system_prompt(sys_tpl, p, behavior_cfg, text_cfg, as_of_date),
            user=template.render(
                as_of_date=as_of_date, content=proposal["content"], reactions=list(REACTIONS),
                known="\n".join(filter(None, (news, ws.material_for(role)))),
            ) + prior_context(ws, pid),
            purpose="session_encounter",
            run_id=f"{ws.project_id}:{branch_id}:{session_id}:{pid}",
            ordinal=0,
            seed=seed,
            member=member,
        )
        parsed, error = _parse(res.text)
        common = dict(branch_id=branch_id, session_id=session_id, stage_type=STAGE, round_num=1,
                      proposal_version=proposal["version"], actor_id=pid, actor_role=role, source="model",
                      model_member=member, **origin(gateway, member, p))
        if parsed is None:
            done[pid] = ws.append_event(**common, event_type="invalid_turn", visibility="self",
                                        private_payload={"error": error})
            continue
        done[pid] = ws.append_event(
            **common, event_type=EVENT, visibility="private",
            public_payload={"speaker_name": (p.get("identity") or {}).get("name") or pid, "speech_act": EVENT},
            private_payload={
                "moment": parsed["moment"], "private_note": parsed["first_thought"],
                "reaction": parsed["reaction"], "understanding": parsed["understanding"],
                "recalled_event_ids": recalled_ids,
            },
        )

    answers = [done[p["persona_id"]] for p in participants]
    valid = [e["private_payload"]["reaction"] for e in answers if e["event_type"] == EVENT]
    summary = {
        "notice": NOTICE,
        "session_id": session_id,
        "stage_type": STAGE,
        "branch_id": branch_id,
        "proposal_version": proposal["version"],
        "participant_count": len(participants),
        "valid_responses": len(valid),
        "errors": [{"persona_id": e["actor_id"], "error": e["private_payload"]["error"]}
                   for e in answers if e["event_type"] == "invalid_turn"],
        "reaction_distribution": dict(Counter(valid)),
    }
    ws.save_session_summary(session_id, summary)
    return summary
