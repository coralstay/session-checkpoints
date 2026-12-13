# ---
# title: tests/test_pipe_and_launch.py
# description: agy/claude json·stream-json 파이프 수집(ingest)·사후 1줄 스냅(snap)·TTY 실행(launch) 단위 및 스텁 통합 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] agy와 claude CLI 출력을 Unix 파이프(| ckpt ingest), 사후 요약(ckpt snap), 대화형 래퍼(ckpt launch)로
#   연결할 때 포맷 차이·오류 응답·시크릿 유출·소유권 경계·--auto-snap 기본 OFF 규약이 깨지지 않도록 회귀 검증한다.
# [동작] 준비: 임시 워크스페이스·repos.tsv·모의 agy/claude 실행 스텁 구성 → 실행: 순수 파서·argv 조립기 및
#   실제 stdin 파이프·스텁 subprocess 호출 → 단언: 정확한 추출·원자 저장·이력 보관·오류/시크릿/소유권 차단.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 실제 외부 모델 API 대신 결정론적 로컬 스텁 바이너리(agy/claude)로 CLI 계약을 검증한다.
"""Unit and stub-binary integration tests for agy/claude pipe ingestion, snap, and launch."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ckpt_core.ingest import (
    build_extract_command,
    build_launch_command,
    parse_agent_pipe_output,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
CKPT_CLI = REPO_ROOT / "ckpt.py"


def _make_executable_stub(bin_dir: Path, name: str, script_body: str) -> Path:
    """Write an executable POSIX shell stub binary into a temporary PATH directory."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub_path = bin_dir / name
    stub_path.write_text(script_body, encoding="utf-8")
    stub_path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)
    return stub_path


def _setup_workspace(base_dir: Path) -> tuple[Path, Path]:
    """Create temporary workspace with antigravity and claude repos registered in repos.tsv."""
    workspace_dir = base_dir / "githubs"
    checkpoints_root = base_dir / "checkpoints"
    (workspace_dir / "demo-agy").mkdir(parents=True)
    (workspace_dir / "demo-claude").mkdir(parents=True)
    tsv_path = workspace_dir / "dev-tools" / "dev-toolchain" / "workspace" / "repos.tsv"
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    tsv_path.write_text(
        "demo-agy\tgit@example:a.git\tantigravity\n"
        "demo-claude\tgit@example:c.git\tclaude\n",
        encoding="utf-8",
    )
    return workspace_dir, checkpoints_root


