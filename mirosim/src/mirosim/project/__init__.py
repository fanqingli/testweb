"""通用项目工作区与灵活场次引擎（docs/08）。"""
from mirosim.project.workspace import ProjectWorkspace, VALID_RESOLUTIONS, VALID_STAGE_TYPES
from mirosim.project.bridge_sessions import (
    VALID_MINDSHARE_STAGES,
    run_diffusion_session,
    run_panel_session,
)
from mirosim.project.runner import (
    SessionMockBackend,
    VALID_RUNNABLE_STAGES,
    estimate_session_calls,
    execute_project_session,
    load_project_participants,
)
from mirosim.project.session_engine import (
    VALID_MODERATOR_MODES,
    VALID_SPEECH_ACTS,
    compute_three_layer_outcome,
    run_breakout_session,
    run_briefing_session,
    run_caucus_session,
    run_decision_session,
    run_discussion_round,
    run_discussion_session,
)

__all__ = [
    "ProjectWorkspace",
    "SessionMockBackend",
    "VALID_RESOLUTIONS",
    "VALID_RUNNABLE_STAGES",
    "VALID_STAGE_TYPES",
    "VALID_MODERATOR_MODES",
    "VALID_MINDSHARE_STAGES",
    "VALID_SPEECH_ACTS",
    "compute_three_layer_outcome",
    "estimate_session_calls",
    "execute_project_session",
    "load_project_participants",
    "run_panel_session",
    "run_diffusion_session",
    "run_discussion_round",
    "run_discussion_session",
    "run_breakout_session",
    "run_caucus_session",
    "run_briefing_session",
    "run_decision_session",
]
