"""MiroSim 本地 Web 观察与操作服务（纯标准库 ThreadingHTTPServer，零外部依赖）。"""

from __future__ import annotations

import json
import re
import shlex
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from mirosim import ROOT
from mirosim.engines.panel import load_personas
from mirosim.experiment.invitation import build_roster
from mirosim.experiment.model_pool import paused_personas
from mirosim.project.archive import prior_history
from mirosim.project.runner import execute_project_session
from mirosim.project.templates import TEMPLATES
from mirosim.project.report import project_report
from mirosim.project.session_engine import run_briefing_session, run_decision_session
from mirosim.project.workspace import ProjectWorkspace
from mirosim.web.loader import (
    detect_dir_kind,
    discover_targets,
    load_personas_index,
    load_target_detail,
    resolve_safe_subdir,
)

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_STATIC_INDEX = Path(__file__).resolve().parent / "static" / "index.html"
_MAX_BODY_BYTES = 1_048_576  # 1 MB
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _validate_safe_id(value: str, field: str) -> str:
    v = value.strip()
    if not _SAFE_ID_RE.match(v) or ".." in v or v.endswith("."):
        raise ValueError(f"非法 {field}：仅允许字母、数字、点号、下划线和连字符（禁止 '..' 及尾随点号），且以字母或数字开头")
    return v


def _auto_personas_dir(root_dir: Path, personas_dir: Path | None) -> Path | None:
    if personas_dir and personas_dir.is_dir():
        return personas_dir.resolve()
    candidate = root_dir / "lib"
    if candidate.is_dir() and any(candidate.glob("*.json")):
        return candidate.resolve()
    return None


