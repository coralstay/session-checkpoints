# ---
# title: ckpt_core/workspace.py
# description: dev-toolchain repos.tsv 기반 전 저장소 목록 로딩, 현재 작업 디렉터리($PWD) 최장접두 자동 감지 및 현황판 매트릭스 (L1 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 특정 저장소로 cd해 작업할 때 --agent/--repo/--target-path를 매번 수동 입력하지 않고
#   dev-toolchain repos.tsv 단일 정본으로 현재 저장소와 담당 에이전트를 자동 판별하며,
#   전 저장소(28개)의 체크포인트 상태와 실시간 Git dirty 여부를 한눈에 추적하기 위해 만들었다.
# [동작] 입력: 워크스페이스 루트·repos.tsv 경로·현재 작업 디렉터리·체크포인트 목록 →
#   처리: repos.tsv 파싱, 고유 슬러그 생성, 최장 접두 경로 매칭, 병렬 읽기 전용 Git 스냅샷 조인 →
#   출력: WorkspaceRepo 목록, 감지된 현재 저장소, WorkspaceStatusRow 매트릭스.
# [확인] tests/test_workspace_and_here.py 단위·하위폴더·소유권 차단·매트릭스 테스트,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] repos.tsv에 없는 임의 디렉터리에서는 자동 추측하지 않고 None을 반환해 Fail-Closed로 동작한다.
"""Workspace repository registry loader, CWD auto-detection, and status matrix builder."""

from __future__ import annotations

import concurrent.futures
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ckpt_core.git_probe import capture_git_snapshot, compare_git_drift
from ckpt_core.io_bounds import MAX_MANIFEST_FILE_BYTES, read_bounded_text
from ckpt_core.schema import CheckpointDocument, GitSnapshot, build_resume_command

NON_SLUG_CHARS_PATTERN = re.compile(r"[^a-z0-9_-]+")
GIT_MATRIX_WORKERS = 8
NULL_OWNER = "null"


@dataclass(frozen=True)
class WorkspaceRepo:
    """Single registered repository entry parsed from dev-toolchain repos.tsv."""

    relative_path: str
    absolute_path: Path
    slug: str
    owner: str
    remote_url: str


def _checkpoint_summary_fields(document: CheckpointDocument | None) -> dict[str, Any]:
    """Extract summary fields from an optional CheckpointDocument."""
    if document is None:
        return {
            "checkpoint_state": "none",
            "title": "",
            "done_count": 0,
            "todo_count": 0,
            "next_todo": "",
            "updated_at": "",
            "session_id": "",
            "resume_command": "",
            "source_path": "",
        }
    done_count = sum(1 for task in document.tasks if task.done)
    todo_items = [task for task in document.tasks if not task.done]
    return {
        "checkpoint_state": document.state,
        "title": document.title,
        "done_count": done_count,
        "todo_count": len(todo_items),
        "next_todo": f"{todo_items[0].task_id} {todo_items[0].text}" if todo_items else "",
        "updated_at": document.updated_at,
        "session_id": document.session_id,
        "resume_command": build_resume_command(document.agent, document.session_id),
        "source_path": document.source_path,
    }


def _git_summary_fields(live_git: GitSnapshot | None, git_drifted: bool) -> dict[str, Any]:
    """Extract summary fields from an optional live GitSnapshot."""
    if live_git is None:
        return {
            "live_branch": "",
            "live_head_sha": "",
            "live_dirty_count": 0,
            "git_drifted": git_drifted,
        }
    return {
        "live_branch": live_git.branch,
        "live_head_sha": live_git.head_sha,
        "live_dirty_count": live_git.dirty_count,
        "git_drifted": git_drifted,
    }


@dataclass(frozen=True)
class WorkspaceStatusRow:
    """Joined workspace repository state combining repos.tsv, checkpoint, and live Git."""

    repo: WorkspaceRepo
    checkpoint: CheckpointDocument | None
    live_git: GitSnapshot | None
    git_drifted: bool

    def to_dict(self) -> dict[str, Any]:
        """Serialize workspace status row into a deterministic JSON dictionary."""
        return {
            "relative_path": self.repo.relative_path,
            "absolute_path": str(self.repo.absolute_path),
            "slug": self.repo.slug,
            "owner": None if self.repo.owner == NULL_OWNER else self.repo.owner,
            **_checkpoint_summary_fields(self.checkpoint),
            **_git_summary_fields(self.live_git, self.git_drifted),
        }


def _sanitize_slug(raw_name: str) -> str:
    """Normalize a repository folder name into a valid lowercase slug."""
    lowered = raw_name.strip().lstrip(".").lower()
    collapsed = NON_SLUG_CHARS_PATTERN.sub("-", lowered).strip("-_")
    return collapsed or "repo"


def _assign_unique_slugs(raw_entries: list[tuple[str, str, str]]) -> list[tuple[str, str, str, str]]:
    """Assign unique slugs using basenames first and path-qualified fallback on collisions."""
    base_counts: dict[str, int] = {}
    for rel_path, _remote, _owner in raw_entries:
        base_slug = _sanitize_slug(Path(rel_path).name)
        base_counts[base_slug] = base_counts.get(base_slug, 0) + 1
    assigned: list[tuple[str, str, str, str]] = []
    for rel_path, remote_url, owner in raw_entries:
        base_slug = _sanitize_slug(Path(rel_path).name)
        if base_counts[base_slug] == 1:
            slug = base_slug
        else:
            slug = _sanitize_slug(rel_path.replace("/", "--"))
        assigned.append((rel_path, remote_url, owner, slug))
    return assigned


