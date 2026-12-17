# ---
# title: ckpt_core/git_probe.py
# description: 대상 저장소 읽기 전용 Git 스냅샷 수집·드리프트 감지 및 에이전트 세션 ID 환경 자동 감지기 (L1 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 체크포인트 저장 시점의 Git 브랜치·HEAD 커밋·미커밋 파일 수를 기록하고 재개 시점에 비교하면
#   중단 이후 외부 변경이 있었는지 즉시 감지할 수 있으며, 세션 식별자 환경변수를 자동 수집해 수동 실수를 줄인다.
# [동작] 입력: 대상 저장소 경로 또는 에이전트 이름 → 처리: stdin=DEVNULL·명시적 timeout(5초) 읽기 전용
#   git 서브프로세스 조회 및 환경변수(ANTIGRAVITY_CONVERSATION_ID/CLAUDE_SESSION_ID) 확인 →
#   출력: GitSnapshot, GitDriftReport, 또는 정규화된 세션 식별자 문자열.
# [확인] tests/test_repository_and_cli.py Git 스냅샷·드리프트·세션 자동감지 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] 대상 경로가 Git 저장소가 아니거나 git 실행이 실패하면 예외를 던지지 않고 None을 반환한다.
"""Read-only Git state probing, drift detection, and session environment auto-detection."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ckpt_core.io_bounds import (
    MAX_MANIFEST_FILE_BYTES,
    BufferLimitExceededError,
    run_bounded_subprocess,
)
from ckpt_core.schema import GitSnapshot

GIT_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class GitDriftReport:
    """Comparison between a stored GitSnapshot and live target repository state."""

    target_path: str
    drifted: bool
    reasons: tuple[str, ...]
    stored: GitSnapshot | None
    live: GitSnapshot | None

    def to_dict(self) -> dict[str, Any]:
        """Serialize drift report into a JSON-compatible dictionary."""
        return {
            "target_path": self.target_path,
            "drifted": self.drifted,
            "reasons": list(self.reasons),
            "stored": self.stored.to_dict() if self.stored else None,
            "live": self.live.to_dict() if self.live else None,
        }


def resolve_session_id(agent: str, requested_session_id: str) -> str:
    """Resolve 'auto' session ID from agent environment variables or return literal value."""
    cleaned = requested_session_id.strip()
    if cleaned.lower() != "auto":
        return cleaned or "none"
    if agent == "antigravity":
        detected = os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "").strip()
        return detected or "none"
    if agent in ("claude", "claude-other"):
        detected = os.environ.get("CLAUDE_SESSION_ID", "").strip()
        return detected or "none"
    return "none"


def _run_git_readonly(target_dir: Path, git_args: tuple[str, ...]) -> tuple[int, str]:
    """Execute a read-only git command with strict stdin isolation, timeout, and byte bounds."""
    try:
        completed = run_bounded_subprocess(
            ["git", "-C", str(target_dir), *git_args],
            timeout_seconds=GIT_TIMEOUT_SECONDS,
            max_stdout_bytes=MAX_MANIFEST_FILE_BYTES,
            max_stderr_bytes=MAX_MANIFEST_FILE_BYTES,
        )
    except (OSError, subprocess.TimeoutExpired, BufferLimitExceededError):
        return 1, ""
    return completed.returncode, completed.stdout


def _resolve_head_commit_iso(directory: Path) -> str:
    """Return deterministic UTC ISO-8601 timestamp from HEAD committer time, or epoch for unborn repos."""
    time_code, time_out = _run_git_readonly(
        directory, ("-c", "log.mailmap=false", "show", "-s", "--format=%ct", "HEAD")
    )
    if time_code == 0 and time_out.strip().isdigit():
        return datetime.fromtimestamp(int(time_out.strip()), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    return "1970-01-01T00:00:00Z"


def capture_git_snapshot(target_path: str) -> GitSnapshot | None:
    """Capture current branch, HEAD commit hash, and dirty count for a Git directory."""
    if not target_path:
        return None
    directory = Path(target_path)
    if not directory.is_dir():
        return None
    inside_code, inside_out = _run_git_readonly(directory, ("rev-parse", "--is-inside-work-tree"))
    if inside_code != 0 or inside_out.strip() != "true":
        return None
    branch_code, branch_out = _run_git_readonly(directory, ("rev-parse", "--abbrev-ref", "HEAD"))
    head_code, head_out = _run_git_readonly(directory, ("rev-parse", "--short=12", "HEAD"))
    status_code, status_out = _run_git_readonly(directory, ("status", "--porcelain"))
    branch_name = branch_out.strip() if branch_code == 0 and branch_out.strip() else "UNBORN"
    head_sha = head_out.strip() if head_code == 0 and head_out.strip() else "UNBORN"
    dirty_count = (
        sum(1 for line in status_out.splitlines() if line.strip()) if status_code == 0 else 0
    )
    return GitSnapshot(
        branch=branch_name,
        head_sha=head_sha,
        dirty_count=dirty_count,
        captured_at=_resolve_head_commit_iso(directory),
    )


def compare_git_drift(
    target_path: str,
    stored_snapshot: GitSnapshot | None,
) -> GitDriftReport:
    """Compare stored GitSnapshot against live target repository state."""
    if stored_snapshot is None:
        return GitDriftReport(
            target_path=target_path,
            drifted=False,
            reasons=(),
            stored=None,
            live=None,
        )
    live_snapshot = capture_git_snapshot(target_path)
    if live_snapshot is None:
        return GitDriftReport(
            target_path=target_path,
            drifted=True,
            reasons=("대상 경로에서 Git 상태를 읽을 수 없습니다.",),
            stored=stored_snapshot,
            live=None,
        )
    reasons: list[str] = []
    if stored_snapshot.branch != live_snapshot.branch:
        reasons.append(f"브랜치 변경: {stored_snapshot.branch} -> {live_snapshot.branch}")
    if stored_snapshot.head_sha != live_snapshot.head_sha:
        reasons.append(f"HEAD 커밋 변경: {stored_snapshot.head_sha} -> {live_snapshot.head_sha}")
    if stored_snapshot.dirty_count != live_snapshot.dirty_count:
        reasons.append(
            f"미커밋 파일 수 변경: {stored_snapshot.dirty_count} -> {live_snapshot.dirty_count}"
        )
    return GitDriftReport(
        target_path=target_path,
        drifted=bool(reasons),
        reasons=tuple(reasons),
        stored=stored_snapshot,
        live=live_snapshot,
    )
