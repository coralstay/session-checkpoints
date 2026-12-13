# ---
# title: tests/test_memory_and_buffer_bounds.py
# description: 대용량 파일·표준입력·폭주 서브프로세스·정규식 역추적(ReDoS)·ENOSPC·피크 메모리(tracemalloc) 경계 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 체크포인트 도구에 비정상 대용량 파일·폭주 파이프·악성 마크다운·디스크 고갈(ENOSPC)이
#   유입되어도 메모리 고갈(OOM), 정규식 역추적(ReDoS), 임시 파일 누수, 기존 상태 손상이 발생하지 않음을
#   실측(tracemalloc·실제 서브프로세스·시간 상한)으로 증명하기 위해 작성했다.
# [동작] 준비: 대용량 임시 파일·바이트 스트림·무한 출력 파이썬 자식 프로세스·악성 펜스 문자열·ENOSPC 모의 →
#   실행: io_bounds·ingest·repository 경계 호출 및 tracemalloc 계측 →
#   단언: BufferLimitExceededError 즉시 차단, 피크 메모리·응답 시간 상한, 임시 파일 0건, 기존 파일 보존.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 실제 커널 디스크 풀(full) 파티션 대신 os.fsync ENOSPC 오류 주입으로 원자적 롤백 경로를 검증한다.
"""Memory, buffer cap, runaway subprocess, ReDoS linear-time, and ENOSPC resilience tests."""

from __future__ import annotations

import errno
import io
import sys
import tempfile
import time
import tracemalloc
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ckpt_core.ingest import parse_agent_pipe_output
from ckpt_core.io_bounds import (
    MAX_CHECKPOINT_FILE_BYTES,
    BufferLimitExceededError,
    read_bounded_stream,
    read_bounded_text,
    run_bounded_subprocess,
)
from ckpt_core.repository import CheckpointRepository
from ckpt_core.schema import CheckpointDocument, TaskItem


def _make_sample_document(repo_slug: str, title: str = "기본 체크포인트") -> CheckpointDocument:
    """Create a valid CheckpointDocument for memory and atomicity tests."""
    return CheckpointDocument(
        agent="antigravity",
        repo_slug=repo_slug,
        title=title,
        state="paused",
        session_id="sess-bound-01",
        target_path="/tmp/sample-repo",
        next_prompt="다음 단계 이어가줘",
        created_at="2026-12-13T00:00:00Z",
        updated_at="2026-12-13T00:00:00Z",
        tasks=(
            TaskItem(task_id="T01", text="완료 항목", done=True),
            TaskItem(task_id="T02", text="남은 항목", done=False),
        ),
    )


