# ---
# title: ckpt_core/repository.py
# description: CheckpointRepository Python SDK 및 원자적 JSON 정본 + 파생 Markdown 동기화 저장소 어댑터 (L1 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 외부 파이썬 워크플로우와 명령줄 인터페이스가 동일한 Python 소프트웨어 개발 키트(Software Development Kit)
#   객체(CheckpointRepository)를 통해 안전하게 체크포인트를 저장·패치·전이·비교·검증할 수 있도록 파일시스템 경계를 캡슐화한다.
# [동작] 입력: checkpoints 루트 경로와 도메인 연산 → 처리: CWE-22/CWE-59/*.bak 경로 방어, 이전 CURRENT.json의
#   history/ 원자 보관, CURRENT.json 및 파생 CURRENT.md 동시 원자 갱신, 동기화 드리프트 및 만료 검증 →
#   출력: SaveResult, CheckpointDocument, CheckpointDiff, ValidationIssue 목록.
# [확인] tests/test_repository_and_cli.py 단위·보안·동기화 드리프트·SDK 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] 로컬 POSIX 파일시스템 원자 교체(mkstemp + os.replace)에 기반하며 원격 Git 푸시는 수행하지 않는다.
"""CheckpointRepository Python SDK and confined atomic filesystem persistence."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ckpt_core.git_probe import GitDriftReport, capture_git_snapshot, compare_git_drift
from ckpt_core.io_bounds import (
    MAX_CHECKPOINT_FILE_BYTES,
    MAX_MANIFEST_FILE_BYTES,
    read_bounded_text,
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
    render_readme_index_block,
    splice_readme_index,
    toggle_task_done,
)
from ckpt_core.schema import (
    ALLOWED_AGENTS,
    CheckpointDocument,
    TaskItem,
    ValidationIssue,
    dump_checkpoint_json,
    extract_expected_path_parts,
    parse_checkpoint_dict,
    parse_utc_iso,
    utc_now_iso,
    validate_agent_name,
    validate_checkpoint_document,
    validate_repo_slug,
)


@dataclass(frozen=True)
class SaveResult:
    """Paths written when persisting a checkpoint document."""

    json_path: Path
    markdown_path: Path
    archived_path: Path | None
    document: CheckpointDocument


def _is_bak_name(name: str) -> bool:
    """Return True if a path segment ends with .bak (case-insensitive)."""
    return name.lower().endswith(".bak")


def _ensure_safe_confined_path(target_path: Path, root_dir: Path) -> None:
    """Reject symlinks and *.bak components anywhere under root_dir (CWE-22/CWE-59)."""
    resolved_root = root_dir.resolve()
    probe = resolved_root
    relative = target_path.relative_to(resolved_root)
    for segment in relative.parts:
        if _is_bak_name(segment):
            raise ValueError(f"격리 백업(*.bak) 경로는 접근할 수 없습니다: {target_path}")
        probe = probe / segment
        if probe.is_symlink():
            raise ValueError(f"심볼릭 링크 경로는 허용되지 않습니다: {probe}")


def _write_text_atomic(destination: Path, content: str) -> None:
    """Write UTF-8 text atomically via same-directory temporary file and os.replace."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.is_symlink():
        raise ValueError(f"심볼릭 링크 대상 파일에 쓸 수 없습니다: {destination}")
    descriptor, temp_name = tempfile.mkstemp(
        prefix=".ckpt.",
        suffix=".tmp",
        dir=str(destination.parent),
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, destination)
    except BaseException:
        if temp_path.exists() or temp_path.is_symlink():
            temp_path.unlink()
        raise


def _archive_json_snapshot(current_json: Path) -> Path:
    """Archive existing CURRENT.json into sibling history/<UTC-stamp>.json atomically."""
    history_dir = current_json.parent / "history"
    history_dir.mkdir(parents=True, exist_ok=True)
    if history_dir.is_symlink():
        raise ValueError(f"심볼릭 링크 history 디렉터리는 허용되지 않습니다: {history_dir}")
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H%M%SZ")
    archive_path = history_dir / f"{stamp}.json"
    suffix_counter = 1
    while archive_path.exists():
        archive_path = history_dir / f"{stamp}-{suffix_counter}.json"
        suffix_counter += 1
    _write_text_atomic(
        archive_path,
        read_bounded_text(current_json, MAX_CHECKPOINT_FILE_BYTES, label="체크포인트 JSON"),
    )
    return archive_path


