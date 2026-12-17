# ---
# title: ckpt_core/pipe_cli.py
# description: agy/claude 파이프 수신(ingest)·사후 1줄 스냅(snap)·대화형 실행(launch)·스키마/프롬프트 출력 핸들러 (L2 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] agy와 claude를 순수 Unix 파이프(`| ckpt ingest`), 대화형 종료 후 1줄 요약(`ckpt snap`),
#   대화형 TTY 래퍼(`ckpt launch`) 세 가지 방식으로 모두 안전하게 연결해 체크포인트 누락을 없앤다.
# [동작] 입력: stdin 파이프 출력 또는 현재 작업 디렉터리 저장소 컨텍스트 →
#   처리: JSON Schema/프롬프트 제공, agy/claude 출력 파싱 및 소유권 검증 후 원자 저장,
#   TTY 보존 대화형 실행 및 선택적 --auto-snap 후처리 → 출력: POSIX 종료 코드(0/1).
# [확인] tests/test_pipe_and_launch.py 픽스처 파이프·스텁 agy/claude·dry-run·auto-snap 테스트,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 실제 모델 API 호출 품질은 외부 agy/claude CLI에 의존하며, 시크릿·소유권 위반 시 Fail-Closed로 거부한다.
"""Pipe ingestion (`ingest`), one-line post-session `snap`, and TTY-safe `launch` CLI handlers."""

from __future__ import annotations

import argparse
import json
import shlex
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from ckpt_core.git_probe import resolve_session_id
from ckpt_core.ingest import (
    DEFAULT_SUMMARIZE_PROMPT,
    IngestedPayload,
    build_extract_command,
    build_launch_command,
    parse_agent_pipe_output,
)
from ckpt_core.io_bounds import (
    MAX_MANIFEST_FILE_BYTES,
    MAX_PIPE_INPUT_BYTES,
    read_bounded_stream,
    read_bounded_text,
    run_bounded_subprocess,
)
from ckpt_core.operations import CheckpointPatch
from ckpt_core.repository import CheckpointRepository, SaveResult
from ckpt_core.schema import (
    CheckpointDocument,
    build_tasks_from_lists,
    utc_now_iso,
)
from ckpt_core.workspace_cli import (
    WorkspaceContext,
    resolve_save_identity,
)

SCHEMA_FILE_PATH = Path(__file__).resolve().parent.parent / "schemas" / "checkpoint-extract.schema.json"
DEFAULT_SNAP_TIMEOUT_SECONDS = 180


def load_inline_schema_json() -> str:
    """Load checkpoint extraction JSON Schema as a compact single-line JSON string."""
    schema_text = read_bounded_text(SCHEMA_FILE_PATH, MAX_MANIFEST_FILE_BYTES, label="스키마 파일")
    schema_object = json.loads(schema_text)
    return json.dumps(schema_object, ensure_ascii=False, separators=(",", ":"))


def _load_existing_checkpoint_optional(
    repository: CheckpointRepository,
    repo_slug: str,
    agent: str,
) -> CheckpointDocument | None:
    """Return existing CheckpointDocument if present, otherwise None."""
    try:
        return repository.load_one(repo_slug, agent)
    except LookupError:
        return None


def _merge_ingested_to_document(
    ingested: IngestedPayload,
    identity: tuple[str, str, str],
    existing: CheckpointDocument | None,
    explicit_session_id: str,
) -> CheckpointDocument:
    """Merge extracted payload with local identity, preserving created_at and detail_doc."""
    agent, repo_slug, target_path = identity
    now_iso = utc_now_iso()
    session_id = _select_effective_session_id(
        agent, ingested.detected_session_id, explicit_session_id, existing
    )
    existing_meta = existing.meta_dict() if existing else {}
    for meta_key, meta_value in ingested.meta:
        existing_meta[meta_key] = meta_value
    merged_meta = tuple(sorted(existing_meta.items()))
    tasks = build_tasks_from_lists(ingested.done_items, ingested.todo_items)
    return CheckpointDocument(
        agent=agent,
        repo_slug=repo_slug,
        title=ingested.title,
        state=ingested.state,
        session_id=session_id,
        target_path=target_path,
        next_prompt=ingested.next_prompt,
        created_at=existing.created_at if existing else now_iso,
        updated_at=now_iso,
        tasks=tasks,
        detail_doc=existing.detail_doc if existing else "",
        git_snapshot=existing.git_snapshot if existing else None,
        meta=merged_meta,
        notes=ingested.notes,
    )


