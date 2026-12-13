# ---
# title: ckpt_core/io_bounds.py
# description: 파일·표준입력·하위 프로세스 출력의 메모리·버퍼 상한 강제 유틸리티 (L1 Shell)
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 무제한 read()/read_text()/capture_output=True 호출은 대용량 파일·폭주 파이프·악성 입력 유입 시
#   프로세스 램(RAM)을 고갈(CWE-400/OOM)시킬 수 있으므로, 모든 읽기 경계에 고정 청크·바이트 상한과
#   초과 시 즉시 종료(Fail-Closed) 방벽을 단일 모듈로 통합한다.
# [동작] 입력: 파일 경로·스트림·서브프로세스 argv와 최대 바이트 상한 →
#   처리: O_NOFOLLOW 정규 파일 확인·fstat 선제 차단·64KiB 청크 누적 검사·이중 스레드 바운드 파이프 드레인 →
#   출력: UTF-8 문자열 또는 BoundedProcessResult (초과 시 BufferLimitExceededError 발생).
# [확인] tests/test_memory_and_buffer_bounds.py 대용량 stdin/파일/폭주 서브프로세스/tracemalloc 테스트,
#   ruff check --no-cache, arch-fitness.py --strict, source-header lint --strict 통과로 확인한다.
# [한계] 기본 상한(체크포인트 1MiB, 매니페스트 2MiB, 파이프/서브프로세스 8MiB)을 초과하는 비정상 입력은
#   잘라내지 않고 오류로 거부한다(Fail-Closed).
"""Bounded memory and buffer I/O helpers for files, stdin streams, and subprocess pipes."""

from __future__ import annotations

import os
import stat
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

CHUNK_SIZE_BYTES = 65_536
MAX_CHECKPOINT_FILE_BYTES = 1 * 1024 * 1024
MAX_MANIFEST_FILE_BYTES = 2 * 1024 * 1024
MAX_PIPE_INPUT_BYTES = 8 * 1024 * 1024
MAX_SUBPROCESS_STDOUT_BYTES = 8 * 1024 * 1024
MAX_SUBPROCESS_STDERR_BYTES = 1 * 1024 * 1024
_POLL_SLICE_SECONDS = 0.05


class BufferLimitExceededError(ValueError):
    """Raised Fail-Closed when a file, stdin stream, or subprocess output exceeds its byte cap."""


@dataclass(frozen=True)
class BoundedProcessResult:
    """Captured result of a subprocess whose stdout and stderr were strictly byte-bounded."""

    returncode: int
    stdout: str
    stderr: str


