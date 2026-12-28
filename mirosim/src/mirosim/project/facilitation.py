"""AI 主持人控场：优先请没说过话的人，反复互驳时让双方先听一轮。只看公开发言，不看私下意愿。"""
from __future__ import annotations

import re
from collections import Counter
from typing import Any

from mirosim.core.rng import u01

MAX_CALLED = 3
MIN_QUIET = 2  # 每轮至少请两位尚未发言的人
LOOP = 3       # 最近两轮内，同两人互相反驳或施压达到此次数，视为循环
QUOTE_CHARS = 150  # 反对意见超过这个长度就只摘原句
MAX_QUOTED = 3
_CONFRONT = {"challenge", "pressure"}


def situation(events: list[dict[str, Any]], names: dict[str, str], eligible: list[str], round_num: int) -> dict[str, Any]:
    """从本场可见的公开事件得出：谁还没说过话、最近两轮谁和谁在反复互驳。"""
    speeches = [e for e in events if e["event_type"] == "speech" and (e.get("public_payload") or {}).get("speech")]
    spoken = {e["actor_id"] for e in speeches}
    author = {e["event_id"]: e["actor_id"] for e in speeches}
    pid_by_name = {name: pid for pid, name in names.items()}
    clashes = Counter()
    for e in speeches:
        if int(e["round"]) < round_num - 2 or e["public_payload"].get("speech_act") not in _CONFRONT:
            continue
        to = str(e.get("addressed_to") or "")
        target = to if to in names else pid_by_name.get(to) or author.get(e.get("reply_to"))
        if target and target != e["actor_id"]:
            clashes[e["actor_id"], target] += 1
    loop = sorted({
        tuple(sorted(pair)) for pair in clashes
        if set(pair) <= set(eligible) and clashes[pair[::-1]] and clashes[pair] + clashes[pair[::-1]] >= LOOP
    })
    return {"quiet": [pid for pid in eligible if pid not in spoken], "loop": loop}


def stances(events: list[dict[str, Any]], names: dict[str, str]) -> dict[str, dict[str, Any]]:
    """在场每人最近一次当众表态的发言事件。"""
    return {
        e["actor_id"]: e for e in events
        if e["event_type"] == "speech" and e["actor_id"] in names
        and (e.get("public_payload") or {}).get("speech") and e["public_payload"].get("public_attitude") is not None
    }


def _resting(state: dict[str, Any], eligible: list[str], keep: set[str]) -> set[str]:
    resting = {pid for pair in state["loop"] for pid in pair} - keep
    return resting if set(eligible) - resting else set()


def dissenters(events: list[dict[str, Any]], state: dict[str, Any], names: dict[str, str], eligible: list[str],
               keep: set[str]) -> dict[str, dict[str, Any]]:
    """本轮要接住的当众反对（人物与发言事件）。每人只追问一次，免得变成施压；给未发言者留出名额。"""
    asked = {pid for e in events if e["event_type"] == "moderator" for pid in (e.get("public_payload") or {}).get("dissent") or []}
    resting = _resting(state, eligible, keep)
    pending = [
        (pid, e) for pid, e in stances(events, names).items()
        if e["public_payload"]["public_attitude"] == "oppose"
        and pid in eligible and pid not in asked | resting
    ]
    return dict(pending[:MAX_CALLED - min(MIN_QUIET, len(set(state["quiet"]) - resting))])


def choose(
    state: dict[str, Any], asked: list[str], names: dict[str, str], eligible: list[str], *,
    keep: set[str], seed: int, session_id: str, round_num: int, dissent: list[str] | tuple[str, ...] = (),
) -> tuple[list[str], list[str]]:
    """返回（本轮点名，本轮先听的人）。keep 为人工点名或须发言的人，不受暂停限制；dissent 必定点到。"""
    pid_by_name = {name: pid for pid, name in names.items()}
    resting = _resting(state, eligible, keep)
    open_to = [pid for pid in eligible if pid not in resting]
    picked = list(dict.fromkeys(pid for a in asked if (pid := a if a in names else pid_by_name.get(a)) in open_to))
    quiet = [pid for pid in picked if pid in state["quiet"]]
    others = sorted((pid for pid in state["quiet"] if pid in open_to and pid not in quiet),
                    key=lambda pid: (u01(seed, "moderator_invite", session_id, round_num, pid), pid))
    quiet += others[:max(0, MIN_QUIET - len(quiet))]
    first = quiet[:MAX_CALLED - len(dissent)] + list(dissent)
    return (first + [pid for pid in picked if pid not in {*quiet, *dissent}])[:MAX_CALLED], sorted(resting)


