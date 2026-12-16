"""通用项目工作区：六要素配置、统一事件时间线、方案版本链、中途干预与任意时点分叉（docs/08）。"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from mirosim import NOTICE
from mirosim.core.attitude import AttitudeSpec
from mirosim.project.templates import TEMPLATES

VALID_STAGE_TYPES = (
    "panel",
    "discussion",
    "breakout",
    "caucus",
    "diffusion",
    "inject",
    "decision",
    "briefing",
)

VALID_RESOLUTIONS = (
    "collect_only",
    "vote",
    "consensus",
    "authority_decides",
    "individual_choice",
)

DEFAULT_ACTION_OPTIONS = ("adopt", "watch", "voice", "workaround", "exit")

VALID_INTERVENTION_KINDS = (
    "news",
    "proposal_revision",
    "add_participant",
    "remove_participant",
    "moderator_style",
    "moderator_call_on",
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def _append_jsonl(path: Path, rec: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


class ProjectWorkspace:
    """管理 projects/<project_id>/ 下的六要素、名单、方案链、事件时间线与分支。"""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.config_path = self.root / "project.yaml"
        self.roster_path = self.root / "roster.json"
        self.proposals_path = self.root / "proposals.jsonl"
        self.events_path = self.root / "events.jsonl"
        self.branches_dir = self.root / "branches"
        self.sessions_dir = self.root / "sessions"
        if not self.config_path.exists():
            raise FileNotFoundError(f"未找到项目配置文件：{self.config_path}")
        self.config: dict[str, Any] = yaml.safe_load(self.config_path.read_text(encoding="utf-8")) or {}

    @classmethod
    def init(
        cls,
        root: Path,
        *,
        project_id: str,
        title: str,
        background: str = "",
        initial_proposal: str = "",
        proposal_title: str = "初始方案",
        as_of_date: str = "2026-12-01",
        resolution: str | None = None,
        template: str | None = None,
        attitude_spec: dict[str, Any] | None = None,
        action_options: list[str] | None = None,
        roles: dict[str, dict[str, Any]] | None = None,
        personas_dir: str | None = None,
        visibility_default: str = "public",
    ) -> "ProjectWorkspace":
        if template and template not in TEMPLATES:
            raise ValueError(f"未知场景模板：{template}")
        preset = TEMPLATES.get(template, {})
        if resolution is None:
            resolution = preset.get("resolution", "collect_only")
        if attitude_spec is None:
            attitude_spec = preset.get("attitude_spec")
        action_options = action_options or preset.get("action_options")
        initial_proposal = initial_proposal or preset.get("proposal", "")
        if resolution not in VALID_RESOLUTIONS:
            raise ValueError(f"不支持的结果机制：{resolution}，可选 {VALID_RESOLUTIONS}")
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True)
        (root / "branches" / "main").mkdir(parents=True, exist_ok=True)
        (root / "sessions").mkdir(parents=True, exist_ok=True)

        # 校验 attitude_spec 合法性
        AttitudeSpec.from_config(attitude_spec)

        default_roles = roles or {
            "stakeholder": {"can_speak": True, "can_vote": True, "can_decide": False},
            "decision_maker": {"can_speak": True, "can_vote": True, "can_decide": True},
            "expert": {"can_speak": True, "can_vote": False, "can_decide": False},
            "observer": {"can_speak": False, "can_vote": False, "can_decide": False},
        }
        cfg: dict[str, Any] = {
            "notice": NOTICE,
            "project_id": project_id,
            "title": title,
            "background": background,
            "as_of_date": as_of_date,
            "roles": default_roles,
            "visibility_default": visibility_default,
            "resolution": resolution,
            "attitude_spec": attitude_spec,
            "action_options": list(action_options or DEFAULT_ACTION_OPTIONS),
        }
        if personas_dir:
            cfg["personas_dir"] = str(personas_dir)
        if template:
            cfg.update(template=template, suggested_stages=preset["stages"])

        (root / "project.yaml").write_text(
            yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
            encoding="utf-8",
        )
        branch_meta = {
            "branch_id": "main",
            "parent_branch": None,
            "fork_event_seq": 0,
            "reason": "主分支初始化",
            "created_at": _utc_now(),
        }
        (root / "branches" / "main" / "branch.json").write_text(
            json.dumps(branch_meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        ws = cls(root)
        if not ws.proposals_path.exists():
            ws.add_proposal(
                "main",
                title=proposal_title,
                content=initial_proposal or title,
                author_id="system",
                source="init",
                diff_note="初始方案 v0",
                version="v0",
                record_event=True,
            )
        return ws

    @classmethod
    def open(cls, root: Path) -> "ProjectWorkspace":
        return cls(root)

    @property
    def project_id(self) -> str:
        return str(self.config.get("project_id") or self.root.name)

    @property
    def title(self) -> str:
        return str(self.config.get("title") or self.project_id)

    @property
    def attitude_spec(self) -> AttitudeSpec:
        return AttitudeSpec.from_config(self.config.get("attitude_spec"))

    @property
    def action_options(self) -> list[str]:
        opts = self.config.get("action_options") or list(DEFAULT_ACTION_OPTIONS)
        return [str(x) for x in opts]

    # ---------- 名单 ----------

    def save_roster(self, roster: dict[str, Any]) -> Path:
        self.roster_path.write_text(
            json.dumps(roster, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return self.roster_path

    def load_roster(self) -> dict[str, Any] | None:
        if not self.roster_path.exists():
            return None
        return json.loads(self.roster_path.read_text(encoding="utf-8"))

    # ---------- 分支 ----------

    def branch_meta(self, branch_id: str) -> dict[str, Any]:
        meta_path = self.branches_dir / branch_id / "branch.json"
        if not meta_path.exists():
            raise ValueError(f"分支不存在：{branch_id}")
        return json.loads(meta_path.read_text(encoding="utf-8"))

    def list_branches(self) -> list[dict[str, Any]]:
        if not self.branches_dir.exists():
            return []
        out: list[dict[str, Any]] = []
        for p in sorted(self.branches_dir.glob("*/branch.json")):
            out.append(json.loads(p.read_text(encoding="utf-8")))
        return out

    def _branch_lineage(self, branch_id: str) -> list[tuple[str, int | None]]:
        """返回从根分支到当前分支的 (branch_id, max_seq_inclusive) 链。"""
        chain: list[tuple[str, int | None]] = []
        cur: str | None = branch_id
        max_seq: int | None = None
        seen: set[str] = set()
        while cur is not None:
            if cur in seen:
                raise ValueError(f"检测到循环分支引用：{cur}")
            seen.add(cur)
            meta = self.branch_meta(cur)
            chain.append((cur, max_seq))
            parent = meta.get("parent_branch")
            fork_seq = meta.get("fork_event_seq")
            if parent is not None:
                max_seq = int(fork_seq) if max_seq is None else min(max_seq, int(fork_seq))
            cur = parent
        chain.reverse()
        return chain

    def fork_branch(
        self,
        new_branch_id: str,
        *,
        from_branch: str = "main",
        at_seq: int | None = None,
        reason: str = "",
    ) -> dict[str, Any]:
        if not new_branch_id or "/" in new_branch_id or ".." in new_branch_id:
            raise ValueError(f"非法分支名：{new_branch_id}")
        target_dir = self.branches_dir / new_branch_id
        if (target_dir / "branch.json").exists():
            raise ValueError(f"分支已存在：{new_branch_id}")
        self.branch_meta(from_branch)
        src_events = self.branch_events(from_branch)
        latest_seq = src_events[-1]["seq"] if src_events else 0
        fork_seq = latest_seq if at_seq is None else int(at_seq)
        if fork_seq < 0 or fork_seq > latest_seq:
            raise ValueError(f"分叉点 at_seq={fork_seq} 超出分支 {from_branch} 有效范围 [0, {latest_seq}]")

        target_dir.mkdir(parents=True, exist_ok=True)
        meta = {
            "branch_id": new_branch_id,
            "parent_branch": from_branch,
            "fork_event_seq": fork_seq,
            "reason": reason or f"从 {from_branch}@{fork_seq} 分叉",
            "created_at": _utc_now(),
        }
        (target_dir / "branch.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.append_event(
            branch_id=new_branch_id,
            session_id="branch_control",
            stage_type="inject",
            round_num=0,
            proposal_version=self.latest_proposal(new_branch_id)["version"],
            actor_id="system",
            actor_role="system",
            source="branch_fork",
            event_type="branch_fork",
            visibility="public",
            public_payload={
                "parent_branch": from_branch,
                "fork_event_seq": fork_seq,
                "reason": meta["reason"],
            },
        )
        return meta

    # ---------- 统一事件时间线 ----------

    def all_events(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.events_path)

    def _next_seq(self) -> int:
        events = self.all_events()
        return (events[-1]["seq"] + 1) if events else 1

    def append_event(
        self,
        *,
        branch_id: str,
        session_id: str,
        stage_type: str,
        round_num: int,
        proposal_version: str,
        actor_id: str,
        actor_role: str,
        source: str,
        event_type: str,
        visibility: str = "public",
        public_payload: dict[str, Any] | None = None,
        private_payload: dict[str, Any] | None = None,
        model_member: str | None = None,
        reply_to: str | None = None,
        addressed_to: str | None = None,
    ) -> dict[str, Any]:
        if stage_type not in VALID_STAGE_TYPES:
            raise ValueError(f"不支持的环节类型：{stage_type}")
        self.branch_meta(branch_id)
        seq = self._next_seq()
        ev: dict[str, Any] = {
            "event_id": f"ev_{seq:06d}",
            "seq": seq,
            "project_id": self.project_id,
            "branch_id": branch_id,
            "session_id": session_id,
            "stage_type": stage_type,
            "round": int(round_num),
            "proposal_version": proposal_version,
            "actor_id": actor_id,
            "actor_role": actor_role,
            "model_member": model_member,
            "source": source,
            "event_type": event_type,
            "visibility": visibility,
            "reply_to": reply_to,
            "addressed_to": addressed_to,
            "public_payload": public_payload or {},
            "private_payload": private_payload,
            "created_at": _utc_now(),
        }
        _append_jsonl(self.events_path, ev)
        return ev

    def branch_events(
        self,
        branch_id: str = "main",
        *,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        lineage = self._branch_lineage(branch_id)
        allowed_bounds = dict(lineage)
        matched: list[dict[str, Any]] = []
        for ev in self.all_events():
            b = ev.get("branch_id")
            if b not in allowed_bounds:
                continue
            bound = allowed_bounds[b]
            if bound is not None and int(ev["seq"]) > bound:
                continue
            if session_id is not None and ev.get("session_id") != session_id:
                continue
            matched.append(ev)
        matched.sort(key=lambda x: int(x["seq"]))
        return matched

    def visible_public_events(
        self,
        branch_id: str = "main",
        *,
        channel: str = "public",
        actor_id: str | None = None,
        session_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """强隔离公开事件读取器：只返回可见范围命中的事件，且绝不包含 private_payload。"""
        out: list[dict[str, Any]] = []
        for ev in self.branch_events(branch_id):
            if session_id is not None and ev.get("session_id") != session_id:
                # 允许跨场次的方案修订、分支分叉或全局公开干预可见
                if ev.get("event_type") not in ("proposal_revision", "intervention", "briefing"):
                    continue
            vis = str(ev.get("visibility") or "self")
            if vis == "self":
                continue
            allowed = False
            if vis == "public":
                allowed = True
            elif vis == channel:
                allowed = True
            elif vis.startswith("private:") and actor_id:
                members = {m.strip() for m in vis.split(":", 1)[1].split(",") if m.strip()}
                if actor_id in members:
                    allowed = True
            if not allowed:
                continue
            sanitized = {k: v for k, v in ev.items() if k != "private_payload"}
            out.append(sanitized)
        return out

    # ---------- 方案版本链 ----------

    def all_proposals(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.proposals_path)

    def proposals_for_branch(self, branch_id: str = "main") -> list[dict[str, Any]]:
        lineage = dict(self._branch_lineage(branch_id))
        out: list[dict[str, Any]] = []
        for p in self.all_proposals():
            b = p.get("branch_id", "main")
            if b not in lineage:
                continue
            bound = lineage[b]
            ev_seq = int(p.get("event_seq", 0))
            if bound is not None and ev_seq > bound:
                continue
            out.append(p)
        return out

    def latest_proposal(self, branch_id: str = "main") -> dict[str, Any]:
        props = self.proposals_for_branch(branch_id)
        if not props:
            return {
                "version": "v0",
                "branch_id": branch_id,
                "parent_version": None,
                "title": self.title,
                "content": self.config.get("background") or self.title,
                "author_id": "system",
                "source": "init",
                "diff_note": "",
                "event_seq": 0,
            }
        return props[-1]

    def add_proposal(
        self,
        branch_id: str,
        *,
        title: str,
        content: str,
        author_id: str = "human",
        source: str = "human_intervention",
        diff_note: str = "",
        version: str | None = None,
        session_id: str = "proposal_control",
        round_num: int = 0,
        record_event: bool = True,
    ) -> dict[str, Any]:
        self.branch_meta(branch_id)
        existing = self.all_proposals()
        branch_props = self.proposals_for_branch(branch_id)
        parent_version = branch_props[-1]["version"] if branch_props else None
        if version is None:
            version = f"v{len(existing)}"
        ev_seq = 0
        if record_event:
            ev = self.append_event(
                branch_id=branch_id,
                session_id=session_id,
                stage_type="inject",
                round_num=round_num,
                proposal_version=version,
                actor_id=author_id,
                actor_role="moderator" if source == "model" else "human",
                source=source,
                event_type="proposal_revision",
                visibility="public",
                public_payload={
                    "version": version,
                    "parent_version": parent_version,
                    "title": title,
                    "content": content,
                    "diff_note": diff_note,
                },
            )
            ev_seq = int(ev["seq"])

        rec = {
            "version": version,
            "branch_id": branch_id,
            "parent_version": parent_version,
            "title": title,
            "content": content,
            "author_id": author_id,
            "source": source,
            "diff_note": diff_note,
            "event_seq": ev_seq,
            "created_at": _utc_now(),
        }
        _append_jsonl(self.proposals_path, rec)
        return rec

    # ---------- 中途干预 ----------

    def inject_intervention(
        self,
        branch_id: str,
        *,
        kind: str,
        content: str,
        session_id: str = "intervention",
        round_num: int = 0,
        payload: dict[str, Any] | None = None,
        visibility: str = "public",
        author_id: str = "human",
    ) -> dict[str, Any]:
        if kind not in VALID_INTERVENTION_KINDS:
            raise ValueError(f"不支持的干预类型：{kind}，可选 {VALID_INTERVENTION_KINDS}")
        self.branch_meta(branch_id)
        if kind == "proposal_revision":
            extra = payload or {}
            prop = self.add_proposal(
                branch_id,
                title=str(extra.get("title") or f"{self.title}（修订）"),
                content=content,
                author_id=author_id,
                source="human_intervention",
                diff_note=str(extra.get("diff_note") or "人工中途修订"),
                session_id=session_id,
                round_num=round_num,
                record_event=True,
            )
            return {
                "intervention_kind": kind,
                "proposal": prop,
                "event_seq": prop["event_seq"],
            }

        pub = {"kind": kind, "content": content}
        if payload:
            pub.update(payload)
        ev = self.append_event(
            branch_id=branch_id,
            session_id=session_id,
            stage_type="inject",
            round_num=round_num,
            proposal_version=self.latest_proposal(branch_id)["version"],
            actor_id=author_id,
            actor_role="human",
            source="human_intervention",
            event_type="intervention",
            visibility=visibility,
            public_payload=pub,
        )
        return ev

    # ---------- 场次产物 ----------

    def session_dir(self, session_id: str) -> Path:
        d = self.sessions_dir / session_id
        d.mkdir(parents=True, exist_ok=True)
        return d

    def save_session_summary(
        self,
        session_id: str,
        summary: dict[str, Any],
        *,
        branch_id: str | None = None,
    ) -> Path:
        b = branch_id or summary.get("branch_id") or "main"
        sdir = self.session_dir(session_id)
        p = sdir / f"summary.{b}.json"
        text = json.dumps(summary, ensure_ascii=False, indent=2)
        p.write_text(text, encoding="utf-8")
        if b == "main":
            (sdir / "summary.json").write_text(text, encoding="utf-8")
        return p

    # ---------- 分支并排比较 ----------

    def compare_branches(self, branch_a: str, branch_b: str) -> dict[str, Any]:
        spec = self.attitude_spec

        def _summarize(branch_id: str) -> dict[str, Any]:
            evs = self.branch_events(branch_id)
            latest_pub: dict[str, Any] = {}
            latest_priv: dict[str, Any] = {}
            latest_act: dict[str, str] = {}
            speech_acts: Counter = Counter()
            surface_comply_n = 0
            speech_n = 0
            for ev in evs:
                if ev.get("event_type") in ("speech", "observer_update"):
                    pid = ev["actor_id"]
                    pub = ev.get("public_payload") or {}
                    priv = ev.get("private_payload") or {}
                    if "public_attitude" in pub and pub["public_attitude"] is not None:
                        latest_pub[pid] = pub["public_attitude"]
                    if "private_attitude" in priv and priv["private_attitude"] is not None:
                        latest_priv[pid] = priv["private_attitude"]
                    if priv.get("action_intent"):
                        latest_act[pid] = str(priv["action_intent"])
                    if ev.get("event_type") == "speech":
                        speech_n += 1
                        act = pub.get("speech_act")
                        if act:
                            speech_acts[str(act)] += 1
                        if priv.get("surface_compliance"):
                            surface_comply_n += 1
            conflict_n = speech_acts.get("challenge", 0) + speech_acts.get("pressure", 0)
            return {
                "branch_id": branch_id,
                "latest_proposal_version": self.latest_proposal(branch_id)["version"],
                "event_count": len(evs),
                "speech_count": speech_n,
                "public_attitude": spec.summarize(list(latest_pub.values())),
                "private_attitude": spec.summarize(list(latest_priv.values())),
                "action_distribution": dict(Counter(latest_act.values())),
                "surface_compliance_rate": round(surface_comply_n / speech_n, 4) if speech_n else 0.0,
                "conflict_rate": round(conflict_n / speech_n, 4) if speech_n else 0.0,
                "speech_acts": dict(speech_acts),
            }

        sa = _summarize(branch_a)
        sb = _summarize(branch_b)
        return {
            "notice": NOTICE,
            "project_id": self.project_id,
            "branch_a": sa,
            "branch_b": sb,
            "delta": {
                "surface_compliance_rate_diff": round(
                    sb["surface_compliance_rate"] - sa["surface_compliance_rate"], 4
                ),
                "conflict_rate_diff": round(sb["conflict_rate"] - sa["conflict_rate"], 4),
            },
        }
