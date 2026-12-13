# ---
# title: ckpt_core/operations.py
# description: 체크포인트 순수 상태 전이(patch/tick/add-todo/diff/query) 및 파생 마크다운 결정론적 렌더러 (L0 Zero I/O)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 체크포인트 수정·작업 완료 전환·이전 스냅샷 비교·필터링·마크다운 렌더링을 부작용 없는 순수 함수로 구현해
#   CLI와 Python 소프트웨어 개발 키트(Software Development Kit)가 동일한 의미론과 결정론적 출력을 공유하게 한다.
# [동작] 입력: 불변 CheckpointDocument와 연산 명세(CheckpointPatch/QueryCriteria) →
#   처리: 작업 ID 자동 채번, 체크박스 전이, 메타데이터 병합, 이전 스냅샷 대비 구조화 diff, 필터링,
#   source-header lint --strict 호환 마크다운 렌더링 → 출력: 새 불변 모델 또는 렌더링 문자열.
# [확인] tests/test_core_operations.py 전이·차분·질의·렌더 테스트, ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] 파일시스템 읽기·쓰기 및 Git 프로세스 호출은 수행하지 않는다.
"""Pure functional state transitions, querying, diffing, and markdown rendering."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any

from ckpt_core.schema import (
    CheckpointDocument,
    GitSnapshot,
    TaskItem,
    build_resume_command,
    detect_secret_leaks,
    parse_utc_iso,
    utc_now_iso,
    validate_state_name,
)


@dataclass(frozen=True)
class CheckpointPatch:
    """Partial immutable field update specification for a CheckpointDocument."""

    title: str | None = None
    state: str | None = None
    session_id: str | None = None
    target_path: str | None = None
    detail_doc: str | None = None
    next_prompt: str | None = None
    notes: str | None = None
    git_snapshot: GitSnapshot | None = None
    set_meta: tuple[tuple[str, str], ...] = ()
    unset_meta: tuple[str, ...] = ()


@dataclass(frozen=True)
class QueryCriteria:
    """Composable filter criteria for programmatic checkpoint querying."""

    agent: str = ""
    status: str = "open"
    stale_days: int | None = None
    has_todo: bool | None = None
    meta_filters: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class CheckpointDiff:
    """Structured difference between a prior checkpoint snapshot and current document."""

    agent: str
    repo_slug: str
    from_timestamp: str
    to_timestamp: str
    field_changes: tuple[tuple[str, str, str], ...]
    tasks_completed: tuple[str, ...]
    tasks_reopened: tuple[str, ...]
    tasks_added: tuple[str, ...]
    tasks_removed: tuple[str, ...]
    meta_changes: tuple[tuple[str, str, str], ...]

    def has_changes(self) -> bool:
        """Return True when at least one semantic field, task, or meta entry changed."""
        return bool(
            self.field_changes
            or self.tasks_completed
            or self.tasks_reopened
            or self.tasks_added
            or self.tasks_removed
            or self.meta_changes
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize structured diff to JSON-compatible dictionary."""
        return {
            "agent": self.agent,
            "repo_slug": self.repo_slug,
            "from_timestamp": self.from_timestamp,
            "to_timestamp": self.to_timestamp,
            "has_changes": self.has_changes(),
            "field_changes": [
                {"field": field_name, "before": before_value, "after": after_value}
                for field_name, before_value, after_value in self.field_changes
            ],
            "tasks_completed": list(self.tasks_completed),
            "tasks_reopened": list(self.tasks_reopened),
            "tasks_added": list(self.tasks_added),
            "tasks_removed": list(self.tasks_removed),
            "meta_changes": [
                {"key": meta_key, "before": before_value, "after": after_value}
                for meta_key, before_value, after_value in self.meta_changes
            ],
        }


def next_task_id(tasks: tuple[TaskItem, ...]) -> str:
    """Allocate the next sequential TNN identifier without reusing existing numbers."""
    highest = 0
    for task in tasks:
        if task.task_id.startswith("T") and task.task_id[1:].isdigit():
            highest = max(highest, int(task.task_id[1:]))
    return f"T{highest + 1:02d}"


def add_todo_task(
    document: CheckpointDocument,
    task_text: str,
    now_iso: str = "",
) -> CheckpointDocument:
    """Return a new document with one newly appended pending TaskItem."""
    cleaned_text = task_text.strip()
    if not cleaned_text:
        raise ValueError("추가할 할 일 내용은 비어 있을 수 없습니다.")
    new_item = TaskItem(task_id=next_task_id(document.tasks), text=cleaned_text, done=False)
    return replace(
        document,
        tasks=(*document.tasks, new_item),
        updated_at=now_iso or utc_now_iso(),
    )