def _parse_csv_list(val: Any) -> list[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        return [s.strip() for s in re.split(r"[,，\s]+", val) if s.strip()]
    return []


class MiroSimHTTPServer(ThreadingHTTPServer):
    """携带工作根目录与人物库路径的本地 HTTP 服务。"""

    def __init__(
        self,
        server_address: tuple[str, int],
        root_dir: Path,
        personas_dir: Path | None = None,
        models_path: Path = ROOT / "config/model_tiers.yaml",
    ) -> None:
        self.root_dir = root_dir.resolve()
        self.personas_dir = _auto_personas_dir(self.root_dir, personas_dir)
        self.models_path = models_path.resolve()
        self.write_lock = threading.Lock()
        super().__init__(server_address, _MiroSimHandler)


class _MiroSimHandler(BaseHTTPRequestHandler):
    server: MiroSimHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _send_html(self, html: str, status: int = HTTPStatus.OK) -> None:
        data = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if not raw_len:
            return {}
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("无效的 Content-Length") from exc
        if length < 0 or length > _MAX_BODY_BYTES:
            raise ValueError("请求体大小超出限制")
        raw = self.rfile.read(length)
        if not raw:
            return {}
        obj = json.loads(raw.decode("utf-8"))
        if not isinstance(obj, dict):
            raise ValueError("请求体必须是 JSON 对象")
        return obj

    def _open_project(self, rel_path: str | None) -> ProjectWorkspace:
        target = resolve_safe_subdir(self.server.root_dir, rel_path)
        if not (target / "project.yaml").is_file():
            raise FileNotFoundError("目标目录不是有效的项目工作区（缺少 project.yaml）")
        return ProjectWorkspace.open(target)

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path in ("/", "/index.html"):
                self._send_html(_STATIC_INDEX.read_text(encoding="utf-8"))
                return

            if path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return

            if path == "/api/health":
                self._send_json({
                    "ok": True,
                    "root_dir": self.server.root_dir.name,
                    "has_personas": self.server.personas_dir is not None,
                })
                return

            if path == "/api/targets":
                targets = discover_targets(self.server.root_dir)
                self._send_json({
                    "targets": targets,
                    "templates": TEMPLATES,
                    "has_personas": self.server.personas_dir is not None,
                })
                return

            if path == "/api/target":
                rel = qs.get("path", ["."])[0]
                branch = qs.get("branch", [None])[0]
                target_dir = resolve_safe_subdir(self.server.root_dir, rel)
                kind = detect_dir_kind(target_dir)
                if not kind:
                    self._send_json({"error": "未在目标目录找到可识别的 MiroSim 产物"}, HTTPStatus.NOT_FOUND)
                    return
                pidx = load_personas_index(self.server.personas_dir)
                detail = load_target_detail(target_dir, kind, branch_id=branch, personas_index=pidx)
                detail["rel_path"] = rel
                self._send_json(detail)
                return

            if path == "/api/personas":
                pidx = load_personas_index(self.server.personas_dir)
                q = (qs.get("q", [""])[0] or "").strip().lower()
                tag_filter = (qs.get("tag", [""])[0] or "").strip().lower()
                items = list(pidx.values())
                if q:
                    items = [
                        p for p in items
                        if q in str(p.get("name", "")).lower()
                        or q in str(p.get("persona_id", "")).lower()
                        or q in str(p.get("occupation_title", "")).lower()
                        or q in str(p.get("city", "")).lower()
                        or q in str(p.get("stakes", "")).lower()
                    ]
                if tag_filter:
                    filtered = []
                    for p in items:
                        all_tags = []
                        for grp in (p.get("tags") or {}).values():
                            if isinstance(grp, list):
                                all_tags.extend(str(t).lower() for t in grp)
                        if any(tag_filter in t for t in all_tags):
                            filtered.append(p)
                    items = filtered
                self._send_json({"total": len(items), "personas": items})
                return

            if path == "/api/project/compare":
                rel = qs.get("path", ["."])[0]
                branch_a = _validate_safe_id(qs.get("branch_a", ["main"])[0], "branch_a")
                branch_b = qs.get("branch_b", [""])[0]
                if not branch_b:
                    self._send_json({"error": "缺少对比分支参数 branch_b"}, HTTPStatus.BAD_REQUEST)
                    return
                branch_b = _validate_safe_id(branch_b, "branch_b")
                ws = self._open_project(rel)
                out = ws.compare_branches(branch_a, branch_b)
                self._send_json(out)
                return

            self._send_json({"error": f"未找到接口: {path}"}, HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except OSError as exc:
            self._send_json({"error": f"文件读写失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _check_same_origin(self) -> None:
        """阻止跨站 CSRF 写请求：要求自定义头，且浏览器携带的 Origin/Referer 必须与 Host 同源。"""
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            parsed_origin = urlparse(origin)
            origin_host = (parsed_origin.netloc or "").lower()
            if not origin_host or origin_host != host:
                raise PermissionError("拒绝跨站写请求：Origin 与当前服务不同源")
        referer = (self.headers.get("Referer") or "").strip()
        if referer and not origin:
            parsed_ref = urlparse(referer)
            ref_host = (parsed_ref.netloc or "").lower()
            if ref_host and ref_host != host:
                raise PermissionError("拒绝跨站写请求：Referer 与当前服务不同源")
        if self.headers.get("X-MiroSim-Request") != "1":
            raise PermissionError("拒绝写请求：缺少 X-MiroSim-Request 同源校验头")

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path
        try:
            self._check_same_origin()
            body = self._read_json_body()
            with self.server.write_lock:
                self._handle_post(path, body)
        except PermissionError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.FORBIDDEN)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
        except json.JSONDecodeError:
            self._send_json({"error": "请求体 JSON 格式不正确"}, HTTPStatus.BAD_REQUEST)
        except OSError as exc:
            self._send_json({"error": f"文件读写失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_post(self, path: str, body: dict[str, Any]) -> None:

            if path == "/api/project/report":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                self._send_json({"markdown": project_report(ws, branch)})
                return

            if path == "/api/project/init":
                project_id = str(body.get("project_id") or "").strip()
                title = str(body.get("title") or "").strip()
                initial_proposal = str(body.get("initial_proposal") or "").strip()
                template = str(body.get("template") or "").strip()
                resolution = str(body.get("resolution") or "").strip() or None
                if not _SAFE_ID_RE.match(project_id):
                    raise ValueError("project_id 仅允许字母、数字、下划线和连字符，且以字母或数字开头")
                if not title or not (initial_proposal or template):
                    raise ValueError("title 和 initial_proposal 不能为空")

                # 如果 root_dir 自身就是个产物目录，则建在 projects/ 下，避免污染原目录
                parent = (
                    self.server.root_dir / "projects"
                    if detect_dir_kind(self.server.root_dir) is not None
                    else self.server.root_dir
                )
                proj_dir = (parent / project_id).resolve()
                proj_dir.relative_to(self.server.root_dir)
                if (proj_dir / "project.yaml").is_file():
                    raise ValueError(f"项目 {project_id} 已存在")

                attitude_spec = body.get("attitude_spec")
                if attitude_spec is not None and not isinstance(attitude_spec, dict):
                    raise ValueError("attitude_spec 必须是对象")

                ws = ProjectWorkspace.init(
                    proj_dir,
                    project_id=project_id,
                    title=title,
                    initial_proposal=initial_proposal,
                    template=template,
                    resolution=resolution,
                    attitude_spec=attitude_spec,
                )
                rel_path = str(proj_dir.relative_to(self.server.root_dir)).replace("\\", "/")
                self._send_json(
                    {"ok": True, "project_id": ws.project_id, "rel_path": rel_path},
                    HTTPStatus.CREATED,
                )
                return

            if path == "/api/project/invite":
                ws = self._open_project(body.get("path"))
                if not self.server.personas_dir:
                    raise ValueError("当前服务未配置人物库（启动时请传 --personas <目录>）")
                personas = load_personas(self.server.personas_dir)
                model_assign_path = self.server.personas_dir / "model_assignment.json"
                model_assignments = None
                if model_assign_path.is_file():
                    raw_ma = json.loads(model_assign_path.read_text(encoding="utf-8"))
                    if isinstance(raw_ma, dict) and isinstance(raw_ma.get("assignments"), dict):
                        model_assignments = raw_ma["assignments"]

                keywords = _parse_csv_list(body.get("keywords"))
                pin_ids = _parse_csv_list(body.get("pin"))
                include_tags = _parse_csv_list(body.get("include_tags"))
                exclude_tags = _parse_csv_list(body.get("exclude_tags"))
                target_n = int(body.get("target_n") or 8)
                seed = int(body.get("seed") or 42)
                if target_n < 1 or target_n > 500:
                    raise ValueError("target_n 必须在 1 到 500 之间")

                filters = []
                if include_tags or exclude_tags:
                    filters.append({
                        "require": include_tags,
                        "exclude": exclude_tags,
                        "limit": target_n,
                    })

                roster = build_roster(
                    personas,
                    topic=str(ws.config.get("title") or ""),
                    history_paths=prior_history(ws),
                    keywords=keywords or None,
                    pin=pin_ids or None,
                    filters=filters or None,
                    recommend_target_n=None if filters else target_n,
                    personas_dir=self.server.personas_dir,
                    model_assignments=model_assignments,
                    paused_ids=paused_personas(model_assignments, self.server.models_path),
                    seed=seed,
                )
                ws.save_roster(roster)
                self._send_json({"ok": True, "roster": roster})
                return

            if path == "/api/project/revise":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                title = str(body.get("title") or "").strip()
                content = str(body.get("content") or "").strip()
                diff_note = str(body.get("diff_note") or "").strip()
                author_id = str(body.get("author_id") or "operator").strip()
                if not content:
                    raise ValueError("修订方案内容 content 不能为空")
                prop = ws.add_proposal(
                    branch_id=branch,
                    title=title or "修订方案",
                    content=content,
                    author_id=author_id,
                    diff_note=diff_note,
                )
                self._send_json({"ok": True, "proposal": prop})
                return

            if path == "/api/project/inject":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                kind = str(body.get("kind") or "news").strip()
                content = str(body.get("content") or "").strip()
                session_id = _validate_safe_id(str(body.get("session_id") or "manual"), "session_id")
                if not content:
                    raise ValueError("注入内容 content 不能为空")
                ev = ws.inject_intervention(
                    branch,
                    kind=kind,
                    content=content,
                    session_id=session_id,
                )
                self._send_json({"ok": True, "event": ev})
                return

            if path == "/api/project/fork":
                ws = self._open_project(body.get("path"))
                parent_branch = _validate_safe_id(str(body.get("parent_branch") or "main"), "parent_branch")
                new_branch = _validate_safe_id(str(body.get("new_branch") or ""), "new_branch")
                reason = str(body.get("reason") or "").strip()
                fork_at_seq = body.get("fork_at_seq")
                meta = ws.fork_branch(
                    new_branch,
                    from_branch=parent_branch,
                    at_seq=int(fork_at_seq) if fork_at_seq not in (None, "") else None,
                    reason=reason,
                )
                self._send_json({"ok": True, "branch": meta}, HTTPStatus.CREATED)
                return

            if path == "/api/project/briefing":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                session_id = _validate_safe_id(str(body.get("session_id") or "s_briefing"), "session_id")
                from_session = str(body.get("from_session") or "").strip()
                if not from_session:
                    raise ValueError("缺少源场次 from_session")
                from_session = _validate_safe_id(from_session, "from_session")
                out = run_briefing_session(
                    ws,
                    session_id=session_id,
                    from_session_id=from_session,
                    branch_id=branch,
                )
                self._send_json({"ok": True, "briefing": out})
                return

            if path == "/api/project/decide":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                raw_sid = str(body.get("session_id") or "").strip()
                if raw_sid:
                    session_id = _validate_safe_id(raw_sid, "session_id")
                else:
                    idx = 1
                    while (ws.sessions_dir / f"s_decision_{idx:02d}").exists():
                        idx += 1
                    session_id = f"s_decision_{idx:02d}"
                resolution = body.get("resolution") or None
                source_session = body.get("source_session") or None
                if source_session:
                    source_session = _validate_safe_id(str(source_session), "source_session")
                decision_maker = body.get("decision_maker") or None
                out = run_decision_session(
                    ws,
                    session_id=session_id,
                    branch_id=branch,
                    source_session_id=source_session,
                    resolution=resolution,
                    decision_maker_id=decision_maker,
                )
                self._send_json({"ok": True, "decision": out})
                return

            if path == "/api/project/estimate":
                ws = self._open_project(body.get("path"))
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                stage_type = str(body.get("stage_type") or "discussion").strip()
                rounds = int(body.get("rounds") or 2)
                groups = int(body.get("groups") or 2)
                steps = int(body.get("steps") or rounds or 3)
                fanout = int(body.get("fanout") if body.get("fanout") is not None else 2)
                moderator_mode = str(body.get("moderator_mode") or "scripted").strip()
                pids = _parse_csv_list(body.get("participants")) or None
                pdir = self.server.personas_dir
                res = execute_project_session(
                    ws,
                    stage_type=stage_type,
                    branch_id=branch,
                    personas_dir=pdir,
                    participant_ids=pids,
                    rounds=rounds,
                    moderator_mode=moderator_mode,
                    groups_count=groups,
                    steps=steps,
                    fanout=fanout,
                    dry_run=True,
                )
                est_calls = res["estimate"]["estimated_calls"]
                cli_args = [
                    "python", "-m", "mirosim.cli", "project", "run-session",
                    "--dir", str(ws.root),
                    "--stage-type", stage_type,
                    "--branch", branch,
                ]
                if stage_type == "diffusion":
                    cli_args.extend(["--steps", str(steps), "--fanout", str(fanout)])
                elif stage_type not in ("panel", "encounter"):
                    cli_args.extend(["--rounds", str(rounds), "--moderator-mode", moderator_mode])
                if stage_type == "breakout":
                    cli_args.extend(["--groups", str(groups)])
                if pdir:
                    cli_args.extend(["--personas", str(pdir)])
                cli_args.extend(["--backend", "openai", "--pool", "--max-calls", str(est_calls + 4)])
                if self.server.models_path != (ROOT / "config/model_tiers.yaml").resolve():
                    cli_args += ["--models", str(self.server.models_path)]
                res["cli_command"] = shlex.join(cli_args)
                self._send_json({"ok": True, **res})
                return

            if path == "/api/project/run-session":
                ws = self._open_project(body.get("path"))
                backend = str(body.get("backend") or "mock").strip()
                if backend != "mock":
                    raise PermissionError("为避免浏览器误消耗真实模型额度，Web 控制台仅支持 mock 离线试跑；真实模型请复制估算命令在终端运行")
                branch = _validate_safe_id(str(body.get("branch") or "main"), "branch")
                raw_sid = str(body.get("session_id") or "").strip()
                session_id = _validate_safe_id(raw_sid, "session_id") if raw_sid else None
                raw_brf = str(body.get("briefing_session") or "").strip()
                briefing_sid = _validate_safe_id(raw_brf, "briefing_session") if raw_brf else None
                stage_type = str(body.get("stage_type") or "discussion").strip()
                rounds = int(body.get("rounds") or 2)
                start_round = int(body.get("start_round") or 1)
                groups = int(body.get("groups") or 2)
                steps = int(body.get("steps") or rounds or 3)
                fanout = int(body.get("fanout") if body.get("fanout") is not None else 2)
                seed_pids = _parse_csv_list(body.get("seed_ids")) or None
                moderator_mode = str(body.get("moderator_mode") or "scripted").strip()
                moderator_style = str(body.get("moderator_style") or "neutral").strip()
                pids = _parse_csv_list(body.get("participants")) or None
                seed = int(body.get("seed") or 42)
                res = execute_project_session(
                    ws,
                    stage_type=stage_type,
                    session_id=session_id,
                    branch_id=branch,
                    personas_dir=self.server.personas_dir,
                    participant_ids=pids,
                    rounds=rounds,
                    start_round=start_round,
                    moderator_mode=moderator_mode,
                    moderator_style=moderator_style,
                    groups_count=groups,
                    steps=steps,
                    fanout=fanout,
                    seed_persona_ids=seed_pids,
                    briefing_session_id=briefing_sid,
                    backend="mock",
                    models_path=self.server.models_path,
                    use_pool=bool(body.get("use_pool", True)),
                    seed=seed,
                )
                self._send_json({"ok": True, **res})
                return

            self._send_json({"error": f"未找到接口: {path}"}, HTTPStatus.NOT_FOUND)


def create_server(
    root_dir: Path,
    *,
    personas_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    models_path: Path = ROOT / "config/model_tiers.yaml",
) -> MiroSimHTTPServer:
    """创建本地 Web 服务实例（仅允许监听本机回环地址，防止未鉴权远程访问）。"""
    if host.strip().lower() not in _LOOPBACK_HOSTS:
        raise ValueError(
            f"为防止未经认证的远程访问，mirosim serve 仅允许监听本机回环地址（{', '.join(sorted(_LOOPBACK_HOSTS))}），收到: {host}"
        )
    return MiroSimHTTPServer((host, port), root_dir=root_dir, personas_dir=personas_dir,
                             models_path=models_path)


def serve(
    root_dir: Path,
    *,
    personas_dir: Path | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    models_path: Path = ROOT / "config/model_tiers.yaml",
) -> None:
    """启动阻塞式本地 Web 观察与操作服务。"""
    server = create_server(root_dir, personas_dir=personas_dir, host=host, port=port, models_path=models_path)
    actual_host, actual_port = server.server_address[:2]
    print(f"MiroSim Web 已启动: http://{actual_host}:{actual_port}")
    print(f"  工作目录: {server.root_dir}")
    if server.personas_dir:
        print(f"  人物库  : {server.personas_dir}")
    print("按 Ctrl+C 停止服务。")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
