# ---
# title: ckpt_core/simple_cli.py
# description: 사람용 핵심 3명령(ckpt ls · ckpt go · ckpt save) 통합 UX 핸들러 (L2 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 명령어와 옵션이 많으면 사용자가 금방 잊어 쓰지 않게 되므로,
#   사람은 딱 3개 명령(`ckpt ls` 보기 · `ckpt go` 작업 · `ckpt save` 저장)만 기억하고
#   나머지 Git 스냅샷·이력 보관·대문 README 링크 갱신·검증은 뒤에서 자동 처리하도록 통합했다.
# [동작] 입력: ls/go/save 인자와 WorkspaceContext → 처리: 현재 폴더($PWD) 자동 판별,
#   ls(저장소 안이면 현재 상세/밖이거나 -a면 28개 전체), go(TTY 대화형 재개),
#   save(무인자 자동 요약 / 한 줄 메모 무토큰 저장 / 명시 플래그 호환 + 대문 README 자동 동기화) →
#   출력: POSIX 종료 코드(0/1).
# [확인] tests/test_simple_three_commands.py 3명령 종단간 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict, cli-audit --strict 통과.
# [한계] 스크립트·파이프 자동화용 세부 명령(query/ingest/tick/patch/diff/validate)은 그대로 병행 유지된다.
"""Human-first 3-command front door (`ckpt ls`, `ckpt go`, `ckpt save`)."""

from __future__ import annotations

import argparse
from dataclasses import replace

from ckpt_core.cli_handlers import handle_save as handle_explicit_save
from ckpt_core.cli_handlers import parse_meta_pairs
from ckpt_core.git_probe import resolve_session_id
from ckpt_core.ingest import build_extract_command
from ckpt_core.io_bounds import MAX_MANIFEST_FILE_BYTES, read_bounded_text
from ckpt_core.operations import README_INDEX_START, add_todo_task
from ckpt_core.pipe_cli import (
    DEFAULT_SNAP_TIMEOUT_SECONDS,
    DEFAULT_SUMMARIZE_PROMPT,
    _emit_dry_run,
    _emit_save_output,
    _execute_llm_snap,
    _load_existing_checkpoint_optional,
    handle_launch,
    load_inline_schema_json,
)
from ckpt_core.repository import CheckpointRepository, SaveResult
from ckpt_core.schema import CheckpointDocument, build_tasks_from_lists, utc_now_iso
from ckpt_core.workspace_cli import (
    WorkspaceContext,
    detect_current_repo,
    handle_here,
    handle_workspace,
    resolve_save_identity,
)


def maybe_refresh_readme_index(repository: CheckpointRepository) -> None:
    """Refresh sibling README.md link table silently when it opts in via CKPT_INDEX markers."""
    readme_path = repository.checkpoints_root.resolve().parent / "README.md"
    if not readme_path.is_file() or readme_path.is_symlink():
        return
    readme_text = read_bounded_text(readme_path, MAX_MANIFEST_FILE_BYTES, label="대문 README.md")
    if README_INDEX_START not in readme_text:
        return
    repository.update_readme_index(readme_path)


