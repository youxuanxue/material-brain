---
title: MB (MaterialBrain) v1.0 双闭环架构与安全基线设计
status: approved
approved_by: feng
date: 2026-12-18
related_prs: []
related_commits: []
---

# MB (MaterialBrain) v1.0 双闭环架构与安全基线设计

## 1. 系统目标与边界
MB（MaterialBrain）围绕材料研发的两个核心闭环构建，全流程采用 **Agent 只读沙箱执行 + Human-in-the-Loop（HITL）双模式修订确认**：
1. **素材库闭环**：输入领域、素材类型（`paper`、`patent`、`experiment_record`、`expert_note`、`book`、`link`）与原素材（上传 PDF/DOCX/XLSX/MD/TXT/HTML 或公开链接，DOCX 保留 `word/styles.xml` 标题/列表层级并按标题边界切页）→ 全局活跃 `file_sha256` 去重（同域跳过、跨域零费用自动挂接至 `material_domains`）→ 后台 Worker 在只读沙箱中抽取正交三层结构（PDF 默认启用按需页图渲染 `render_images`，与 `fast`/`thorough` 解耦）→ 引用闭合校验（失败时自动调用修复 Agent）→ 独立回源核验准确率/召回率（`fast` 模式遇有效 `flagged_items` 触发 1 轮低成本定点轻修）→ 人工可随时可视化直编（含样品配方 `ingredients[]`/`process_params[]`）、JSON 编辑或提意见重生成 → 确认入库，实时投影至科学库。
2. **研发空间闭环**：输入主领域（及可选跨领域参考 `reference_domains`）与研究问题/产品目标 → 自动生成唯一 `MB-RD-XXXX` 编号 → Agent 检索主领域与参考领域已确认素材（去重分区目录 + `domain_code`/`evidence_basis` 列）设计对照方案（验收标准严格对齐主领域）与 `generated_title` → 人工直编/修订并锁定方案 → 登记实验回流数据/附件 → Agent 评估目标达成度并直接产出新的 `experiment_record` 三层素材 → 独立核验后回到素材库确认入库。

## 2. 数据模型（PostgreSQL）
- `domains`：动态研发领域字典（预置 `separator-coating` 电池隔膜与 `elastomer-compound` 弹性体混炼胶配方；含 `domain_code`、`name`、`domain_group`、`authority_ref`、`description`、`focus_hints`、`standard_metrics`、`formulation_slots`、`domain_rules`），遵循领域划分三原则（同台竞技原则与 ≥70% 对称指标重合提示拦截/确认放行、产业组件锚定原则、样品 `process_route`/`material_family` 正交双维原则）。
- `materials`：素材资产与三层草稿（`material_id`、`domain_code` 主领域、`material_type`、`origin_kind`、`origin_task_id`、`title`、`parsed_markdown`、`file_bytes`、`three_layer_draft` JSONB、`audit_report` JSONB、`reference_payload` JSONB、`status`、`revision`）；配合局部唯一索引 `idx_materials_active_sha256`（非删除态全局 SHA-256 唯一）与 `material_domains(material_id, domain_code, is_primary)` 多域关联表（含 `AFTER INSERT OR UPDATE OF domain_code` 同步触发器）；`db.get_material` 默认 `include_bytes=False` 按需延迟加载 `file_bytes` TOAST 列并在 SQL 层计算 `has_file` 与 `is_pdf`。
- `rd_tasks`：研发任务与方案（`task_id` `MB-RD-XXXX`、`domain_code`、`reference_domains` JSONB、`goal_input`、`title`、`title_customized`、`plan_draft` JSONB、`plan_status`、`feedback_input` JSONB、`iteration_summary` JSONB、`produced_material_id`、`revision`）。
- `agent_runs`：异步任务队列与版本栅栏（`run_id`、`target_kind`、`target_id`、`expected_revision`、`instruction`、`state`、`stage_detail`、`provenance` JSONB、`error_code`、`error_message`）。
- `hitl_revisions`：HITL 人工修订 diff 采集表（`revision_event_id`、`target_kind`、`target_id`、`domain_code`、`action_type`、`instruction`、`diff_summary` JSONB、`actor`、`created_at`），支撑离线科学认知理解 RSI（`eval-freeze` / `eval-replay` / `rsi-check` 及 `.agents/skills/mb-comprehension-rsi/SKILL.md`）。
- `instance_config` / `model_settings` / `model_endpoints`（含 `protocol` 字段：`auto` / `anthropic_cli` / `agy_cli` / `codex_cli` / `openai_responses` / `openai_chat` / `gemini_v1beta`）/ `agent_profiles` / `accounts`：单例 Fernet 密钥、多节点排序多协议 Failover 模型服务（支持专家专属模型异构节点自适应降级）、运行容错策略（`worker_concurrency` `1–8`、`max_attempts` `1–8`、`auto_refine_rounds` `0–3`、`extract_mode` `staged`/`single`）与全产品 8 位 Agent 专家热配置。

