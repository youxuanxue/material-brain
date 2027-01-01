# 已明确决定（Decided）

记录用户已明确拍板且可跨轮复用的产品与架构决定；改判时直接更新对应条目。

## 1. 产品品牌与独立仓库
- **结论**：产品定名为 **MB（MaterialBrain）**，采用独立私有仓库 `youxuanxue/material-brain`，视觉采用高对比蓝白科研智脑风格。

## 2. 正交三层模型与科学库双视角
- **结论**：素材抽取输出统一遵循正交三层结构（`L1 study_units` / `L2 measurements & findings` / `L3 locators`），科学库不设独立状态机，直接实时投影已确认素材。
- **结论**：科学库取消「记录类别」下拉筛选，采用 **「定量实测 / 科学结论」双视角分段切换**（基于电池隔膜与弹性体混炼胶论文实证，避免定量列与定性列混排）。

## 3. 研发空间任务编号与自动标题
- **结论**：创建研发任务仅保留「目标领域」与「研究问题或产品目标（必填）」，移除手工任务标题输入；数据库通过序列分配全局唯一不可变 `MB-RD-XXXX` 编号，由 Agent 自动生成 `generated_title` 并支持人工随时编辑覆盖（`title_customized = true`）。

## 4. 全产品 Agent 热编排与系统配置边界
- **结论**：全产品 Agent 的 Prompt 模板、追加系统约束、只读沙箱工具白名单、思考深度（`--effort`）及专属模型/超时/预算覆写统一收敛到「系统配置（`/settings`）」集中管理与热生效，一级导航收敛为 **「Agent 专家 / 材料领域 / 模型服务 / 费用清单」** 四大板块，素材库默认收起「新增素材」抽屉。
- **结论**：系统配置表单按使用频率分层：高频工作指令与补充要求前置，低频参数与输出结构说明默认折叠收纳，专家列表按核心业务专家在前、核对与修正专家在后排序。

## 5. 平台治理切换至 CC Switch 离线治理包
- **结论**：全面退役旧三件套（`dev-rules`、`infra-skills`、`agent-skills`），使用 `cc-switch` 离线平台治理包（`.cc-switch/governance/` + `.cc-switch/governance.lock.json`）作为唯一治理与门禁事实来源。

## 6. API Key 脱敏核对与素材库软删除
- **结论**：系统配置界面保留 Fernet 加密存库的同时，脱敏展示 API Key 的前 4 位与后 4 位（`xxxx****yyyy`）方便运营核对，并支持配置可选 HTTP/HTTPS 代理（自动剔除 `claude` CLI 不兼容的 `socks*://` 代理）。
- **结论**：素材库采用软删除（`status = 'deleted'` + `pre_delete_status` 快照），界面操作统一命名为 **「删除」**（附带一键「撤销删除」），常规列表与科学库/研发检索自动隔离，支持按「已删除」筛选并一键恢复。

## 7. 多 Worker 动态并发、多模型 Failover、2 轮自主修复与研发空间知识检索演进
- **结论**：后台 Worker 采用基于 PostgreSQL `FOR UPDATE SKIP LOCKED` 的线程池多并发调度，默认并发 `3`，在【模型服务】支持 `1–8` 动态可配并实时生效；模型服务支持多节点优先级排序 Failover（`max_attempts` 1–8 可配，默认 3），且当专家专属模型在异构备用节点不支持时自动降级回退为备用节点默认模型。
- **结论**：素材解析在独立核对检出存疑或漏项时，默认自动执行最多 **2 轮**核对驱动二次修复（`auto_refine_rounds` 0–3 可配）；PDF 沙箱提供页面 PNG 对无表对比曲线图强制读数（标注估算）并提取 `DOI / 年份 / 期刊 / 原文标题`；【材料领域】提供可热编辑的 `standard_metrics` 与 `formulation_slots` 引导（P1），统一指标命名与配方细粒度，同时禁止外部提示词污染客观摘要。
- **结论**：研发空间方案生成阶段严禁读取原 PDF 全文与全量合并 JSON，现阶段采用 **L0（`00_catalog.md`）/ L1（`measurements.tsv` & `findings.tsv`）/ L2（去引文精简 `materials/<id>.json`）** 三级轻量检索；未来突破千篇进入海量规模时，在 PostgreSQL 演进为「数值归一化区间索引 + 材料同义词表 + `pgvector`/BM25 混合检索 + Agent 只读查询工具」终极方案（详见 [docs/architecture.md](docs/architecture.md) §6）。

