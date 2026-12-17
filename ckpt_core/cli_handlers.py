# ---
# title: ckpt_core/cli_handlers.py
# description: 프로그래머블 ckpt 명령줄 서브명령 핸들러 및 table/text/json/ndjson 출력 포매터 (L2 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-17'
# ---
# [왜] 얇은 진입점(ckpt.py)에서 서브명령 실행·표준입력 JSON 배치 반영·포맷 출력을 분리해
#   모듈 길이와 순환 복잡도를 낮추고 파이프라인 친화적 입출력(JSON/NDJSON/stdin)을 일관되게 제공한다.
# [동작] 입력: argparse.Namespace와 CheckpointRepository → 처리: list/query/show/resume/save/
#   apply/tick/add-todo/patch/diff/render/validate 호출 및 출력 직렬화 → 출력: POSIX 종료 코드(0/1).
# [확인] tests/test_repository_and_cli.py 파이프라인·상태전이·차분·드리프트 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] 인자 파싱과 종료 코드 2 처리는 ckpt.py argparse 계층이 담당한다.
"""Subcommand handlers and formatters for the programmable ckpt CLI."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ckpt_core.git_probe import resolve_session_id
from ckpt_core.io_bounds import (
    MAX_PIPE_INPUT_BYTES,
    read_bounded_stream,
    read_bounded_text,
)
from ckpt_core.operations import CheckpointPatch, QueryCriteria, filter_checkpoints
from ckpt_core.repository import CheckpointRepository, SaveResult
from ckpt_core.schema import (
    CheckpointDocument,
    build_resume_command,
    build_tasks_from_lists,
    utc_now_iso,
)
from ckpt_core.workspace_cli import (
    WorkspaceContext,
    resolve_positional_repo_and_value,
    resolve_save_identity,
    resolve_slug_and_agent,
)


def parse_meta_pairs(raw_pairs: list[str]) -> tuple[tuple[str, str], ...]:
    """Parse CLI key=value pairs into an immutable tuple of string pairs."""
    parsed: list[tuple[str, str]] = []
    for raw_pair in raw_pairs:
        if "=" not in raw_pair:
            raise ValueError(f"메타데이터는 key=value 형식이어야 합니다: {raw_pair!r}")
        key_part, value_part = raw_pair.split("=", 1)
        cleaned_key = key_part.strip()
        if not cleaned_key:
            raise ValueError(f"메타데이터 키가 비어 있습니다: {raw_pair!r}")
        parsed.append((cleaned_key, value_part.strip()))
    return tuple(sorted(dict(parsed).items()))


def _format_save_result(result: SaveResult) -> dict[str, Any]:
    """Serialize SaveResult for JSON CLI responses."""
    return {
        "json_path": str(result.json_path),
        "markdown_path": str(result.markdown_path),
        "archived_path": str(result.archived_path) if result.archived_path else None,
        "checkpoint": result.document.to_api_dict(),
    }


def _print_table_row(document: CheckpointDocument) -> None:
    """Print one human-readable checkpoint summary block for table output."""
    done_count = sum(1 for task in document.tasks if task.done)
    todo_items = [task for task in document.tasks if not task.done]
    next_todo = f"{todo_items[0].task_id} {todo_items[0].text}" if todo_items else "(남은 할 일 없음)"
    resume_command = build_resume_command(document.agent, document.session_id) or "(세션 ID 없음)"
    print(
        f"[{document.state:6s}] {document.agent}/{document.repo_slug} "
        f"(완료 {done_count} · 남은 {len(todo_items)}) | {document.updated_at[:10]} | {document.title}"
    )
    print(f"         다음: {next_todo}")
    print(f"         재개: {resume_command}")


def _ck_envelope(
    command: str,
    verdict: str,
    summary: dict[str, Any],
    items: list[dict[str, Any]],
    extra: dict[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "tool": "ck",
        "command": command,
        "verdict": verdict,
        "summary": summary,
        "items": items,
        **extra,
    }


def _checkpoint_pipe_item(document: CheckpointDocument, *, command: str = "query") -> dict[str, Any]:
    data = document.to_api_dict()
    return {
        "schema_version": 1,
        "tool": "ck",
        "command": command,
        "verdict": "PASS",
        "path": document.target_path or document.source_path,
        **data,
    }


def _emit_documents(
    documents: list[CheckpointDocument],
    output_format: str,
    issue_count: int,
    *,
    command: str = "query",
) -> int:
    """Emit filtered checkpoint documents in table, text, json, or ndjson format."""
    if output_format == "json":
        checkpoint_dicts = [document.to_api_dict() for document in documents]
        pipe_items = [_checkpoint_pipe_item(document, command=command) for document in documents]
        payload = _ck_envelope(
            command=command,
            verdict="WARN" if issue_count else "PASS",
            summary={"count": len(documents), "issues": issue_count},
            items=pipe_items,
            extra={
                "count": len(documents),
                "issue_count": issue_count,
                "checkpoints": checkpoint_dicts,
            },
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if output_format == "ndjson":
        for document in documents:
            print(
                json.dumps(_checkpoint_pipe_item(document, command=command), ensure_ascii=False),
                flush=True,
            )
        return 0
    if not documents:
        print("표시할 체크포인트가 없습니다.")
        return 0
    for document in documents:
        _print_table_row(document)
    if issue_count:
        print(f"경고: 검증 오류 {issue_count}건 발견 (`ckpt validate --strict` 실행 필요)", file=sys.stderr)
    return 0


def handle_list_or_query(args: argparse.Namespace, repository: CheckpointRepository) -> int:
    """Handle `ckpt list` and `ckpt query` with composable filtering and formats."""
    documents, issues = repository.load_all()
    has_todo_filter: bool | None = None
    if getattr(args, "has_todo", False):
        has_todo_filter = True
    elif getattr(args, "no_todo", False):
        has_todo_filter = False
    criteria = QueryCriteria(
        agent=args.agent,
        status=args.status,
        stale_days=args.stale_days,
        has_todo=has_todo_filter,
        meta_filters=parse_meta_pairs(args.meta),
    )
    filtered = filter_checkpoints(documents, criteria)
    command_name = getattr(args, "command", None) or "query"
    return _emit_documents(filtered, args.output_format, len(issues), command=command_name)


def _print_show_task_groups(document: CheckpointDocument) -> None:
    """Print remaining and completed task lists for `ckpt show`."""
    todo_tasks = [task for task in document.tasks if not task.done]
    done_tasks = [task for task in document.tasks if task.done]
    print(f"\n[남은 할 일 ({len(todo_tasks)}건)]")
    for task in todo_tasks:
        print(f"  - [ ] {task.task_id} {task.text}")
    print(f"\n[완료된 항목 ({len(done_tasks)}건)]")
    for task in done_tasks:
        print(f"  - [x] {task.task_id} {task.text}")


def handle_show(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt show [repo_slug]` with CWD auto-detection."""
    repo_slug, agent = resolve_slug_and_agent(args.repo_slug, args.agent, context)
    document = repository.load_one(repo_slug, agent)
    if args.output_format == "json":
        item = _checkpoint_pipe_item(document, command="show")
        payload = _ck_envelope(
            command="show",
            verdict="PASS",
            summary={"repo_slug": document.repo_slug, "state": document.state},
            items=[item],
            extra=document.to_api_dict(),
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    resume_command = build_resume_command(document.agent, document.session_id) or "(없음)"
    print(f"# {document.title} ({document.agent}/{document.repo_slug})")
    print(f"- 상태: {document.state} | 갱신(UTC): {document.updated_at}")
    print(f"- 세션: {document.session_id} | 재개: {resume_command}")
    print(f"- 대상 경로: {document.target_path}")
    if document.detail_doc:
        print(f"- 상세 문서: {document.detail_doc}")
    if document.git_snapshot:
        snapshot = document.git_snapshot
        print(f"- Git: branch={snapshot.branch} head={snapshot.head_sha} dirty={snapshot.dirty_count}")
    if document.meta:
        joined_meta = ", ".join(f"{key}={value}" for key, value in document.meta)
        print(f"- 메타: {joined_meta}")
    print(f"- 다음 지시문: {document.next_prompt}")
    _print_show_task_groups(document)
    return 0


def handle_resume(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt resume [repo_slug]` with CWD detection and optional live Git drift check."""
    repo_slug, agent = resolve_slug_and_agent(args.repo_slug, args.agent, context)
    document = repository.load_one(repo_slug, agent)
    resume_command = build_resume_command(document.agent, document.session_id)
    drift_report = repository.check_git_drift(document) if args.check_git else None
    if args.print_command:
        if not resume_command:
            print("오류: 이 체크포인트에는 재개 가능한 세션 ID가 없습니다.", file=sys.stderr)
            return 1
        print(resume_command)
        return 0
    if args.output_format == "json":
        payload: dict[str, Any] = {
            "agent": document.agent,
            "repo_slug": document.repo_slug,
            "session_id": document.session_id,
            "resume_command": resume_command,
            "next_prompt": document.next_prompt,
            "detail_doc": document.detail_doc,
            "source_path": document.source_path,
            "git_drift": drift_report.to_dict() if drift_report else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if resume_command:
        print(f"세션 재개 명령: {resume_command}")
    print(f"다음 지시문: {document.next_prompt}")
    if document.detail_doc:
        print(f"상세 체크포인트: {document.detail_doc}")
    print(f"체크포인트 파일: {document.source_path}")
    if drift_report and drift_report.drifted:
        print("주의: 체크포인트 이후 대상 저장소 Git 상태가 변경되었습니다:", file=sys.stderr)
        for reason in drift_report.reasons:
            print(f"  - {reason}", file=sys.stderr)
    return 0


def handle_save(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt save` creating or replacing CURRENT.json + CURRENT.md with CWD defaults."""
    now_iso = utc_now_iso()
    agent, repo_slug, target_path = resolve_save_identity(args, context)
    session_id = resolve_session_id(agent, args.session_id)
    tasks = build_tasks_from_lists(tuple(args.done_items), tuple(args.todo_items))
    document = CheckpointDocument(
        agent=agent,
        repo_slug=repo_slug,
        title=args.title,
        state=args.status,
        session_id=session_id,
        target_path=target_path,
        next_prompt=args.next_prompt,
        created_at=now_iso,
        updated_at=now_iso,
        tasks=tasks,
        detail_doc=args.detail_doc,
        meta=parse_meta_pairs(args.meta),
        notes=args.notes,
    )
    should_capture_git = not args.no_capture_git
    result = repository.save(
        document,
        archive_previous=args.archive_previous,
        capture_git=should_capture_git,
    )
    return _print_mutation_result(result, args.output_format, "저장 완료")


def _parse_ndjson_lines(stripped: str) -> list[dict[str, Any]]:
    """Parse newline-delimited JSON objects into a list of dictionaries."""
    payloads: list[dict[str, Any]] = []
    for line in stripped.splitlines():
        clean_line = line.strip()
        if not clean_line:
            continue
        item = json.loads(clean_line)
        if not isinstance(item, dict):
            raise TypeError("NDJSON 각 줄은 JSON 객체여야 합니다.")
        payloads.append(item)
    return payloads


def _parse_json_stream(raw_text: str) -> list[dict[str, Any]]:
    """Parse a single JSON object, JSON array, or NDJSON stream into dict payloads."""
    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("입력 JSON이 비어 있습니다.")
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        return _parse_ndjson_lines(stripped)
    if isinstance(parsed, dict):
        return [parsed]
    if isinstance(parsed, list) and all(isinstance(entry, dict) for entry in parsed):
        return parsed
    raise ValueError("JSON 입력은 객체, 객체 배열, 또는 NDJSON이어야 합니다.")


def handle_apply(args: argparse.Namespace, repository: CheckpointRepository) -> int:
    """Handle `ckpt apply --from-json <path|->` for scripted batch updates."""
    if args.from_json == "-":
        raw_input = read_bounded_stream(sys.stdin, MAX_PIPE_INPUT_BYTES, label="배치 입력(stdin)")
    else:
        raw_input = read_bounded_text(
            Path(args.from_json), MAX_PIPE_INPUT_BYTES, label="배치 입력 파일"
        )
    payloads = _parse_json_stream(raw_input)
    results: list[SaveResult] = []
    for payload in payloads:
        result = repository.apply_payload(
            payload,
            archive_previous=args.archive_previous,
            capture_git=args.capture_git,
        )
        results.append(result)
    if args.output_format == "json":
        print(
            json.dumps(
                {
                    "applied_count": len(results),
                    "results": [_format_save_result(entry) for entry in results],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    for result in results:
        print(f"반영 완료: {result.json_path}")
    return 0


def handle_tick(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt tick [repo_slug] <task_id_or_index>` with CWD auto-detection."""
    repo_slug, selector, agent = resolve_positional_repo_and_value(
        args.first_arg, args.second_arg, args.agent, context
    )
    result, toggled_task = repository.tick_task(
        repo_slug,
        selector,
        done=not args.undo,
        agent=agent,
        archive_previous=args.archive_previous,
    )
    action_label = "완료 취소" if args.undo else "완료 처리"
    if args.output_format == "json":
        payload = _format_save_result(result)
        payload["toggled_task"] = toggled_task.to_dict()
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    print(f"{action_label}: {toggled_task.task_id} {toggled_task.text}")
    print(f"갱신 파일: {result.json_path}")
    return 0


def handle_add_todo(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt add-todo [repo_slug] <text>` with CWD auto-detection."""
    repo_slug, task_text, agent = resolve_positional_repo_and_value(
        args.first_arg, args.second_arg, args.agent, context
    )
    result = repository.add_todo(
        repo_slug,
        task_text,
        agent=agent,
        archive_previous=args.archive_previous,
    )
    return _print_mutation_result(result, args.output_format, "할 일 추가 완료")


def handle_patch(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt patch [repo_slug]` for partial atomic updates with CWD detection."""
    repo_slug, agent = resolve_slug_and_agent(args.repo_slug, args.agent, context)
    resolved_session = (
        resolve_session_id(agent or "antigravity", args.session_id)
        if args.session_id is not None
        else None
    )
    patch_spec = CheckpointPatch(
        title=args.title,
        state=args.state,
        session_id=resolved_session,
        target_path=args.target_path,
        detail_doc=args.detail_doc,
        next_prompt=args.next_prompt,
        notes=args.notes,
        set_meta=parse_meta_pairs(args.meta),
        unset_meta=tuple(args.unset_meta),
    )
    result = repository.patch(
        repo_slug,
        patch_spec,
        agent=agent,
        archive_previous=args.archive_previous,
        capture_git=args.capture_git,
    )
    return _print_mutation_result(result, args.output_format, "패치 완료")


def handle_diff(
    args: argparse.Namespace,
    repository: CheckpointRepository,
    context: WorkspaceContext,
) -> int:
    """Handle `ckpt diff [repo_slug]` against latest or specified history snapshot."""
    repo_slug, agent = resolve_slug_and_agent(args.repo_slug, args.agent, context)
    diff_result = repository.diff_latest(
        repo_slug,
        agent=agent,
        against_name=args.against,
    )
    if args.output_format == "json":
        print(json.dumps(diff_result.to_dict(), ensure_ascii=False, indent=2))
        return 0
    print(
        f"# Diff {diff_result.agent}/{diff_result.repo_slug} "
        f"({diff_result.from_timestamp} -> {diff_result.to_timestamp})"
    )
    if not diff_result.has_changes():
        print("(변경 사항 없음)")
        return 0
    for field_name, before_value, after_value in diff_result.field_changes:
        print(f"  ~ {field_name}: {before_value!r} -> {after_value!r}")
    for completed_text in diff_result.tasks_completed:
        print(f"  [x] 완료: {completed_text}")
    for reopened_text in diff_result.tasks_reopened:
        print(f"  [ ] 재오픈: {reopened_text}")
    for added_text in diff_result.tasks_added:
        print(f"  + 추가: {added_text}")
    for removed_text in diff_result.tasks_removed:
        print(f"  - 삭제: {removed_text}")
    for meta_key, before_value, after_value in diff_result.meta_changes:
        print(f"  ~ meta.{meta_key}: {before_value!r} -> {after_value!r}")
    return 0


def handle_render(args: argparse.Namespace, repository: CheckpointRepository) -> int:
    """Handle `ckpt render` regenerating derived CURRENT.md and optional README index."""
    rendered_paths = repository.render_all(agent=args.agent, repo_slug=args.repo_slug)
    updated_readme = repository.update_readme_index() if args.update_readme else None
    if args.output_format == "json":
        print(
            json.dumps(
                {
                    "rendered_count": len(rendered_paths),
                    "paths": [str(item) for item in rendered_paths],
                    "readme_updated": str(updated_readme) if updated_readme else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    print(f"렌더링 완료: {len(rendered_paths)}개 CURRENT.md 동기화")
    if updated_readme:
        print(f"대문 링크 갱신 완료: {updated_readme}")
    return 0


def handle_validate(args: argparse.Namespace, repository: CheckpointRepository) -> int:
    """Handle `ckpt validate` checking JSON schema, secrets, MD sync, and staleness."""
    documents, issues = repository.validate_all(
        strict_sync=args.strict or True,
        stale_days=args.stale_days,
    )
    if args.output_format == "json":
        issue_items = [
            {"path": issue.source_path, "code": issue.code, "message": issue.message}
            for issue in issues
        ]
        payload = _ck_envelope(
            command="validate",
            verdict="PASS" if not issues else "FAIL",
            summary={"checked": len(documents), "issues": len(issues), "valid": len(issues) == 0},
            items=issue_items,
            extra={
                "checked_count": len(documents),
                "issue_count": len(issues),
                "valid": len(issues) == 0,
                "issues": issue_items,
            },
        )
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif not issues:
        print(f"PASS: 체크포인트 {len(documents)}건 스키마·동기화·보안 검증 통과")
    else:
        for issue in issues:
            print(f"FAIL [{issue.code}] {issue.source_path}: {issue.message}", file=sys.stderr)
    return 0 if not issues else 1


def _print_mutation_result(result: SaveResult, output_format: str, label: str) -> int:
    """Print save/patch/add-todo output in json or concise human text format."""
    if output_format == "json":
        print(json.dumps(_format_save_result(result), ensure_ascii=False, indent=2))
        return 0
    print(f"{label}: {result.json_path}")
    print(f"파생 문서: {result.markdown_path}")
    if result.archived_path:
        print(f"이전 스냅샷 보관: {result.archived_path}")
    return 0