def toggle_task_done(
    document: CheckpointDocument,
    selector: str,
    done: bool = True,
    now_iso: str = "",
) -> tuple[CheckpointDocument, TaskItem]:
    """Toggle one task by TNN ID or 1-based position and return updated document + task."""
    cleaned = selector.strip()
    target_index = _resolve_task_index(document.tasks, cleaned)
    updated_tasks = list(document.tasks)
    target_task = replace(updated_tasks[target_index], done=done)
    updated_tasks[target_index] = target_task
    updated_document = replace(
        document,
        tasks=tuple(updated_tasks),
        updated_at=now_iso or utc_now_iso(),
    )
    return updated_document, target_task


def _resolve_task_index(tasks: tuple[TaskItem, ...], selector: str) -> int:
    """Resolve a task selector (e.g., 'T03' or 1-based index '3') into a tuple index."""
    upper_selector = selector.upper()
    for index, task in enumerate(tasks):
        if task.task_id.upper() == upper_selector:
            return index
    if selector.isdigit():
        numeric_index = int(selector) - 1
        if 0 <= numeric_index < len(tasks):
            return numeric_index
    raise LookupError(f"작업 항목을 찾을 수 없습니다: {selector!r}")


def _pick_stripped(override: str | None, fallback: str) -> str:
    """Return stripped override string when provided, otherwise keep fallback."""
    return override.strip() if override is not None else fallback


def _merge_patch_meta(
    existing_meta: dict[str, str],
    patch_spec: CheckpointPatch,
) -> tuple[tuple[str, str], ...]:
    """Apply unset_meta and set_meta mutations to a copy of existing metadata."""
    merged = dict(existing_meta)
    for unset_key in patch_spec.unset_meta:
        merged.pop(unset_key, None)
    for meta_key, meta_value in patch_spec.set_meta:
        cleaned_key = meta_key.strip()
        if not cleaned_key:
            raise ValueError("meta 키는 비어 있을 수 없습니다.")
        merged[cleaned_key] = meta_value.strip()
    return tuple(sorted(merged.items()))


def apply_checkpoint_patch(
    document: CheckpointDocument,
    patch_spec: CheckpointPatch,
    now_iso: str = "",
) -> CheckpointDocument:
    """Apply a partial CheckpointPatch immutably and refresh updated_at."""
    next_state = (
        validate_state_name(patch_spec.state)
        if patch_spec.state is not None
        else document.state
    )
    next_snapshot = (
        patch_spec.git_snapshot if patch_spec.git_snapshot is not None else document.git_snapshot
    )
    return replace(
        document,
        title=_pick_stripped(patch_spec.title, document.title),
        state=next_state,
        session_id=_pick_stripped(patch_spec.session_id, document.session_id),
        target_path=_pick_stripped(patch_spec.target_path, document.target_path),
        detail_doc=_pick_stripped(patch_spec.detail_doc, document.detail_doc),
        next_prompt=_pick_stripped(patch_spec.next_prompt, document.next_prompt),
        notes=_pick_stripped(patch_spec.notes, document.notes),
        git_snapshot=next_snapshot,
        meta=_merge_patch_meta(document.meta_dict(), patch_spec),
        updated_at=now_iso or utc_now_iso(),
    )


def compute_checkpoint_diff(
    previous: CheckpointDocument,
    current: CheckpointDocument,
) -> CheckpointDiff:
    """Compute semantic diff between previous and current checkpoint documents."""
    field_changes: list[tuple[str, str, str]] = []
    scalar_pairs = (
        ("title", previous.title, current.title),
        ("state", previous.state, current.state),
        ("session_id", previous.session_id, current.session_id),
        ("target_path", previous.target_path, current.target_path),
        ("next_prompt", previous.next_prompt, current.next_prompt),
        (
            "git_head",
            previous.git_snapshot.head_sha if previous.git_snapshot else "",
            current.git_snapshot.head_sha if current.git_snapshot else "",
        ),
    )
    for field_name, before_value, after_value in scalar_pairs:
        if before_value != after_value:
            field_changes.append((field_name, before_value, after_value))
    completed, reopened, added, removed = _diff_tasks(previous.tasks, current.tasks)
    meta_changes = _diff_meta(previous.meta_dict(), current.meta_dict())
    return CheckpointDiff(
        agent=current.agent,
        repo_slug=current.repo_slug,
        from_timestamp=previous.updated_at,
        to_timestamp=current.updated_at,
        field_changes=tuple(field_changes),
        tasks_completed=completed,
        tasks_reopened=reopened,
        tasks_added=added,
        tasks_removed=removed,
        meta_changes=meta_changes,
    )