## 8. 领域划分三原则与 `file_bytes` 按需 TOAST 加载
- **结论**：材料领域划分遵循**同台竞技原则**（对称指标重合度 ≥ 70% 经 `check_domain_metric_overlap` 提示拦截，支持人工确认放行）、**产业组件锚定原则**（`domains.domain_group` 分组与 `domains.authority_ref` 标准锚点，如 `电池隔膜` / `弹性体混炼胶配方`）与**正交双维原则**（样品支持 `process_route` 与 `material_family`）。
- **结论**：退役历史临时域 `medical-rubber`（原药用弹性体密封件），由通用主领域 `elastomer-compound`（弹性体混炼胶配方，锚定 `ASTM D2000 / ISO 37 / ISO 815 / CPC C08L 21/00`）替代，剔除 0% 覆盖的穿刺类指标并覆盖完整硫化流变、力学、压缩永久变形、回弹性、溶胀率、交联密度与老化保留率。
- **结论**：`materials` 表扩展 `reference_payload` JSONB 字段；`db.get_material` 默认 `include_bytes=False` 不读取 `file_bytes` TOAST 列，仅由 SQL 计算 `has_file` / `is_pdf`，仅原文件预览与抽取任务按需加载二进制字节。

## 9. 系统配置 → 费用清单与 CSV 审计导出
- **结论**：在 `/settings` 新增第 4 个标签页 **「费用清单（`/settings?tab=costs`）」** 及顶部累计费用概览，直接从 `agent_runs.provenance` 聚合单次任务与分阶段模型调用费用、Token 与耗时，并提供 `/settings/costs/export` 导出 UTF-8 BOM 审计 CSV。

## 10. 日常以页面录入为主，外部数据适配 MB 标准
- **结论**：日常素材录入优先通过产品页面（`/sources` 支持多文件批量上传、`<stem>-SI.pdf` 自动归并、SHA256 去重与解析精度档位选择）；若未来有外部离线批量导入，须由外部按 MB 标准格式整理，主仓不再维护一次性历史异构宽表或旧库迁移脚本。

## 11. 多协议运行时、全局多域关联、结构化配方与专家机理笔记
- **结论**：模型节点支持 `protocol` 路由（`auto` / `anthropic_cli` / `agy_cli` / `codex_cli` / `openai_responses` / `openai_chat` / `gemini_v1beta`），支持异构多节点 Failover；详见第 15 条三模型家族原生 CLI 配对决策。
- **结论**：`file_sha256` 升级为非删除态全局唯一（`idx_materials_active_sha256`），引入 `material_domains` 支持单素材 1 主域 + N 关联域（跨域同 SHA 零费用自动挂接），`rd_tasks.reference_domains` 支持跨领域检索参考（验收标准严格对齐主领域）。
- **结论**：`samples[]` 扩展领域无关的可选 `ingredients[]` + `process_params[]` + `sample_type`，`measurements[]` 增加 `data_origin` 与去单位括号清洗，`export.py` 升级为 `X（配方+工艺）+ Y（性能）` 建模宽表；解耦 PDF `render_images` 与 `fast` 模式，并在 `fast` 模式检出有效 `flagged_items` 时触发 1 轮定点轻修。
- **结论**：新增 `expert_note` 素材类型与 `findings[].evidence_basis`（`experimental` / `mechanistic_prior` / `literature_review`），DOCX 解析保留 `word/styles.xml` 标题与列表层级，统一走素材库三层抽取与 HITL 确认闭环。

