# LocalQuant Agent 源码

系统架构、数据链和验证记录见[项目介绍](../LocalQuant-README.md)。

## 配置与启动

将 [`config/.env.example`](config/.env.example) 复制为 `config/.env`，按需填入自己的模型 API Key。本地配置文件已被 Git 忽略。运行参数与数据源的公开配置集中在 [`config/`](config/)。

项目使用 Python 3.11。以下命令从本目录运行。

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt -c requirements.lock
.\.venv\Scripts\python.exe main.py init-db
.\.venv\Scripts\python.exe main.py --help
.\.venv\Scripts\python.exe -m web.server --help
```

联网数据源使用 `requirements-data.txt` 中的可选依赖。完整历史研究、回测档案复算和部分集成测试需要自行准备公开行情、公告及它们的历史时点快照。

| 目录 | 职责 |
| --- | --- |
| `data_layer/`、`store/` | 数据源适配与数据库迁移 |
| `agents/`、`models/`、`combo/` | 专业 Agent、模型接口和证据聚合 |
| `quant/`、`strategies/`、`evaluation/` | 时点控制、策略、模拟成交和评估 |
| `web/`、`scripts/`、`tests/` | 本地工作台、命令行工具和测试 |