def _select_effective_session_id(
    agent: str,
    detected_session_id: str,
    explicit_session_id: str,
    existing: CheckpointDocument | None,
) -> str:
    """Select session ID by priority: explicit flag > CLI envelope > env auto > existing > none."""
    cleaned_explicit = explicit_session_id.strip()
    if cleaned_explicit and cleaned_explicit.lower() != "auto":
        return cleaned_explicit
    if detected_session_id:
        return detected_session_id
    env_detected = resolve_session_id(agent, "auto")
    if env_detected != "none":
        return env_detected
    if existing and existing.session_id and existing.session_id != "none":
        return existing.session_id
    return "none"


def _emit_save_output(result: SaveResult, output_format: str, label: str) -> int:
    """Emit standardized JSON or human-readable confirmation after persisting."""
    if output_format == "json":
        payload: dict[str, Any] = {
            "json_path": str(result.json_path),
            "markdown_path": str(result.markdown_path),
            "archived_path": str(result.archived_path) if result.archived_path else None,
            "checkpoint": result.document.to_api_dict(),
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"{label}: {result.json_path}")
    print(f"파생 문서: {result.markdown_path}")
    if result.archived_path:
        print(f"이전 스냅샷 보관: {result.archived_path}")
    return 0


def handle_schema(args: argparse.Namespace) -> int:
    """Handle `ckpt schema` printing either schema file path or compact JSON Schema."""
    if args.print_path:
        print(str(SCHEMA_FILE_PATH))
        return 0
    print(load_inline_schema_json())
    return 0


def handle_prompt(args: argparse.Namespace) -> int:
    """Handle `ckpt prompt` printing standard summarization prompt for raw CLI pipes."""
    _ = args
    print(DEFAULT_SUMMARIZE_PROMPT)
    return 0


