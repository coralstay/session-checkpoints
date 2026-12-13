# ---
# title: tests/test_simple_three_commands.py
# description: 사람용 핵심 3명령(ckpt ls · ckpt go · ckpt save)과 무인자 ckpt, README 자동 갱신 종단간 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 사용자가 기억해야 할 명령을 딱 3개(`ckpt ls`, `ckpt go`, `ckpt save`)로 압축했을 때
#   무인자 `ckpt`, 한 줄 메모 무토큰 저장, 무인자 자동 요약 저장, 대문 README 자동 갱신이 모두 깨지지 않음을 검증한다.
# [동작] 준비: 임시 워크스페이스·README 표식·모의 agy 스텁 구성 →
#   실행: `ckpt`, `ckpt ls -a`, `ckpt go`, `ckpt save "메모"`, `ckpt save` 실행 →
#   단언: 현재 저장소/전체 자동 분기, 무토큰·자동 요약 저장, README 링크 자동 갱신, 엄격 검증 통과.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict, cli-audit --strict 통과.
# [한계] 모의 agy 실행 스텁으로 대화형 실행과 요약 파이프를 결정론 검증한다.
"""End-to-end tests for the 3-command human front door (`ckpt ls`, `ckpt go`, `ckpt save`)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
CKPT_CLI = REPO_ROOT / "ckpt.py"


def _create_stub_agy(bin_dir: Path, call_log: Path) -> None:
    """Install a deterministic mock agy binary recording calls and returning JSON on -p."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub_payload = json.dumps({
        "conversation_id": "agy-simple-77",
        "structured_output": {
            "title": "자동 요약 저장 완료",
            "state": "paused",
            "done_items": ["기능 정리"],
            "todo_items": ["다음 단계"],
            "next_prompt": "다음 단계 진행해줘",
        },
    })
    script = (
        "#!/usr/bin/env bash\n"
        f'printf "agy:%s\\n" "$*" >> "{call_log}"\n'
        'for arg in "$@"; do\n'
        '  if [ "$arg" = "-p" ]; then\n'
        f"    printf '%s\\n' '{stub_payload}'\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        "exit 0\n"
    )
    stub_path = bin_dir / "agy"
    stub_path.write_text(script, encoding="utf-8")
    stub_path.chmod(stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


class TestThreeCommandHumanUx(unittest.TestCase):
    """Verify `ckpt` / `ckpt ls` / `ckpt go` / `ckpt save` cover the entire daily loop."""

    def _run_ckpt(
        self,
        cwd: Path,
        workspace_dir: Path,
        checkpoints_root: Path,
        *cli_args: str,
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
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )

    def test_ls_go_and_smart_save_end_to_end(self) -> None:
        """Verify zero-arg ckpt, ckpt ls -a, quick save, auto-summary save, go, and README sync."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir = base_dir / "githubs"
            repo_dir = workspace_dir / "my-app"
            repo_dir.mkdir(parents=True)
            tsv_path = workspace_dir / "dev-tools" / "dev-toolchain" / "workspace" / "repos.tsv"
            tsv_path.parent.mkdir(parents=True, exist_ok=True)
            tsv_path.write_text("my-app\tgit@example:m.git\tantigravity\n", encoding="utf-8")

            checkpoints_root = base_dir / "ckpt-repo" / "checkpoints"
            checkpoints_root.mkdir(parents=True)
            readme_path = checkpoints_root.parent / "README.md"
            readme_path.write_text(
                "# Hub\n<!-- CKPT_INDEX:START -->\n<!-- CKPT_INDEX:END -->\n",
                encoding="utf-8",
            )
            stub_bin = base_dir / "stub_bin"
            call_log = base_dir / "calls.log"
            _create_stub_agy(stub_bin, call_log)

            # 1) Bare `ckpt` inside repo shows current repo; `ckpt ls -a` shows workspace table.
            bare_in_repo = self._run_ckpt(repo_dir, workspace_dir, checkpoints_root)
            self.assertEqual(bare_in_repo.returncode, 0, bare_in_repo.stderr)
            self.assertIn("현재 저장소: my-app", bare_in_repo.stdout)

            ls_all = self._run_ckpt(repo_dir, workspace_dir, checkpoints_root, "ls", "-a")
            self.assertEqual(ls_all.returncode, 0, ls_all.stderr)
            self.assertIn("my-app", ls_all.stdout)

            # 2) Quick 1-line note save (zero LLM calls) + auto README sync.
            quick_save = self._run_ckpt(
                repo_dir, workspace_dir, checkpoints_root,
                "save", "1단계 완료", "--todo", "2단계 구현",
                extra_bin=stub_bin,
            )
            self.assertEqual(quick_save.returncode, 0, quick_save.stderr)
            self.assertFalse(call_log.exists())
            self.assertIn("checkpoints/antigravity/my-app/CURRENT.md", readme_path.read_text(encoding="utf-8"))

            # 3) Zero-arg `ckpt save` invokes agy summary pipe + archives previous + syncs README.
            auto_save = self._run_ckpt(
                repo_dir, workspace_dir, checkpoints_root, "save", extra_bin=stub_bin
            )
            self.assertEqual(auto_save.returncode, 0, auto_save.stderr)
            self.assertIn("자동 요약 저장 완료", readme_path.read_text(encoding="utf-8"))
            self.assertEqual(len(call_log.read_text(encoding="utf-8").splitlines()), 1)

            # 4) `ck go` resumes saved session.
            go_run = self._run_ckpt(
                repo_dir, workspace_dir, checkpoints_root, "go", extra_bin=stub_bin
            )
            self.assertEqual(go_run.returncode, 0, go_run.stderr)
            self.assertIn("agy:-r agy-simple-77", call_log.read_text(encoding="utf-8"))

            # 5) Strict validation still passes cleanly.
            validate_run = self._run_ckpt(
                repo_dir, workspace_dir, checkpoints_root, "validate", "--strict"
            )
            self.assertEqual(validate_run.returncode, 0, validate_run.stderr)

    def test_go_new_with_slug_from_outside_auto_injects_next_prompt(self) -> None:
        """Verify `ck go <slug> --new` resolves saved target and injects next_prompt."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir = base_dir / "githubs"
            repo_dir = workspace_dir / "my-app"
            repo_dir.mkdir(parents=True)
            tsv_path = workspace_dir / "dev-tools" / "dev-toolchain" / "workspace" / "repos.tsv"
            tsv_path.parent.mkdir(parents=True, exist_ok=True)
            tsv_path.write_text("my-app\tgit@example:m.git\tantigravity\n", encoding="utf-8")
            checkpoints_root = base_dir / "ckpt-repo" / "checkpoints"
            checkpoints_root.mkdir(parents=True)
            self._run_ckpt(
                repo_dir, workspace_dir, checkpoints_root,
                "save", "--title", "요약", "--next-prompt", "다음 단계 진행해줘",
            )
            go_new = self._run_ckpt(
                workspace_dir, workspace_dir, checkpoints_root,
                "go", "my-app", "--new", "--dry-run", "--format", "json",
            )
            self.assertEqual(go_new.returncode, 0, go_new.stderr)
            dry_payload = json.loads(go_new.stdout)
            self.assertEqual(dry_payload["argv"], ["agy", "-i", "다음 단계 진행해줘"])


if __name__ == "__main__":
    sys.exit(unittest.main())