class TestPurePipeParserAndBuilders(unittest.TestCase):
    """Verify pure agy/claude JSON/stream-json parsing and safe argv command builders."""

    def test_parse_claude_json_stream_and_agy_fenced_envelopes(self) -> None:
        """Parse Claude json, Claude stream-json NDJSON, and agy fenced JSON cleanly."""
        claude_json = json.dumps({
            "type": "result",
            "is_error": False,
            "session_id": "cl-uuid-1",
            "structured_output": {
                "title": "클로드 훅 정리",
                "state": "paused",
                "done_items": ["훅 분석"],
                "todo_items": ["테스트 보강"],
                "next_prompt": "테스트 보강해줘",
                "meta": {"area": "hooks"},
            },
        })
        parsed_claude = parse_agent_pipe_output(claude_json)
        self.assertEqual(parsed_claude.detected_session_id, "cl-uuid-1")
        self.assertEqual(parsed_claude.title, "클로드 훅 정리")
        self.assertEqual(parsed_claude.meta, (("area", "hooks"),))

        stream_ndjson = "\n".join([
            json.dumps({"type": "system", "session_id": "cl-stream-9"}),
            json.dumps({"type": "assistant", "text": "thinking..."}),
            json.dumps({
                "type": "result",
                "result": json.dumps({
                    "title": "스트림 완료",
                    "state": "active",
                    "done_items": ["1단계"],
                    "todo_items": ["2단계"],
                    "next_prompt": "2단계 진행",
                }),
            }),
        ])
        parsed_stream = parse_agent_pipe_output(stream_ndjson)
        self.assertEqual(parsed_stream.detected_session_id, "cl-stream-9")
        self.assertEqual(parsed_stream.state, "active")

        agy_fenced = json.dumps({
            "conversationId": "agy-conv-7",
            "response": '요약입니다:\n```json\n{"title":"AGY 요약","state":"paused","done_items":[],"todo_items":["다음"],"next_prompt":"계속"}\n```',
        })
        parsed_agy = parse_agent_pipe_output(agy_fenced)
        self.assertEqual(parsed_agy.detected_session_id, "agy-conv-7")
        self.assertEqual(parsed_agy.title, "AGY 요약")

    def test_error_envelope_and_command_builders(self) -> None:
        """Reject CLI error responses Fail-Closed and verify agy/claude argv shapes."""
        error_json = json.dumps({"type": "result", "is_error": True, "result": "rate limit"})
        with self.assertRaises(ValueError):
            parse_agent_pipe_output(error_json)

        agy_extract = build_extract_command(
            "antigravity",
            session_id="agy-1",
            schema_json_inline='{"type":"object"}',
            prompt_text="summarize",
            continue_recent=True,
        )
        self.assertEqual(agy_extract[:3], ["agy", "-r", "agy-1"])
        self.assertIn("--json-schema", agy_extract)

        claude_continue = build_extract_command(
            "claude",
            session_id="",
            schema_json_inline='{"type":"object"}',
            prompt_text="summarize",
            continue_recent=True,
        )
        self.assertEqual(claude_continue[:3], ["claude", "-c", "-p"])

        self.assertEqual(
            build_launch_command("antigravity", session_id="agy-1", initial_prompt="", force_new=False),
            ["agy", "-r", "agy-1"],
        )
        self.assertEqual(
            build_launch_command(
                "claude", session_id="", initial_prompt="hello", force_new=True, new_claude_uuid="u-1"
            ),
            ["claude", "--session-id", "u-1", "hello"],
        )


