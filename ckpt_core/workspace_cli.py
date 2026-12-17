# ---
# title: ckpt_core/workspace_cli.py
# description: 현재 작업 디렉터리($PWD) 자동 인식 헬퍼 및 ckpt here / ckpt workspace 명령 핸들러 (L2 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-17'
# ---
# [왜] 특정 저장소로 cd해 작업·저장하는 일상 흐름에서 --agent/--repo/--target-path 반복 입력을 없애고,
#   소유권 경계(antigravity/claude/claude-other)를 자동 강제하며 전 저장소 28개 현황판을 제공하기 위해 분리했다.
# [동작] 입력: WorkspaceContext(workspace_root, repos_tsv, cwd)와 argparse.Namespace →
#   처리: repos.tsv 기반 최장접두 저장소 판별, 소유권 불일치 Fail-Closed 차단,
#   ckpt here 상세/안내 출력, ckpt workspace 매트릭스(table/json/ndjson) 출력 → 출력: POSIX 종료 코드(0/1).
# [확인] tests/test_workspace_and_here.py CWD 자동감지·소유권 차단·매트릭스 테스트,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] repos.tsv에 없는 임의 디렉터리에서는 자동 추측하지 않고 명시 인자를 요구한다.
"""CWD auto-detection helpers and `ckpt here` / `ckpt workspace` CLI handlers."""

from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ckpt_core.git_probe import capture_git_snapshot
from ckpt_core.repository import CheckpointRepository
from ckpt_core.schema import CheckpointDocument, build_resume_command
from ckpt_core.workspace import (
    NULL_OWNER,
    WorkspaceRepo,
    WorkspaceStatusRow,
    build_workspace_matrix,
    detect_repo_from_cwd,
    load_workspace_repos,
)


@dataclass(frozen=True)
class WorkspaceContext:
    """Resolved workspace registry location and caller working directory."""

    workspace_root: Path
    repos_tsv: Path | None
    cwd: Path


def detect_current_repo(context: WorkspaceContext) -> WorkspaceRepo | None:
    """Detect the registered repository containing context.cwd."""
    repos = load_workspace_repos(context.workspace_root, context.repos_tsv)
    return detect_repo_from_cwd(context.cwd, repos)


def _infer_agent_from_env() -> str:
    """Infer active agent namespace from standard Antigravity/Claude session env vars."""
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip():
        return "antigravity"
    if os.environ.get("CLAUDE_SESSION_ID", "").strip():
        return "claude"
    return ""


def _resolve_effective_owner(owner: str) -> str:
    """Return concrete owner agent, or infer from env when repository owner is null."""
    if owner and owner != NULL_OWNER:
        return owner
    return _infer_agent_from_env()


def resolve_slug_and_agent(
    repo_slug: str | None,
    agent: str,
    context: WorkspaceContext,
) -> tuple[str, str]:
    """Use explicit repo_slug when given, or infer (slug, owner) from current directory."""
    if repo_slug:
        return repo_slug, agent
    detected = detect_current_repo(context)
    if detected is None:
        raise ValueError(
            "현재 디렉터리가 등록된 저장소(repos.tsv) 안이 아닙니다. 저장소 슬러그를 명시하세요."
        )
    return detected.slug, agent or _resolve_effective_owner(detected.owner)


def resolve_positional_repo_and_value(
    first_arg: str,
    second_arg: str | None,
    agent: str,
    context: WorkspaceContext,
) -> tuple[str, str, str]:
    """Support both `ckpt tick T01` (CWD repo) and `ckpt tick <repo> T01` (explicit repo)."""
    if second_arg is not None:
        return first_arg, second_arg, agent
    resolved_slug, resolved_agent = resolve_slug_and_agent(None, agent, context)
    return resolved_slug, first_arg, resolved_agent


def _enforce_repo_ownership(
    detected: WorkspaceRepo | None,
    repo_slug: str,
    agent: str,
) -> None:
    """Block saving another agent's checkpoint for a repository owned by a different agent."""
    if detected is None or repo_slug != detected.slug:
        return
    if detected.owner in ("", NULL_OWNER):
        return
    if agent not in ("", "human", detected.owner):
        raise ValueError(
            f"소유권 경계 오류: {detected.relative_path}의 담당은 {detected.owner!r}입니다 "
            f"({agent!r}로 저장할 수 없습니다)."
        )


