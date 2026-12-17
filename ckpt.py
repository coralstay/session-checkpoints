#!/usr/bin/env python3
# ---
# title: ckpt.py
# description: 사람용 3명령(ls/go/save)과 스크립트용 프로그래머블 인터페이스를 통합한 세션 체크포인트 CLI (~/githubs/bin/ck)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-17'
# ---
# [왜] 사람은 딱 3명령(`ck ls` 보기 · `ck go` 작업 · `ck save` 저장)만 기억해 바로 쓰고,
#   스크립트·파이프·에이전트는 세부 명령(query/ingest/apply/tick/patch/diff/validate)을 그대로 조합할 수 있게 한다.
# [동작] 입력: 무인자(ls), ls/go/save 핵심 3명령, 또는 스크립트용 확장 서브명령 →
#   처리: 현재 작업 디렉터리($PWD) 자동 판별 및 소유권 보호 후 각 핸들러로 위임 →
#   출력: table/text/json/ndjson 출력(종료 코드 0), 실행/검증 오류(1), 사용법 오류(2).
# [확인] python3 -B -m unittest, ~/githubs/bin/cli-audit --strict ~/githubs/bin/ck,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 로컬 체크포인트 파일과 읽기 전용 Git·repos.tsv 상태만 다루며 원격 Git 푸시는 수행하지 않는다.
"""Thin POSIX CLI entrypoint with 3-command human UX and full programmable subcommands."""

from __future__ import annotations

import argparse
import os
import signal
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from ckpt_core.cli_handlers import (
    handle_add_todo,
    handle_apply,
    handle_diff,
    handle_list_or_query,
    handle_patch,
    handle_render,
    handle_resume,
    handle_show,
    handle_tick,
    handle_validate,
)
from ckpt_core.io_bounds import BufferLimitExceededError
from ckpt_core.pipe_cli import (
    DEFAULT_SNAP_TIMEOUT_SECONDS,
    handle_ingest,
    handle_launch,
    handle_prompt,
    handle_schema,
    handle_snap,
)
from ckpt_core.repository import CheckpointRepository
from ckpt_core.schema import ALLOWED_AGENTS, ALLOWED_STATES
from ckpt_core.simple_cli import handle_simple_go, handle_simple_ls, handle_smart_save
from ckpt_core.workspace_cli import WorkspaceContext, handle_here, handle_workspace

CLI_VERSION = "ck 3.0.0"
DEFAULT_CHECKPOINTS_ROOT = SCRIPT_DIR / "checkpoints"
DEFAULT_WORKSPACE_ROOT = SCRIPT_DIR.parent


def _resolve_root_dir(cli_root: str | None) -> Path:
    """Resolve checkpoints root directory from CLI option, env var, or repo default."""
    if cli_root:
        return Path(cli_root).expanduser()
    env_root = os.environ.get("SESSION_CHECKPOINTS_ROOT", "").strip()
    if env_root:
        return Path(env_root).expanduser()
    return DEFAULT_CHECKPOINTS_ROOT


def _resolve_workspace_context(args: argparse.Namespace) -> WorkspaceContext:
    """Build WorkspaceContext from CLI flags, env vars, and current working directory."""
    workspace_raw = args.workspace_root or os.environ.get("SESSION_WORKSPACE_ROOT", "").strip()
    workspace_root = Path(workspace_raw).expanduser() if workspace_raw else DEFAULT_WORKSPACE_ROOT
    tsv_raw = args.repos_tsv or os.environ.get("SESSION_REPOS_TSV", "").strip()
    repos_tsv = Path(tsv_raw).expanduser() if tsv_raw else None
    return WorkspaceContext(workspace_root=workspace_root, repos_tsv=repos_tsv, cwd=Path.cwd())


def _add_format_flags(
    target_parser: argparse.ArgumentParser,
    *,
    choices: tuple[str, ...] = ("text", "json"),
    default: str = "text",
) -> None:
    target_parser.add_argument("--format", choices=choices, default=default, dest="output_format")
    target_parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="RFC 8259 JSON 파이프 봉투 출력(--format json 단축)",
    )