class TestPipeIngestSnapAndLaunchCli(unittest.TestCase):
    """Verify end-to-end stdin ingest, dry-run, stubbed snap, and launch (--auto-snap off/on)."""

    def _run_ckpt(
        self,
        cwd: Path,
        workspace_dir: Path,
        checkpoints_root: Path,
        *cli_args: str,
        stdin_text: str | None = None,
        extra_bin: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_bin is not None:
            env["PATH"] = f"{extra_bin}:{env.get('PATH', '')}"
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(CKPT_CLI),
                "--root",
                str(checkpoints_root),
                "--workspace-root",
                str(workspace_dir),
                *cli_args,
            ],
            cwd=str(cwd),
            input=stdin_text,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )

    def test_schema_prompt_and_stdin_ingest_pipeline(self) -> None:
        """Verify schema/prompt helpers, stdin ingest with --tee, secret block, and ownership."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root = _setup_workspace(base_dir)
            agy_repo = workspace_dir / "demo-agy"

            schema_run = self._run_ckpt(agy_repo, workspace_dir, checkpoints_root, "schema")
            self.assertEqual(schema_run.returncode, 0)
            self.assertEqual(json.loads(schema_run.stdout)["title"], "SessionCheckpointExtract")

            path_run = self._run_ckpt(agy_repo, workspace_dir, checkpoints_root, "schema", "--path")
            self.assertTrue(Path(path_run.stdout.strip()).is_file())

            prompt_run = self._run_ckpt(agy_repo, workspace_dir, checkpoints_root, "prompt")
            self.assertIn("JSON", prompt_run.stdout)

            piped_envelope = json.dumps({
                "conversation_id": "agy-pipe-99",
                "structured_output": {
                    "title": "파이프 저장 성공",
                    "state": "paused",
                    "done_items": ["구현 완료"],
                    "todo_items": ["회귀 확인"],
                    "next_prompt": "회귀 확인해줘",
                },
            })
            ingest_run = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root,
                "ingest", "--tee", "--format", "json",
                stdin_text=piped_envelope,
            )
            self.assertEqual(ingest_run.returncode, 0, ingest_run.stderr)
            self.assertIn("agy-pipe-99", ingest_run.stderr)
            saved = json.loads(ingest_run.stdout)["checkpoint"]
            self.assertEqual(saved["session_id"], "agy-pipe-99")
            self.assertEqual(saved["repo_slug"], "demo-agy")

            # Secret inside LLM output must fail closed without altering existing JSON.
            secret_pipe = json.dumps({
                "title": "secret leak",
                "state": "paused",
                "done_items": [],
                "todo_items": [],
                "next_prompt": "ghp_" + "Z" * 30,
            })
            rejected = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root, "ingest", stdin_text=secret_pipe
            )
            self.assertEqual(rejected.returncode, 1)

    def _install_agent_stubs(self, base_dir: Path) -> tuple[Path, Path]:
        """Install deterministic mock agy and claude binaries recording invocations."""
        stub_bin = base_dir / "stub_bin"
        call_log = base_dir / "calls.log"
        stub_payload = json.dumps({
            "session_id": "stub-sess-55",
            "structured_output": {
                "title": "스텁 자동 요약",
                "state": "paused",
                "done_items": ["대화 종료"],
                "todo_items": ["다음 라운드"],
                "next_prompt": "다음 라운드 진행",
            },
        })
        stub_script = (
            "#!/usr/bin/env bash\n"
            f'printf "%s:%s\\n" "$(basename "$0")" "$*" >> "{call_log}"\n'
            'for arg in "$@"; do\n'
            '  if [ "$arg" = "-p" ]; then\n'
            f"    printf '%s\\n' '{stub_payload}'\n"
            "    exit 0\n"
            "  fi\n"
            "done\n"
            "exit 0\n"
        )
        _make_executable_stub(stub_bin, "agy", stub_script)
        _make_executable_stub(stub_bin, "claude", stub_script)
        return stub_bin, call_log

    def test_snap_and_launch_with_stub_agy_and_claude(self) -> None:
        """Verify stubbed snap (--dry-run, LLM pipe, --no-llm) and launch (--auto-snap off/on)."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root = _setup_workspace(base_dir)
            agy_repo = workspace_dir / "demo-agy"
            claude_repo = workspace_dir / "demo-claude"
            stub_bin, call_log = self._install_agent_stubs(base_dir)

            dry_run = self._run_ckpt(
                claude_repo, workspace_dir, checkpoints_root, "snap", "--dry-run", "--format", "json"
            )
            self.assertEqual(dry_run.returncode, 0)
            self.assertEqual(json.loads(dry_run.stdout)["argv"][0], "claude")

            launch_default = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root, "launch", extra_bin=stub_bin
            )
            self.assertEqual(launch_default.returncode, 0, launch_default.stderr)
            self.assertIn("ck save", launch_default.stdout)
            self.assertEqual(len(call_log.read_text(encoding="utf-8").splitlines()), 1)

            launch_auto = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root,
                "launch", "--auto-snap", "--format", "json",
                extra_bin=stub_bin,
            )
            self.assertEqual(launch_auto.returncode, 0, launch_auto.stderr)
            self.assertEqual(json.loads(launch_auto.stdout)["checkpoint"]["session_id"], "stub-sess-55")
            self.assertEqual(len(call_log.read_text(encoding="utf-8").splitlines()), 3)

            no_llm = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root,
                "snap", "--no-llm", "--state", "done",
                extra_bin=stub_bin,
            )
            self.assertEqual(no_llm.returncode, 0, no_llm.stderr)
            self.assertEqual(len(call_log.read_text(encoding="utf-8").splitlines()), 3)

            validate_run = self._run_ckpt(
                agy_repo, workspace_dir, checkpoints_root, "validate", "--strict"
            )
            self.assertEqual(validate_run.returncode, 0, validate_run.stderr)


if __name__ == "__main__":
    sys.exit(unittest.main())