def handle_simple_ls(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt` (no args) or `ckpt ls`: current repo inside repo, else full workspace."""
    detected = detect_current_repo(context)
    show_all = getattr(args, "show_all", False) or getattr(args, "only_dirty", False)
    if detected is not None and not show_all:
        requested_format = getattr(args, "output_format", "table")
        here_format = requested_format if requested_format in ("json", "ndjson") else "text"
        here_args = argparse.Namespace(output_format=here_format, command="ls")
        return handle_here(here_args, repository, context)
    workspace_args = argparse.Namespace(
        agent=getattr(args, "agent", ""),
        only_dirty=getattr(args, "only_dirty", False),
        only_missing=False,
        only_open=False,
        no_git=getattr(args, "no_git", False),
        output_format=getattr(args, "output_format", "table"),
    )
    return handle_workspace(workspace_args, repository, context)


def handle_simple_go(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt go`: launch agy/claude in current repo, or guide user if outside repo."""
    detected = detect_current_repo(context)
    if detected is None and not args.repo_slug:
        requested_format = getattr(args, "output_format", "table")
        if requested_format in ("json", "ndjson"):
            return handle_simple_ls(
                argparse.Namespace(show_all=True, output_format=requested_format),
                repository,
                context,
            )
        print("안내: 작업할 저장소 폴더로 이동(cd)한 뒤 'ck go'를 실행하세요.\n")
        return handle_simple_ls(argparse.Namespace(show_all=True), repository, context)
    launch_args = argparse.Namespace(
        agent=args.agent,
        repo_slug=args.repo_slug,
        target_path=args.target_path,
        force_new=args.force_new,
        initial_prompt=args.initial_prompt,
        inject_prompt=args.inject_prompt,
        auto_snap=args.auto_save,
        timeout=args.timeout,
        dry_run=args.dry_run,
        output_format=args.output_format,
    )
    exit_code = handle_launch(launch_args, repository, context)
    if exit_code == 0 and args.auto_save and not args.dry_run:
        maybe_refresh_readme_index(repository)
    return exit_code


def _resolve_quick_session_id(
    agent: str,
    requested_session: str,
    existing: CheckpointDocument | None,
) -> str:
    """Resolve session ID from environment or preserve existing checkpoint's session."""
    env_session = resolve_session_id(agent, requested_session)
    if env_session != "none":
        return env_session
    return existing.session_id if existing else "none"


def _build_quick_document(
    identity: tuple[str, str, str],
    existing: CheckpointDocument | None,
    args: argparse.Namespace,
) -> CheckpointDocument:
    """Create or update CheckpointDocument quickly without invoking an LLM."""
    agent, repo_slug, target_path = identity
    now_iso = utc_now_iso()
    note_text = (args.quick_note or "").strip()
    title_text = note_text or (existing.title if existing else f"{repo_slug} 작업 체크포인트")
    session_id = _resolve_quick_session_id(agent, args.session_id, existing)
    default_prompt = existing.next_prompt if existing else f"ck ls 확인 후 {repo_slug} 작업 이어가줘"
    next_prompt = args.next_prompt or default_prompt
    if existing is not None:
        updated = replace(
            existing,
            title=title_text,
            state=args.status or existing.state,
            session_id=session_id,
            target_path=target_path,
            next_prompt=next_prompt,
            updated_at=now_iso,
            notes=args.notes or existing.notes,
        )
        for todo_text in args.todo_items:
            updated = add_todo_task(updated, todo_text, now_iso=now_iso)
        return updated
    tasks = build_tasks_from_lists(tuple(args.done_items), tuple(args.todo_items))
    return CheckpointDocument(
        agent=agent,
        repo_slug=repo_slug,
        title=title_text,
        state=args.status or "paused",
        session_id=session_id,
        target_path=target_path,
        next_prompt=next_prompt,
        created_at=now_iso,
        updated_at=now_iso,
        tasks=tasks,
        meta=parse_meta_pairs(args.meta),
        notes=args.notes,
    )


def _run_quick_save(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Save or update checkpoint locally without LLM tokens and refresh README."""
    identity = resolve_save_identity(args, context)
    agent, repo_slug, _target_path = identity
    existing = _load_existing_checkpoint_optional(repository, repo_slug, agent)
    document = _build_quick_document(identity, existing, args)
    result: SaveResult = repository.save(
        document,
        archive_previous=True,
        capture_git=not args.no_capture_git,
    )
    maybe_refresh_readme_index(repository)
    return _emit_save_output(result, args.output_format, "체크포인트 저장 완료")


def _run_auto_summary_save(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Summarize most recent agy/claude session via pipe, save atomically, and refresh README."""
    identity = resolve_save_identity(args, context)
    agent, _repo_slug, target_path = identity
    extract_argv = build_extract_command(
        agent,
        session_id="" if args.session_id == "auto" else args.session_id,
        schema_json_inline=load_inline_schema_json(),
        prompt_text=DEFAULT_SUMMARIZE_PROMPT,
        continue_recent=True,
    )
    if args.dry_run:
        return _emit_dry_run(extract_argv, target_path, args.output_format)
    result = _execute_llm_snap(
        identity,
        extract_argv,
        repository,
        timeout_seconds=args.timeout or DEFAULT_SNAP_TIMEOUT_SECONDS,
        explicit_session_id=args.session_id,
    )
    maybe_refresh_readme_index(repository)
    return _emit_save_output(result, args.output_format, "자동 요약 체크포인트 저장 완료")


def handle_smart_save(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle unified `ckpt save`: zero-arg auto summary, 1-arg quick note, or explicit flags."""
    if args.title and args.next_prompt:
        exit_code = handle_explicit_save(args, repository, context)
        if exit_code == 0:
            maybe_refresh_readme_index(repository)
        return exit_code
    if args.quick or args.quick_note or args.todo_items or args.done_items or args.title:
        if args.title and not args.quick_note:
            args.quick_note = args.title
        return _run_quick_save(args, repository, context)
    return _run_auto_summary_save(args, repository, context)