def _diff_tasks(
    previous_tasks: tuple[TaskItem, ...],
    current_tasks: tuple[TaskItem, ...],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Classify completed, reopened, added, and removed tasks by task_id."""
    previous_map = {task.task_id: task for task in previous_tasks}
    current_map = {task.task_id: task for task in current_tasks}
    completed: list[str] = []
    reopened: list[str] = []
    added: list[str] = []
    removed: list[str] = []
    for task in current_tasks:
        prior = previous_map.get(task.task_id)
        if prior is None:
            added.append(f"{task.task_id}: {task.text}")
        elif not prior.done and task.done:
            completed.append(f"{task.task_id}: {task.text}")
        elif prior.done and not task.done:
            reopened.append(f"{task.task_id}: {task.text}")
    for task in previous_tasks:
        if task.task_id not in current_map:
            removed.append(f"{task.task_id}: {task.text}")
    return tuple(completed), tuple(reopened), tuple(added), tuple(removed)


def _diff_meta(
    previous_meta: dict[str, str],
    current_meta: dict[str, str],
) -> tuple[tuple[str, str, str], ...]:
    """Compute sorted key-level metadata changes."""
    changes: list[tuple[str, str, str]] = []
    for meta_key in sorted(set(previous_meta) | set(current_meta)):
        before_value = previous_meta.get(meta_key, "")
        after_value = current_meta.get(meta_key, "")
        if before_value != after_value:
            changes.append((meta_key, before_value, after_value))
    return tuple(changes)


def filter_checkpoints(
    documents: list[CheckpointDocument],
    criteria: QueryCriteria,
    reference_now: datetime | None = None,
) -> list[CheckpointDocument]:
    """Filter checkpoints using composable QueryCriteria."""
    now_datetime = reference_now or datetime.now(timezone.utc)
    matched: list[CheckpointDocument] = []
    for document in documents:
        if _matches_criteria(document, criteria, now_datetime):
            matched.append(document)
    return matched


def _matches_status_filter(state: str, status_filter: str) -> bool:
    """Check whether document state satisfies status_filter ('open'/'all'/exact)."""
    if status_filter == "all":
        return True
    if status_filter == "open":
        return state != "done"
    return state == status_filter


def _matches_criteria(
    document: CheckpointDocument,
    criteria: QueryCriteria,
    now_datetime: datetime,
) -> bool:
    """Return True if a single CheckpointDocument satisfies all filter predicates."""
    if criteria.agent and document.agent != criteria.agent:
        return False
    if not _matches_status_filter(document.state, criteria.status):
        return False
    if criteria.has_todo is not None:
        todo_present = any(not task.done for task in document.tasks)
        if todo_present != criteria.has_todo:
            return False
    if criteria.stale_days is not None:
        age_days = (now_datetime - parse_utc_iso(document.updated_at)).total_seconds() / 86400.0
        if age_days < float(criteria.stale_days):
            return False
    meta_map = document.meta_dict()
    return all(meta_map.get(meta_key) == expected for meta_key, expected in criteria.meta_filters)


def _yaml_quote(raw_value: str) -> str:
    """Format a scalar string as a single-quoted YAML literal."""
    collapsed = " ".join(raw_value.splitlines()).strip()
    return "'" + collapsed.replace("'", "''") + "'"


def _build_derived_header(document: CheckpointDocument) -> list[str]:
    """Render strict source-header YAML frontmatter and 4-section comment block."""
    author_id = "ai-antigravity" if document.agent == "antigravity" else document.agent
    description = (
        f"{document.repo_slug} 저장소의 {document.agent} 체크포인트 "
        "(CURRENT.json에서 자동 파생 렌더됨)"
    )
    created_date = document.created_at[:10]
    updated_date = document.updated_at[:10]
    return [
        "---",
        f"title: {_yaml_quote(document.title)}",
        f"description: {_yaml_quote(description)}",
        "status: draft",
        f"created_date: {_yaml_quote(created_date)}",
        f"updated_date: {_yaml_quote(updated_date)}",
        f"authors: [{author_id}]",
        "license: AGPL-3.0-only",
        "---",
        "<!--",
        f"[왜] {document.repo_slug} 체크포인트 단일 정본(CURRENT.json)을 사람과 GitHub 웹에서 즉시 읽을 수 있게 자동 렌더링한다.",
        f"[동작] CURRENT.json(schema_version={document.schema_version})을 읽어 완료/남은 할 일·Git 스냅샷·재개 명령을 결정론적으로 생성한다.",
        "[확인] ck validate --strict(JSON↔Markdown 바이트 일치 및 시크릿 0건) 및 source-header lint --strict 통과로 확인한다.",
        "[한계] 파생 산출물이므로 직접 편집하지 않고 ck save/patch/tick/add-todo/apply 명령으로 CURRENT.json을 갱신한다.",
        "-->",
    ]


def _build_derived_body(document: CheckpointDocument) -> list[str]:
    """Render markdown summary bullets, Git snapshot, tasks, metadata, and notes."""
    resume_command = build_resume_command(document.agent, document.session_id)
    lines = [
        "",
        f"# {document.title}",
        "",
        "> 자동 생성 문서입니다. 수정은 `CURRENT.json` 또는 `ck` 명령을 사용하세요.",
        "",
        f"- **담당 에이전트**: `{document.agent}`",
        f"- **대상 저장소 슬러그**: `{document.repo_slug}`",
        f"- **현재 상태**: `{document.state}`",
        f"- **세션 식별자**: `{document.session_id}`",
        f"- **갱신 시각 (UTC)**: `{document.updated_at}`",
        f"- **대상 경로**: `{document.target_path}`",
    ]
    if document.detail_doc:
        lines.append(f"- **상세 문서**: `{document.detail_doc}`")
    if resume_command:
        lines.append(f"- **세션 재개 명령**: `{resume_command}`")
    lines.append(f"- **다음 재개 지시문**: `{document.next_prompt}`")
    if document.git_snapshot is not None:
        snapshot = document.git_snapshot
        lines.append(
            f"- **Git 스냅샷**: branch=`{snapshot.branch}`, head=`{snapshot.head_sha}`, "
            f"dirty=`{snapshot.dirty_count}` ({snapshot.captured_at})"
        )
    if document.meta:
        meta_joined = ", ".join(
            f"{meta_key}={meta_value}" for meta_key, meta_value in sorted(document.meta)
        )
        lines.append(f"- **메타데이터**: `{meta_joined}`")
    _append_task_sections(document.tasks, lines)
    if document.notes:
        lines.extend(["", "## 메모 및 안전 경계", "", document.notes])
    return lines


def _append_task_sections(tasks: tuple[TaskItem, ...], lines: list[str]) -> None:
    """Append rendered Done and Remaining To-Do sections to markdown output lines."""
    done_tasks = [task for task in tasks if task.done]
    todo_tasks = [task for task in tasks if not task.done]
    lines.extend(["", f"## 남은 할 일 ({len(todo_tasks)}건)", ""])
    if todo_tasks:
        lines.extend(f"- [ ] `{task.task_id}` {task.text}" for task in todo_tasks)
    else:
        lines.append("- (남은 할 일 없음)")
    lines.extend(["", f"## 완료된 항목 ({len(done_tasks)}건)", ""])
    if done_tasks:
        lines.extend(f"- [x] `{task.task_id}` {task.text}" for task in done_tasks)
    else:
        lines.append("- (아직 기록된 완료 항목 없음)")


README_INDEX_START = "<!-- CKPT_INDEX:START -->"
README_INDEX_END = "<!-- CKPT_INDEX:END -->"


def render_checkpoint_markdown(document: CheckpointDocument) -> str:
    """Deterministically render derived CURRENT.md from CURRENT.json document."""
    rendered = "\n".join([*_build_derived_header(document), *_build_derived_body(document)]) + "\n"
    leak_rules = detect_secret_leaks(rendered)
    if leak_rules:
        joined = ", ".join(leak_rules)
        raise ValueError(f"민감 정보 패턴이 탐지되어 렌더링을 중단했습니다: {joined}")
    return rendered


def render_readme_index_block(documents: list[CheckpointDocument]) -> str:
    """Render deterministic markdown table of checkpoint links for README.md."""
    lines = [
        README_INDEX_START,
        "| 상태 | 에이전트 | 저장소 / 캠페인 | 진행 (완료/남은) | 갱신일 | 바로가기 |",
        "| :---: | :--- | :--- | :---: | :---: | :--- |",
    ]
    if not documents:
        lines.append("| - | - | (등록된 체크포인트 없음) | 0 / 0 | - | - |")
    else:
        for document in documents:
            done_count = sum(1 for task in document.tasks if task.done)
            todo_count = len(document.tasks) - done_count
            relative_md = f"checkpoints/{document.agent}/{document.repo_slug}/CURRENT.md"
            lines.append(
                f"| `{document.state}` | `{document.agent}` | `{document.repo_slug}` | "
                f"{done_count} / {todo_count} | {document.updated_at[:10]} | "
                f"[{document.title}]({relative_md}) |"
            )
    lines.append(README_INDEX_END)
    return "\n".join(lines)


def splice_readme_index(readme_text: str, index_block: str) -> str:
    """Replace the CKPT_INDEX marker block in README.md deterministically."""
    start_index = readme_text.find(README_INDEX_START)
    end_index = readme_text.find(README_INDEX_END)
    if start_index < 0 or end_index < 0 or end_index < start_index:
        raise ValueError(
            f"README.md에 {README_INDEX_START} ... {README_INDEX_END} 표식이 없습니다."
        )
    end_tail = end_index + len(README_INDEX_END)
    return readme_text[:start_index] + index_block + readme_text[end_tail:]
