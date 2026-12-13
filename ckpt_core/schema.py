# ---
# title: ckpt_core/schema.py
# description: 체크포인트 JSON 단일 정본(schema_version=1) 데이터 모델·직렬화·스키마 및 시크릿 순수 검증 커널 (L0 Zero I/O)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 마크다운 정규식 파싱의 취약점을 없애고 스크립트·에이전트·워크플로우가 안전하게 조작할 수 있는
#   단일 정본 JSON(schema_version=1) 데이터 모델과 순수 검증·시크릿 유출 차단 계층을 분리한다.
# [동작] 입력: JSON 딕셔너리 또는 CheckpointDocument → 처리: 스키마 버전·에이전트·슬러그·상태·작업ID·
#   ISO 타임스탬프·시크릿 패턴 순수 검증 및 직렬화 → 출력: 불변 모델 객체 또는 ValidationIssue 목록.
# [확인] tests/test_core_operations.py 단위·경계·시크릿 차단 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] Python 3.9+ 표준 라이브러리만 사용하며 파일시스템 입출력이나 Git 실행은 포함하지 않는다.
"""Immutable JSON schema models, serialization, and validation kernel for checkpoints."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
ALLOWED_AGENTS: tuple[str, ...] = ("antigravity", "claude", "claude-other", "human")
ALLOWED_STATES: tuple[str, ...] = ("active", "paused", "done")
REPO_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,80}$")
TASK_ID_PATTERN = re.compile(r"^T\d{2,4}$")
ISO_TIMESTAMP_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("github_pat", re.compile(r"\b(?:ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("openai_like_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
)


@dataclass(frozen=True)
class TaskItem:
    """Single trackable checklist item with stable task identifier."""

    task_id: str
    text: str
    done: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize task item to JSON dictionary."""
        return {"id": self.task_id, "text": self.text, "done": self.done}