class TestMemoryAndBufferBounds(unittest.TestCase):
    """Verify strict memory, buffer, subprocess, ReDoS, and ENOSPC failure boundaries."""

    def test_oversized_file_rejected_before_allocating_memory(self) -> None:
        """Verify fstat rejects a 5 MiB file before allocating its contents in RAM."""
        with tempfile.TemporaryDirectory() as temp_dir:
            huge_file = Path(temp_dir) / "huge.json"
            huge_file.write_bytes(b"x" * (5 * 1024 * 1024))
            tracemalloc.start()
            try:
                with self.assertRaises(BufferLimitExceededError):
                    read_bounded_text(huge_file, max_bytes=128 * 1024, label="대형 파일")
                _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
            self.assertLess(peak_bytes, 128 * 1024)

    def test_oversized_stdin_stream_stops_early_with_bounded_memory(self) -> None:
        """Verify bounded stream reader aborts early without loading a 4 MiB payload."""
        oversized_stream = io.BytesIO(b"a" * (4 * 1024 * 1024))
        tracemalloc.start()
        try:
            with self.assertRaises(BufferLimitExceededError):
                read_bounded_stream(oversized_stream, max_bytes=256 * 1024, label="표준입력")
            _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak_bytes, 1024 * 1024)

    def test_runaway_subprocess_stdout_and_stderr_aborted_promptly(self) -> None:
        """Verify runaway child printing endless stdout or stderr is killed without OOM."""
        flood_stdout = [sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('A'*16384)"]
        started_stdout = time.monotonic()
        with self.assertRaises(BufferLimitExceededError):
            run_bounded_subprocess(
                flood_stdout,
                timeout_seconds=5.0,
                max_stdout_bytes=256 * 1024,
                max_stderr_bytes=128 * 1024,
            )
        self.assertLess(time.monotonic() - started_stdout, 2.5)

        flood_stderr = [sys.executable, "-c", "import sys\nwhile True: sys.stderr.write('E'*16384)"]
        started_stderr = time.monotonic()
        with self.assertRaises(BufferLimitExceededError):
            run_bounded_subprocess(
                flood_stderr,
                timeout_seconds=5.0,
                max_stdout_bytes=256 * 1024,
                max_stderr_bytes=128 * 1024,
            )
        self.assertLess(time.monotonic() - started_stderr, 2.5)

    def test_oversized_checkpoint_files_reported_as_validation_errors(self) -> None:
        """Verify oversized CURRENT.json and CURRENT.md fail validation without OOM."""
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoints_root = Path(temp_dir) / "checkpoints"
            repository = CheckpointRepository(checkpoints_root)
            repository.save(_make_sample_document("big-md"), capture_git=False)

            oversized_json_dir = checkpoints_root / "antigravity" / "big-json"
            oversized_json_dir.mkdir(parents=True)
            (oversized_json_dir / "CURRENT.json").write_bytes(
                b" " * (MAX_CHECKPOINT_FILE_BYTES + 4096)
            )

            oversized_md_path = checkpoints_root / "antigravity" / "big-md" / "CURRENT.md"
            oversized_md_path.write_bytes(b"#" * (MAX_CHECKPOINT_FILE_BYTES + 4096))

            _documents, issues = repository.validate_all(strict_sync=True)
            issue_codes = {issue.code for issue in issues}
            self.assertIn("E_PARSE", issue_codes)
            self.assertIn("E_MD_DRIFT", issue_codes)

    def test_adversarial_redos_fence_payload_is_linear_time_and_rejects_failed_status(self) -> None:
        """Verify 1 MiB repeated unclosed markdown fences never backtrack quadratically."""
        adversarial_payload = ("```json\n{\"title\": \"unfinished\"\n" * 35_000) + "tail"
        started_at = time.monotonic()
        with self.assertRaises(ValueError):
            parse_agent_pipe_output(adversarial_payload)
        elapsed_seconds = time.monotonic() - started_at
        self.assertLess(elapsed_seconds, 0.5)

        failed_envelope = '{"conversation_id":"agy-fail","status":"FAILED","error":"quota"}'
        with self.assertRaises(ValueError):
            parse_agent_pipe_output(failed_envelope)

    def test_enospc_during_atomic_save_cleans_temp_file_and_keeps_original(self) -> None:
        """Verify ENOSPC on fsync cleans temporary files and preserves prior checkpoint."""
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoints_root = Path(temp_dir) / "checkpoints"
            repository = CheckpointRepository(checkpoints_root)
            original = _make_sample_document("disk-full", title="안전 보존 원본")
            saved = repository.save(original, capture_git=False)
            original_json_bytes = saved.json_path.read_bytes()
            original_md_bytes = saved.markdown_path.read_bytes()

            disk_full_error = OSError(errno.ENOSPC, "No space left on device")
            fsync_patch = mock.patch("ckpt_core.repository.os.fsync", side_effect=disk_full_error)
            with fsync_patch, self.assertRaises(OSError):
                repository.save(
                    _make_sample_document("disk-full", title="덮어쓰기 실패"),
                    capture_git=False,
                )

            leftover_temps = list(saved.json_path.parent.glob(".ckpt.*.tmp"))
            self.assertEqual(leftover_temps, [])
            self.assertEqual(saved.json_path.read_bytes(), original_json_bytes)
            self.assertEqual(saved.markdown_path.read_bytes(), original_md_bytes)
            _docs, issues = repository.validate_all(strict_sync=True)
            self.assertEqual(issues, [])

    def test_thirty_checkpoints_load_and_validate_within_memory_budget(self) -> None:
        """Verify loading and validating 30 realistic checkpoints stays under 8 MiB peak RAM."""
        with tempfile.TemporaryDirectory() as temp_dir:
            checkpoints_root = Path(temp_dir) / "checkpoints"
            repository = CheckpointRepository(checkpoints_root)
            for index in range(30):
                repository.save(
                    _make_sample_document(f"repo-{index:02d}", title=f"저장소 {index:02d} 작업"),
                    capture_git=False,
                )

            tracemalloc.start()
            try:
                documents, issues = repository.validate_all(strict_sync=True)
                _current_bytes, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertEqual(len(documents), 30)
            self.assertEqual(issues, [])
            self.assertLess(peak_bytes, 8 * 1024 * 1024)


if __name__ == "__main__":
    sys.exit(unittest.main())
