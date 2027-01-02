---
trigger: always_on
description: "研发执行边界、提交与 PR 规范；默认单 PR 直接实现。"
---

# 产品研发工作流

## 默认路径

单用户意图、单 PR：实现/测试 → preflight → review（先 rebase 对齐最新主干、清晰缺陷自动修复并推送更新 PR 至 `merge-ready`）→ 人工确认 → merge → 盯 CI 至全绿。
多步骤、多文件、存在多个合理实现本身不构成先计划的理由；可 `git revert` 的清晰任务（含在未合并 PR 分支上 rebase 对齐主干、提交并推送 review 修复）直接做，不中途打扰人类。

## 必须先停下问人

- 不可逆外部副作用：生产部署、数据迁移、已 apply 的 schema、大量付费调用。
- 需要人裁决的业务/架构取舍，或无法确定目标状态。
- 公共契约、安全边界（鉴权/凭证/租户隔离）、DB schema 等高代价变更：动手前先给出方案（harness 支持时用 plan 模式）获得确认；**合并前须人工明确批准，绝不自动合并**（在未合并 PR 分支上推送实现、rebase 对齐后 `--force-with-lease` 或 review 修复提交可逆，无需为推送停下请示）。

## 决策台账

业务/产品提问前查 `docs/decisions/decided.md`（做）和 `declined.md`（不做），适用则照办，冲突或过时才重提。只记人已明确、可复用的决定，按议题写结论与范围。

## 分支、提交与 PR

- 分支：`feature/[issue-id]-描述`、`fix/[issue-id]-描述`、`chore/描述`、`docs/描述`；上游合并用 `merge/upstream-YYYY-MM-DD`。
- commit 一行解释单个原子变化的原因；PR 只解决一个意图。
- PR body 用中文，默认仅 `摘要`、`风险`、`验证`、`提交`；`提交` 列 `git log --oneline <base>..HEAD` 和 `最新提交：<HEAD short SHA>`，新 commit 先更新正文再推送。
- 改动触及公共契约、多入口行为或替代旧路径时，推送前按关键符号/旧概念反搜全仓，同 PR 收口文档、台账与旧路径。
- release 语境禁止方括号形式的 skip-ci / ci-skip marker。
- review 只报阻塞问题、真实风险、缺失验证。合并后 CI 失败、取消或长时间 pending 及时报告并修复。

## 门禁

commit、push、PR、新 commit 后复审、部署、发布、tag 前运行 `./scripts/preflight.sh`（无项目 wrapper 用 `.cc-switch/governance/templates/preflight.sh`）；普通进度汇报不跑全量。失败修复后重跑，禁止带红提交或 `--no-verify`（紧急回滚除外）。

文档不写无助决策的计数（多少段/类/行）。
