---
name: mb-comprehension-rsi
description: "MB 第一道「科学认知理解 RSI」闭环剧本（v4.2 闭环 + RAS 1-SE + Answer Guard）：Gate 0 基线对齐/rsi-check 零成本 clean_skip/Open [RSI] PR 互斥 → Stage 1 隔离 worktree rsi/comprehension-<YYYYMMDD> → Stage 2 黑匣子 100% 归因 + 冰山架构追问 + 反补丁宪章 + check_answer_guard + 独立上下文 Black-Box Auditor & /xj-review → Stage 3 preflight + eval-replay 配对 1-SE 与 Recall Floor 门控 + 中文 [RSI] PR → Stage 4 水位线落盘（严禁自动合并与触碰线上部署）。"
---

# MB 科学认知理解 RSI 闭环剧本（Comprehension RSI）

面向 MaterialBrain（MB）第一道闭环（文献/专利/实验记录 → 正交三层科学认知理解抽取）的自动化递归自我改进（RSI）剧本。通过离线金标准 Replay 评测尺子、配对 1-SE 防退化门控、HITL Diff 采集与静态防背答案扫描，以可逆 PR 交付结构化根因升级，并将人类审批严格收敛在最终合并门禁。

## 硬性执行契约

1. **输出语言硬约束**：全流程对外输出一律使用**简体中文**（包括对话总结、PR 标题与正文、归因表与 Replay 对比表）。
2. **零中途打断自主执行契约**：
   - 在隔离 worktree 与未合并 PR 分支内的所有黑匣子诊断、结构化重构、独立对抗审查、修复与 Replay 验证均为 **100% 可逆操作**，不中途停下请示人类。
   - **唯一的人类审批点（HITL）**：PR 就绪后的 `gh pr merge`。
3. **生产与安全红线**：
   - **严禁**直接修改生产部署目录或线上工作副本。
   - **严禁**运行 `scripts/deploy-local.sh` 或触碰任何线上服务/数据库写操作（`eval-replay` 严格只读，绝不写 `materials` 表）。
   - **严禁**运行 `gh pr merge` 或使用 `--no-verify`。

## Gate 0：对齐 `origin/main`、`rsi-check` 零成本跳过与 Open `[RSI]` PR 互斥

1. **对齐最新主线**：
   ```bash
   git fetch origin main --quiet
   ```
2. **拉取黑匣子摘要（零 LLM 成本）**：
   ```bash
   uv run python -m material_brain rsi-check --json --state <state.json>
   ```
   检查返回字段：
   - **Open `[RSI]` PR 单并发互斥**：先检查 `open_pr_check_error`（非空时排查 `gh` 鉴权/网络，禁止盲目并发）；若 `blocked_by_open_pr` 为 `true`（`open_rsi_prs` 非空），检查对应 Open PR 状态；若健康未超时则直接退出，禁止新开竞争 `[RSI]` PR。
   - **零成本 `clean_skip`**：若 `needs_rsi` 为 `false`（无未处理 `hitl_revisions`、无失败/超时 `agent_runs`、无 `step_a_diagnostics.blocking`、且 `chronic_refine_regression` 为 `false`），推进水位线后立即退出：
     ```bash
     uv run python -m material_brain rsi-check --mark-processed <next_watermark_ts> --status clean_skip --state <state.json>
     ```

## Stage 1：隔离 Worktree

- 基于最新 `origin/main` 创建隔离工作树与独立分支 `rsi/comprehension-<YYYYMMDD>`：
  ```bash
  git worktree add -b rsi/comprehension-$(date +%Y%m%d) <worktree_dir> origin/main
  ```
- 所有读改、单测与 Replay 均在隔离 worktree 内完成，绝不触碰主仓库生产目录。

## Stage 2：黑匣子 100% 归因、冰山架构追问、反补丁宪章与对抗闭环

### 1. 黑匣子 100% 逐项归因表
- 逐条核查 `rsi-check --json` 汇总的全部信号：
  - `hitl_revisions`（`inline_edit` / `confirm_with_edit` / `nl_revise` 及结构化 `error_tags`）
  - `failed_runs`（失败/超时 `material_extract` 任务）
  - `blocking_materials`（含 `step_a_diagnostics.blocking` 的素材）
  - `chronic_refine_regression`（连续高频 `auto_refined_rounds >= 1` 的慢性自愈退化）
