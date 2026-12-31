---
name: review-loop
description: >-
  Main-controller orchestrated 1-5 round dual-model code review loop: each round
  spawns fresh independent read-only `/agy` (Gemini 4 Carbon High) and `/gpt`
  (Codex gpt-6.3-astra medium) reviewers to avoid context pollution, with large-diff
  risk stratification (Tier 1 core vs Tier 2 boilerplate, tests & R100 renames skipped
  by default) and `/flow` headless delivery compatibility. Use whenever the user asks
  to run review-loop, auto review-and-fix, multi-round code review loop, or mentions
  "review-loop", "自动review修复", "双审自动修", or "循环review".
argument-hint: "[--rounds 1..5] [--base <ref>] [--committed-only] [--spec <path>] [--check-cmd <cmd>] [--dry-run]"
---

# Review-Loop Skill（主控编排 · 每轮全新双审 · 零阻塞收敛）

当前窗口作为**唯一主控与 ROI 裁决官**，编排 **1~5 轮（默认上限 3 轮）**异构双审闭环：每轮并行启动**全新独立只读** `/agy` + `/gpt` 避免上下文污染与锚定偏见，由主控结合当前业务上下文与源码查证做第一性原理裁决与定向修复，**一旦阻塞项清零立即收敛结束**。

## 定位边界与铁律

- **职责单一**：独立可单跑；编码分批实现与修复闭环由 `/orchestrator` 独占。被 `/flow` 托管时，**只负责执行指定范围的独立终审与闭合**，不自行决定是否该被调用。
- **零台账耦合（适配 `/flow` 硬不变量）**：本技能 **100% 独立可单跑、严禁读写飞书台账**；被 `/flow deliver` 拉起时仅按边界契约收发输入/输出。
- **Reviewer 每轮必开新**：双审调用**严禁**传 `--conversation` / `--resume`；每轮都是无历史包袱的全新只读会话（`agy --mode plan` 与 `gpt --sandbox read-only`，脚本自动注入 `SKIP_JAVA_QUALITY_HOOK=1`）。
- **测试文件默认跳过**：测试文件（`src/test/**`、`*Test.java`、`*_test.*`、`*.spec.*`）及 `R100` 纯重命名、二进制/锁文件默认 0-Token 跳过，不污染双审上下文；仅在核查核心事务/Lua/索引测试保真度时按需点查，或显式传 `--include-tests`。
- **防补丁螺旋**：R2+ 仅审**上轮修复的精确增量 Diff** 并附带精简 `ledger.md`（明令禁重提 `WONT_FIX` / `ASK_HUMAN`，禁发散新 `P2`）。
- **严禁擅自提交**：除非用户或外层 `/flow` 收尾流程明确要求，运行前后禁止 `git commit` / `git push`。
- **静默后台兜底**：若用户显式要求“脱离当前窗口后台无人值守跑”，再回退调用独立 CLI `~/.local/bin/review-loop`。

## 参数映射

- **最大轮次**：支持 `1~5` 轮，默认 `3` 轮（合入后/提测前全分支终审推荐 `2` 轮）；零阻塞项提前结束。
- **对比基准**：默认 `origin/master`（自动取 `merge-base`，依次回退 `origin/main` → `HEAD`）；仅审未提交改动传 `--base HEAD`。**若分支可能已合入主干，必显式传交付实际基准（如 `start_sha`）**——空 diff 是事实，不能单独证明审查完成。
- **仅审已提交**：工作区含无关脏改动或做最终分支验收必传 `--committed-only`。
- **上下文与门禁**：`--spec <path>`（实施方案，如 `/tmp/orch-<id>/impl.md`，按需查阅禁全文内联；同目录若有 `common.md` 一并作为既有拍板参考）、`--check-cmd "<cmd>"`（如 `mvn -B -pl <modules> -am -DskipTests test-compile`）、`--dry-run`（仅跑 R1 双审与主控裁决不改代码）、`--include-tests`、`--out-dir <path>`（如 `/flow` 可指定落 `<orch_dir>/review-loop/`）。

## 标准闭环流程

确定性 Git 快照、过滤分层与漏修核对统一走极薄助手：
`HELPER=~/.agents/skills/review-loop/scripts/review_helper.py`

### R0. 初始化与工作区洁净检查

1. 运行 `python3 "$HELPER" init`（透传 `--base` / `--committed-only` / `--include-tests` / `--out-dir`），获得：
   - 状态目录 `out_dir`（默认 `/tmp/review-loop-<timestamp>-...`，存放 `ledger.md`、`contract-brief.md`、`r<N>-{agy,gpt}.md`、`r<N>-delta.diff`、`check-r<N>.log`）；
   - 无污染初始快照 `initial_tree`（报告附 `git diff <initial_tree>` 整体回溯）；
   - 自动过滤测试文件、`R100` 纯重命名与锁/二进制文件后的分片清单（`tier1_chunks`、`tier2_chunks`、`is_large_diff`、`file_map_file`）。
