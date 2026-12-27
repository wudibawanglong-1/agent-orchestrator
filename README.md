<div align="center">

# agent-orchestrator

**Zero-framework, zero-hook multi-agent coding orchestrator + hardened atomic Git worktree manager (`worktree.sh`) + dual-model automated `review-loop` CLI.**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-orchestrator/actions/workflows/ci.yml)
[![Part of agent-dev-workflow](https://img.shields.io/badge/Suite-agent--dev--workflow-purple.svg)](https://github.com/wudibawanglong-1/agent-dev-workflow)

**English** | [简体中文](README_CN.md) | [Full Dev Suite](https://github.com/wudibawanglong-1/agent-dev-workflow) | [Design Half: prd-to-design](https://github.com/wudibawanglong-1/prd-to-design)

</div>

---

## Why This Exists

- **Stop losing multi-hour agent sessions to context compaction** — Live `STATE.md` + Git ground-truth cross-reconciliation lets a single coordinator window self-heal across compactions (proven: **4.9 hours unattended delivery · 107 files · +30,044 LOC · 0 merge conflicts**).
- **Never let an AI grade its own homework** — Clean-room cross-model verification runs a fresh, strictly read-only reviewer in the coder's worktree and **bans feeding the coder's self-narrative**.
- **Parallel agent worktrees that actually land cleanly** — 613-line battle-hardened `worktree.sh` with atomic `land` lock, crash-safe stale-PID reclaim, multi-commit rollback, `--squash`, `--expect-head`, and `git cherry` patch-equivalent `prune`.
- **AI code review without 80-line defensive spaghetti** — Standalone zero-dep `review-loop` CLI pairs parallel sharded dual-model review with Tech-Lead **ROI Triage** (`FIX` / `SIMPLIFY` / `WONT_FIX` / `ASK_HUMAN`), an immutable `DO_NOT_TOUCH` ledger, and a `1.8x` bloat guard.

---

## Architecture

```mermaid
flowchart LR
    PLAN["Controller Window\nRead-Only Plan Gate\n+ Live STATE.md Self-Healing"] --> WT["worktree.sh create\nIsolated Ephemeral Worktrees"]
    WT --> CODER["Coder / Fixer\n(agy / Gemini / Claude)\nHot-Session Resume"]
    WT --> REV["Sterile-Room Reviewer\n(gpt / Codex)\nRead-Only · No Coder Narrative"]
    REV -->|"Structured Report"| TRIAGE["Controller ROI Triage\nReal P0 / Fake P0 / P1 ROI / P2\n<=30-Line Index Fix Card (Max 2 Rounds)"]
    TRIAGE -->|"Fix"| CODER
    TRIAGE -->|"PASS"| LAND["worktree.sh land\nAtomic Lock + Rollback\n+ Auto Cleanup"]
    LAND --> RLOOP["review-loop CLI\nSharded Dual Review -> ROI Triage\n-> DO_NOT_TOUCH Ledger -> Bloat Guard"]
```

---

## How It Compares

| Framework | Typical Pain Point | `agent-orchestrator` Approach |
|---|---|---|
| `claude-flow` | Heavyweight Node/MCP daemon, opaque state, vendor-locked | **Zero-daemon, zero-dep, <40KB Markdown + stdlib Python/Bash.** Filesystem-as-bus. |
| `superpowers` | Prompt-only; same-vendor self-review sycophancy; no Git landing engine | **Heterogeneous cross-model clean-room review** + atomic `worktree.sh` + `review-loop` CLI. |
| `ralph` | Brute-force loop until tests pass → defensive bloat spirals | **Anti-Patch-Spiral**: `DO_NOT_TOUCH` ledger, per-item line budget + bloat guard, Round 2+ convergence lock. |

---

## Included Components

| Component | Path | Highlights |
|---|---|---|
| **`orchestrator` Protocol** | `skills/orchestrator/` | 70-line core SOP, `ops.md`, `STATE.md` / `coder-card.md` / `reviewer-card.md` templates |
| **`worktree.sh`** | `skills/orchestrator/scripts/worktree.sh` | Atomic lock, stale-PID reclaim, `--squash`, `--expect-head`, atomic cherry-pick rollback, `git cherry` prune |
| **`orch_stats.py`** | `skills/orchestrator/scripts/orch_stats.py` | SQLite WAL telemetry accurately handling cumulative (`codex`/`agy` `MAX`) vs incremental (`claude` `SUM`) tokens |
| **CLI Delegation Wrappers** | `skills/{agy,gpt}/` | Uniform `key=value` + `meta.json` + `failure_kind`, hot resume, process-group wall+idle timeout watchdog |
| **`review-loop` CLI** | `tools/review-loop/` | Zero-dep Python CLI: non-destructive `git write-tree` snapshots, module-grouped diff sharding, JSON Schema review/triage, bloat guard |

---

## Quick Start

```bash
git clone https://github.com/wudibawanglong-1/agent-orchestrator.git
cd agent-orchestrator

# 1. Verify tests (runs real temp-Git worktree + telemetry tests)
python3 -m unittest discover -s tests -v

# 2. Install skills & review-loop CLI
./install.sh

# 3. Try review-loop immediately on any git branch (dry-run preview):
review-loop --dry-run
```

In your AI coding harness:
```text
/orchestrator <link or path to frozen impl.md>
/review-loop
```

---

## License

MIT License — see [LICENSE](LICENSE).