## 3. 正交三层契约与确定性校验
所有抽取、自动修复、回流生成与人工直编均必须通过 `material_brain/schemas.py` 的 `validate_three_layer`（及落盘前 `sanitize_three_layer_metrics` 去指标尾部单位括号清洗与 `metric_direction` 补全）：
- **测试体系（`test_systems[]`）**：结构化电池/测试池配置（`system_id`、`name`、`system_type`、`cathode`、`anode`、`electrolyte`、`test_conditions`、`missing_info`）。
- **L1（`study_units[]`）**：研究单元与所属样品字典 `samples[]`（`unit_id`、`sample_id` 全局唯一；支持 `confounders` 混杂变量警示、`missing_params[]` 未报告参数、可选 `sample_type`、`modification_tags[]`、`ingredients[]` 结构化组分含 `specs` 物性规格与 `properties[]` 结构化数值物性、`process_params[]` 结构化工艺参数，向后兼容存量 `composition`）；`expert_note` 专家笔记允许 `samples=[]` 与 `measurements=[]`。
- **L2-A（`measurements[]`）**：定量实测与内联对照差值 `baseline_delta`，支持 `value_num`、`is_approx`、`uncertainty`、`replicates`、`data_origin`（`table_measured` / `text_reported` / `vendor_spec` / `plot_estimated` / `model_predicted` / `derived`）、`measurement_object`、`measurement_basis`、`test_system_id`、`metric_direction`（`higher_is_better` / `lower_is_better` / `target_range` / `neutral`），必须绑定有效的 `unit_id`、`sample_id` 与至少一个 `locator_id`。
- **表征观察（`observations[]`）**：独立定性/微观表征观察实体（`observation_id`、`unit_id`、`sample_ids[]`、`method`、`observation_object`、`summary`、`conditions`、`test_system_id`、`locator_ids[]`）。
- **L2-B（`findings[]`）**：科学判断，必须绑定有效的 `unit_id`、`relation_to_l1`、`assessment`（严格枚举）、可选 `evidence_basis`（`experimental` / `mechanistic_prior` / `literature_review`）、`claim_type`（`experimental_finding` / `mechanistic_explanation` / `author_speculation` / `design_guideline`）、`evidence_quality`（6 维结构化证据质量）、`applicable_scope`、`confounder_note`、有效 `measurement_ids[]` / `observation_ids[]` 与至少一个 `locator_id`。
- **L3（`locators[]`）**：原文证据定位（正整数 `page`、`section`、`quote`、`evidence_role`）。

注：Step A+（`R1–R10`）已完成前端全宽卡片布局（`.sample-card`）、实测零裁切（`.meas-table`）、`properties[]` / `is_approx` / `uncertainty` / `replicates` / `text_reported` / `vendor_spec` / `observations[]` / 6 维 `evidence_quality` 渲染与直编持久化以及跨 Tab 溯源跳转高亮；双源重融工具链 `material_brain/curated_fusion.py` 提供 `refusion-audit` / `refusion-run` / `refusion-apply` CLI 子命令；Step B/L3 与 Step C/L4 暂缓，待 Step A 数据复盘后再定。

## 4. 状态机与运行时自愈
- **乐观版本栅栏（Revision Fencing）**：Worker 抢单时记录 `expected_revision`，提交结果时带 `WHERE revision = expected_revision`；若期间人工已先修改，则拒绝覆盖并将该次后台 run 标记为 `STALE_REVISION` 失败。
- **僵尸任务自愈（`recover_stale_runs`）**：
  - `AgentWorker.start()` 启动时自动回收上次进程异常退出遗留的全部 `state = 'running'` 任务；
  - `process_next_run` / `_claim_next_run` 每次抢单前基于阶段心跳 `heartbeat_at` 巡检超过动态闲置阈值（`max(2100, timeout_seconds * max_attempts + 300)`）且不在当前进程活跃池中的僵死 `running` 任务；
  - 回收时统一置 `agent_runs.state = 'failed'`（`WORKER_RECOVERED`），并同步恢复关联 `materials.status = 'failed'`、`rd_tasks.plan_status = 'failed'`（`rd_feedback` 回退为 `locked`），确保页面永远出现可点击的「重试」入口而不永久卡死。
