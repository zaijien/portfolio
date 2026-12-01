# LocalQuant 系统架构与数据链

代码基准 `f892c2c`，核对日期 2026-11-23。范围为 LocalQuant-Agent 仓库的实际入口、运行模块和本机文件结构。QBot 以项目调用边界为准。两张 PNG 可独立查看。

- [系统架构图](LocalQuant-系统架构图.png)从前端和 CLI 看模块职责、共用底层与外部依赖。
- [系统数据链图](LocalQuant-系统数据链图.png)按公告、历史策略、情绪前瞻、验证四条链追踪数据来源、时点、落盘和复核。

## 入口和模块

| 用户从哪里进入 | 后端实际调用 | 可以查看或输出 |
| --- | --- | --- |
| 公告研究 `/` | 静态 HTML/JS → `web.server` → 只读 SQLite、原文目录与快照。新公告采集、分析和 Combo 运行经 CLI 触发。 | 事件筛选、运行记录、证据、公告 PDF、分析用快照、事后 K 线、已有组合结论 |
| 策略研究 `/strategy` | `/api/strategy/jobs` → `ResearchJobs` 的准备、批准、执行和复核。后台保留阶段状态，前端查询进度。 | 周度行情对照、独立历史情绪对照、单只沪股双均线和布林带、任务历史、参数变更和 ZIP |
| 板块情绪 `/sentiment` | `/api/sentiment/latest` 与注册、封存下载接口。后台由 Windows 定时任务和 CLI 采集与推进前瞻。 | 预览、计划、周度决策、跨周影子持仓和封存证据。审查由 CLI 触发，网页读取已保存的审查报告。 |
| 命令行与离线验证 | `main.py` 的 `probe`、`sample`、`analyze`、`agents`、`combo`、`h3`、`eval`、`combo-verify`，以及 `scripts/` 中的策略、概率与归档工具。 | 独立采样与运行、计算报告、开发集实验、历史回放和归档复核 |

本机工作台使用 Python `ThreadingHTTPServer` 和同源静态前端。启停脚本默认端口 8777，直接启动模块时默认 8000。策略请求与前瞻登记有本机请求检查。

## 三条业务链如何对接

### 公告、事件和联合研究

- 探针用巨潮及东方财富比较公告来源，分层采样从巨潮读取。入库保存证券、披露时间及精度、来源和原文路径。公告分析提取 PDF 文本，校验引文，记录模型版本、运行、预测和原始响应。可生成公告前个股与指数日线快照，保存为事件与运行绑定的文件。
- CLI 的 `analyze` 生成分析。注册的 News Agent 给组合读取已保存的可用预测。Market 在事件任务中读取冻结快照，也可独立计算指数背景。Quant 从截至 `as_of` 的行情计算个股历史特征。它和用于交易回测的撮合引擎职责不同。
- Combo 通过专业 Agent 注册表并发调用，以 `AgentTask`、`AgentReport` 传递任务和结果。统一处理主体、时间窗口、证据关系与引用链。默认无模型合成，也支持通用 LLM 合成和公告加市场的联合预测。合成建议经校验后写入组合记录。
- 事后 K 线供复核，只显示当时已收盘的日线。公告前快照与预测窗口后的行情在工作台分别呈现。

### 历史策略研究

- 以股票、日期、资金和可选研究方向创建任务。准备阶段读取核验交易日历、行情、公告和已登记的历史情绪。优先读本地日线 Parquet，缺口可用 BaoStock 补齐。有重叠来源且价格冲突的日期会隔离。
- 公告信号有两个入口。按实际生成读取会检查原始披露、入库、预测与运行时间。历史重放另存来源、排除原因和重建依据。两种入口的周度策略信号都要求分钟级披露时间。
- 工作台周度方案生成只向模型提供研究方向、标的数与区间。日线策略有预设模板。冻结输入先写盘，人工确认全部参数后开始执行。执行只恢复并校验任务中的冻结数据。回测后的 AI 解读基于计算产出。
- 周度策略在每周最后一个交易日 15:00 计算目标，次一交易日开盘模拟成交。行情、加公告、再加情绪是标准三个对照组。独立的历史行业情绪对照可以只比较行情与行情加情绪。双均线及布林带由 Backtrader 计算和观察指标信号，LocalQuant 负责次日开盘撮合以及费用、限制、净值与回撤。
- 任务级归档含状态、已审批规则、输入、报告和完整性清单，按用到的资料选配公告 PDF 与情绪记录。工作台和离线检查脚本可用同一包复核。旧档缺原始清单时，完整性检查范围有限。

### 板块情绪与正式前瞻

- 从中证指数成分和 BaoStock 收盘日线计算覆盖率、涨跌广度、五日相对上证强弱、成交额倍数及情绪项。首批代码支持沪市地产和 AI 主题子集。预览可用当前成分描述观测结果，正式前瞻检验按时点有效的成分和实收行情。
- 正式连续前瞻先登记股票池、参数、结束日和执行代码版本。收盘后定时采集，实收截面须在 18:00 截止前保存。正式周度决策还需要 20 个同口径预热截面。决策使用截至截止时的公告分析。
- A 组是行情动量加公告基准，B 组再加板块走势，C 组再加板块情绪。最后一个交易日盘后冻结，次交易日开盘模拟，逐日估值，持仓跨周延续。结束时账本合格且至少一个共同有效周才封存，否则记录中止。
- 封存资格和阶段性效果门槛分开。阶段性门槛是 12 个共同有效周，且 C 相对 B 至少 6 次改变配置。封存后审查读取证据，提示失效及待复核点。当前正式股票池待定，仓库路径中尚无正式登记计划。

