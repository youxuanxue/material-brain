# MB (MaterialBrain) 架构设计

## 1. 正交三层数据模型

- **独立测试体系（`test_systems[]`）**：结构化记录半电池 / 全电池 / 对称电池 / 离子电导率测试池等配置（`system_id`、`name`、`system_type`、`cathode`、`anode`、`electrolyte`、`test_conditions`、`missing_info`），供 `measurements[].test_system_id` 显式引用。
- **L1（`study_units[]`）**：研究/技术单元，承载研究问题 `question`、实验设计 `design`、归纳 `summary`、适用边界 `limit_text`、混杂变量警示 `confounders`、未报告关键参数 `missing_params[]` 与样品字典 `samples[]`（支持可选正交维度 `process_route` 工艺路线与 `material_family` 材料体系、`modification_tags[]` 改性标签，以及结构化 `sample_type`、`ingredients[]` 配方组分含 `specs` 物性规格与 `properties[]` 结构化数值物性与 `process_params[]` 工艺参数，向后兼容 `composition`）；`expert_note` 专家笔记允许 `samples=[]`、`measurements=[]`。前端详情页默认全宽阅读（按需点击「原文对照预览」或 `P1`/`P2` 展开右侧原文面板，支持拖拽分隔条调整分栏宽度与「收起」），Tab 1 采用全宽 `.sample-card` 卡片式布局平铺配方与工艺子表，消除右侧裁切。
- **L2-A（`measurements[]`）**：定量实测记录，绑定 `unit_id`、`sample_id`、`metric`（经 `sanitize_three_layer_metrics` 自动剥离尾部单位括号并回填 `metric_direction`）、`value_text`、`value_num`、`is_approx`、`uncertainty`、`replicates`、`unit`、`conditions`、`baseline_delta`（同组对照差值，直接吸收传统单独的“样品对比”表）、`data_origin`（`table_measured | text_reported | vendor_spec | plot_estimated | model_predicted | derived`）、`measurement_object`（基膜/涂层/复合隔膜/界面/电池器件等分层测量对象）、`measurement_basis`（测量口径）、`test_system_id`（绑定测试体系）、`metric_direction`（`higher_is_better | lower_is_better | target_range | neutral`）与 `locator_ids[]`。前端 Tab 2 显式展示 `measurement_id` 编号、近似/误差/平行样标记与固定列宽零裁切布局。
- **定性/微观表征观察（`observations[]`）**：独立表征观察实体（如 FE-SEM、XRD、FTIR 等），绑定 `observation_id`（如 `OBS01`）、`unit_id`、`sample_ids[]`、`method`、`observation_object`、`summary`、`conditions`、`test_system_id` 与 `locator_ids[]`，在 Tab 2 独立区块呈现并支持直编持久化。
- **L2-B（`findings[]`）**：科学结论与判断，绑定 `unit_id`、`relation_to_l1`、`statement`、`conditions`、`assessment`（`supported | supported_limited | mixed_evidence | refuted | insufficient_evidence | unassessed`）、`evidence_basis`（`experimental | mechanistic_prior | literature_review`）、`claim_type`（`experimental_finding | mechanistic_explanation | author_speculation | design_guideline`）、`evidence_quality`（6 维结构化证据质量：证据类型/对照充分性/重复性/变量控制/一致性/适用范围）、`applicable_scope`、`confounder_note`、`assessment_rationale`、`measurement_ids[]`、`observation_ids[]` 与 `locator_ids[]`。前端 Tab 3 支持点击 `Mxx` / `OBSxx` 一键跨 Tab 跳转并高亮对应行。
- **L3（`locators[]`）**：原文证据定位，绑定正整数 `page`、`section`、原文 `quote` 与 `evidence_role`。

所有入库及人工编辑操作均强制经过 `material_brain/schemas.py` 中的 `validate_three_layer` 确定性引用闭合校验（零孤立 L2、零悬空 L3）。

## 2. 科学库双视角最优决策（基于 20 篇真实论文分析）

对既有 20 篇电池隔膜与弹性体混炼胶论文（共 307 条定量测量、33 种物化指标、225 条差值对比、170 条科学判断）的实证分析表明：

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

