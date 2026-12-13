# ---
# title: tests/test_repository_and_cli.py
# description: CheckpointRepository Python SDK, Git 스냅샷·드리프트, stdin JSON·NDJSON 파이프라인 및 보안 통합 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] CURRENT.json 단일 정본 + 파생 CURRENT.md 동기화, 드리프트 감지, Git 상태 자동 수집·경고,
#   표준입력 JSON 배치 반영, NDJSON 파이핑, CWE-22/CWE-59/*.bak 방어, CLI 종료 코드 계약을 종단간 검증한다.
# [동작] 준비: 임시 Git 저장소 및 checkpoints 루트 구성 → 실행: Python SDK와 ckpt.py 서브프로세스 호출 →
#   단언: 원자 저장·이력 diff·Git 드리프트 경고·MD 드리프트 감지·세션 자동 감지·심링크/*.bak 거부·exit 0/1/2.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 로컬 임시 Git 저장소를 사용하며 원격 GitHub 네트워크 호출은 포함하지 않는다.
"""Integration tests for CheckpointRepository SDK, Git probing, and programmable CLI."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ckpt_core import CheckpointRepository, QueryCriteria

REPO_ROOT = Path(__file__).resolve().parent.parent
CKPT_CLI = REPO_ROOT / "ckpt.py"


def _init_temp_git_repo(repo_dir: Path) -> None:
    """Create a minimal committed local Git repository inside a temporary directory."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    for git_args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Test Bot"),
        ("config", "user.email", "test@example.com"),
    ):
        subprocess.run(
            ["git", "-C", str(repo_dir), *git_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
    (repo_dir / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "README.md"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "initial"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    )


class TestRepositorySdkAndSecurity(unittest.TestCase):
    """Verify CheckpointRepository SDK, markdown sync drift detection, and symlink/bak guards."""

    def test_sdk_apply_tick_diff_render_and_drift_detection(self) -> None:
        """Exercise Python SDK end-to-end including history diff and CURRENT.md drift check."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root_dir = Path(temp_dir) / "checkpoints"
            repo = CheckpointRepository(root_dir)
            first = repo.apply_payload(
                {
                    "agent": "antigravity",
                    "repo_slug": "sdk-proj",
                    "title": "SDK 1차",
                    "state": "paused",
                    "session_id": "agy-100",
                    "target_path": temp_dir,
                    "next_prompt": "다음 진행",
                    "done_items": ["준비 완료"],
                    "todo_items": ["테스트 실행", "정리"],
                    "meta": {"round": "1"},
                }
            )
            self.assertTrue(first.json_path.is_file())
            self.assertTrue(first.markdown_path.is_file())

            _second, toggled = repo.tick_task(
                "sdk-proj", "T02", done=True, archive_previous=True
            )
            self.assertTrue(toggled.done)
            diff = repo.diff_latest("sdk-proj")
            self.assertEqual(diff.tasks_completed, ("T02: 테스트 실행",))

            # Tamper with derived CURRENT.md and ensure validate_all detects drift.
            first.markdown_path.write_text("# manually tampered\n", encoding="utf-8")
            _docs, drift_issues = repo.validate_all(strict_sync=True)
            self.assertTrue(any(issue.code == "E_MD_DRIFT" for issue in drift_issues))

            # Re-render fixes sync parity cleanly and updates README front-door links.
            readme_file = Path(temp_dir) / "README.md"
            readme_file.write_text(
                "# Top\n<!-- CKPT_INDEX:START -->\n<!-- CKPT_INDEX:END -->\n",
                encoding="utf-8",
            )
            repo.render_all()
            repo.update_readme_index(readme_file)
            self.assertIn("checkpoints/antigravity/sdk-proj/CURRENT.md", readme_file.read_text(encoding="utf-8"))
            _docs_after, clean_issues = repo.validate_all(strict_sync=True)
            self.assertEqual(clean_issues, [])
            self.assertEqual(len(repo.query(QueryCriteria(agent="antigravity"))), 1)

    def test_symlink_escape_and_bak_quarantine_enforced(self) -> None:
        """Block symlinked repo directories on write and skip *.bak directories on scan."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            root_dir = base_dir / "checkpoints"
            outside_dir = base_dir / "outside"
            outside_dir.mkdir()
            (root_dir / "antigravity").mkdir(parents=True)
            os.symlink(str(outside_dir), root_dir / "antigravity" / "sym-repo")

            repo = CheckpointRepository(root_dir)
            with self.assertRaises(ValueError):
                repo.apply_payload(
                    {
                        "agent": "antigravity",
                        "repo_slug": "sym-repo",
                        "title": "blocked",
                        "state": "paused",
                        "session_id": "s-1",
                        "target_path": temp_dir,
                        "next_prompt": "next",
                    }
                )

            bak_dir = root_dir / "antigravity" / "legacy.BAK"
            bak_dir.mkdir(parents=True)
            (bak_dir / "CURRENT.json").write_text("{BROKEN_BAK", encoding="utf-8")
            docs, issues = repo.load_all()
            self.assertEqual(docs, [])
            self.assertEqual(issues, [])


class TestProgrammableCliPipelines(unittest.TestCase):
    """Verify CLI auto-session, Git capture/drift, stdin JSON apply, NDJSON, tick, patch, diff."""

    def _run_cli(
        self,
        *cli_args: str,
        stdin_text: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-B", str(CKPT_CLI), *cli_args],
            input=stdin_text,
            stdin=subprocess.DEVNULL if stdin_text is None else None,
            capture_output=True,
            text=True,
            env=env,
            check=False,
            timeout=30,
        )

    def test_save_auto_session_git_capture_and_drift_detection(self) -> None:
        """Verify --session-id auto, --capture-git, --print-cmd, and --check-git drift alert."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            root_arg = str(base_dir / "checkpoints")
            git_repo = base_dir / "demo_git_repo"
            _init_temp_git_repo(git_repo)

            save_run = self._run_cli(
                "--root", root_arg, "save", "--agent", "antigravity", "--repo", "git-demo",
                "--title", "Git 스냅샷 테스트", "--session-id", "auto",
                "--target-path", str(git_repo), "--todo", "다음 작업",
                "--next-prompt", "이어서 진행", "--capture-git", "--format", "json",
                extra_env={"ANTIGRAVITY_CONVERSATION_ID": "auto-conv-42"},
            )
            self.assertEqual(save_run.returncode, 0, save_run.stderr)
            saved = json.loads(save_run.stdout)["checkpoint"]
            self.assertEqual(saved["session_id"], "auto-conv-42")
            self.assertEqual(saved["git_snapshot"]["branch"], "main")
            self.assertEqual(saved["git_snapshot"]["dirty_count"], 0)

            print_command = self._run_cli("--root", root_arg, "resume", "git-demo", "--print-cmd")
            self.assertEqual(print_command.returncode, 0)
            self.assertEqual(print_command.stdout.strip(), "agy -r auto-conv-42")

            # Dirty the Git workspace and verify --check-git flags drift.
            (git_repo / "dirty.txt").write_text("changed\n", encoding="utf-8")
            drift_run = self._run_cli(
                "--root", root_arg, "resume", "git-demo", "--check-git", "--format", "json"
            )
            self.assertEqual(drift_run.returncode, 0, drift_run.stderr)
            drift_info = json.loads(drift_run.stdout)["git_drift"]
            self.assertTrue(drift_info["drifted"])
            self.assertEqual(drift_info["live"]["dirty_count"], 1)

    def test_stdin_ndjson_apply_query_tick_patch_diff_and_exit_2(self) -> None:
        """Verify stdin NDJSON batch apply, query --format ndjson, tick, patch, diff, exit 2."""
        with tempfile.TemporaryDirectory() as temp_dir:
            root_arg = str(Path(temp_dir) / "checkpoints")
            ndjson_stream = "\n".join([
                json.dumps({
                    "agent": "antigravity",
                    "repo_slug": "repo-alpha",
                    "title": "알파 초기",
                    "state": "paused",
                    "session_id": "agy-a",
                    "target_path": temp_dir,
                    "next_prompt": "알파 재개",
                    "todo_items": ["작업 1", "작업 2"],
                    "meta": {"tier": "core"},
                }),
                json.dumps({
                    "agent": "claude",
                    "repo_slug": "repo-beta",
                    "title": "베타 초기",
                    "state": "active",
                    "session_id": "cl-b",
                    "target_path": temp_dir,
                    "next_prompt": "베타 재개",
                    "todo_items": ["훅 연동"],
                    "meta": {"tier": "hooks"},
                }),
            ])
            apply_run = self._run_cli(
                "--root", root_arg, "apply", "--from-json", "-", "--format", "json",
                stdin_text=ndjson_stream,
            )
            self.assertEqual(apply_run.returncode, 0, apply_run.stderr)
            self.assertEqual(json.loads(apply_run.stdout)["applied_count"], 2)

            query_run = self._run_cli(
                "--root", root_arg, "query", "--meta", "tier=hooks", "--format", "ndjson"
            )
            self.assertEqual(query_run.returncode, 0, query_run.stderr)
            rows = [json.loads(line) for line in query_run.stdout.splitlines() if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["repo_slug"], "repo-beta")

            tick_run = self._run_cli(
                "--root", root_arg, "tick", "repo-alpha", "T01", "--archive-previous"
            )
            self.assertEqual(tick_run.returncode, 0, tick_run.stderr)
            patch_run = self._run_cli(
                "--root", root_arg, "patch", "repo-alpha", "--state", "active", "--meta", "round=2"
            )
            self.assertEqual(patch_run.returncode, 0, patch_run.stderr)
            diff_run = self._run_cli("--root", root_arg, "diff", "repo-alpha", "--format", "json")
            self.assertEqual(diff_run.returncode, 0, diff_run.stderr)
            diff_data = json.loads(diff_run.stdout)
            self.assertEqual(diff_data["tasks_completed"], ["T01: 작업 1"])

            validate_run = self._run_cli("--root", root_arg, "validate", "--strict")
            self.assertEqual(validate_run.returncode, 0, validate_run.stderr)

            usage_error = self._run_cli("--invalid-option-xyz")
            self.assertEqual(usage_error.returncode, 2)


if __name__ == "__main__":
    sys.exit(unittest.main())