def _register_core_three_subparsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register the 3 human-first commands: `ls`, `go`, and smart `save`."""
    ls_parser = subparsers.add_parser("ls", help="[기본1] 현재 저장소 보기 (-a: 전체 저장소)")
    ls_parser.add_argument("-a", "--all", action="store_true", dest="show_all")
    ls_parser.add_argument("--dirty", action="store_true", dest="only_dirty")
    ls_parser.add_argument("--agent", choices=(*ALLOWED_AGENTS, "null"), default="")
    ls_parser.add_argument("--no-git", action="store_true")
    _add_format_flags(ls_parser, choices=("table", "text", "json", "ndjson"), default="table")

    go_parser = subparsers.add_parser("go", help="[기본2] 현재 저장소 체크포인트 이어서 agy/claude 실행")
    go_parser.add_argument("repo_slug", nargs="?", default="")
    go_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    go_parser.add_argument("--target-path", default="")
    go_parser.add_argument("--new", action="store_true", dest="force_new")
    go_parser.add_argument("--prompt", default="", dest="initial_prompt")
    go_parser.add_argument("--inject-prompt", action="store_true")
    go_parser.add_argument("--auto-save", action="store_true")
    go_parser.add_argument("--timeout", type=int, default=DEFAULT_SNAP_TIMEOUT_SECONDS)
    go_parser.add_argument("--dry-run", action="store_true")
    _add_format_flags(go_parser)

    save_parser = subparsers.add_parser(
        "save", help='[기본3] 저장 (무인자: 자동 요약 | "메모": 무토큰 즉시 저장)'
    )
    save_parser.add_argument("quick_note", nargs="?", default="")
    save_parser.add_argument("--quick", action="store_true")
    save_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    save_parser.add_argument("--repo", default="", dest="repo_slug")
    save_parser.add_argument("--title", default="")
    save_parser.add_argument("--status", choices=ALLOWED_STATES, default="paused")
    save_parser.add_argument("--session-id", default="auto")
    save_parser.add_argument("--target-path", default="")
    save_parser.add_argument("--next-prompt", default="")
    save_parser.add_argument("--detail-doc", default="")
    save_parser.add_argument("--done", action="append", default=[], dest="done_items")
    save_parser.add_argument("--todo", action="append", default=[], dest="todo_items")
    save_parser.add_argument("--meta", action="append", default=[])
    save_parser.add_argument("--notes", default="")
    save_parser.add_argument("--capture-git", action="store_true", default=True)
    save_parser.add_argument("--no-capture-git", action="store_true")
    save_parser.add_argument("--archive-previous", action="store_true")
    save_parser.add_argument("--timeout", type=int, default=DEFAULT_SNAP_TIMEOUT_SECONDS)
    save_parser.add_argument("--dry-run", action="store_true")
    _add_format_flags(save_parser)


def _register_query_subparsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register programmable read/query/inspect subcommands for scripts and agents."""
    here_parser = subparsers.add_parser("here", help="[확장] 현재 저장소 상세 확인")
    _add_format_flags(here_parser, choices=("text", "json", "ndjson"), default="text")

    workspace_parser = subparsers.add_parser("workspace", help="[확장] repos.tsv 전 저장소 현황판")
    workspace_parser.add_argument("--agent", choices=(*ALLOWED_AGENTS, "null"), default="")
    workspace_parser.add_argument("--only-dirty", action="store_true")
    workspace_parser.add_argument("--only-missing", action="store_true")
    workspace_parser.add_argument("--only-open", action="store_true")
    workspace_parser.add_argument("--no-git", action="store_true")
    _add_format_flags(workspace_parser, choices=("table", "text", "json", "ndjson"), default="table")

    for command_name, help_text in (
        ("list", "[확장] 저장된 체크포인트 목록"),
        ("query", "[확장] 조건 필터링 파이프라인 조회"),
    ):
        query_parser = subparsers.add_parser(command_name, help=help_text)
        query_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
        query_parser.add_argument("--status", choices=(*ALLOWED_STATES, "open", "all"), default="open")
        query_parser.add_argument("--stale-days", type=int, default=None)
        query_parser.add_argument("--has-todo", action="store_true")
        query_parser.add_argument("--no-todo", action="store_true")
        query_parser.add_argument("--meta", action="append", default=[])
        _add_format_flags(query_parser, choices=("table", "text", "json", "ndjson"), default="table")

    show_parser = subparsers.add_parser("show", help="[확장] 체크포인트 상세")
    show_parser.add_argument("repo_slug", nargs="?", default=None)
    show_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    _add_format_flags(show_parser)

    resume_parser = subparsers.add_parser("resume", help="[확장] 재개 명령·Git 드리프트 확인")
    resume_parser.add_argument("repo_slug", nargs="?", default=None)
    resume_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    resume_parser.add_argument("--check-git", action="store_true")
    resume_parser.add_argument("--print-cmd", action="store_true", dest="print_command")
    _add_format_flags(resume_parser)


