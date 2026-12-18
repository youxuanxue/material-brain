# MB (MaterialBrain) 架构设计

## 1. 正交三层数据模型

- **L1（`study_units[]`）**：研究/技术单元，承载研究问题 `question`、实验设计 `design`、归纳 `summary`、适用边界 `limit_text` 与样品字典 `samples[]`。
- **L2-A（`measurements[]`）**：定量实测记录，绑定 `unit_id`、`sample_id`、`metric`、`value_text`、`unit`、`conditions`、`baseline_delta`（同组对照差值，直接吸收传统单独的“样品对比”表）与 `locator_ids[]`。
- **L2-B（`findings[]`）**：科学结论与判断，绑定 `unit_id`、`relation_to_l1`、`statement`、`conditions`、`assessment`（`supported | supported_limited | mixed_evidence | refuted | insufficient_evidence | unassessed`）、`assessment_rationale`、`measurement_ids[]` 与 `locator_ids[]`。
- **L3（`locators[]`）**：原文证据定位，绑定正整数 `page`、`section`、原文 `quote` 与 `evidence_role`。

所有入库及人工编辑操作均强制经过 `material_brain/schemas.py` 中的 `validate_three_layer` 确定性引用闭合校验（零孤立 L2、零悬空 L3）。

## 2. 科学库双视角最优决策（基于 20 篇真实论文分析）

对既有 20 篇隔膜涂层与医药橡胶论文（共 307 条定量测量、33 种物化指标、225 条差值对比、170 条科学判断）的实证分析表明：

1. 将“定量测量”与“科学判断”混排在同一张表并通过下拉框选择「记录类别」，会导致定量列（数值/单位/样品/条件）与定性列（论证关系/证据评价/支撑链）互相挤占，信噪比低。
2. 独立“样品对比”类别与“定量测量”高度重叠，拆成独立类别反而割裂了“实测值 + 相对基线变化量”。

因此 MB 科学库取消「记录类别」下拉筛选，采用 **「定量实测」 / 「科学结论」双视角分段切换**：
- **定量实测视角**：聚焦指标、实测值与内联 `baseline_delta` 对照差值、样品配方、测试条件，并自动聚合高频物化指标快捷胶囊。
- **科学结论视角**：聚焦结论陈述、论证关系、适用条件、证据评价与关联实测数量。

## 3. 研发空间任务标识与标题生成机制

- 创建任务表单只保留「目标领域」与「研究问题或产品目标（必填）」，移除手工【任务标题】输入框。
- 数据库通过序列 `rd_task_seq` 为每条研发任务分配全局唯一不可变编号 `MB-RD-XXXX`。
- Agent 在设计实验方案时同步输出 `generated_title`；若人类尚未人工编辑标题（`title_customized = false`），系统自动将任务标题更新为 `generated_title`。人类随时可通过任务详情页内联编辑标题（置 `title_customized = true`），此后 Agent 重生成方案不会覆盖人工标题。

## 4. 只读沙箱、Agent 热配置中心与凭证安全边界

- **全产品 Agent 集中热编排（`agent_profiles`）**：素材三层抽取（`material_extract`）、闭合自修复（`material_closure_repair`）、独立回源核验（`material_audit`）、研发方案与标题设计（`rd_plan`）、回流评估与新素材生成（`rd_feedback`）、回流素材核验（`rd_feedback_audit`）共 6 个 Agent 角色，全部在系统配置（`/settings?tab=agents`）统一管理 Prompt 模板、追加系统提示词、只读工具白名单、推理强度（`--effort`）及阶段专属模型/超时/预算覆盖，保存后无需重启立即热生效。
- **只读沙箱与工具白名单**：所有 `claude -p` 调用均在 `0700` 临时目录下运行，使用 `--bare --safe-mode --restricted --permission-mode dontAsk --permission-prompts none --json-schema ...`；工具白名单严格限定为 `Read`、`Grep`、`Glob`（或无工具内联推理），后端硬性拒绝 `Bash`/`Write`/`Edit` 等越权工具。
- **凭证安全**：模型 API Key 使用 PostgreSQL 单例 `instance_config.fernet_key` 经 Fernet 加密保存，仅在子进程允许环境变量白名单中解密注入，永不回显至页面或日志。
