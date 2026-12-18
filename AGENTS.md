<!-- dev-rules:codex BEGIN — generated, do not edit by hand -->

本节由 `dev-rules/sync.sh` 经 `dev-rules/scripts/gen_codex_agents.py` 确定性生成；请勿手工编辑标记之间的内容（手写说明放到标记之外）。

## 工作宪法（单一事实来源）
- 会话级硬纪律与身份：见 [`dev-rules/global/CLAUDE.md`](dev-rules/global/CLAUDE.md)。Codex 与 Claude Code、Cursor 共用同一份宪法。

## 行为规则（按需展开阅读）
Codex 不自动加载 `.cursor/rules/*.mdc`；需要时按下表路径读取对应文件：

- [`.cursor/rules/dev-rules-convention.mdc`](.cursor/rules/dev-rules-convention.mdc) — 规则、技能与入口的源头、同步和提交纪律；安装/故障细节按需读取。
- [`.cursor/rules/product-dev.mdc`](.cursor/rules/product-dev.mdc) — 研发风险、执行路径、提交与 PR 门禁；默认单 PR 直接实现。
- [`.cursor/rules/test-philosophy.mdc`](.cursor/rules/test-philosophy.mdc) — 按风险匹配测试；核心行为验证常驻，完整 Story 细则按需读取。

## 可用技能（progressive disclosure）
- （本项目 `.cursor/skills/` 暂无技能）

## 全局技能与工具
- 代码审查走三端通用 skill `xj-review`：先跑 `preflight.sh` 取 ground-truth，再按风险分级审；Codex 里描述"review 这个 diff/PR"即触发。

<!-- dev-rules:codex END -->