def _register_mutate_subparsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register programmable mutation, diff, validate, and render subcommands."""
    apply_parser = subparsers.add_parser("apply", help="[확장] JSON/NDJSON 파일·stdin 배치 반영")
    apply_parser.add_argument("--from-json", required=True)
    apply_parser.add_argument("--capture-git", action="store_true")
    apply_parser.add_argument("--archive-previous", action="store_true")
    _add_format_flags(apply_parser)

    tick_parser = subparsers.add_parser("tick", help="[확장] 작업 항목 완료/취소")
    tick_parser.add_argument("first_arg")
    tick_parser.add_argument("second_arg", nargs="?", default=None)
    tick_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    tick_parser.add_argument("--undo", action="store_true")
    tick_parser.add_argument("--archive-previous", action="store_true")
    _add_format_flags(tick_parser)

    add_parser = subparsers.add_parser("add-todo", help="[확장] 할 일 항목 추가")
    add_parser.add_argument("first_arg")
    add_parser.add_argument("second_arg", nargs="?", default=None)
    add_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    add_parser.add_argument("--archive-previous", action="store_true")
    _add_format_flags(add_parser)

    patch_parser = subparsers.add_parser("patch", help="[확장] 필드·메타 부분 갱신")
    patch_parser.add_argument("repo_slug", nargs="?", default=None)
    patch_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    patch_parser.add_argument("--title", default=None)
    patch_parser.add_argument("--state", choices=ALLOWED_STATES, default=None)
    patch_parser.add_argument("--session-id", default=None)
    patch_parser.add_argument("--target-path", default=None)
    patch_parser.add_argument("--detail-doc", default=None)
    patch_parser.add_argument("--next-prompt", default=None)
    patch_parser.add_argument("--notes", default=None)
    patch_parser.add_argument("--meta", action="append", default=[])
    patch_parser.add_argument("--unset-meta", action="append", default=[])
    patch_parser.add_argument("--capture-git", action="store_true")
    patch_parser.add_argument("--archive-previous", action="store_true")
    _add_format_flags(patch_parser)

    diff_parser = subparsers.add_parser("diff", help="[확장] 이전 history 대비 변경점")
    diff_parser.add_argument("repo_slug", nargs="?", default=None)
    diff_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    diff_parser.add_argument("--against", default="")
    _add_format_flags(diff_parser)

    render_parser = subparsers.add_parser("render", help="[확장] 파생 CURRENT.md·대문 재렌더")
    render_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    render_parser.add_argument("--repo", default="", dest="repo_slug")
    render_parser.add_argument("--update-readme", action="store_true")
    _add_format_flags(render_parser)

    validate_parser = subparsers.add_parser("validate", help="[확장] 스키마·시크릿·동기화 검사")
    validate_parser.add_argument("--strict", action="store_true")
    validate_parser.add_argument("--stale-days", type=int, default=None)
    _add_format_flags(validate_parser)


def _register_pipe_subparsers(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    """Register agy/claude pipe primitives for scripting (`schema`, `prompt`, `ingest`, `snap`, `launch`)."""
    schema_parser = subparsers.add_parser("schema", help="[파이프] agy/claude --json-schema 출력")
    schema_parser.add_argument("--path", action="store_true", dest="print_path")

    subparsers.add_parser("prompt", help="[파이프] 요약 프롬프트 출력")

    ingest_parser = subparsers.add_parser("ingest", help="[파이프] agy/claude 출력을 stdin으로 저장")
    ingest_parser.add_argument("--input", default="-", dest="input_path")
    ingest_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    ingest_parser.add_argument("--repo", default="", dest="repo_slug")
    ingest_parser.add_argument("--target-path", default="")
    ingest_parser.add_argument("--session-id", default="auto")
    ingest_parser.add_argument("--tee", action="store_true")
    ingest_parser.add_argument("--no-capture-git", action="store_true")
    ingest_parser.add_argument("--no-archive", action="store_true")
    ingest_parser.add_argument("--format", choices=("text", "json"), default="text", dest="output_format")
    ingest_parser.add_argument("--json", action="store_true", dest="json_output", help="JSON 출력(--format json 단축)")

    snap_parser = subparsers.add_parser("snap", help="[파이프] 직전 세션 요약 저장")
    snap_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    snap_parser.add_argument("--repo", default="", dest="repo_slug")
    snap_parser.add_argument("--target-path", default="")
    snap_parser.add_argument("--session-id", default="")
    snap_parser.add_argument("--prompt", default="", dest="prompt_text")
    snap_parser.add_argument("--no-llm", action="store_true")
    snap_parser.add_argument("--state", choices=ALLOWED_STATES, default=None)
    snap_parser.add_argument("--notes", default=None)
    snap_parser.add_argument("--timeout", type=int, default=DEFAULT_SNAP_TIMEOUT_SECONDS)
    snap_parser.add_argument("--dry-run", action="store_true")
    snap_parser.add_argument("--format", choices=("text", "json"), default="text", dest="output_format")
    snap_parser.add_argument("--json", action="store_true", dest="json_output", help="JSON 출력(--format json 단축)")

    launch_parser = subparsers.add_parser("launch", help="[파이프] agy/claude TTY 실행")
    launch_parser.add_argument("--agent", choices=ALLOWED_AGENTS, default="")
    launch_parser.add_argument("--repo", default="", dest="repo_slug")
    launch_parser.add_argument("--target-path", default="")
    launch_parser.add_argument("--new", action="store_true", dest="force_new")
    launch_parser.add_argument("--prompt", default="", dest="initial_prompt")
    launch_parser.add_argument("--inject-prompt", action="store_true")
    launch_parser.add_argument("--auto-snap", action="store_true")
    launch_parser.add_argument("--timeout", type=int, default=DEFAULT_SNAP_TIMEOUT_SECONDS)
    launch_parser.add_argument("--dry-run", action="store_true")
    launch_parser.add_argument("--format", choices=("text", "json"), default="text", dest="output_format")
    launch_parser.add_argument("--json", action="store_true", dest="json_output", help="JSON 출력(--format json 단축)")


def _build_parser() -> argparse.ArgumentParser:
    """Build POSIX-compliant argument parser highlighting the 3 core human commands."""
    parser = argparse.ArgumentParser(
        prog="ck",
        description=(
            "ck — 전 저장소 에이전트 세션 체크포인트 조회·재개·저장 도구\n"
            "  1) ck ls           보기 (저장소 안이면 내 상태, 밖이거나 -a면 전체 저장소)\n"
            "  2) ck go           작업 시작/이어하기 (담당 agy/claude 바로 실행)\n"
            '  3) ck save         저장 (무인자: 자동 요약 | "메모": 무토큰 즉시 저장)\n\n'
            "Examples:\n"
            "  ck ls --json\n"
            "  ck query --format ndjson | jq -r '.path'"
        ),
        epilog=(
            "Common Subcommand Flags: --format text|json|ndjson, --json, --dry-run\n\n"
            "Exit Codes:\n"
            "  0    정상 완료\n"
            "  1    조회 대상 없음 · 검증 실패 · 실행 오류\n"
            "  2    알 수 없는 옵션 또는 인자 오류\n"
            "  141  하류 파이프 조기 종료(SIGPIPE)\n\n"
            "Environment:\n"
            "  NO_COLOR   비어 있지 않은 값 설정 시 ANSI 제어문자 출력 금지"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("-V", "--version", action="version", version=CLI_VERSION)
    parser.add_argument("--root", default=None, help="체크포인트 루트 디렉터리 지정")
    parser.add_argument("--workspace-root", default=None, help="워크스페이스 루트(~/githubs) 지정")
    parser.add_argument("--repos-tsv", default=None, help="dev-toolchain repos.tsv 경로 지정")
    subparsers = parser.add_subparsers(dest="command", required=False)
    _register_core_three_subparsers(subparsers)
    _register_query_subparsers(subparsers)
    _register_mutate_subparsers(subparsers)
    _register_pipe_subparsers(subparsers)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning POSIX exit codes (0 ok, 1 error, 2 usage)."""
    if hasattr(signal, "SIGPIPE"):
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    parser = _build_parser()
    args = parser.parse_args(argv)
    if getattr(args, "json_output", False):
        args.output_format = "json"
    command = args.command or "ls"
    if command == "schema":
        return handle_schema(args)
    if command == "prompt":
        return handle_prompt(args)
    repository = CheckpointRepository(_resolve_root_dir(args.root))
    context = _resolve_workspace_context(args)
    context_handlers = {
        "ls": handle_simple_ls,
        "go": handle_simple_go,
        "save": handle_smart_save,
        "here": handle_here,
        "workspace": handle_workspace,
        "show": handle_show,
        "resume": handle_resume,
        "tick": handle_tick,
        "add-todo": handle_add_todo,
        "patch": handle_patch,
        "diff": handle_diff,
        "ingest": handle_ingest,
        "snap": handle_snap,
        "launch": handle_launch,
    }
    plain_handlers = {
        "list": handle_list_or_query,
        "query": handle_list_or_query,
        "apply": handle_apply,
        "render": handle_render,
        "validate": handle_validate,
    }
    try:
        if command in context_handlers:
            return context_handlers[command](args, repository, context)
        return plain_handlers[command](args, repository)
    except BufferLimitExceededError as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 2
    except (LookupError, ValueError, TypeError, OSError, RuntimeError) as exc:
        print(f"오류: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