- 每项必须归类为「已结构化修复 / 真实上游不可抗力（如扫描件缺页/外部源失效）」，**未归因项必须为 0**。

### 2. 冰山架构追问（Architectural Root-Cause Elevation）
- 动代码前必须显式回答：
  > “本次人工修订/抽取缺陷/慢性自愈只是冰山一角，底层是哪一层 Schema 校验（`schemas.py`）、领域规则（`domains.domain_rules`）、阶段 Prompt（`agent.py`）或单位/数值归一化（`export.py`）抽象缺失导致它必然复发？”
- 优先将修复下沉到声明式 Schema、确定性清洗/校验或领域 SSOT 规则，而非局部特判。

### 3. 反补丁宪章（Anti-Patch Charter）
- **禁止跨模块复制词表/单位表**：所有单位与指标归一化必须复用 `schemas.py` 与 `export.py`（`export._UNIT_MAP` / `export.canonicalize_value_and_unit`）唯一真相。
- **禁止内部双轨兼容遗骸**：修改内部契约同步收口全仓调用点与测试。
- **禁止背答案过拟合（Answer Guard）**：对所有新增或修改的 Prompt 模板、领域规则文本，必须运行静态防背答案扫描：
  ```python
  eval_replay.check_answer_guard(text, gold_benchmark=gold_benchmark, max_chars=2000)
  ```
  严禁出现 URL、DOI、金标准文献标题/DOI/独特样品名（长度 ≥ 5）、超过 40 个小数的密集数值表或超长文本。

### 4. 独立上下文对抗闭环（禁止同上下文自审）
1. **Round 1 — Builder**：完成 100% 归因表、冰山架构追问、结构化代码/Prompt 修复与回归单测。
2. **Round 2 — 独立 Black-Box Auditor**：启动全新上下文只读审查，独立核验黑匣子归因完整性、冰山追问深度、反补丁宪章与 `check_answer_guard` 扫描结果；有真实遗漏直接同分支修复。
3. **Round 3 — 独立 `/xj-review` Critic**：按 `/xj-review` 五层规范审查 `origin/main..HEAD` 与机械门禁输出，修复所有阻塞项直至明确签发 `merge-ready`。

## Stage 3：机械门禁、离线金标准 Replay（1-SE + Recall Floor）与推送 `[RSI]` PR

1. **全量机械门禁**：
   ```bash
   PREFLIGHT_BASE=origin/main ./scripts/preflight.sh
   ```
2. **离线金标准配对 Replay 评测**（严格只读，不修改 `materials` 表）：
   ```bash
   uv run python -m material_brain eval-replay \
     --benchmark <gold_benchmark.json> \
     --baseline <baseline_run.json> \
     --output <candidate_run.json> \
     --refine-mode fast
   ```
   必须同时满足 `compare_paired_runs` 全部 3 条硬门控（`comparison.verdict == "pass"`）：
   - `no_gate_lost`：任意共有素材均不得从 `gate_ok=true` 退化为 `false`；
   - `recall_floor_kept`：单篇 `recall_floor_ok`（金标准有实测/样品时 `measurement_recall >= 0.50` 且 `sample_recall >= 0.50`）不丢失，且均值 `measurement_recall` 跌幅 `<= 0.03`；
   - `one_se_pass`：配对均值增益 `mean_delta > se` 且 `mean_delta > 0`（`n == 1` 时 `mean_delta > 0.02`）。
   若 `verdict == "reject"`，禁止提 PR，回到 Stage 2 根治或放弃该轮改动。
3. **推送分支并创建中文 `[RSI]` PR**：
   - 分支：`rsi/comprehension-<YYYYMMDD>`，标题以 `[RSI]` 开头，正文使用简体中文，包含 `摘要`（附《黑匣子 100% 归因表》与《Replay 配对对比表》）、`风险`、`验证`、`提交`（`git log --oneline origin/main..HEAD` 与 `最新提交：<short SHA>`）。

## Stage 4：推进水位线与人工合并门禁

1. 记录水位线与指标：
   ```bash
   uv run python -m material_brain rsi-check \
     --mark-processed <next_watermark_ts> \
     --status pr_ready \
     --pr-url <pr_url> \
     --metrics '<json>' \
     --state <state.json>
   ```
2. **硬红线**：严禁运行 `gh pr merge`，严禁触发生产部署，等待人类明确批准后由人类合并。