## 数据存在哪里

| 持久化位置 | 内容和用途 |
| --- | --- |
| `database/research.db` | **一套业务 SQLite 主库**。实际读取到 24 张表，包含迁移表。公告及运行是 `event / hypothesis / run / prediction`。证券身份与状态是 `instrument / instrument_status / security`。H3 是 `experiment / outcome / judgment`。组合用 `combo_*`、`claim_mapping_event` 和谓词字典。统一评估用 `eval_suite / eval_case / eval_result`。 |
| `data/raw/announcements/`、`data/raw/llm_outputs/` | 公告 PDF 与分析过程留存的模型原始输出。工作台通过 HTTP 提供可点击的 PDF。 |
| `data/raw/market/`、其下 `baostock-research/` 与 `data/coverage/` | 不复权行情 Parquet、独立补数缓存及交易日覆盖清单。结合指数交易日和版本核验来限定可用范围。 |
| `data/snapshots/events/`、`data/snapshots/probe-001/`、`data/snapshots/h3-002/` | 事件分析时冻结的行情以及探针、实验抽样的样本证据。事件快照按事件和运行区分，包含截断时间和来源。 |
| `data/processed/strategy_jobs/<任务号>/` | `state.json`、`inputs.json`、`report.json`、`archive.json`，以及可选的 `announcements/` 和 `sentiment.json`。 |
| `data/processed/strategy_sentiment/` | 工作台历史情绪数据集的登记目录。导入与筛选单独执行，行内保留可用时点、取值和来源。 |
| `data/processed/sentiment/` | 成分和行情来源、预览、日截面、日历、评估和操作回执。正式研究按 `forward/<研究号>/` 保存计划、决策、账本、封存或中止与审查。其 `runner-lock.db` 用于防止采集或封存重复并发，属于运行锁。 |
| `reports/`、`.cache/llm/`、`docs/开发留痕/` | CLI 与实验输出、模型调用缓存及 Git 支撑的开发交接。QBot 验收产物也在 `reports/`，工作台独立读取。 |

## 评估与接入边界

- H3 检查公告预测的交易可行性和结果标签。统一评估集检验 News、Market、Quant 和预测能力。新联合开发批次 004 与 H3 使用同一评估退出日。开发集对照与正式前瞻分别出报告；开发评分可将日期级公告记到当日 23:59:59。
- QBot 接入脚本验证它的示例和 Backtrader 适配。当前正式回测链使用本项目周度引擎，日线模板使用 Backtrader 的指标观察能力。券商实盘下单、任意策略自动生成与执行、DSR/PBO 的通用裁决层属于后续范围。
- Harness 的交接入口是 Git 提交、留痕和冻结资料。职责是只读验证、回测和报告差异。包内哈希可定位意外变更，归档与校验清单同时被改写的情形需要独立证据判断。

## 主要代码入口

| 方向 | 可从这些文件核对 |
| --- | --- |
| 公告工作台与 CLI | [web/server.py](../../web/server.py)、[main.py](../../main.py)、[data_layer/probe.py](../../data_layer/probe.py)、[data_layer/sampler.py](../../data_layer/sampler.py)、[agents/news_agent.py](../../agents/news_agent.py)、[quant/market_snapshot.py](../../quant/market_snapshot.py) |
| 专业 Agent 与组合 | [agents/contract.py](../../agents/contract.py)、[agents/orchestrator.py](../../agents/orchestrator.py)、[agents/market_agent.py](../../agents/market_agent.py)、[agents/quant_agent.py](../../agents/quant_agent.py)、[combo/runner.py](../../combo/runner.py)、[combo/joint_forecast.py](../../combo/joint_forecast.py) |
| 策略准备、执行与归档 | [web/strategy_jobs.py](../../web/strategy_jobs.py)、[agents/strategy_research.py](../../agents/strategy_research.py)、[strategies/research_data.py](../../strategies/research_data.py)、[strategies/weekly_research.py](../../strategies/weekly_research.py)、[strategies/daily_research.py](../../strategies/daily_research.py)、[web/strategy_archive.py](../../web/strategy_archive.py) |
| 情绪与前瞻 | [agents/sentiment_agent.py](../../agents/sentiment_agent.py)、[scripts/collect_sentiment_data.py](../../scripts/collect_sentiment_data.py)、[scripts/sentiment_forward_schedule.ps1](../../scripts/sentiment_forward_schedule.ps1)、[scripts/run_sentiment_forward.py](../../scripts/run_sentiment_forward.py)、[strategies/sentiment_forward.py](../../strategies/sentiment_forward.py)、[strategies/sentiment_forward_review.py](../../strategies/sentiment_forward_review.py) |
| 评估、时点和存储 | [quant/h3.py](../../quant/h3.py)、[evaluation/runner.py](../../evaluation/runner.py)、[scripts/run_joint_batch.py](../../scripts/run_joint_batch.py)、[scripts/probe_qbot_engine.py](../../scripts/probe_qbot_engine.py)、[store/repo.py](../../store/repo.py)、[store/migrations/](../../store/migrations/)、[quant/coverage.py](../../quant/coverage.py) |
