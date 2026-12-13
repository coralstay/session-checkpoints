# ---
# title: tests/test_core_operations.py
# description: ckpt_core.schema 및 ckpt_core.operations의 순수 상태 전이·차분·질의·보안·렌더 단위 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 파일 입출력 없이 체크포인트 JSON 단일 정본 스키마 검증, 시크릿 차단, 작업 전이(tick/add-todo),
#   부분 패치(patch), 스냅샷 차분(diff), 복합 질의(query), 결정론적 마크다운 렌더를 정밀 검증한다.
# [동작] 준비: 순수 CheckpointDocument 생성 → 실행: schema·operations 순수 함수 호출 →
#   단언: 라운드트립 일치, 시크릿/슬러그 거부, 작업 ID 채번·전이, diff 정확성, stale_days·meta 필터링.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 파일시스템 원자성·Git 프로브·CLI 서브프로세스 검증은 test_repository_and_cli.py에서 담당한다.
"""Unit tests for pure functional schema, operations, diffing, querying, and rendering."""

from __future__ import annotations

import json
import sys
import unittest
from datetime import datetime, timezone

from ckpt_core.operations import (
    CheckpointPatch,
    QueryCriteria,
    add_todo_task,
    apply_checkpoint_patch,
    compute_checkpoint_diff,
    filter_checkpoints,
    render_checkpoint_markdown,
    toggle_task_done,
)
from ckpt_core.schema import (
    SCHEMA_VERSION,
    CheckpointDocument,
    GitSnapshot,
    TaskItem,
    build_resume_command,
    build_tasks_from_lists,
    detect_secret_leaks,
    dump_checkpoint_json,
    parse_checkpoint_dict,
    validate_checkpoint_document,
)


def _sample_document(updated_at: str = "2026-12-13T01:00:00Z") -> CheckpointDocument:
    """Construct a valid baseline CheckpointDocument for pure unit tests."""
    return CheckpointDocument(
        agent="antigravity",
        repo_slug="demo-repo",
        title="데모 1단계 체크포인트",
        state="paused",
        session_id="sess-001",
        target_path="/tmp/demo-repo",
        next_prompt="2단계 이어서 진행해줘",
        created_at="2026-12-01T00:00:00Z",
        updated_at=updated_at,
        tasks=build_tasks_from_lists(("1단계 설계",), ("2단계 구현", "3단계 검증")),
        detail_doc="/tmp/demo-repo/CHECKPOINT.md",
        git_snapshot=GitSnapshot("main", "abc123456789", 2, "2026-12-13T01:00:00Z"),
        meta=(("phase", "2"), ("round", "5b")),
        notes="외부 푸시 금지",
    )