- **全产品 Agent 集中热编排（`agent_profiles`）**：核心专家（5 位：`material_extract` 文本/表格结构抽取、`material_chart_extract` 图表视觉与表征观察补抽、`material_insight_synth` 证据裁决与洞察提炼、`rd_plan` 研发方案与标题设计、`rd_feedback` 回流评估与新素材生成）与核对修正专家（3 位：`material_audit` 独立回源核验、`rd_feedback_audit` 回流素材核验、`material_closure_repair` 闭合自修复）共 8 个 Agent 角色，全部在系统配置（`/settings?tab=agents`）统一管理 Prompt 模板、追加系统提示词、只读工具白名单、推理强度（`--effort`）及阶段专属模型/超时/预算覆盖，保存后无需重启立即热生效。系统配置支持在 `staged`（多阶段专职拆解，默认）与 `single`（单阶段直出）间切换 `extract_mode`。
- **只读沙箱与多协议工具白名单**：支持三套原生配对只读 CLI——受限 `claude -p`（`anthropic_cli`）、隔离 `agy -p`（`agy_cli`，会话级 `--settings` 显式拒绝写/命令/联网/MCP 并绑定 `GEMINI_API_KEY` + `GOOGLE_GEMINI_BASE_URL`）与 OS 级只读 `codex exec -s read-only`（`codex_cli`，隔离 `CODEX_HOME/config.toml` + `OPENAI_API_KEY` + strict JSON Schema 适配，见 `material_brain/cli_runners.py`），以及显式可选的纯 HTTP 运行时（`openai_responses` / `openai_chat` / `gemini_v1beta`，见 `material_brain/openai_runtime.py`）。`auto` 模式下严格配对路由：`claude*` → `anthropic_cli`、`gemini*` → `agy_cli`、`gpt*`/`o1*`/`o3*`/`o4*`/`codex*` → `codex_cli`、其余 → `openai_responses`，支持异构多节点 Failover。所有执行均在 `0700` 临时目录下运行，严守只读与凭证隔离红线。
- **凭证安全**：模型 API Key 使用 PostgreSQL 单例 `instance_config.fernet_key` 经 Fernet 加密保存，仅在子进程允许环境变量白名单中解密注入，永不回显至页面或日志。

## 5. 异步多 Worker 动态并发调度

- **异步多 Worker 动态并发调度**：后台任务队列（`agent_runs`）基于 PostgreSQL `FOR UPDATE SKIP LOCKED` 实现无锁竞争抢单，每次执行在独立临时沙箱中进行，回写阶段通过 `revision` 乐观版本栅栏防止并发覆盖。`AgentWorker` 采用“单调度循环 + `ThreadPoolExecutor`”模型，默认并发数为 `3`；运维人员可在【系统配置 → 模型服务】动态调整 `worker_concurrency`（范围 `1–8`），无需重启服务即可在下一轮调度周期生效。
- **多模型服务 Failover 与核对后自主修复**：
  - `model_endpoints` 支持配置多个有序模型服务节点，Agent 调用按 `max_attempts`（1–8，默认 `3`）依次尝试：认证/额度/模型不支持等硬故障立即切下一启用节点，超时/429/5xx 等软故障切换或退避重试，并在 `provenance.attempt_trace` 记录完整切换轨迹；若某专家单独配置了专属模型（`model_override`）且备用异构节点不支持该模型名，系统自动在该备用节点上降级回退为节点自身默认模型重试（不误杀健康备用节点）。
  - `run_material_pipeline` 在首轮抽取与独立核对后，若 `thorough` 模式检出 `flagged_items`、`missed_candidates` 或准确率/覆盖率未达阈值，自动将核对意见反馈给解析专家执行最多 `auto_refine_rounds` 轮（0–3 可配，默认 `2` 轮）定向补抽与纠偏；`fast` 模式遇有效 `flagged_items` 亦自动触发 1 轮低成本定点轻修（不重跑审计）。
  - 针对 PDF 原文，只读沙箱默认启用页面 PNG 渲染（`render_images` 与 `fast`/`thorough` 解耦），强制无表对比曲线图按需读图估算（标注 `（图表读数估算，约值）` 与 `data_origin="plot_estimated"`），同时提取轻量文献元数据 `source_meta`（`original_title`、`doi`、`year`、`venue`）；针对 DOCX，保留 `word/styles.xml` 标题/列表层级并在标题边界切页；内联预览自动消除 PDF `/PageMode /UseOutlines` 避免大纲栏遮挡正文。
