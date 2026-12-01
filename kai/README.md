# 楷 · AI 直播 Agent 源码

架构、Prompt 工程和验证结果见[项目介绍](../Kai-README.md)。完整开发过程见[开发日志公开版](docs/楷开发日志.txt)。

## 配置与启动

在源码目录运行 `python -m pip install Flask requests`，然后运行 `python platform/app.py`。打开 `http://127.0.0.1:8090/`，进入「配置」页填写模型端点、API Key、语音、OBS 和 B 站直播配置。人格、应答规则、主播语音与主动接话等提示词可在同一页编辑和恢复默认。提示词中已有的模板变量需要保留。

保存后重启相关进程。自定义值写入本机 `config/local.json`，该文件已加入 Git 忽略规则。控制台只显示凭据的配置状态。需要从命令行部署时，可直接设置 [环境变量模板中的名称](.env.example)。连接类环境变量优先于控制台设置。

桌面语音、热键、OBS 与进程管理路径以 Windows 为目标。各运行模块需要安装其依赖，弹幕接入依赖 [blivedm](https://github.com/xfgryujk/blivedm)。模型文件和 OBS 配置由运行环境提供。先启动 `server.py`，再按需要启动应答、弹幕、向量服务与插件。

| 入口 | 职责 |
| --- | --- |
| `server.py` | 本地 SQLite、互动记录、上下文服务 |
| `danmu.py` | B 站直播事件接入 |
| `kai.py` | 实时应答、语音合成、OBS 字幕与后台任务 |
| `vector_server.py` | 向量记忆写入与检索 |
| `look.py` | 主播触发的视觉与语音输入 |
| `platform/app.py`、`game_plugins/` | 本地管理面板及独立插件进程 |

公开版保留业务源码。运行产生的数据库、聊天记录、账号会话、模型文件、浏览器配置、备份和本地凭据不在仓库中。
