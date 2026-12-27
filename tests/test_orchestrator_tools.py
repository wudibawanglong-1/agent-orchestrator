"""Real unit tests for worktree.sh, orch_stats.py, and tools/review-loop/chunking.py."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKTREE_SH = ROOT / "skills/orchestrator/scripts/worktree.sh"
ORCH_STATS = ROOT / "skills/orchestrator/scripts/orch_stats.py"
sys.path.insert(0, str(ROOT / "tools/review-loop"))


class TestOrchestratorStack(unittest.TestCase):
    def test_skills_and_templates_exist(self) -> None:
        for rel in (
            "skills/orchestrator/SKILL.md",
            "skills/orchestrator/references/ops.md",
            "skills/orchestrator/templates/STATE.md",
            "skills/orchestrator/templates/coder-card.md",
            "skills/orchestrator/templates/reviewer-card.md",
            "skills/review-loop/SKILL.md",
            "tools/review-loop/review_loop.py",
        ):
            self.assertTrue((ROOT / rel).is_file(), f"Missing {rel}")

    def test_worktree_create_and_atomic_land(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "init", "-b", "feature/demo", str(repo)], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)
            (repo / "a.txt").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            cr = subprocess.run(
                ["bash", str(WORKTREE_SH), "create", "--repo", str(repo), "--name", "b1"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(cr.returncode, 0, cr.stderr)
            kv = dict(line.split("=", 1) for line in cr.stdout.splitlines() if "=" in line)
            wt_dir = Path(kv["worktree_dir"])
            self.assertTrue(wt_dir.is_dir())

            (wt_dir / "a.txt").write_text("updated\n", encoding="utf-8")
            land = subprocess.run(
                ["bash", str(WORKTREE_SH), "land", "--repo", str(repo), "--worktree", str(wt_dir), "--message", "feat: update a"],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(land.returncode, 0, land.stderr)
            self.assertEqual((repo / "a.txt").read_text(encoding="utf-8"), "updated\n")
            self.assertFalse(wt_dir.exists())

    def test_orch_stats_cumulative_vs_incremental_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "metrics.sqlite"
            env = {**os.environ, "ORCH_METRICS_DB": str(db)}
            # Codex cumulative: two records same session_id -> MAX(100, 250) = 250
            for idx, tok in enumerate((100, 250)):
                meta = Path(tmp) / f"gpt-{idx}.json"
                meta.write_text(json.dumps({
                    "model": "codex",
                    "session_id": "s1",
                    "exit": 0,
                    "duration_seconds": 10.0,
                    "usage": {"total_tokens": tok},
                }), encoding="utf-8")
                cmd = [sys.executable, str(ORCH_STATS), "record", "--meta", str(meta), "--runner", "gpt"]
                if idx > 0:
                    cmd.append("--resumed")
                subprocess.run(cmd, env=env, check=True, capture_output=True)
            # Claude incremental: two records same session_id -> SUM(100 + 250) = 350
            for idx, tok in enumerate((100, 250)):
                meta = Path(tmp) / f"claude-{idx}.json"
                meta.write_text(json.dumps({
                    "model": "opus",
                    "session_id": "c1",
                    "exit": 0,
                    "duration_seconds": 10.0,
                    "usage": {"total_tokens": tok},
                }), encoding="utf-8")
                cmd = [sys.executable, str(ORCH_STATS), "record", "--meta", str(meta), "--runner", "claude"]
                if idx > 0:
                    cmd.append("--resumed")
                subprocess.run(cmd, env=env, check=True, capture_output=True)
            rep = subprocess.run(
                [sys.executable, str(ORCH_STATS), "summary", "--limit", "5"],
                env=env, capture_output=True, text=True, check=True,
            )
            self.assertIn("gpt", rep.stdout)
            self.assertIn("250", rep.stdout)
            self.assertIn("claude", rep.stdout)
            self.assertIn("350", rep.stdout)

    def test_review_loop_chunking_imports_cleanly(self) -> None:
        import chunking
        self.assertTrue(chunking.is_test_file("tests/test_sample.py"))
        self.assertFalse(chunking.is_test_file("src/main/App.java"))
        self.assertTrue(chunking.should_exclude("package-lock.json", False))
        changes = chunking.parse_numstat_z("10\t2\tsrc/app.py\0")
        self.assertEqual(len(changes), 1)
        self.assertEqual(changes[0].total_lines, 12)


if __name__ == "__main__":
    unittest.main()