def _load_single_json_file(
    current_json: Path,
    resolved_root: Path,
    documents: list[CheckpointDocument],
    issues: list[ValidationIssue],
) -> None:
    """Load, parse, and validate one CURRENT.json file."""
    try:
        expected_agent, expected_slug = extract_expected_path_parts(current_json, resolved_root)
        raw_payload = json.loads(
            read_bounded_text(current_json, MAX_CHECKPOINT_FILE_BYTES, label="체크포인트 JSON")
        )
        document = parse_checkpoint_dict(raw_payload, source_path=str(current_json))
    except (OSError, ValueError, TypeError) as exc:
        issues.append(ValidationIssue(str(current_json), "E_PARSE", str(exc)))
        return
    issues.extend(
        validate_checkpoint_document(
            document,
            expected_agent=expected_agent,
            expected_repo_slug=expected_slug,
        )
    )
    documents.append(document)


def _check_markdown_sync(
    document: CheckpointDocument,
    markdown_path: Path,
    issues: list[ValidationIssue],
) -> None:
    """Verify CURRENT.md exists and matches render_checkpoint_markdown(document)."""
    if not markdown_path.is_file() or markdown_path.is_symlink():
        issues.append(
            ValidationIssue(
                str(markdown_path),
                "E_MD_MISSING",
                "파생 CURRENT.md가 없거나 심볼릭 링크입니다 (`ck render` 실행 필요).",
            )
        )
        return
    expected_markdown = render_checkpoint_markdown(document)
    try:
        actual_markdown = read_bounded_text(
            markdown_path, MAX_CHECKPOINT_FILE_BYTES, label="파생 CURRENT.md"
        )
    except (OSError, ValueError) as exc:
        issues.append(ValidationIssue(str(markdown_path), "E_MD_DRIFT", str(exc)))
        return
    if actual_markdown != expected_markdown:
        issues.append(
            ValidationIssue(
                str(markdown_path),
                "E_MD_DRIFT",
                "CURRENT.md가 CURRENT.json과 불일치합니다 (`ck render`로 재동기화 필요).",
            )
        )


def _latest_history_json_file(history_dir: Path) -> Path:
    """Return the lexicographically newest regular history/*.json snapshot."""
    candidates = sorted(
        item
        for item in history_dir.iterdir()
        if item.is_file() and not item.is_symlink() and item.suffix == ".json"
    )
    if not candidates:
        raise LookupError(f"비교할 이전 이력 JSON이 없습니다: {history_dir}")
    return candidates[-1]


def _resolve_history_json_file(history_dir: Path, against_name: str) -> Path:
    """Resolve either an explicit history filename or the latest history/*.json snapshot."""
    if not history_dir.is_dir() or history_dir.is_symlink():
        raise LookupError(f"비교할 이전 이력 스냅샷이 없습니다: {history_dir}")
    if against_name:
        if "/" in against_name or "\\" in against_name or _is_bak_name(against_name):
            raise ValueError(f"유효하지 않은 이력 파일명입니다: {against_name!r}")
        history_file = history_dir / against_name
    else:
        history_file = _latest_history_json_file(history_dir)
    if not history_file.is_file() or history_file.is_symlink():
        raise LookupError(f"이력 파일을 찾을 수 없습니다: {history_file}")
    return history_file