## 12. Step A / Step A+ 认知与结构增强及双源重融工具链
- **结论**：Step A 在 `schemas.py` / `agent.py` / `export.py` / `web.py` 全链路落地独立测试体系 `test_systems[]`、研究单元 `confounders` / `missing_params[]`、样品 `modification_tags[]` 与 `ingredients[].specs`、实测分层对象 `measurement_object` / `measurement_basis` / `test_system_id` / `metric_direction`（↑/↓/◎）以及结论 `claim_type` / `applicable_scope` / `confounder_note`，并在宽表导出与素材详情/科学库视图完整呈现与直编持久化。
- **结论**：Step A+（`R1–R10`）进一步完善 `ingredients[].properties[]` 结构化数值物性、`data_origin` 细分为 `text_reported`（正文报告）与 `vendor_spec`（厂商/材料规格）、`measurements[]` 的 `value_num` / `is_approx` / `uncertainty` / `replicates`、独立 `observations[]` 表征观察实体以及 `findings[].evidence_quality` 6 维证据质量；前端素材详情页重构 Tab 1 为全宽 `.sample-card`、优化 `.meas-table` 消灭 1440×900 视口右侧裁切、新增 Tab 3 → Tab 2 `Mxx`/`OBSxx` 一键跨 Tab 跳转高亮，并保证编辑保存零字段丢失。
- **结论**：新增 `material_brain/curated_fusion.py` 与 CLI 子命令 `refusion-audit` / `refusion-run` / `refusion-apply`，支持精修 Excel 与 PDF/SI 双源重融审计、批量对比与 SHA256 校验幂等回写。
- **结论**：Step B/L3 与 Step C/L4 暂缓，待 Step A 数据复盘后再定。

## 13. 离线金标准 Replay 评测尺子、1-SE 防退化门控与科学认知理解 RSI
- **结论**：新增 `hitl_revisions` 极简表（预留 `target_kind` 兼容 `rd_task`），在 `source_edit`、`source_confirm`（仅含直编时）与 `source_revise` 同事务采集结构化 `diff_summary` / `error_tags`；新增确定性 `material_brain/eval_replay.py`（复用 `schemas.py` / `export.py` SSOT，无 LLM 裁判）与 `eval-freeze` / `eval-replay` / `rsi-check` CLI 子命令，采用配对 1-SE + `no_gate_lost` + Recall Floor（`>= 0.50` 且均值跌幅 `<= 0.03`）防退化门控与 `check_answer_guard` 静态防背答案扫描，并将第一道「科学认知理解 RSI」外置为 `.agents/skills/mb-comprehension-rsi/SKILL.md`（隔离 worktree 提 PR，严禁自动合并与触碰线上部署）。

## 14. 只读安全版后端确定性定量建模与 RAS 置换审计
- **结论**：定量建模不开放 Agent 代码执行权限（保持 `ALLOWED_SANDBOX_TOOLS = ("Read", "Grep", "Glob")` 只读红线），统一由 `material_brain/modeling.py` 在后端确定性运行（剔除 `model_predicted` 目标值、论文级 `GroupKFold`、`Pipeline` 内插补缩放、4 次 RAS 标签置换审计与 8 次 Bootstrap 不确定性），将精简结果 `source/model_insights.md` 注入 `rd_plan` 只读沙箱（未通过审计显式扣留预测），并通过 `model-audit` CLI 提供存量可建模性诊断与审计报告。

## 15. 三模型家族原生 CLI 严格配对与隔离沙箱边界
- **结论**：`auto` 协议按模型家族严格配对原生 CLI——`claude*` → `claude` CLI（`anthropic_cli`）、`gemini*` → `agy` CLI（`agy_cli`）、`gpt*`/`o1*`/`o3*`/`o4*`/`codex*` → `codex` CLI（`codex_cli`），其余模型默认走 `openai_responses` HTTP；同时保留显式 `openai_responses` / `openai_chat` / `gemini_v1beta` 协议供手动指定。宿主机缺失配对 CLI 时直接返回 `AGENT_CLI_MISSING`（不静默降级为 HTTP，多节点场景下正常触发 Failover）。
- **结论**：三套 CLI 统一严格消费 MB 系统配置中的节点 `endpoint + api_key`（隔离临时 `--settings` / `CODEX_HOME` / `CLAUDE_CONFIG_DIR`，不读取也不污染本机 `~/.gemini` / `~/.codex` / `~/.claude` 登录态）；认可 `codex exec -s read-only --ephemeral --skip-git-repo-check --ignore-rules` 的 OS 级只读沙箱与 `agy` 会话级 `permissions.deny`（禁写、禁命令、禁网、禁 MCP）满足 MB 只读安全边界。