@dataclass(frozen=True)
class GitSnapshot:
    """Read-only Git state snapshot captured when saving a checkpoint."""

    branch: str
    head_sha: str
    dirty_count: int
    captured_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize Git snapshot to JSON dictionary."""
        return {
            "branch": self.branch,
            "head_sha": self.head_sha,
            "dirty_count": self.dirty_count,
            "captured_at": self.captured_at,
        }


@dataclass(frozen=True)
class CheckpointDocument:
    """Immutable Single Source of Truth document persisted in CURRENT.json."""

    agent: str
    repo_slug: str
    title: str
    state: str
    session_id: str
    target_path: str
    next_prompt: str
    created_at: str
    updated_at: str
    tasks: tuple[TaskItem, ...] = ()
    detail_doc: str = ""
    git_snapshot: GitSnapshot | None = None
    meta: tuple[tuple[str, str], ...] = ()
    notes: str = ""
    schema_version: int = SCHEMA_VERSION
    source_path: str = ""

    def meta_dict(self) -> dict[str, str]:
        """Return custom metadata entries as an ordered string dictionary."""
        return dict(self.meta)

    def to_storage_dict(self) -> dict[str, Any]:
        """Serialize document to deterministic storage JSON without ephemeral paths."""
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "agent": self.agent,
            "repo_slug": self.repo_slug,
            "title": self.title,
            "state": self.state,
            "session_id": self.session_id,
            "target_path": self.target_path,
            "detail_doc": self.detail_doc,
            "next_prompt": self.next_prompt,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "tasks": [task.to_dict() for task in self.tasks],
            "git_snapshot": self.git_snapshot.to_dict() if self.git_snapshot else None,
            "meta": dict(self.meta),
            "notes": self.notes,
        }
        return payload

    def to_api_dict(self) -> dict[str, Any]:
        """Serialize document with computed summary counters and resume command."""
        payload = self.to_storage_dict()
        done_count = sum(1 for task in self.tasks if task.done)
        payload["done_count"] = done_count
        payload["todo_count"] = len(self.tasks) - done_count
        payload["resume_command"] = build_resume_command(self.agent, self.session_id)
        payload["source_path"] = self.source_path
        return payload


@dataclass(frozen=True)
class ValidationIssue:
    """Single validation violation detected on a checkpoint file."""

    source_path: str
    code: str
    message: str


def utc_now_iso() -> str:
    """Return current UTC timestamp in canonical RFC 3339 Z format."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc_iso(timestamp_text: str) -> datetime:
    """Parse canonical YYYY-MM-DDTHH:MM:SSZ timestamp into aware UTC datetime."""
    if not ISO_TIMESTAMP_PATTERN.match(timestamp_text):
        raise ValueError(f"타임스탬프 형식 오류: {timestamp_text!r} (YYYY-MM-DDTHH:MM:SSZ 필요)")
    return datetime.strptime(timestamp_text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


def validate_agent_name(agent: str) -> str:
    """Validate and return an allowed checkpoint agent namespace."""
    if agent not in ALLOWED_AGENTS:
        allowed_text = ", ".join(ALLOWED_AGENTS)
        raise ValueError(f"허용되지 않은 에이전트 이름입니다: {agent!r} (허용: {allowed_text})")
    return agent


def validate_state_name(state: str) -> str:
    """Validate and return an allowed checkpoint lifecycle state."""
    if state not in ALLOWED_STATES:
        allowed_text = ", ".join(ALLOWED_STATES)
        raise ValueError(f"허용되지 않은 체크포인트 상태입니다: {state!r} (허용: {allowed_text})")
    return state


def validate_repo_slug(repo_slug: str) -> str:
    """Validate a repository slug against traversal and *.bak quarantine rules."""
    if not REPO_SLUG_PATTERN.match(repo_slug) or repo_slug.lower().endswith(".bak"):
        raise ValueError(
            f"유효하지 않은 저장소 슬러그입니다: {repo_slug!r} "
            "(영문 소문자·숫자·하이픈·밑줄만 허용, .bak 금지)"
        )
    return repo_slug


def build_resume_command(agent: str, session_id: str) -> str:
    """Build terminal resume command for the checkpoint agent and session ID."""
    cleaned_session = session_id.strip()
    if not cleaned_session or cleaned_session.lower() == "none":
        return ""
    if agent == "antigravity":
        return f"agy -r {cleaned_session}"
    if agent in ("claude", "claude-other"):
        return f"claude --resume {cleaned_session}"
    return ""


def detect_secret_leaks(content: str) -> list[str]:
    """Return rule identifiers for any secret or private-key patterns detected."""
    hits: list[str] = []
    for rule_name, pattern in SECRET_PATTERNS:
        if pattern.search(content):
            hits.append(rule_name)
    return hits


def build_tasks_from_lists(
    done_texts: tuple[str, ...],
    todo_texts: tuple[str, ...],
) -> tuple[TaskItem, ...]:
    """Construct sequentially numbered TaskItem tuple from done and todo lists."""
    items: list[TaskItem] = []
    sequence = 1
    for text in done_texts:
        items.append(TaskItem(task_id=f"T{sequence:02d}", text=text.strip(), done=True))
        sequence += 1
    for text in todo_texts:
        items.append(TaskItem(task_id=f"T{sequence:02d}", text=text.strip(), done=False))
        sequence += 1
    return tuple(items)


def _parse_tasks_payload(raw_tasks: Any) -> tuple[TaskItem, ...]:
    """Parse JSON tasks array into an immutable tuple of TaskItem objects."""
    if not isinstance(raw_tasks, list):
        raise TypeError("tasks 필드는 JSON 배열이어야 합니다.")
    parsed_tasks: list[TaskItem] = []
    for index, raw_item in enumerate(raw_tasks, start=1):
        if not isinstance(raw_item, dict):
            raise TypeError(f"tasks[{index - 1}] 항목은 객체여야 합니다.")
        task_id = str(raw_item.get("id", f"T{index:02d}")).strip()
        text = str(raw_item.get("text", "")).strip()
        done = raw_item.get("done", False)
        if not isinstance(done, bool):
            raise TypeError(f"tasks[{index - 1}].done 값은 boolean이어야 합니다.")
        parsed_tasks.append(TaskItem(task_id=task_id, text=text, done=done))
    return tuple(parsed_tasks)


def _parse_git_snapshot_payload(raw_snapshot: Any) -> GitSnapshot | None:
    """Parse optional git_snapshot JSON object into GitSnapshot or None."""
    if raw_snapshot is None:
        return None
    if not isinstance(raw_snapshot, dict):
        raise TypeError("git_snapshot 필드는 객체 또는 null이어야 합니다.")
    dirty_value = raw_snapshot.get("dirty_count", 0)
    if isinstance(dirty_value, bool) or not isinstance(dirty_value, int) or dirty_value < 0:
        raise ValueError("git_snapshot.dirty_count는 0 이상의 정수여야 합니다.")
    return GitSnapshot(
        branch=str(raw_snapshot.get("branch", "")).strip(),
        head_sha=str(raw_snapshot.get("head_sha", "")).strip(),
        dirty_count=dirty_value,
        captured_at=str(raw_snapshot.get("captured_at", "")).strip(),
    )


def _parse_meta_payload(raw_meta: Any) -> tuple[tuple[str, str], ...]:
    """Parse optional custom metadata dictionary into sorted string tuples."""
    if raw_meta is None:
        return ()
    if not isinstance(raw_meta, dict):
        raise TypeError("meta 필드는 JSON 객체여야 합니다.")
    entries: list[tuple[str, str]] = []
    for raw_key in sorted(raw_meta.keys()):
        key_text = str(raw_key).strip()
        if not key_text:
            raise ValueError("meta 키는 비어 있을 수 없습니다.")
        entries.append((key_text, str(raw_meta[raw_key]).strip()))
    return tuple(entries)


def parse_checkpoint_dict(
    payload: dict[str, Any],
    source_path: str = "",
) -> CheckpointDocument:
    """Convert a JSON dictionary into a CheckpointDocument."""
    if not isinstance(payload, dict):
        raise TypeError("체크포인트 JSON 최상위는 객체여야 합니다.")
    raw_version = payload.get("schema_version", SCHEMA_VERSION)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise TypeError("schema_version은 정수여야 합니다.")
    now_iso = utc_now_iso()
    if "tasks" in payload:
        tasks = _parse_tasks_payload(payload["tasks"])
    else:
        done_raw = tuple(str(item) for item in payload.get("done_items", []))
        todo_raw = tuple(str(item) for item in payload.get("todo_items", []))
        tasks = build_tasks_from_lists(done_raw, todo_raw)
    return CheckpointDocument(
        schema_version=raw_version,
        agent=str(payload.get("agent", "")).strip(),
        repo_slug=str(payload.get("repo_slug", "")).strip(),
        title=str(payload.get("title", "")).strip(),
        state=str(payload.get("state", "paused")).strip(),
        session_id=str(payload.get("session_id", "none")).strip(),
        target_path=str(payload.get("target_path", "")).strip(),
        next_prompt=str(payload.get("next_prompt", "")).strip(),
        created_at=str(payload.get("created_at") or now_iso).strip(),
        updated_at=str(payload.get("updated_at") or now_iso).strip(),
        tasks=tasks,
        detail_doc=str(payload.get("detail_doc", "")).strip(),
        git_snapshot=_parse_git_snapshot_payload(payload.get("git_snapshot")),
        meta=_parse_meta_payload(payload.get("meta")),
        notes=str(payload.get("notes", "")).strip(),
        source_path=source_path,
    )


def dump_checkpoint_json(document: CheckpointDocument) -> str:
    """Serialize CheckpointDocument into canonical UTF-8 JSON with trailing newline."""
    return json.dumps(document.to_storage_dict(), ensure_ascii=False, indent=2) + "\n"


def validate_checkpoint_document(
    document: CheckpointDocument,
    expected_agent: str = "",
    expected_repo_slug: str = "",
) -> list[ValidationIssue]:
    """Validate schema version, fields, task IDs, folder alignment, and secret safety."""
    issues: list[ValidationIssue] = []
    label = document.source_path or f"{document.agent}/{document.repo_slug}"
    if document.schema_version != SCHEMA_VERSION:
        issues.append(
            ValidationIssue(
                label,
                "E_SCHEMA_VERSION",
                f"지원하지 않는 schema_version: {document.schema_version} (기대: {SCHEMA_VERSION})",
            )
        )
    _check_identity_fields(document, label, expected_agent, expected_repo_slug, issues)
    _check_required_and_tasks(document, label, issues)
    serialized = dump_checkpoint_json(document)
    for leak_rule in detect_secret_leaks(serialized):
        issues.append(
            ValidationIssue(label, "E_SECRET", f"민감 정보 패턴 탐지({leak_rule}) — 저장 금지")
        )
    return issues


def _check_identity_fields(
    document: CheckpointDocument,
    label: str,
    expected_agent: str,
    expected_repo_slug: str,
    issues: list[ValidationIssue],
) -> None:
    """Validate agent, repo slug, folder parity, and lifecycle state."""
    if document.agent not in ALLOWED_AGENTS:
        issues.append(ValidationIssue(label, "E_AGENT", f"허용되지 않은 에이전트: {document.agent!r}"))
    if expected_agent and document.agent != expected_agent:
        issues.append(
            ValidationIssue(
                label, "E_AGENT_DIR", f"폴더({expected_agent})와 agent({document.agent})가 다릅니다."
            )
        )
    if not REPO_SLUG_PATTERN.match(document.repo_slug) or document.repo_slug.lower().endswith(".bak"):
        issues.append(ValidationIssue(label, "E_SLUG", f"유효하지 않은 슬러그: {document.repo_slug!r}"))
    if expected_repo_slug and document.repo_slug != expected_repo_slug:
        issues.append(
            ValidationIssue(
                label,
                "E_SLUG_DIR",
                f"폴더({expected_repo_slug})와 repo_slug({document.repo_slug})가 다릅니다.",
            )
        )
    if document.state not in ALLOWED_STATES:
        issues.append(ValidationIssue(label, "E_STATE", f"허용되지 않은 상태: {document.state!r}"))


def _check_required_and_tasks(
    document: CheckpointDocument,
    label: str,
    issues: list[ValidationIssue],
) -> None:
    """Validate required scalars, timestamps, and unique well-formed task IDs."""
    for field_name, field_value in (
        ("title", document.title),
        ("session_id", document.session_id),
        ("target_path", document.target_path),
        ("next_prompt", document.next_prompt),
    ):
        if not field_value.strip():
            issues.append(ValidationIssue(label, "E_REQUIRED", f"필수 필드 누락: {field_name}"))
    for timestamp_name, timestamp_value in (
        ("created_at", document.created_at),
        ("updated_at", document.updated_at),
    ):
        if not ISO_TIMESTAMP_PATTERN.match(timestamp_value):
            issues.append(
                ValidationIssue(
                    label,
                    "E_TIMESTAMP",
                    f"타임스탬프 형식 오류({timestamp_name}): {timestamp_value!r}",
                )
            )
    seen_task_ids: set[str] = set()
    for task in document.tasks:
        if not TASK_ID_PATTERN.match(task.task_id):
            issues.append(ValidationIssue(label, "E_TASK_ID", f"유효하지 않은 작업 ID: {task.task_id!r}"))
        if task.task_id in seen_task_ids:
            issues.append(ValidationIssue(label, "E_TASK_DUP", f"중복 작업 ID: {task.task_id!r}"))
        seen_task_ids.add(task.task_id)
        if not task.text.strip():
            issues.append(ValidationIssue(label, "E_TASK_TEXT", f"빈 작업 내용: {task.task_id}"))


def extract_expected_path_parts(checkpoint_file: Path, checkpoints_root: Path) -> tuple[str, str]:
    """Extract expected (agent, repo_slug) from checkpoints/<agent>/<slug>/CURRENT.json."""
    relative_parts = checkpoint_file.relative_to(checkpoints_root).parts
    if len(relative_parts) != 3 or relative_parts[2] != "CURRENT.json":
        raise ValueError(f"예상 경로 규격 위반: {checkpoint_file}")
    return relative_parts[0], relative_parts[1]