def open_questions(events: list[dict[str, Any]], names: dict[str, str], answerer_id: str) -> list[str]:
    """答疑人上次发言之后，其他人当众提出的问题（原话）。"""
    speeches = [e for e in events if e["event_type"] == "speech" and (e.get("public_payload") or {}).get("speech")]
    last = max((i for i, e in enumerate(speeches) if e["actor_id"] == answerer_id), default=-1)
    found = []
    for e in speeches[last + 1:]:
        text = e["public_payload"]["speech"]
        asked = [q.strip() for q in re.findall(r"[^。！？!?\n]*[？?]", text)]
        if not asked and e["public_payload"].get("speech_act") == "question":
            asked = [text]
        if asked:
            found.append(f"{names.get(e['actor_id'], e['actor_id'])}：{''.join(asked)}")
    return found


# 英文句点只在中文之后、或后面是空白时才算句末；“39.5”“1. 价格”不断开
_SENTENCE = re.compile(
    r"""[^\n]+?(?:[。！？!?]+|(?<=[^\x00-\x7f])\.(?![.A-Za-z0-9])|(?<!\d)\.(?=[”’」』"']*(?:\s|$)))[”’」』"']*|[^\n]+"""
)


def _sentences(speech: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(speech) if s.strip()]


def is_long(speech: str) -> bool:
    return len(speech) > QUOTE_CHARS and len(_sentences(speech)) > 1


def numbered(speech: str) -> str:
    """长发言逐句编号，供主持人只报句号、不改写。"""
    return "".join(f"[{i}]{s}" for i, s in enumerate(_sentences(speech), 1)) if is_long(speech) else speech


def excerpt(speech: str, picks: Any) -> str:
    """按主持人报的句号摘原句；没报或报错时取首尾两句。"""
    parts = _sentences(speech)
    chosen: list[int] = []
    for n in picks if isinstance(picks, list) else []:
        if type(n) is int and 1 <= n <= len(parts) and n not in chosen and len(chosen) < MAX_QUOTED and (
                not chosen or sum(len(parts[i - 1]) for i in [*chosen, n]) <= QUOTE_CHARS):
            chosen.append(n)
    chosen = sorted(chosen or {1, len(parts)})
    text = parts[chosen[0] - 1]
    for prev, n in zip(chosen, chosen[1:]):
        text += ("……" if n != prev + 1 else " " if text.endswith(".") else "") + parts[n - 1]
    return text


def announce(prompt: str, called: list[str], asked: list[str], resting: list[str], names: dict[str, str],
             keep: set[str] = frozenset(), *, invite_dissent: bool = True, dissent: dict[str, dict[str, Any]] | None = None,
             points: Any = None, full_quote: bool = False) -> str:
    """把程序补点、暂停的人和当众反对的原话写进主持词，所有人看到的就是实际安排。"""
    dissent = dissent or {}
    extra = [names[pid] for pid in called if pid not in asked and names[pid] not in asked and pid not in dissent]
    if extra:
        prompt += f"\n也请{'、'.join(extra)}说说，一句话也可以，暂时没想好也可以直说。"
    later = [name for pid, name in names.items() if {pid, name} & set(asked) and pid not in {*called, *resting, *keep}]
    if later:
        prompt += f"\n这一轮先请还没说过话的人，{'、'.join(later)}可以留到下一轮再说。"
    if resting:
        prompt += f"\n{'、'.join(names[pid] for pid in resting)}的分歧已经记录，本轮先听其他人说，下一轮可以再补充。"
    if invite_dissent and "不同意" not in prompt:
        prompt += "\n有不同意的，也请直说理由。"
    points = points if isinstance(points, dict) else {}
    for pid in dissent:
        speech = dissent[pid]["public_payload"]["speech"]
        cut = is_long(speech) and not full_quote
        quote = excerpt(speech, points.get(names[pid], points.get(pid))) if cut else speech
        prompt += (f"\n{names[pid]}当众对方案 {dissent[pid]['proposal_version']} 表示反对，原话{'节选' if cut else ''}是：「{quote}」"
                   f"\n请{names[pid]}说说，什么情况下会改变看法；仍然反对也可以直说。")
    return prompt