2. **洁净闸门**：若传了 `--committed-only` 且 `dirty_overlap_files` 非空（工作区未提交修改与待审文件重叠），**暂停并提示先 `git stash` / 提交**（无头模式下返回 `BLOCKED`）；若 `chunks` 为空，须核清是“确实无待审生产增量”还是“基准选错 / 被过滤排空”——后者返 `BLOCKED` 而非假 `PASS`。
3. 在 `<out_dir>/ledger.md` 初始化账本（记录 `initial_tree`、基准、配置与空表）。

### R1 大 Diff 分层漏斗（当脚本返回 `is_large_diff == true`）

避免把大改动硬塞给双审导致上下文污染、跨模块失明或主控爆仓：
1. **Tier 1 / Tier 2 风险分层（由 `review_helper.py` 自动分桶，涉及外部契约/序列化/状态枚举时须人工提级为 Tier 1）**：
   - **`tier1_chunks`（核心逻辑/事务/并发/MQ/SQL/配置/契约）**：走 `agy`（`gemini-4-carbon-high`）∥ `gpt` 全新双审精审；
   - **`tier2_chunks`（纯 DTO/VO/Entity/Enum/Converter 等样板）**：**不混入核心双审**；仅派 **1 次单模型轻审**（`gemini-4-neon-high`）快扫硬规范，其余按需点查。
2. **跨片契约上下文**：若已有 `--spec`（如 `impl.md`）直接引用对应章节，**不再重复提炼第三份 `contract-brief.md`**；仅在无 `--spec` 或出现跨片新增契约差异时补精简 `<out_dir>/contract-brief.md`。
3. **分波次推进（防主控窗口撑爆）**：按依赖顺序分波次审（契约/数据/消费层 → 核心业务编排层），每波次按当前上下文与资源压力控制并发；每波次回收后立即去重核实写入 `ledger.md` 再开下一波次。

### 循环 Round `N` = `1 .. max_rounds`

#### Step 1：并行拉起全新只读双审（`agy` ∥ `gpt`）

- 默认模型：`/agy` 核心双审（单包或 `tier1_chunks`）用 `gemini-4-carbon-high`（`--mode plan`；`tier2_chunks` 轻审与 Step 3 Fixer 保持 `gemini-4-neon-high` 保障写审异构），`/gpt` 用 `gpt-6.3-astra` `medium`（`--sandbox read-only`；显式指定时按规范透传）。
- 通过 `~/.agents/skills/agy/scripts/run_agy.sh` 与 `~/.agents/skills/gpt/scripts/run_gpt.sh` **并发后台拉起、等自然退出（禁轮询）**；每轮必开新会话（禁 `--conversation` / `--resume`）。
- **覆盖门禁**：若任一 Tier 1 分片双模型均失败（0 覆盖），绝不宣布 `PASS`，直接报 `BLOCKED`；单模型失败时须在报告中显式注明降级为单审的实际覆盖范围。
- **双审提示词约束**（精简落盘用 `--prompt-file` 传参）：
  - **R1 全量初审**：传入本片 diff 路径 + `file-map.md`（多片时）+ 可选 `--spec`（或跨片 `contract-brief.md`）；要求只读查源码核实后输出结构化 Markdown：`[ID][P0|P1|P2][类别][概率][预估行数] 文件:行号 — 标题`、具体触发路径、最小修复建议；无实质问题回 `LGTM` **并附简短已核验的关键不变量与源码锚点**（禁无证据纯 `LGTM`，仍严禁凑 `P2`）。
  - **R2+ 增量复审**：**仅传 `r<N-1>-delta.diff` 路径 + `<out_dir>/ledger.md` 路径**；明令只查两件事——① 上轮 `FIXED` 是否修到位；② 修复是否引入新 `P0`/真实 `P1`。无新前提变化时不重提 `WONT_FIX`/`ASK_HUMAN`，禁发散新 `P2`/风格建议；无新阻塞直接回 `LGTM`。
- 回收结果统一用 `--save-result <out_dir>/r<N>-agy.md`、`--save-result <out_dir>/r<N>-gpt.md` 原子落盘，不在主控回复粘贴报告全文。

#### Step 2：当前主控独立核实与第一性原理裁决

去重合并双审意见（标出 `agy+gpt` 双审共识 vs 单审独报），结合当前会话上下文、`common.md` 既有拍板与源码点查逐条裁决并追加到 `<out_dir>/ledger.md`：

