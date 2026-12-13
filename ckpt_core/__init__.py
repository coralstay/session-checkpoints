# ---
# title: ckpt_core/__init__.py
# description: session-checkpoints 공식 Python 소프트웨어 개발 키트(Software Development Kit) 공개 진입점
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 외부 워크플로우·자동화 스크립트·테스트가 내부 모듈 경로에 결합하지 않고 단일 공개 API로
#   CheckpointRepository와 순수 도메인 모델·상태 전이 연산을 임포트할 수 있도록 파사드를 제공한다.
# [동작] schema·operations·git_probe·repository 핵심 심볼을 재노출한다.
# [확인] python3 -B -m unittest, ruff check --no-cache, arch-fitness.py --strict,
#   source-header lint --strict 통과로 확인한다.
# [한계] Python 3.9+ 표준 라이브러리만 사용한다.
"""Public Python Software Development Kit (SDK) for session-checkpoints."""

from __future__ import annotations

from ckpt_core.git_probe import (
    GitDriftReport,
    capture_git_snapshot,
    compare_git_drift,
    resolve_session_id,
)
from ckpt_core.ingest import (
    DEFAULT_SUMMARIZE_PROMPT,
    IngestedPayload,
    build_extract_command,
    build_launch_command,
    parse_agent_pipe_output,
)
from ckpt_core.operations import (
    CheckpointDiff,
    CheckpointPatch,
    QueryCriteria,
    add_todo_task,
    apply_checkpoint_patch,
    compute_checkpoint_diff,
    filter_checkpoints,
    render_checkpoint_markdown,
    toggle_task_done,
)
from ckpt_core.repository import CheckpointRepository, SaveResult
from ckpt_core.schema import (
    ALLOWED_AGENTS,
    ALLOWED_STATES,
    SCHEMA_VERSION,
    CheckpointDocument,
    GitSnapshot,
    TaskItem,
    ValidationIssue,
    build_resume_command,
    build_tasks_from_lists,
    detect_secret_leaks,
    dump_checkpoint_json,
    parse_checkpoint_dict,
    utc_now_iso,
    validate_agent_name,
    validate_checkpoint_document,
    validate_repo_slug,
    validate_state_name,
)
from ckpt_core.workspace import (
    WorkspaceRepo,
    WorkspaceStatusRow,
    build_workspace_matrix,
    detect_repo_from_cwd,
    load_workspace_repos,
)

__all__ = [
    "ALLOWED_AGENTS",
    "ALLOWED_STATES",
    "DEFAULT_SUMMARIZE_PROMPT",
    "SCHEMA_VERSION",
    "CheckpointDiff",
    "CheckpointDocument",
    "CheckpointPatch",
    "CheckpointRepository",
    "GitDriftReport",
    "GitSnapshot",
    "IngestedPayload",
    "QueryCriteria",
    "SaveResult",
    "TaskItem",
    "ValidationIssue",
    "WorkspaceRepo",
    "WorkspaceStatusRow",
    "add_todo_task",
    "apply_checkpoint_patch",
    "build_extract_command",
    "build_launch_command",
    "build_resume_command",
    "build_tasks_from_lists",
    "build_workspace_matrix",
    "capture_git_snapshot",
    "compare_git_drift",
    "compute_checkpoint_diff",
    "detect_repo_from_cwd",
    "detect_secret_leaks",
    "dump_checkpoint_json",
    "filter_checkpoints",
    "load_workspace_repos",
    "parse_agent_pipe_output",
    "parse_checkpoint_dict",
    "render_checkpoint_markdown",
    "resolve_session_id",
    "toggle_task_done",
    "utc_now_iso",
    "validate_agent_name",
    "validate_checkpoint_document",
    "validate_repo_slug",
    "validate_state_name",
]