def _read_fd_bounded(descriptor: int, max_bytes: int, label: str) -> bytes:
    """Read at most max_bytes from an already-open file descriptor using fixed chunks."""
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = os.read(descriptor, CHUNK_SIZE_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise BufferLimitExceededError(
                f"{label} 크기가 허용 상한({max_bytes:,} 바이트)을 초과했습니다."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def read_bounded_bytes(path: Path, max_bytes: int, label: str = "파일") -> bytes:
    """Open regular file with O_NOFOLLOW, verify size via fstat, and read bounded bytes."""
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(str(path), open_flags)
    try:
        file_stat = os.fstat(descriptor)
        if not stat.S_ISREG(file_stat.st_mode):
            raise ValueError(f"일반 파일이 아닌 대상은 읽을 수 없습니다: {path}")
        if file_stat.st_size > max_bytes:
            raise BufferLimitExceededError(
                f"{label}({path.name}) 크기({file_stat.st_size:,} 바이트)가 "
                f"허용 상한({max_bytes:,} 바이트)을 초과했습니다."
            )
        return _read_fd_bounded(descriptor, max_bytes, f"{label}({path.name})")
    finally:
        os.close(descriptor)


def read_bounded_text(path: Path, max_bytes: int, label: str = "파일") -> str:
    """Read a regular UTF-8 file strictly bounded to max_bytes."""
    raw_bytes = read_bounded_bytes(path, max_bytes, label=label)
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label}({path.name})이 유효한 UTF-8이 아닙니다: {exc}") from exc


def read_bounded_stream(stream: Any, max_bytes: int, label: str = "표준입력") -> str:
    """Read UTF-8 text from stdin or file-like stream in fixed chunks up to max_bytes."""
    binary_buffer = getattr(stream, "buffer", None)
    if binary_buffer is not None:
        return _read_binary_stream_bounded(binary_buffer, max_bytes, label).decode("utf-8")
    chunks: list[str] = []
    total_bytes = 0
    while True:
        piece = stream.read(CHUNK_SIZE_BYTES)
        if not piece:
            break
        encoded_len = len(piece.encode("utf-8")) if isinstance(piece, str) else len(piece)
        total_bytes += encoded_len
        if total_bytes > max_bytes:
            raise BufferLimitExceededError(
                f"{label} 크기가 허용 상한({max_bytes:,} 바이트)을 초과했습니다."
            )
        chunks.append(piece if isinstance(piece, str) else piece.decode("utf-8"))
    return "".join(chunks)


def _read_binary_stream_bounded(binary_stream: BinaryIO, max_bytes: int, label: str) -> bytes:
    """Read fixed chunks from a binary stream, failing closed as soon as max_bytes is exceeded."""
    chunks: list[bytes] = []
    total_bytes = 0
    while True:
        chunk = binary_stream.read(CHUNK_SIZE_BYTES)
        if not chunk:
            break
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise BufferLimitExceededError(
                f"{label} 크기가 허용 상한({max_bytes:,} 바이트)을 초과했습니다."
            )
        chunks.append(chunk)
    return b"".join(chunks)


class _PipeDrainState:
    """Thread-safe container recording bounded output bytes and overflow flag for one pipe."""

    def __init__(self, stream_name: str, max_bytes: int) -> None:
        self.stream_name = stream_name
        self.max_bytes = max_bytes
        self.chunks: list[bytes] = []
        self.total_bytes = 0
        self.overflowed = False

    def collect(self, pipe: BinaryIO | None, abort_event: threading.Event) -> None:
        """Drain binary pipe in fixed chunks until EOF or byte limit exceeded."""
        if pipe is None:
            return
        try:
            while True:
                chunk = pipe.read(CHUNK_SIZE_BYTES)
                if not chunk:
                    break
                self.total_bytes += len(chunk)
                if self.total_bytes > self.max_bytes:
                    self.overflowed = True
                    abort_event.set()
                    break
                self.chunks.append(chunk)
        except OSError:
            pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def decode_text(self) -> str:
        """Join collected chunks and decode safely as UTF-8."""
        return b"".join(self.chunks).decode("utf-8", errors="replace")


def _terminate_process_safely(process: subprocess.Popen[bytes]) -> None:
    """Terminate and reap a child process without leaking zombies."""
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=1.0)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _wait_for_process_with_abort(
    process: subprocess.Popen[bytes],
    abort_event: threading.Event,
    timeout_seconds: float,
) -> bool:
    """Wait until process exits, abort_event fires, or timeout expires; return True on timeout."""
    deadline = time.monotonic() + timeout_seconds
    while process.poll() is None:
        if abort_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        abort_event.wait(min(_POLL_SLICE_SECONDS, remaining))
    return False


def run_bounded_subprocess(
    argv: list[str],
    *,
    cwd: str | None = None,
    timeout_seconds: float = 30.0,
    max_stdout_bytes: int = MAX_SUBPROCESS_STDOUT_BYTES,
    max_stderr_bytes: int = MAX_SUBPROCESS_STDERR_BYTES,
) -> BoundedProcessResult:
    """Execute subprocess with DEVNULL stdin, timeout, and strict stdout/stderr byte caps."""
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    abort_event = threading.Event()
    stdout_state = _PipeDrainState("stdout", max_stdout_bytes)
    stderr_state = _PipeDrainState("stderr", max_stderr_bytes)
    stdout_thread = threading.Thread(
        target=stdout_state.collect, args=(process.stdout, abort_event), daemon=True
    )
    stderr_thread = threading.Thread(
        target=stderr_state.collect, args=(process.stderr, abort_event), daemon=True
    )
    stdout_thread.start()
    stderr_thread.start()
    timed_out = _wait_for_process_with_abort(process, abort_event, timeout_seconds)
    if timed_out or abort_event.is_set():
        _terminate_process_safely(process)
    stdout_thread.join(timeout=2.0)
    stderr_thread.join(timeout=2.0)
    if timed_out:
        raise subprocess.TimeoutExpired(argv, timeout_seconds)
    for pipe_state in (stdout_state, stderr_state):
        if pipe_state.overflowed:
            raise BufferLimitExceededError(
                f"하위 프로세스 {pipe_state.stream_name} 출력이 "
                f"허용 상한({pipe_state.max_bytes:,} 바이트)을 초과해 중단했습니다."
            )
    return BoundedProcessResult(
        returncode=process.returncode if process.returncode is not None else 1,
        stdout=stdout_state.decode_text(),
        stderr=stderr_state.decode_text(),
    )