class CheckpointRepository:
    """Programmable Python SDK facade over checkpoints/<agent>/<repo-slug>/CURRENT.json."""

    def __init__(self, checkpoints_root: Path) -> None:
        self.checkpoints_root = checkpoints_root

    def resolve_paths(self, agent: str, repo_slug: str) -> tuple[Path, Path]:
        """Resolve confined (CURRENT.json, CURRENT.md) paths for an agent/repo pair."""
        safe_agent = validate_agent_name(agent)
        safe_slug = validate_repo_slug(repo_slug)
        resolved_root = self.checkpoints_root.resolve()
        folder = resolved_root / safe_agent / safe_slug
        json_path = folder / "CURRENT.json"
        markdown_path = folder / "CURRENT.md"
        _ensure_safe_confined_path(json_path, resolved_root)
        _ensure_safe_confined_path(markdown_path, resolved_root)
        return json_path, markdown_path

    def save(
        self,
        document: CheckpointDocument,
        *,
        archive_previous: bool = False,
        capture_git: bool = False,
    ) -> SaveResult:
        """Validate, optionally capture Git/archive prior snapshot, and write JSON + MD."""
        json_path, markdown_path = self.resolve_paths(document.agent, document.repo_slug)
        effective_document = document
        if capture_git:
            snapshot = capture_git_snapshot(document.target_path)
            if snapshot is not None:
                effective_document = replace(effective_document, git_snapshot=snapshot)
        effective_document = replace(effective_document, source_path=str(json_path))
        issues = validate_checkpoint_document(
            effective_document,
            expected_agent=effective_document.agent,
            expected_repo_slug=effective_document.repo_slug,
        )
        if issues:
            joined = "; ".join(f"{item.code}: {item.message}" for item in issues)
            raise ValueError(f"체크포인트 검증 실패: {joined}")
        json_text = dump_checkpoint_json(effective_document)
        markdown_text = render_checkpoint_markdown(effective_document)
        archived_path: Path | None = None
        if archive_previous and json_path.is_file():
            archived_path = _archive_json_snapshot(json_path)
        _write_text_atomic(json_path, json_text)
        _write_text_atomic(markdown_path, markdown_text)
        return SaveResult(json_path, markdown_path, archived_path, effective_document)

    def apply_payload(
        self,
        payload: dict[str, Any],
        *,
        archive_previous: bool = False,
        capture_git: bool = False,
    ) -> SaveResult:
        """Parse a raw JSON dictionary payload and persist it via save()."""
        document = parse_checkpoint_dict(payload)
        return self.save(
            document,
            archive_previous=archive_previous,
            capture_git=capture_git,
        )

    def load_all(self) -> tuple[list[CheckpointDocument], list[ValidationIssue]]:
        """Scan all CURRENT.json documents across allowed agents, skipping symlinks/*.bak."""
        documents: list[CheckpointDocument] = []
        issues: list[ValidationIssue] = []
        if not self.checkpoints_root.is_dir():
            return documents, issues
        resolved_root = self.checkpoints_root.resolve()
        for agent_name in ALLOWED_AGENTS:
            agent_dir = resolved_root / agent_name
            if not agent_dir.is_dir() or agent_dir.is_symlink():
                continue
            for entry in sorted(agent_dir.iterdir(), key=lambda candidate: candidate.name):
                if _is_bak_name(entry.name) or entry.is_symlink() or not entry.is_dir():
                    continue
                current_json = entry / "CURRENT.json"
                if not current_json.exists() or current_json.is_symlink():
                    continue
                _load_single_json_file(current_json, resolved_root, documents, issues)
        documents.sort(key=lambda item: (item.updated_at, item.repo_slug, item.agent), reverse=True)
        return documents, issues

    def load_one(self, repo_slug: str, agent: str = "") -> CheckpointDocument:
        """Load a single checkpoint by repo slug and optional agent filter."""
        validate_repo_slug(repo_slug)
        if agent:
            validate_agent_name(agent)
        documents, _issues = self.load_all()
        matches = [
            item
            for item in documents
            if item.repo_slug == repo_slug and (not agent or item.agent == agent)
        ]
        if not matches:
            raise LookupError(f"체크포인트를 찾을 수 없습니다: repo={repo_slug!r}, agent={agent or '*'}")
        if len(matches) > 1:
            agents_found = ", ".join(sorted(item.agent for item in matches))
            raise LookupError(
                f"동일 슬러그({repo_slug})가 여러 에이전트에 존재합니다({agents_found}). "
                "--agent 옵션을 지정하세요."
            )
        return matches[0]

    def query(self, criteria: QueryCriteria) -> list[CheckpointDocument]:
        """Return checkpoints matching composable QueryCriteria."""
        documents, _issues = self.load_all()
        return filter_checkpoints(documents, criteria)

    def tick_task(
        self,
        repo_slug: str,
        selector: str,
        *,
        done: bool = True,
        agent: str = "",
        archive_previous: bool = False,
    ) -> tuple[SaveResult, TaskItem]:
        """Toggle a task's completion status and persist atomically."""
        current = self.load_one(repo_slug, agent)
        updated, toggled_task = toggle_task_done(current, selector, done=done)
        result = self.save(updated, archive_previous=archive_previous)
        return result, toggled_task

    def add_todo(
        self,
        repo_slug: str,
        task_text: str,
        *,
        agent: str = "",
        archive_previous: bool = False,
    ) -> SaveResult:
        """Append a pending task with auto-assigned TNN ID and persist atomically."""
        current = self.load_one(repo_slug, agent)
        updated = add_todo_task(current, task_text)
        return self.save(updated, archive_previous=archive_previous)

    def patch(
        self,
        repo_slug: str,
        patch_spec: CheckpointPatch,
        *,
        agent: str = "",
        archive_previous: bool = False,
        capture_git: bool = False,
    ) -> SaveResult:
        """Apply partial field/metadata updates and persist atomically."""
        current = self.load_one(repo_slug, agent)
        updated = apply_checkpoint_patch(current, patch_spec)
        return self.save(updated, archive_previous=archive_previous, capture_git=capture_git)

    def diff_latest(
        self,
        repo_slug: str,
        *,
        agent: str = "",
        against_name: str = "",
    ) -> CheckpointDiff:
        """Compute semantic diff between CURRENT.json and latest (or named) history JSON."""
        current = self.load_one(repo_slug, agent)
        json_path, _markdown_path = self.resolve_paths(current.agent, current.repo_slug)
        history_file = _resolve_history_json_file(json_path.parent / "history", against_name)
        prior_payload = json.loads(
            read_bounded_text(history_file, MAX_CHECKPOINT_FILE_BYTES, label="이력 JSON")
        )
        prior_document = parse_checkpoint_dict(prior_payload, source_path=str(history_file))
        return compute_checkpoint_diff(prior_document, current)

    def render_all(self, *, agent: str = "", repo_slug: str = "") -> list[Path]:
        """Deterministically re-render derived CURRENT.md files from CURRENT.json."""
        documents, _issues = self.load_all()
        rendered_paths: list[Path] = []
        for document in documents:
            if agent and document.agent != agent:
                continue
            if repo_slug and document.repo_slug != repo_slug:
                continue
            _json_path, markdown_path = self.resolve_paths(document.agent, document.repo_slug)
            _write_text_atomic(markdown_path, render_checkpoint_markdown(document))
            rendered_paths.append(markdown_path)
        return rendered_paths

    def update_readme_index(self, readme_path: Path | None = None) -> Path:
        """Regenerate the CKPT_INDEX link table inside repository README.md atomically."""
        target_readme = readme_path or (self.checkpoints_root.resolve().parent / "README.md")
        if not target_readme.is_file() or target_readme.is_symlink():
            raise LookupError(f"대문 README.md를 찾을 수 없습니다: {target_readme}")
        documents, _issues = self.load_all()
        index_block = render_readme_index_block(documents)
        readme_text = read_bounded_text(
            target_readme, MAX_MANIFEST_FILE_BYTES, label="대문 README.md"
        )
        updated_readme = splice_readme_index(readme_text, index_block)
        _write_text_atomic(target_readme, updated_readme)
        return target_readme

    def validate_all(
        self,
        *,
        strict_sync: bool = True,
        stale_days: int | None = None,
    ) -> tuple[list[CheckpointDocument], list[ValidationIssue]]:
        """Validate all JSON documents, derived CURRENT.md sync parity, and staleness."""
        documents, issues = self.load_all()
        now_datetime = parse_utc_iso(utc_now_iso())
        for document in documents:
            _json_path, markdown_path = self.resolve_paths(document.agent, document.repo_slug)
            if strict_sync:
                _check_markdown_sync(document, markdown_path, issues)
            if stale_days is not None and document.state != "done":
                age_days = (now_datetime - parse_utc_iso(document.updated_at)).total_seconds() / 86400.0
                if age_days >= float(stale_days):
                    issues.append(
                        ValidationIssue(
                            document.source_path,
                            "E_STALE",
                            f"갱신 후 {age_days:.1f}일 경과 (기준 {stale_days}일 초과)",
                        )
                    )
        return documents, issues

    def check_git_drift(self, document: CheckpointDocument) -> GitDriftReport:
        """Check whether live Git state of document.target_path drifted since snapshot."""
        return compare_git_drift(document.target_path, document.git_snapshot)
