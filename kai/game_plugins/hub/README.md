# 插件统筹页（hub）

一个网页把 `game_plugins/` 下**所有**插件管起来：**展示 / 启停 / 可操作**。
独立进程，**不做进 kai.py**。

```bash
python hub.py                # → htt[本地路径]
python hub.py --port 9000
python hub.py --list         # 只打印扫到的插件（排障）
```

---

## 一、设计硬要求：可扩展（新增插件**不用改这里的任何一行**）

| 要求 | 实现 |
|---|---|
| **不写死插件列表** | 每次请求都扫 `game_plugins/*/manifest.json`，扫到几个渲染几张卡片。新增插件 = 建目录 + 放 manifest |
| 统一形态 | 约定每个插件必须提供 **`/health`**（探活）与 **`/status`**（状态）。卡片的在线状态与状态面板都靠它 |
| **操作面板按能力动态渲染** | 见下（两条来源，都是数据驱动） |

### 操作面板的两条来源

1. **插件自己声明（首选）**——在 `manifest.json` 里写 `actions`：
   ```json
   "actions": [
     {"id":"command","label":"点歌 / 下命令","path":"/command",
      "params":[{"name":"cmd","label":"歌名或命令","type":"text","required":true,
                 "placeholder":"点歌 晴天"}]}
   ]
   ```
   `params` 支持 `type: text | number | select`（select 用 `options`）、`value`（默认值）、
   `required`。**加一个操作 = 改插件自己的 manifest**，hub 与 index.html 一行都不用动。

2. **按接口能力探测（兜底，供"已完成、不动"的插件用）**——
   插件没声明 `actions` 时，hub 按**接口路径的语义**去探它会不会用（`hub.py` 的 `CAPABILITIES` 表）。
   这张表是"已知**工具接口**"的字典，**不是插件白名单**：新插件只要暴露 `/search`、`/play`
   这类同名接口，就自动获得对应面板。

   ⚠️ **只探只读或"空参无副作用"的接口**（`/search?q=`、`/play?name=`、`/list`、`/status`…）。
   `/stop` `/stopall` `/next` `/pause` `/resume` 这类**有副作用的一律不探**（探测本身就会真的执行）——
   它们要么由插件在 manifest 里声明，要么用通用面板直呼。
   判定口径：**404 = 没这个接口**；**400 也算"有"**（`/search?q=` 返回 `missing_q` 就是这种情况）。

3. **通用面板**（上面两条都没有时）：读取 `/health` `/status`，外加一个"任意接口"直呼框
   （填路径 + 查询串）。所以**任何**插件都能被操作，最差也能直呼。

---

## 二、HTTP 接口（hub 自己）

| 接口 | 说明 |
|---|---|
| `GET /` | 统筹页页面（`index.html`） |
| `GET /api/plugins` | 动态扫到的插件列表 + 实时 `/health` `/status` 探测结果 + 能力 |
| `GET /api/start?id=<插件ID>` | 启停（**复用 `game_manager.py`**，start 带 `--force`） |
| `GET /api/stop?id=<插件ID>` | 同上 |
| `GET /api/action?id=&action=&<参数>` | 按能力的操作转发（转发给插件自己的 HTTP 接口） |
| `GET /api/raw?id=&path=&query=` | 通用面板：直呼插件的任意接口 |
| `GET /api/log?id=` | 看该插件的 `control_api.log` 尾部 |

**插件 ID = 目录名**（与 `game_manager.py list` 的 ID 一致），中英文都行，网页里会自动 URL 编码。

---

## 三、新增一个插件的完整步骤

1. 建目录 `game_plugins/<你的插件>/`
2. 放 `manifest.json`（照抄任一现有插件，改 `name` / `control_port` / `description`）
3. 提供 `entry.js`（照抄，只改里面的 `SCRIPT` 文件名）
4. 你的 Python 服务实现 `GET /health` 与 `GET /status`，其余接口随意
5. 想让统筹页出现"带电按钮"，就在 manifest 里补 `actions`
6. 刷新统筹页 → 卡片自动出现

**不需要**改 `hub.py`、`index.html`、`game_manager.py` 里的任何东西。

---

## 四、与凯主程序的关系（架构约束）

- 插件一律**独立进程**、统一 HTTP 形态、**不修改 kai.py**。
- 凯主程序侧的分工（**判断层、输出层不动**）：
  - **导演层**：直播规划 / 到点提醒 / 监测插件使用情况 / **接收凯的插件申请并调插件 API**
  - **判断层**：决定回不回复
  - **输出层**：人格化生成
- 插件调用流程：用户提问 → 判断层决定回复且需要实时信息 → 凯申请调用插件
  → **导演层调插件 HTTP API** → 结果交回生成流程 → 输出层人格化生成回复。

本统筹页只做**展示 + 启停 + 手操**，不参与上述链路；链路调的是各插件的 `control_port`。