def _validate_required_identity(
    detected: WorkspaceRepo | None,
    agent: str,
    repo_slug: str,
    target_path: str,
) -> None:
    """Ensure resolved (agent, repo_slug, target_path) are non-empty, Fail-Closed."""
    if detected is not None and detected.owner == NULL_OWNER and not agent:
        raise ValueError(
            f"소유자가 null인 공용 저장소({detected.relative_path})입니다. "
            "--agent antigravity 또는 --agent claude를 지정하세요."
        )
    required_pairs = (("--agent", agent), ("--repo", repo_slug), ("--target-path", target_path))
    missing = [flag for flag, value in required_pairs if not value]
    if missing:
        joined = ", ".join(missing)
        raise ValueError(
            f"현재 디렉터리에서 저장소를 자동 인식할 수 없습니다. 필수 옵션을 지정하세요: {joined}"
        )


def resolve_save_identity(
    args: argparse.Namespace,
    context: WorkspaceContext,
) -> tuple[str, str, str]:
    """Infer missing --agent/--repo/--target-path from CWD and enforce ownership bounds."""
    detected = detect_current_repo(context)
    default_slug = detected.slug if detected else ""
    default_agent = _resolve_effective_owner(detected.owner) if detected else ""
    default_target = str(detected.absolute_path) if detected else ""
    repo_slug = args.repo_slug or default_slug
    agent = args.agent or default_agent
    target_path = args.target_path or default_target
    _enforce_repo_ownership(detected, repo_slug, agent)
    _validate_required_identity(detected, agent, repo_slug, target_path)
    return agent, repo_slug, target_path


def _find_checkpoint_for_repo(
    repository: CheckpointRepository,
    detected: WorkspaceRepo,
) -> CheckpointDocument | None:
    """Look up existing checkpoint matching detected repository owner and slug."""
    documents, _issues = repository.load_all()
    for document in documents:
        if document.agent == detected.owner and document.repo_slug == detected.slug:
            return document
    resolved_repo = str(detected.absolute_path.resolve())
    for document in documents:
        if document.target_path and str(Path(document.target_path).expanduser().resolve()) == resolved_repo:
            return document
    return None


def _print_here_text(
    detected: WorkspaceRepo,
    document: CheckpointDocument | None,
    live_git_text: str,
    drift_reasons: tuple[str, ...],
) -> None:
    """Render concise human-readable `ckpt here` status for current repository."""
    print(f"# 현재 저장소: {detected.relative_path} (슬러그: {detected.slug} | 담당: {detected.owner})")
    print(f"- 경로: {detected.absolute_path}")
    print(f"- 실시간 Git: {live_git_text}")
    if document is None:
        print("- 체크포인트: 없음 (아직 저장된 체크포인트가 없습니다)")
        if detected.owner == NULL_OWNER:
            print(
                '- 다음 실행: ck go --agent antigravity|claude | '
                'ck save --agent antigravity|claude "메모"'
            )
        else:
            print(
                '- 다음 실행: ck go (작업 시작) | ck save (자동 요약) | '
                'ck save "메모" (무토큰 저장)'
            )
        return
    done_count = sum(1 for task in document.tasks if task.done)
    todo_tasks = [task for task in document.tasks if not task.done]
    resume_command = build_resume_command(document.agent, document.session_id) or "(없음)"
    print(
        f"- 체크포인트: [{document.state}] {document.title} "
        f"(완료 {done_count} · 남은 {len(todo_tasks)} | 갱신 {document.updated_at})"
    )
    print(f"- 재개 명령: {resume_command}")
    print(f"- 다음 지시문: {document.next_prompt}")
    for task in todo_tasks:
        print(f"  - [ ] {task.task_id} {task.text}")
    if drift_reasons:
        print("주의: 체크포인트 이후 Git 상태 변경:", file=sys.stderr)
        for reason in drift_reasons:
            print(f"  - {reason}", file=sys.stderr)