- **动态多 Worker 并发与研发空间三级轻量检索**：
  - `AgentWorker` 使用单调度线程 + 线程池（默认 `3` 路并发，可在【模型服务】动态调整 `1–8` 实时生效）；
  - 研发空间方案设计阶段不读取原 PDF 与全量合并 JSON，仅通过 `00_catalog.md` / `model_insights.md`（后端确定性定量建模与 RAS 标签置换审计摘要，未通过审计时显式扣留预测，CLI 对应 `model-audit`） / `measurements.tsv` & `findings.tsv` / 去引文精简 `materials/<id>.json` 三级轻量沙箱按需检索（海量规模长期演进见 `docs/architecture.md` §6.2）。

## 5. 安全边界
- **只读沙箱（多协议）**：
  - **Claude CLI（`anthropic_cli`）**：`claude -p` 运行于 `0700` 临时目录，输入文件只读 `0444`，启用 `--bare --safe-mode --restricted --permission-mode dontAsk --permission-prompts none --strict-mcp-config`，工具白名单硬性限制为 `("Read", "Grep", "Glob")` 子集；
  - **Antigravity CLI（`agy_cli`，Gemini 系列）**：`agy --no-server -p` 运行于 `0700` 临时目录，隔离注入 `GEMINI_API_KEY` + `GOOGLE_GEMINI_BASE_URL` 并通过会话级 `--settings` 绑定 `modelProvider="gemini"` + `customModelsConfig` 且显式 `permissions.deny` 禁止写文件、执行命令、联网与 MCP；
  - **Codex CLI（`codex_cli`，GPT 系列）**：`codex exec -s read-only --ephemeral --skip-git-repo-check --ignore-rules` 运行于 OS 级只读沙箱，隔离 `CODEX_HOME/config.toml` + `OPENAI_API_KEY` 指向 MB 节点并通过 strict JSON Schema 适配确保结构化输出；
  - **多协议 HTTP 原生运行时（`material_brain/openai_runtime.py`，`openai_responses` / `openai_chat` / `gemini_v1beta`）**：仅使用 Python 标准库调用 `<base>/v1/responses`、`<base>/v1/chat/completions` 或 `<base>/v1beta/models/<model>:streamGenerateContent?alt=sse`（`x-goog-api-key`，原生保留 `thoughtSignature` 与并行 `functionCall`），在 `0700` 临时沙箱 `work_dir` 内执行只读工具循环（`Read`/`Grep`/`Glob`），强制 `Path.resolve().is_relative_to(root)` 拦截 `..`、绝对路径、空字节与 symlink 逃逸，限制工具输出/图片数量与体积上限（`MAX_OUTPUT_BYTES`、`MAX_IMAGES_PER_RUN`），过滤 `socks*` 代理并在异常中自动脱敏 API Key。
- **SSRF 逐跳防护**：公开 URL 抓取禁止内网/保留/回环地址与 URL 凭据，且通过自定义 `_SafeRedirectHandler` 限制最多 5 跳并在每一跳重定向目标上重新执行 DNS 解析与私有 IP 拦截。
- **离线文档解析防线**：`.docx` / `.xlsx` 基于标准库 `zipfile` + `xml.etree.ElementTree` 解析，限制压缩包条目数与解压总字节上限（防 zip bomb），并在 XML 解析前显式拒绝 `<!DOCTYPE` / `<!ENTITY`（防 XXE / 实体扩展）；DOCX `styles.xml` 同样经过防 XXE 解析。
- **凭证安全与脱敏核对**：API Key 经 Fernet 加密存库（不隐性回退读取环境变量密钥），仅注入最小化白名单子进程环境变量或受控请求头；界面与状态栏仅脱敏展示前 4 位与后 4 位（如 `sk-s****t-mb`）供运营核对，永不回显完整明文或写入日志。
- **素材软删除与恢复**：`materials` 支持 `status = 'deleted'`（记录 `pre_delete_status`、`deleted_by`、`deleted_at`）；常规列表、科学库投影与研发空间跨领域知识检索自动排除已删除素材，`running` 状态素材不可直接删除，已删除素材可从「已删除（回收站）」筛选中一键恢复至原状态（恢复前显式校验全局活跃 `file_sha256` 唯一索引冲突）。
- **沙箱网络代理隔离**：`build_child_env` 自动剔除 `claude` CLI 不兼容的 `socks*://` 环境代理，并支持在系统配置 `model_settings.proxy_url` 中配置经校验的 `http://` / `https://` 代理。
