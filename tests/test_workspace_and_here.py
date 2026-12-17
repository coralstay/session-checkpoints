# ---
# title: tests/test_workspace_and_here.py
# description: repos.tsv 최장접두 CWD 자동 감지, 소유권 경계 차단, 무인자 작업 흐름(here/save/tick/resume), workspace 현황판 테스트
# authors: [ai-antigravity]
# license: AGPL-3.0-only
# status: draft
# created_date: '2026-12-13'
# updated_date: '2026-12-13'
# ---
# [왜] 특정 저장소로 cd해 작업 후 체크포인트를 저장하는 일상 흐름에서 중첩 저장소(freeride/doctree vs freeride)
#   오인식, 타 에이전트 저장소 오기록(소유권 위반), 미등록 폴더 추측 실패를 방지하고
#   ckpt workspace 28개 현황판 필터링·NDJSON 파이핑을 회귀 검증한다.
# [동작] 준비: 임시 워크스페이스 + repos.tsv + 중첩 Git 저장소 구성 → 실행: detect_repo_from_cwd 및
#   저장소 하위 폴더에서 ckpt here/save/show/tick/add-todo/patch/diff/resume/workspace 실행 →
#   단언: 최장접두 매칭, 소유권 오류 차단, 무인자 흐름 성공, dirty/missing/agent 필터 정확성.
# [확인] python3 -B -m unittest, /usr/bin/python3(3.9), ruff check --no-cache,
#   arch-fitness.py --strict, source-header lint --strict 통과.
# [한계] 임시 로컬 저장소와 가상 repos.tsv를 사용해 테스트한다.
"""Tests for repos.tsv CWD auto-detection, ownership guards, and `ckpt workspace`."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from ckpt_core.workspace import detect_repo_from_cwd, load_workspace_repos

REPO_ROOT = Path(__file__).resolve().parent.parent
CKPT_CLI = REPO_ROOT / "ckpt.py"


def _seed_git_repo(repo_dir: Path) -> None:
    """Create a committed temporary Git repo without triggering GPG signing."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    for git_args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Tester"),
        ("config", "user.email", "tester@example.com"),
    ):
        subprocess.run(
            ["git", "-C", str(repo_dir), *git_args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=True,
            timeout=15,
        )
    (repo_dir / "README.md").write_text("# repo\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(repo_dir), "add", "README.md"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    )
    subprocess.run(
        ["git", "-C", str(repo_dir), "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "init"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=True,
        timeout=15,
    )


def _create_fake_workspace(base_dir: Path) -> tuple[Path, Path, Path]:
    """Create temporary workspace with nested freeride/doctree, claude repo, and repos.tsv."""
    workspace_dir = base_dir / "githubs"
    checkpoints_root = base_dir / "checkpoints"
    _seed_git_repo(workspace_dir / "freeride")
    (workspace_dir / "freeride" / ".gitignore").write_text("doctree/\n", encoding="utf-8")
    subprocess.run(
        ["git", "-C", str(workspace_dir / "freeride"), "add", ".gitignore"],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
    )
    subprocess.run(
        ["git", "-C", str(workspace_dir / "freeride"), "-c", "commit.gpgsign=false", "commit", "--no-verify", "-m", "ignore nested"],
        stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=15,
    )
    _seed_git_repo(workspace_dir / "freeride" / "doctree")
    _seed_git_repo(workspace_dir / "troubleshooting")
    (workspace_dir / "freeride" / "doctree" / "src").mkdir(parents=True)
    (workspace_dir / "freeride" / "doctree" / "dirty.txt").write_text("wip\n", encoding="utf-8")

    tsv_path = workspace_dir / "dev-tools" / "dev-toolchain" / "workspace" / "repos.tsv"
    tsv_path.parent.mkdir(parents=True, exist_ok=True)
    tsv_path.write_text(
        "# mock repos.tsv\n"
        ".github-profile\tgit@example:p.git\tantigravity\n"
        "freeride\tgit@example:f.git\tantigravity\n"
        "freeride/doctree\tgit@example:d.git\tantigravity\n"
        "troubleshooting\tgit@example:t.git\tclaude\n",
        encoding="utf-8",
    )
    return workspace_dir, checkpoints_root, tsv_path


class TestWorkspaceDetectionAndMatrix(unittest.TestCase):
    """Verify longest-prefix CWD matching, ownership guards, CWD CLI flow, and matrix."""

    def _run_in_cwd(
        self,
        cwd: Path,
        workspace_dir: Path,
        checkpoints_root: Path,
        *cli_args: str,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        env.pop("CLAUDE_SESSION_ID", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        if extra_env:
            env.update(extra_env)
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

    def test_longest_prefix_nested_repo_detection(self) -> None:
        """Match nested freeride/doctree/src to doctree instead of parent freeride."""
        with tempfile.TemporaryDirectory() as temp_dir:
            workspace_dir, _ckpt, tsv_path = _create_fake_workspace(Path(temp_dir))
            repos = load_workspace_repos(workspace_dir, tsv_path)
            self.assertEqual([item.slug for item in repos], ["github-profile", "freeride", "doctree", "troubleshooting"])

            nested = detect_repo_from_cwd(workspace_dir / "freeride" / "doctree" / "src", repos)
            assert nested is not None
            self.assertEqual((nested.slug, nested.owner), ("doctree", "antigravity"))

            parent = detect_repo_from_cwd(workspace_dir / "freeride", repos)
            assert parent is not None
            self.assertEqual(parent.slug, "freeride")

            outside = detect_repo_from_cwd(Path(temp_dir), repos)
            self.assertIsNone(outside)

    def test_zero_arg_cwd_workflow_and_ownership_guard(self) -> None:
        """Exercise cd <repo> -> here -> save -> tick -> add-todo -> patch -> diff -> resume."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root, _tsv = _create_fake_workspace(base_dir)
            doctree_src = workspace_dir / "freeride" / "doctree" / "src"

            here_before = self._run_in_cwd(doctree_src, workspace_dir, checkpoints_root, "here", "--format", "json")
            self.assertEqual(here_before.returncode, 0, here_before.stderr)
            self.assertIsNone(json.loads(here_before.stdout)["checkpoint"])

            save_run = self._run_in_cwd(
                doctree_src, workspace_dir, checkpoints_root,
                "save", "--title", "doctree 파서 정리", "--todo", "변이 보강",
                "--next-prompt", "변이 보강 진행해줘", "--format", "json",
                extra_env={"ANTIGRAVITY_CONVERSATION_ID": "conv-doctree-1"},
            )
            self.assertEqual(save_run.returncode, 0, save_run.stderr)
            saved_payload = json.loads(save_run.stdout)["checkpoint"]
            self.assertEqual(saved_payload["agent"], "antigravity")
            self.assertEqual(saved_payload["repo_slug"], "doctree")
            self.assertEqual(saved_payload["git_snapshot"]["dirty_count"], 1)

            tick_run = self._run_in_cwd(
                doctree_src, workspace_dir, checkpoints_root, "tick", "T01", "--archive-previous"
            )
            self.assertEqual(tick_run.returncode, 0, tick_run.stderr)
            add_run = self._run_in_cwd(
                doctree_src, workspace_dir, checkpoints_root, "add-todo", "후속 검증"
            )
            self.assertEqual(add_run.returncode, 0, add_run.stderr)
            diff_run = self._run_in_cwd(
                doctree_src, workspace_dir, checkpoints_root, "diff", "--format", "json"
            )
            self.assertEqual(diff_run.returncode, 0, diff_run.stderr)
            self.assertEqual(json.loads(diff_run.stdout)["tasks_completed"], ["T01: 변이 보강"])

            resume_run = self._run_in_cwd(
                doctree_src, workspace_dir, checkpoints_root, "resume", "--print-cmd"
            )
            self.assertEqual(resume_run.stdout.strip(), "agy -r conv-doctree-1")

            # Ownership guard: writing antigravity checkpoint inside claude-owned repo must fail.
            claude_repo = workspace_dir / "troubleshooting"
            blocked = self._run_in_cwd(
                claude_repo, workspace_dir, checkpoints_root,
                "save", "--agent", "antigravity", "--title", "forbidden", "--next-prompt", "no",
            )
            self.assertEqual(blocked.returncode, 1)
            self.assertIn("소유권 경계 오류", blocked.stderr)

    def test_workspace_matrix_filters_dirty_missing_and_agent(self) -> None:
        """Verify `ckpt workspace` joins all repos.tsv rows with checkpoints and live Git."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root, _tsv = _create_fake_workspace(base_dir)
            doctree_dir = workspace_dir / "freeride" / "doctree"
            self._run_in_cwd(
                doctree_dir, workspace_dir, checkpoints_root,
                "save", "--title", "doctree 체크포인트", "--next-prompt", "계속",
            )

            all_run = self._run_in_cwd(
                workspace_dir, workspace_dir, checkpoints_root, "workspace", "--format", "json"
            )
            self.assertEqual(all_run.returncode, 0, all_run.stderr)
            all_data = json.loads(all_run.stdout)
            self.assertEqual(all_data["total_repos"], 4)

            dirty_run = self._run_in_cwd(
                workspace_dir, workspace_dir, checkpoints_root,
                "workspace", "--only-dirty", "--format", "ndjson",
            )
            dirty_rows = [json.loads(line) for line in dirty_run.stdout.splitlines() if line.strip()]
            self.assertEqual([row["slug"] for row in dirty_rows], ["doctree"])
            self.assertEqual(dirty_rows[0]["checkpoint_state"], "paused")

            missing_claude = self._run_in_cwd(
                workspace_dir, workspace_dir, checkpoints_root,
                "workspace", "--agent", "claude", "--only-missing", "--format", "json",
            )
            claude_rows = json.loads(missing_claude.stdout)["repositories"]
            self.assertEqual([row["slug"] for row in claude_rows], ["troubleshooting"])

    def test_null_owner_repo_allows_both_agents_and_serializes_json_null(self) -> None:
        """Verify explicit 'null' owner in repos.tsv renders null and permits both agents."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root, tsv_path = _create_fake_workspace(base_dir)
            shared_repo = workspace_dir / "session-checkpoints"
            shared_repo.mkdir(parents=True)
            with tsv_path.open("a", encoding="utf-8") as handle:
                handle.write("session-checkpoints\tgit@example:sc.git\tnull\n")

            here_json = self._run_in_cwd(
                shared_repo, workspace_dir, checkpoints_root, "here", "--format", "json"
            )
            self.assertEqual(here_json.returncode, 0, here_json.stderr)
            self.assertIsNone(json.loads(here_json.stdout)["owner"])

            null_filter = self._run_in_cwd(
                workspace_dir, workspace_dir, checkpoints_root,
                "workspace", "--agent", "null", "--format", "json",
            )
            self.assertEqual(null_filter.returncode, 0, null_filter.stderr)
            null_rows = json.loads(null_filter.stdout)["repositories"]
            self.assertEqual([row["slug"] for row in null_rows], ["session-checkpoints"])
            self.assertIsNone(null_rows[0]["owner"])

            # Without --agent or active agent env var, fail-closed with helpful hint.
            missing_agent = self._run_in_cwd(
                shared_repo, workspace_dir, checkpoints_root, "save", "공용 메모"
            )
            self.assertEqual(missing_agent.returncode, 1)
            self.assertIn("--agent", missing_agent.stderr)

            # With active Antigravity session env var, agent is inferred automatically.
            env_inferred = self._run_in_cwd(
                shared_repo, workspace_dir, checkpoints_root, "save", "환경변수 추론 메모",
                extra_env={"ANTIGRAVITY_CONVERSATION_ID": "env-agy-123"},
            )
            self.assertEqual(env_inferred.returncode, 0, env_inferred.stderr)

            # Both antigravity and claude may save under their own namespaces.
            for agent_name in ("antigravity", "claude"):
                save_run = self._run_in_cwd(
                    shared_repo, workspace_dir, checkpoints_root,
                    "save", f"{agent_name} 메모", "--agent", agent_name,
                )
                self.assertEqual(save_run.returncode, 0, save_run.stderr)

            validate_run = self._run_in_cwd(
                shared_repo, workspace_dir, checkpoints_root, "validate", "--strict"
            )
            self.assertEqual(validate_run.returncode, 0, validate_run.stderr)

    def test_determinism_ndjson_command_and_text_format_parity(self) -> None:
        """Verify deterministic live_git.captured_at, NDJSON command key, ls NDJSON, and --format text."""
        with tempfile.TemporaryDirectory() as temp_dir:
            base_dir = Path(temp_dir)
            workspace_dir, checkpoints_root, _tsv = _create_fake_workspace(base_dir)
            doctree_dir = workspace_dir / "freeride" / "doctree"
            save_run = self._run_in_cwd(
                doctree_dir, workspace_dir, checkpoints_root,
                "save", "--title", "determinism check", "--next-prompt", "next",
            )
            self.assertEqual(save_run.returncode, 0, save_run.stderr)

            first_ls = self._run_in_cwd(doctree_dir, workspace_dir, checkpoints_root, "ls", "--json")
            second_ls = self._run_in_cwd(doctree_dir, workspace_dir, checkpoints_root, "ls", "--json")
            self.assertEqual(first_ls.returncode, 0, first_ls.stderr)
            self.assertEqual(first_ls.stdout, second_ls.stdout)

            ls_ndjson = self._run_in_cwd(
                doctree_dir, workspace_dir, checkpoints_root, "ls", "--format", "ndjson"
            )
            self.assertEqual(ls_ndjson.returncode, 0, ls_ndjson.stderr)
            ls_lines = [line for line in ls_ndjson.stdout.splitlines() if line.strip()]
            self.assertEqual(len(ls_lines), 1)
            ls_record = json.loads(ls_lines[0])
            self.assertEqual(
                (ls_record["schema_version"], ls_record["tool"], ls_record["command"], ls_record["verdict"]),
                (1, "ck", "ls", "PASS"),
            )

            for subcommand in ("query", "list"):
                ndjson_run = self._run_in_cwd(
                    workspace_dir, workspace_dir, checkpoints_root, subcommand, "--format", "ndjson"
                )
                self.assertEqual(ndjson_run.returncode, 0, ndjson_run.stderr)
                records = [json.loads(line) for line in ndjson_run.stdout.splitlines() if line.strip()]
                self.assertEqual(len(records), 1)
                self.assertEqual(records[0]["command"], subcommand)

            for subcommand in ("ls", "workspace", "query", "list"):
                text_run = self._run_in_cwd(
                    workspace_dir, workspace_dir, checkpoints_root, subcommand, "--format", "text"
                )
                self.assertEqual(text_run.returncode, 0, f"{subcommand} --format text failed: {text_run.stderr}")


if __name__ == "__main__":
    sys.exit(unittest.main())