def _emit_here_pipe_output(
    command_name: str,
    output_format: str,
    detected: WorkspaceRepo,
    document: CheckpointDocument | None,
    live_git: Any,
    drift_report: Any,
) -> int:
    """Emit structured JSON envelope or NDJSON record for `ck here` / `ck ls` inside a repo."""
    repo_item = {
        "path": str(detected.absolute_path),
        "relative_path": detected.relative_path,
        "absolute_path": str(detected.absolute_path),
        "slug": detected.slug,
        "owner": None if detected.owner == NULL_OWNER else detected.owner,
        "live_git": live_git.to_dict() if live_git else None,
        "checkpoint": document.to_api_dict() if document else None,
        "git_drift": drift_report.to_dict() if drift_report else None,
    }
    if output_format == "ndjson":
        record = {
            "schema_version": 1,
            "tool": "ck",
            "command": command_name,
            "verdict": "PASS",
            **repo_item,
        }
        print(json.dumps(record, ensure_ascii=False), flush=True)
        return 0
    payload: dict[str, Any] = {
        "schema_version": 1,
        "tool": "ck",
        "command": command_name,
        "verdict": "PASS",
        "summary": {"slug": detected.slug, "has_checkpoint": document is not None},
        "items": [repo_item],
        **repo_item,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def handle_here(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt here` inspecting current working directory repository and checkpoint."""
    detected = detect_current_repo(context)
    if detected is None:
        print(
            f"오류: 현재 디렉터리({context.cwd})가 등록된 저장소(repos.tsv) 안이 아닙니다.",
            file=sys.stderr,
        )
        return 1
    document = _find_checkpoint_for_repo(repository, detected)
    live_git = capture_git_snapshot(str(detected.absolute_path))
    drift_report = repository.check_git_drift(document) if document else None
    if args.output_format in ("json", "ndjson"):
        command_name = getattr(args, "command", None) or "here"
        return _emit_here_pipe_output(
            command_name, args.output_format, detected, document, live_git, drift_report
        )
    live_git_text = (
        f"branch={live_git.branch}, head={live_git.head_sha}, dirty={live_git.dirty_count}"
        if live_git
        else "(Git 저장소 아님)"
    )
    drift_reasons = drift_report.reasons if (drift_report and drift_report.drifted) else ()
    _print_here_text(detected, document, live_git_text, drift_reasons)
    return 0


def _filter_workspace_rows(
    rows: list[WorkspaceStatusRow],
    args: argparse.Namespace,
) -> list[WorkspaceStatusRow]:
    """Filter workspace matrix rows by agent, dirty, missing, or open flags."""
    filtered: list[WorkspaceStatusRow] = []
    for row in rows:
        if args.agent and row.repo.owner != args.agent:
            continue
        if args.only_dirty and (row.live_git is None or row.live_git.dirty_count == 0):
            continue
        if args.only_missing and row.checkpoint is not None:
            continue
        if args.only_open and (row.checkpoint is None or row.checkpoint.state == "done"):
            continue
        filtered.append(row)
    return filtered


def _print_workspace_table(rows: list[WorkspaceStatusRow]) -> None:
    """Print aligned human-readable workspace matrix across registered repositories."""
    if not rows:
        print("조건에 해당하는 저장소가 없습니다.")
        return
    print(f"{'상태':8s} {'담당':13s} {'dirty':>6s} {'할일':>7s}  {'슬러그':36s} {'경로'}")
    print("-" * 100)
    for row in rows:
        state_label = row.checkpoint.state if row.checkpoint else "none"
        dirty_text = str(row.live_git.dirty_count) if row.live_git else "-"
        if row.checkpoint:
            done_count = sum(1 for task in row.checkpoint.tasks if task.done)
            todo_count = len(row.checkpoint.tasks) - done_count
            progress_text = f"{done_count}/{todo_count}"
        else:
            progress_text = "-"
        drift_mark = " *" if row.git_drifted else ""
        print(
            f"{state_label:8s} {row.repo.owner:13s} {dirty_text:>6s} {progress_text:>7s}  "
            f"{row.repo.slug:36s} {row.repo.relative_path}{drift_mark}"
        )


def handle_workspace(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt workspace` listing all repos.tsv repositories with checkpoint + Git status."""
    repos = load_workspace_repos(context.workspace_root, context.repos_tsv)
    if not repos:
        print("오류: repos.tsv에서 등록된 저장소를 찾지 못했습니다.", file=sys.stderr)
        return 1
    documents, _issues = repository.load_all()
    rows = build_workspace_matrix(repos, documents, probe_git=not args.no_git)
    filtered = _filter_workspace_rows(rows, args)
    if args.output_format == "json":
        repo_rows = [{"path": str(row.repo.absolute_path), **row.to_dict()} for row in filtered]
        payload = {
            "schema_version": 1,
            "tool": "ck",
            "command": "workspace",
            "verdict": "PASS",
            "summary": {"total_repos": len(repos), "matched": len(filtered)},
            "items": repo_rows,
            "total_repos": len(repos),
            "matched_count": len(filtered),
            "repositories": [row.to_dict() for row in filtered],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if args.output_format == "ndjson":
        for row in filtered:
            record = {
                "schema_version": 1,
                "tool": "ck",
                "command": "workspace",
                "verdict": "PASS",
                "path": str(row.repo.absolute_path),
                **row.to_dict(),
            }
            print(json.dumps(record, ensure_ascii=False), flush=True)
        return 0
    _print_workspace_table(filtered)
    return 0
