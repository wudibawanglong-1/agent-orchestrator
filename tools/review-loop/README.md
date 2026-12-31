# review-loop

本地跨 CLI 自动 `Code Review（Codex + Gemini 4 并行双审） → ROI 裁决 → Gemini 4 修复（编译失败热续接） → 增量复审` 闭环工具。

默认模型与核心机制：
- **Codex Reviewer**：`gpt-6.3-astra` (`reasoning_effort=medium`)
- **Gemini Reviewer**：`gemini-4-carbon-high`（只读异构终审，支持 `--agy-review-model` 覆盖）
- **Gemini Triage / Fixer**：`gemini-4-neon-high`（支持 `--agy-model` 覆盖）
- **默认循环轮次**：`3` 轮（支持 `-n` / `--rounds` / `--max-rounds` 覆盖；`/orchestrator` 跑完后做最终全分支终审推荐 `--rounds 2`）
- **大 Diff 自动分片并行 + 全局文件地图**：默认跳过测试文件（如需评审加 `--include-tests`）及二进制/锁文件；改动超过 `1200` 行或 `40,000` 字符时自动按目录模块分片并行评审（每模型默认并发 `3` 片），每片附带全分支变更文件地图用于跨模块核对；任意分片 0 覆盖时拒绝宣布 LGTM 并返回非 0 退出码
- **Java Hook 精准控制**：只读 Reviewer 与 Triage 自动注入 `SKIP_JAVA_QUALITY_HOOK=1`（防止拦截只读评审或覆盖 Codex JSON 输出）；Fixer 自动按批准修改清单传入 `JAVA_QUALITY_HOOK_FILES` 白名单（重试时自动扩展到新改动的关联 Java 文件）
- **编译重试热续接**：`--check-cmd` 失败时优先提取 `[ERROR]`/`FAILURE` 报错上下文，通过 `agy --conversation` 复用热会话秒级自修；修复/校验失败不误记为「已修复」并返回非 0 退出码
- **磁盘零残留**：中间文件默认跑完自动删除；需要排查问题时可加 `--keep-logs` 保留到 `.git/review-loop/<timestamp>/`

## CLI 直接调用

在任意 Git 仓库根目录执行：

```bash
# 1. 先试跑（默认基于 origin/master 评审当前分支所有提交+未提交改动，不改代码）
review-loop --dry-run

# 2. 默认跑最多 3 轮（基于 origin/master）
review-loop

# 3. /orchestrator 跑完所有批次后的全分支最终 Review（推荐）
review-loop --rounds 2 --committed-only \
  --spec /tmp/orch-<需求ID>/impl.md \
  --check-cmd "mvn -B -pl modules/order-service,apps/api-gateway -am -DskipTests test-compile"

# 4. 仅评审未提交改动（或指定其他基准分支）
review-loop --base HEAD
review-loop --base origin/main -n 3

# 5. 如需显式注入额外短规范文件（大文档请用 --spec）
review-loop --rules ~/.codex/AGENTS.md
```

## 通过 Skill 调用

已安装全局 Skill：`~/.gemini/config/skills/review-loop/SKILL.md`。在任意 `agy` 对话窗口中直接说即可触发：
- “跑一下 review-loop”
- “用 review-loop 跑 2 轮，只审已提交，参考 `/tmp/orch-xxx/impl.md`”
- “先 dry-run 跑一次 review-loop”
