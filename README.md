# MB (MaterialBrain)

**MB（MaterialBrain）** 是面向材料研发团队的 **Agent + Human-in-the-Loop（HITL）** 双闭环智能研发系统。

## 核心架构

1. **素材库（`理解 → 解析 → 抽取 → 独立核验 → HITL 修订确认`）**：
   - 支持任意可配置领域（预置电池隔膜、弹性体混炼胶配方）与多类型素材（论文、专利、实验记录、专家笔记/机理经验、书籍、公开链接）。
   - 服务端将原素材解析为分页文本放入只读临时沙箱，交由多协议受限 Agent（`auto` 模式下按模型家族配对原生只读 CLI：`claude -p` / `agy -p` / `codex exec`，并保留显式 OpenAI `/v1/responses`、`/v1/chat/completions` 与 Google Gemini `/v1beta/models/<model>:streamGenerateContent?alt=sse` HTTP 运行时）抽取**正交三层结构化资产**（L1 研究单元与结构化配方工艺、L2 定量实测 + 科学结论、L3 原文页码定位），再由独立会话核算**准确率（Precision）与召回率（Recall）**。
   - 支持「自然语言意见让 Agent 重生成」与「人工直编结构化 JSON 校验」双模式 HITL，确认后正式入库。
2. **科学库（跨素材双视角投影）**：
   - 无独立录入状态机，实时聚合素材库全部已确认资产。
   - 按**「定量实测」**（内联对照差值 + 高频物化指标快捷筛选）与**「科学结论」**双视角分表投影，消除异构列混排。
3. **研发空间（目标驱动 → 方案设计 → HITL 锁定 → 回流产新素材闭环）**：
   - 创建任务仅需选定主领域（及可选跨领域参考知识库）与填写研发目标，系统自动分配唯一不可变标识 `MB-RD-XXXX` 并由 Agent 自动拟定任务标题（支持人工随时编辑修改）。
   - 实验回流实测后，Agent 自动评估达成度并直接生成一篇 `experiment_record` 三层新素材送回素材库确认入库，形成完整知识闭环。

## 快速开始

```bash
uv sync --all-groups
export MATERIALSPACE_DSN="host=/tmp/mb-pg dbname=postgres user=materialspace"
uv run python -m material_brain init
uv run python -m material_brain account researcher
uv run python -m material_brain seed-demo
uv run python -m material_brain serve --host 127.0.0.1 --port 8768
```

更多架构决策见 [docs/architecture.md](docs/architecture.md)，运维与门禁见 [docs/operations.md](docs/operations.md)。