def resolve_repos_tsv_path(workspace_root: Path, explicit_tsv: Path | None = None) -> Path:
    """Resolve repos.tsv path from explicit override or standard dev-toolchain location."""
    if explicit_tsv is not None:
        return explicit_tsv
    return workspace_root / "dev-tools" / "dev-toolchain" / "workspace" / "repos.tsv"


def load_workspace_repos(
    workspace_root: Path,
    repos_tsv_path: Path | None = None,
) -> list[WorkspaceRepo]:
    """Load registered repositories and owners from dev-toolchain workspace/repos.tsv."""
    tsv_file = resolve_repos_tsv_path(workspace_root, repos_tsv_path)
    if not tsv_file.is_file() or tsv_file.is_symlink():
        return []
    raw_entries: list[tuple[str, str, str]] = []
    tsv_content = read_bounded_text(tsv_file, MAX_MANIFEST_FILE_BYTES, label="repos.tsv")
    for raw_line in tsv_content.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        columns = raw_line.split("\t")
        if len(columns) < 2:
            continue
        owner_raw = columns[2].strip() if len(columns) >= 3 else ""
        normalized_owner = NULL_OWNER if owner_raw.lower() in ("", NULL_OWNER) else owner_raw
        raw_entries.append((columns[0].strip(), columns[1].strip(), normalized_owner))
    resolved_root = workspace_root.resolve()
    result: list[WorkspaceRepo] = []
    for rel_path, remote_url, owner, slug in _assign_unique_slugs(raw_entries):
        result.append(
            WorkspaceRepo(
                relative_path=rel_path,
                absolute_path=(resolved_root / rel_path).resolve(),
                slug=slug,
                owner=owner,
                remote_url=remote_url,
            )
        )
    return result


def detect_repo_from_cwd(cwd: Path, repos: list[WorkspaceRepo]) -> WorkspaceRepo | None:
    """Match cwd to the deepest registered repository in repos.tsv (longest prefix)."""
    resolved_cwd = cwd.resolve()
    best_match: WorkspaceRepo | None = None
    best_depth = -1
    for repo in repos:
        repo_path = repo.absolute_path.resolve()
        if resolved_cwd == repo_path or repo_path in resolved_cwd.parents:
            depth = len(repo_path.parts)
            if depth > best_depth:
                best_match = repo
                best_depth = depth
    return best_match


def _index_checkpoints_for_repos(
    documents: list[CheckpointDocument],
) -> tuple[dict[tuple[str, str], CheckpointDocument], dict[str, CheckpointDocument]]:
    """Index checkpoints by (agent, slug) and resolved target_path for fast lookup."""
    by_agent_slug: dict[tuple[str, str], CheckpointDocument] = {}
    by_target_path: dict[str, CheckpointDocument] = {}
    for document in documents:
        by_agent_slug[(document.agent, document.repo_slug)] = document
        if document.target_path:
            resolved_target = str(Path(document.target_path).expanduser().resolve())
            by_target_path.setdefault(resolved_target, document)
    return by_agent_slug, by_target_path


def _probe_single_row(
    repo: WorkspaceRepo,
    checkpoint: CheckpointDocument | None,
    probe_git: bool,
) -> WorkspaceStatusRow:
    """Build one WorkspaceStatusRow with optional read-only Git inspection."""
    live_git = capture_git_snapshot(str(repo.absolute_path)) if probe_git else None
    git_drifted = False
    if probe_git and checkpoint is not None and checkpoint.git_snapshot is not None:
        drift_report = compare_git_drift(str(repo.absolute_path), checkpoint.git_snapshot)
        git_drifted = drift_report.drifted
    return WorkspaceStatusRow(
        repo=repo,
        checkpoint=checkpoint,
        live_git=live_git,
        git_drifted=git_drifted,
    )


def build_workspace_matrix(
    repos: list[WorkspaceRepo],
    documents: list[CheckpointDocument],
    *,
    probe_git: bool = True,
) -> list[WorkspaceStatusRow]:
    """Join all workspace repositories with stored checkpoints and optional live Git state."""
    by_agent_slug, by_target_path = _index_checkpoints_for_repos(documents)
    pairs: list[tuple[WorkspaceRepo, CheckpointDocument | None]] = []
    for repo in repos:
        matched = by_agent_slug.get((repo.owner, repo.slug))
        if matched is None:
            matched = by_target_path.get(str(repo.absolute_path.resolve()))
        pairs.append((repo, matched))
    if not probe_git or len(pairs) <= 1:
        return [_probe_single_row(repo, checkpoint, probe_git) for repo, checkpoint in pairs]
    with concurrent.futures.ThreadPoolExecutor(max_workers=GIT_MATRIX_WORKERS) as executor:
        return list(
            executor.map(
                lambda pair: _probe_single_row(pair[0], pair[1], True),
                pairs,
            )
        )