class TestSchemaAndSecretBlocking(unittest.TestCase):
    """Verify JSON roundtrip, schema checks, resume commands, and secret leak defenses."""

    def test_json_roundtrip_and_derived_markdown_render(self) -> None:
        """Roundtrip CheckpointDocument through JSON and verify deterministic markdown."""
        original = _sample_document()
        serialized = dump_checkpoint_json(original)
        restored = parse_checkpoint_dict(json.loads(serialized), source_path="CURRENT.json")
        self.assertEqual(
            validate_checkpoint_document(
                restored, expected_agent="antigravity", expected_repo_slug="demo-repo"
            ),
            [],
        )
        self.assertEqual(restored.to_storage_dict(), original.to_storage_dict())
        markdown_first = render_checkpoint_markdown(restored)
        markdown_second = render_checkpoint_markdown(restored)
        self.assertEqual(markdown_first, markdown_second)
        self.assertEqual(SCHEMA_VERSION, 1)
        self.assertIn("title: '데모 1단계 체크포인트'", markdown_first)
        self.assertIn("created_date: '2026-12-01'", markdown_first)
        self.assertIn("updated_date: '2026-12-13'", markdown_first)
        self.assertIn("authors: [ai-antigravity]", markdown_first)
        self.assertIn("`T02` 2단계 구현", markdown_first)
        self.assertIn("`T01` 1단계 설계", markdown_first)
        self.assertIn("상세 문서", markdown_first)
        self.assertIn("Git 스냅샷", markdown_first)
        self.assertIn("completed_round", render_checkpoint_markdown(
            apply_checkpoint_patch(restored, CheckpointPatch(set_meta=(("completed_round", "5b"),)))
        ))
        self.assertIn("외부 푸시 금지", markdown_first)
        self.assertIn("agy -r sess-001", markdown_first)
        self.assertIn('\n  "schema_version": 1,', serialized)
        self.assertEqual(build_resume_command("claude", "cl-9"), "claude --resume cl-9")
        self.assertEqual(build_resume_command("antigravity", "none"), "")

    def test_schema_edge_types_boundaries_and_folder_mismatch(self) -> None:
        """Verify strict TypeError/ValueError parsing edges and directory mismatch checks."""
        with self.assertRaises(TypeError):
            parse_checkpoint_dict({"schema_version": True})
        with self.assertRaises(TypeError):
            parse_checkpoint_dict({"tasks": "not-a-list"})
        with self.assertRaises(TypeError):
            parse_checkpoint_dict({"tasks": [{"id": "T01", "text": "x", "done": "yes"}]})
        with self.assertRaises(TypeError):
            parse_checkpoint_dict({"git_snapshot": "invalid"})
        with self.assertRaises(ValueError):
            parse_checkpoint_dict({"git_snapshot": {"dirty_count": -1}})
        with self.assertRaises(ValueError):
            parse_checkpoint_dict({"git_snapshot": {"dirty_count": True}})
        with self.assertRaises(TypeError):
            parse_checkpoint_dict({"meta": ["not-dict"]})

        clean_zero = parse_checkpoint_dict(
            {
                "agent": "claude",
                "repo_slug": "good-repo",
                "title": "클로드",
                "state": "active",
                "session_id": "cl-1",
                "target_path": "/tmp/r",
                "next_prompt": "go",
                "tasks": [{"text": "auto id"}],
                "git_snapshot": {"branch": "main", "head_sha": "123", "captured_at": "2026-12-13T00:00:00Z"},
            }
        )
        self.assertEqual(clean_zero.tasks[0].task_id, "T01")
        assert clean_zero.git_snapshot is not None
        self.assertEqual(clean_zero.git_snapshot.dirty_count, 0)
        self.assertIn("authors: [claude]", render_checkpoint_markdown(clean_zero))

        mismatch_codes = {
            issue.code
            for issue in validate_checkpoint_document(
                clean_zero, expected_agent="antigravity", expected_repo_slug="other-repo"
            )
        }
        self.assertEqual(mismatch_codes, {"E_AGENT_DIR", "E_SLUG_DIR"})
        bak_slug_doc = parse_checkpoint_dict({"agent": "antigravity", "repo_slug": "valid.bak"})
        self.assertIn("E_SLUG", {item.code for item in validate_checkpoint_document(bak_slug_doc)})

    def test_secret_patterns_and_invalid_fields_caught(self) -> None:
        """Catch raw API keys, private key headers, invalid schema versions, and bad slugs."""
        fake_key = "sk-proj-" + "AbCdEfGhIjKlMnOpQrStUvWxYz"
        self.assertIn("openai_like_key", detect_secret_leaks(fake_key))
        secret_document = apply_checkpoint_patch(
            _sample_document(), CheckpointPatch(notes=f"leaked={fake_key}")
        )
        issue_codes = {item.code for item in validate_checkpoint_document(secret_document)}
        self.assertIn("E_SECRET", issue_codes)

        bad_document = parse_checkpoint_dict(
            {
                "schema_version": 99,
                "agent": "unknown",
                "repo_slug": "../escape.bak",
                "title": "",
                "state": "invalid",
                "session_id": "",
                "target_path": "",
                "next_prompt": "",
                "created_at": "bad-date",
                "updated_at": "bad-date",
                "tasks": [{"id": "BAD", "text": "", "done": False}],
            }
        )
        bad_codes = {item.code for item in validate_checkpoint_document(bad_document)}
        self.assertTrue(
            {"E_SCHEMA_VERSION", "E_AGENT", "E_SLUG", "E_STATE", "E_REQUIRED", "E_TIMESTAMP", "E_TASK_ID"}
            <= bad_codes
        )