- **材料领域标准指标词表、配方要素与专属约束（`domains.domain_rules`）**：`domains` 表扩展 `domain_group`、`authority_ref`、`standard_metrics`、`formulation_slots` 与 `domain_rules`（在【系统配置 → 材料领域】可热编辑），遵循**领域划分三原则**（同台竞技原则、`authority_ref` 产业组件锚定原则、`process_route`/`material_family` 正交双维原则），并通过 `check_domain_metric_overlap` 在对称指标重合度 ≥ 70% 时提示拦截重复建域（支持确认不同服役场景后显式放行）；强领域禁令从全局 Prompt 下沉至 `domain_rules`，随领域动态注入素材解析、图表视觉、洞察裁决、核对与方案/回流专家的上下文。
- **`file_bytes` 按需 TOAST 加载与 `reference_payload`**：`materials` 表支持 `reference_payload` JSONB 字段；`db.get_material(..., include_bytes=False)` 默认不读取 `m.file_bytes` 大对象，仅在 SQL 层计算 `has_file` 与 `is_pdf`（避免 PostgreSQL TOAST 解压开销），仅在后台抽取（`worker.py` `material_extract`）与原文件预览（`web.py` `/sources/<id>/file`）显式传 `include_bytes=True`。
- **费用清单与调用审计（`/settings?tab=costs`）**：基于 `agent_runs.provenance` 实时聚合各任务的模型调用次数、Input/Output/Cache-Read Token、耗时与 USD 费用（`summarize_cost_totals` / `list_cost_ledger`），支持按业务类型、任务状态、时间窗口与关键词筛选，并提供 `GET /settings/costs/export` 导出 UTF-8 BOM 审计 CSV（`material-brain-cost-ledger.csv`）。
- **双源重融引擎（`material_brain/curated_fusion.py`）**：提供 `refusion-audit`、`refusion-run`、`refusion-apply` CLI 子命令，用于基于人工精修 Excel 与 PDF/SI 文献的双源融合审计、批量重融对比与 SHA256 校验幂等回写（Step B/L3 与 Step C/L4 暂缓，待 Step A 数据复盘后再定）。
- **离线金标准 Replay 评测与科学认知理解 RSI（`material_brain/eval_replay.py`、`hitl_revisions`）**：
  - `hitl_revisions` 表在同事务中记录人工直编（`inline_edit`）、直编并确认（`confirm_with_edit`）与自然语言修订（`nl_revise`）的结构化 `diff_summary` 与 `error_tags`（预留 `target_kind` 兼容未来 `rd_task` 第二道 RSI）；
  - `eval_replay.py` 复用 `schemas.py` 与 `export.py` SSOT（不复制单位表），提供确定性金标准冻结（`eval-freeze`）、只读离线重放与配对 1-SE / Recall Floor 防退化门控（`eval-replay`）、静态防背答案扫描（`check_answer_guard`）以及黑匣子水位线与慢性自愈退化巡检（`rsi-check`）；
  - 外置第一道 RSI 剧本位于 `.agents/skills/mb-comprehension-rsi/SKILL.md`，以隔离 worktree 与人工合并门禁交付结构化改进。

## 6. 研发空间知识检索与海量科学库长期演进路线

### 6.1 当前已实现：L0 / L1 / L2 跨领域轻量分级沙箱（面向单领域百~千篇规模）
研发空间生成实验方案时**完全不读取原始 PDF 与解析全文**，通过 `material_domains` 聚合主领域与可选 `reference_domains`（严格按 `material_id` 去重），投影出三级精简只读上下文：
- **L0 全局目录（`00_catalog.md`）与定量审计摘要（`model_insights.md`）**：`00_catalog.md` 展示高频定量指标分布与主领域/跨领域素材分区摘要；`model_insights.md` 由 `material_brain/modeling.py` 在后端确定性生成（保持沙箱严格只读），提供存量可建模性诊断、论文级 `GroupKFold` 排序评估（Spearman / 方向感知 NDCG@10 / MAE）与 4 次 RAS 标签置换审计（未通过审计时显式扣留预测），并通过 CLI 子命令 `model-audit` 支持离线自检。
- **L1 科学库行级表（`measurements.tsv` / `findings.tsv`）**：去除原文长引文 `quote`，显式携带 `domain_code`、`data_origin` 与 `evidence_basis` 列，供 Agent 使用 `Grep` 按指标、聚合物、填料关键词精准检索匹配行。
- **L2 单篇配方档案（`materials/<material_id>.json`）**：移除全量合并大文件 `domain_materials.json` 与冗长原文 `quote`，保留研究问题、结构化样品配方/工艺（`ingredients`/`process_params`）、实测值、结论边界与页码定位，供 Agent 按需 `Read` 最相关的 3–5 篇素材。

### 6.2 长期演进规划：海量科学库终极方案（面向万级~百万级素材，当前仅作架构预留）
当单领域已确认素材突破千篇进入万级以上规模时，沙箱全量落盘与文本 `Grep` 将遇到目录膨胀、同义词漏召回与缺少数值区间过滤的瓶颈。届时在**零迁移复用现有正交三层 JSON 资产**的前提下，可在 PostgreSQL 原生演进为四层混合检索引擎：
1. **数值与单位归一化索引层**：入库时将 `value_text` + `unit` + `conditions` 归一化为标准化数值列与温度/条件列，支持数据库级毫秒不等式筛选（如 `热收缩率 <= 3% AND 温度 >= 150°C`）。
2. **材料学同义词与标准词表层（Material Ontology）**：覆盖化学式/中英文俗名/缩写映射（如 `EPDM ↔ 三元乙丙橡胶`、`Al2O3 ↔ 氧化铝`），在入库打标与查询改写时自动扩展。
3. **混合检索与重排层**：在 PostgreSQL 引入 `pgvector` 对 `study_units` 与 `findings` 做向量语义召回，结合全文 BM25 关键词检索与数值过滤做多路融合重排（Hybrid Search）。
4. **Agent 只读检索工具化（CLI / MCP）**：不再预写全领域文件到临时沙箱，而是向方案设计专家开放只读数据库查询工具（如 `query_measurements`、`query_findings`、`read_material_card`），无论库容十万还是百万篇，均只按需召回 Top-K 证据。