| 裁决 | 阻塞？ | 判定标准 |
|---|---|---|
| **`FIX`** | **是** | 核实为真的 `P0`（确定性 Bug、数据错乱/安全、仓库 `AGENTS.md` 硬规范违规）或高 ROI 真 `P1` |
| **`SIMPLIFY`** | **是** | 真实风险但主路径不应复杂化，可用不引入额外状态/职责的轻量方案（Fail-Fast/关键日志/唯一约束）治本 |
| **`WONT_FIX`** | 否 | 源码核实为误报；已有外围兜底（事务/MQ重试/幂等/补偿）；防御代价大于风险；纯风格/范围外重构（单审 `P2` 快速剪枝） |
| **`ASK_HUMAN`** | 视情况 | 确涉核心资损、不可逆语义、架构级改动或契约/范围冲突（哪怕仅改 1 行口径）；**交互模式阻塞级当场暂停问用户，无头模式立即 `FUSE` 退出交外层** |

- **收敛判定（统一 `PASS` 语义）**：仅当**目标范围可证明已覆盖、必修项已闭合、最后一次语义修改已经复验且无未处理阻塞**时返回 `PASS`；`--dry-run` 仅完成 R1 裁决时，**若有阻塞项严禁报告代码 `PASS`**，如实报待修结论（无头模式下返回 `BLOCKED`）。若达到轮次上限但本轮刚改完代码尚未复验，返回 **`FUSE`**。
- **熔断保护**：修复反复破坏同一不变量、无收敛进展或改动复杂度失控 → **立即暂停并保留 `<out_dir>`，返回 `FUSE`**。

#### Step 3：定向治本修复 + 校验 + 漏修门禁

1. 记录修复前快照（提取 JSON 中的 `tree` 字段）：
   ```bash
   pre_fix_tree=$(python3 "$HELPER" snapshot | python3 -c "import json,sys; print(json.load(sys.stdin)['tree'])")
   ```
2. **定向修复**：按上下文与隔离需求由主控直修或派 `/agy --mode accept-edits`（默认 `gemini-4-neon-high`，传批准清单、`DO_NOT_TOUCH` 及 `--hook-files`）；`--check-cmd` 失败允许 Fixer `--conversation` 热续接，下轮 Reviewer 仍强制新开。
3. **编译/门禁校验**：如提供 `--check-cmd`（或改动 Java 生产代码需跑最小模块 `test-compile` / `dev-hooks`），执行并将日志落盘 `<out_dir>/check-r<N>.log`。重试仍失败 → 保留 `<out_dir>`、输出 `pre_fix_tree` 回滚提示并终止（`FUSE` / `BLOCKED`）。
4. **精确增量与漏修门禁**：
   ```bash
   python3 "$HELPER" delta --pre "$pre_fix_tree" \
     --expected-files "<逗号分隔的批准文件路径>" \
     --out "<out_dir>/r<N>-delta.diff"
   ```
   - `untouched_expected_files` 非空 → **禁止静默记为 `FIXED`**，当场补修或说明根因改点后更新账本。
   - `has_any_change == false` → 停止并如实报告；`has_any_change == true` 但 `has_delta == false`（含测试/锁文件/纯重命名等过滤项）→ 核对 `all_changed_files` 均属非阻塞低风险变更且 `--check-cmd` 通过后更新账本收敛，禁向 Reviewer 发空 delta。
   - 更新 `<out_dir>/ledger.md`，若仍有轮次预算则携 `r<N>-delta.diff` 进入 Round `N+1`；否则按 `FUSE` 收口上报未复验修改。

## 与 `/flow` 集成契约（无头运行兼容）

当被 `/flow deliver` 收尾交付拉起时，遵循以下边界契约（单窗交互跑完全不变）：
- **无头零挂起**：严禁停等交互确认；遇阻塞级 `ASK_HUMAN`（契约/范围冲突）、反复破坏同一不变量不收敛，或轮次耗尽仍有未复验修改，写明现场与 `<out_dir>/ledger.md` 后以 **`FUSE`** 退出；遇工具故障/脏文件重叠/错误空范围/分片 0 覆盖以 **`BLOCKED`** 退出。
- **现场保护**：同范围续跑复用原 `<out_dir>` 裁决；范围变化时换用新 `--out-dir`，不覆盖上一次未闭合现场。
- **标准结论回传**：最终报告顶部明确输出 `result: PASS | FUSE | BLOCKED`、`code_changed: true | false`、`initial_tree`、`rounds_run` 与 `<out_dir>` 路径，方便 `/flow` 决定是否重跑构测并 commit/push 刷新 `feature_sha`（或按 4 类停机条件写 Base `blocker`）。

## 最终交付汇报

输出精炼中文报告：
1. **收敛状态**：`result`、`code_changed`、执行轮次与终止原因、`initial_tree`（附 `git diff <initial_tree>` 整体对比命令）；
2. **✅ 已修复阻塞项**：按轮次列 `文件:行号`、来源与治本改法；
3. **⏭️ 已拦截非阻塞 / 过度防御项**：精炼列出拒绝理由；
4. **❓ `ASK_HUMAN` 待拍板项 & ⚠️ 告警**（如有）。
5. 正常收敛且无外层审计保留要求时清理 `<out_dir>`；异常/熔断/有未决项时保留 `<out_dir>` 并打印路径。