class TestStateTransitionsDiffAndQuery(unittest.TestCase):
    """Verify immutable add-todo, tick, patch, structured diff, and query filtering."""

    def test_add_todo_tick_patch_and_diff(self) -> None:
        """Execute task transitions and partial patch, then verify structured CheckpointDiff."""
        baseline = _sample_document("2026-12-13T01:00:00Z")
        with_added = add_todo_task(baseline, "4단계 릴리스 점검", now_iso="2026-12-13T02:00:00Z")
        self.assertEqual(with_added.tasks[-1].task_id, "T04")

        with_ticked, toggled = toggle_task_done(
            with_added, "T02", done=True, now_iso="2026-12-13T02:05:00Z"
        )
        self.assertTrue(toggled.done)
        self.assertEqual(toggled.task_id, "T02")

        patched = apply_checkpoint_patch(
            with_ticked,
            CheckpointPatch(
                state="active",
                set_meta=(("round", "6"), ("owner", "antigravity")),
                unset_meta=("phase",),
            ),
            now_iso="2026-12-13T03:00:00Z",
        )
        diff = compute_checkpoint_diff(baseline, patched)
        self.assertTrue(diff.has_changes())
        self.assertIn(("state", "paused", "active"), diff.field_changes)
        self.assertEqual(diff.tasks_completed, ("T02: 2단계 구현",))
        self.assertEqual(diff.tasks_added, ("T04: 4단계 릴리스 점검",))
        self.assertIn(("round", "5b", "6"), diff.meta_changes)
        self.assertIn(("phase", "2", ""), diff.meta_changes)
        self.assertEqual(diff.tasks_reopened, ())
        self.assertEqual(diff.tasks_removed, ())

        reopened_doc, reopened_task = toggle_task_done(
            patched, "1", done=False, now_iso="2026-12-13T03:10:00Z"
        )
        self.assertFalse(reopened_task.done)
        reopened_doc = apply_checkpoint_patch(
            reopened_doc,
            CheckpointPatch(git_snapshot=GitSnapshot("dev", "def987654321", 0, "2026-12-13T03:10:00Z")),
            now_iso="2026-12-13T03:10:00Z",
        )
        shrunk_doc = CheckpointDocument(
            agent=reopened_doc.agent,
            repo_slug=reopened_doc.repo_slug,
            title=reopened_doc.title,
            state=reopened_doc.state,
            session_id=reopened_doc.session_id,
            target_path=reopened_doc.target_path,
            next_prompt=reopened_doc.next_prompt,
            created_at=reopened_doc.created_at,
            updated_at="2026-12-13T03:20:00Z",
            tasks=(TaskItem("T01", "1단계 설계", False), TaskItem("T10", "장기 작업", False)),
            git_snapshot=reopened_doc.git_snapshot,
        )
        second_diff = compute_checkpoint_diff(patched, shrunk_doc)
        self.assertEqual(second_diff.tasks_reopened, ("T01: 1단계 설계",))
        self.assertIn("T02: 2단계 구현", second_diff.tasks_removed)
        self.assertIn(("git_head", "abc123456789", "def987654321"), second_diff.field_changes)
        self.assertEqual(add_todo_task(shrunk_doc, "다음").tasks[-1].task_id, "T11")
        with self.assertRaises(LookupError):
            toggle_task_done(shrunk_doc, "T99")
        with self.assertRaises(ValueError):
            add_todo_task(shrunk_doc, "   ")

    def test_composable_query_filters_stale_meta_and_todo(self) -> None:
        """Filter checkpoints by agent, status, stale_days, has_todo, and meta key=value."""
        fresh_doc = _sample_document("2026-12-12T12:00:00Z")
        exact_boundary_doc = _sample_document("2026-11-29T00:00:00Z")
        stale_doc = apply_checkpoint_patch(
            _sample_document("2026-11-01T00:00:00Z"),
            CheckpointPatch(set_meta=(("round", "3"),)),
            now_iso="2026-11-01T00:00:00Z",
        )
        done_doc = apply_checkpoint_patch(
            _sample_document("2026-12-12T00:00:00Z"),
            CheckpointPatch(state="done"),
            now_iso="2026-12-12T00:00:00Z",
        )
        all_done_tasks_doc = CheckpointDocument(
            agent="claude",
            repo_slug="finished-repo",
            title="전부 완료",
            state="paused",
            session_id="cl-2",
            target_path="/tmp/fin",
            next_prompt="close",
            created_at="2026-12-01T00:00:00Z",
            updated_at="2026-12-12T00:00:00Z",
            tasks=(TaskItem("T01", "끝남", True),),
        )
        reference_now = datetime(2026, 12, 13, 0, 0, 0, tzinfo=timezone.utc)

        stale_matches = filter_checkpoints(
            [fresh_doc, exact_boundary_doc, stale_doc, done_doc],
            QueryCriteria(status="open", stale_days=14),
            reference_now=reference_now,
        )
        self.assertEqual(
            [item.updated_at for item in stale_matches],
            ["2026-11-29T00:00:00Z", "2026-11-01T00:00:00Z"],
        )

        claude_no_todo = filter_checkpoints(
            [fresh_doc, all_done_tasks_doc],
            QueryCriteria(agent="claude", has_todo=False),
            reference_now=reference_now,
        )
        self.assertEqual([item.repo_slug for item in claude_no_todo], ["finished-repo"])
        self.assertIn("(남은 할 일 없음)", render_checkpoint_markdown(all_done_tasks_doc))

        meta_matches = filter_checkpoints(
            [fresh_doc, stale_doc, done_doc],
            QueryCriteria(status="all", meta_filters=(("round", "5b"),), has_todo=True),
            reference_now=reference_now,
        )
        self.assertEqual(len(meta_matches), 2)


if __name__ == "__main__":
    sys.exit(unittest.main())