def handle_ingest(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt ingest` reading agy/claude json or stream-json from stdin/file."""
    identity = resolve_save_identity(args, context)
    if args.input_path == "-":
        raw_text = read_bounded_stream(sys.stdin, MAX_PIPE_INPUT_BYTES, label="파이프 입력(stdin)")
    else:
        raw_text = read_bounded_text(
            Path(args.input_path), MAX_PIPE_INPUT_BYTES, label="파이프 입력 파일"
        )
    if args.tee and raw_text:
        print(raw_text, file=sys.stderr, end="" if raw_text.endswith("\n") else "\n")
    ingested = parse_agent_pipe_output(raw_text)
    agent, repo_slug, _target_path = identity
    existing = _load_existing_checkpoint_optional(repository, repo_slug, agent)
    document = _merge_ingested_to_document(ingested, identity, existing, args.session_id)
    result = repository.save(
        document,
        archive_previous=not args.no_archive,
        capture_git=not args.no_capture_git,
    )
    return _emit_save_output(result, args.output_format, "파이프 수집 완료")


def _execute_llm_snap(
    identity: tuple[str, str, str],
    extract_argv: list[str],
    repository: CheckpointRepository,
    *,
    timeout_seconds: int,
    explicit_session_id: str,
) -> SaveResult:
    """Run agy/claude non-interactive JSON extraction and ingest output atomically."""
    agent, repo_slug, target_path = identity
    completed = run_bounded_subprocess(
        extract_argv,
        cwd=target_path,
        timeout_seconds=timeout_seconds,
    )
    if completed.returncode != 0:
        stderr_snippet = completed.stderr.strip() or completed.stdout.strip()
        raise RuntimeError(
            f"에이전트 요약 명령 실패(종료 {completed.returncode}): {stderr_snippet}"
        )
    ingested = parse_agent_pipe_output(completed.stdout)
    existing = _load_existing_checkpoint_optional(repository, repo_slug, agent)
    document = _merge_ingested_to_document(ingested, identity, existing, explicit_session_id)
    return repository.save(document, archive_previous=True, capture_git=True)


def handle_snap(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt snap` running post-session agent summary pipe or zero-token Git snap."""
    identity = resolve_save_identity(args, context)
    agent, repo_slug, target_path = identity
    if args.no_llm:
        patch_spec = CheckpointPatch(state=args.state, notes=args.notes)
        result = repository.patch(
            repo_slug,
            patch_spec,
            agent=agent,
            archive_previous=True,
            capture_git=True,
        )
        return _emit_save_output(result, args.output_format, "무토큰 스냅샷 갱신 완료")
    prompt_text = args.prompt_text or DEFAULT_SUMMARIZE_PROMPT
    extract_argv = build_extract_command(
        agent,
        session_id=args.session_id,
        schema_json_inline=load_inline_schema_json(),
        prompt_text=prompt_text,
        continue_recent=True,
    )
    if args.dry_run:
        return _emit_dry_run(extract_argv, target_path, args.output_format)
    result = _execute_llm_snap(
        identity,
        extract_argv,
        repository,
        timeout_seconds=args.timeout,
        explicit_session_id=args.session_id,
    )
    return _emit_save_output(result, args.output_format, "자동 요약 체크포인트 저장 완료")


def _emit_dry_run(argv: list[str], cwd_path: str, output_format: str) -> int:
    """Print planned argv safely without executing external binaries."""
    if output_format == "json":
        print(json.dumps({"dry_run": True, "cwd": cwd_path, "argv": argv}, ensure_ascii=False, indent=2))
        return 0
    print(f"DRY-RUN (cwd={cwd_path}):")
    print(f"  {shlex.join(argv)}")
    return 0


def _prepare_launch_plan(
    agent: str,
    existing: CheckpointDocument | None,
    args: argparse.Namespace,
) -> tuple[list[str], str]:
    """Build interactive launch argv and effective session ID for optional --auto-snap."""
    resumed_session = "" if args.force_new else (existing.session_id if existing else "")
    needs_claude_uuid = (
        agent in ("claude", "claude-other")
        and (args.force_new or not resumed_session or resumed_session == "none")
    )
    new_claude_uuid = (
        ("00000000-0000-4000-8000-000000000000" if getattr(args, "dry_run", False) else str(uuid.uuid4()))
        if needs_claude_uuid
        else ""
    )
    should_inject = args.inject_prompt or args.force_new
    initial_prompt = args.initial_prompt or (
        existing.next_prompt if (existing and should_inject) else ""
    )
    launch_argv = build_launch_command(
        agent,
        session_id=resumed_session,
        initial_prompt=initial_prompt,
        force_new=args.force_new,
        new_claude_uuid=new_claude_uuid,
    )
    return launch_argv, (resumed_session or new_claude_uuid)


def _resolve_launch_target(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> tuple[tuple[str, str, str], CheckpointDocument | None]:
    """Resolve launch (agent, repo_slug, target_path) from saved slug or current CWD repo."""
    if args.repo_slug:
        saved = _load_existing_checkpoint_optional(repository, args.repo_slug, args.agent)
        if saved is not None:
            resolved_agent = args.agent or saved.agent
            resolved_target = args.target_path or saved.target_path
            return (resolved_agent, saved.repo_slug, resolved_target), saved
    identity = resolve_save_identity(args, context)
    agent, repo_slug, _target_path = identity
    return identity, _load_existing_checkpoint_optional(repository, repo_slug, agent)


def handle_launch(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt launch` starting interactive TTY agy/claude with optional --auto-snap."""
    identity, existing = _resolve_launch_target(args, repository, context)
    agent, _repo_slug, target_path = identity
    launch_argv, snap_session = _prepare_launch_plan(agent, existing, args)
    if args.dry_run:
        return _emit_dry_run(launch_argv, target_path, args.output_format)
    completed = subprocess.run(launch_argv, cwd=target_path, check=False)
    if completed.returncode != 0:
        return completed.returncode
    if not args.auto_snap:
        print(
            "팁: 체크포인트 저장은 'ck save' (대화 자동 요약) 또는 "
            "'ck save \"한 줄 메모\"' (무토큰 즉시 저장) 를 실행하세요."
        )
        return 0
    extract_argv = build_extract_command(
        agent,
        session_id=snap_session,
        schema_json_inline=load_inline_schema_json(),
        prompt_text=DEFAULT_SUMMARIZE_PROMPT,
        continue_recent=True,
    )
    result = _execute_llm_snap(
        identity,
        extract_argv,
        repository,
        timeout_seconds=args.timeout,
        explicit_session_id=snap_session,
    )
    return _emit_save_output(result, args.output_format, "종료 후 자동 체크포인트 저장 완료")
