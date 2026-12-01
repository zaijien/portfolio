# websearch 联网搜索插件（楷插件 #1）

> 状态：v0.3 可用（2026-10-16 实测）
> 定位：独立插件，不修改凯主程序（kai.py）任何代码；安装/接入由用户统一处理。

## 调研结论（2026-10-16，开源库实测）

先调研了开源方案（webscout / duckduckgo-search / agent-web-search-mcp / SearxNG 等），
受控实验结论：
- **webscout**（Apache-2.0）Bing 引擎连续调用不稳定：第 1、2 次命中，**第 3 次开始返回 0 条**；
  DDG 国内直连超时；Brave 被反爬。开源库不迷信，实测说话（对齐经验教训 #4「测量会骗人」）。
- **自写 urllib Bing 解析**连续 3 次全命中，稳定。

=> 最终架构：**主链路 = 自写 Bing（稳定）**；webscout 仅作扩展引擎（brave/yahoo/ddg），
可用则用、失败结构化报错，不拖垮主链路。

## 依赖

```powershell
# 主链路（bing_stable）零依赖，标准库即可
# 扩展引擎才需要：
pip install webscout          # Python >=3.10
```

## 用法

### CLI 单次调用（导演/主程序按需调）

```powershell
# 人类可读（默认 bing 主链路）
python search_api.py "周杰伦 演唱会 2026"

# 结构化输出（喂 LLM）
python search_api.py "今天的热点" --top 5 --json

# 指定扩展引擎
python search_api.py "长沙天气" --engine brave
```

### HTTP 服务（常驻，供 game_manager 探测/导演挂载）

```powershell
python search_api.py --serve --port 8085
```

| 端点 | 说明 |
|---|---|
| `GET /health` | `{"ok":true,"plugin":"websearch"}` 探活 |
| `GET /search?q=关键词&top=5` | 搜索，返回 `{query, engine, ts, total, results[], source}`（中文需 URL 编码） |

### game_manager 规范接入

`manifest.json` 已备案（control_port=8085, default_enabled=false）。入口 `entry.js`（node 包装 python），与杀戮尖塔同一套规范。

## 结果格式（每条）

```json
{"title": "标题", "url": "链接", "summary": "≤150字摘要"}
```

`source` 标识实际来源：`bing_stable`（主链路）/ `brave`/`yahoo`/`ddg`（扩展，需 webscout）。

## 引擎状态（实测）

| engine | 链路 | 国内网络 | 稳定性 |
|---|---|---|---|
| `bing`（默认） | 自写 urllib | ✅ 直连 | ✅ 连续 3 次全命中（实测） |
| `brave` | webscout | ❌ 反爬 | ❌ 实测失败 |
| `yahoo` | webscout | 待测 | 待测 |
| `ddg` | webscout | ❌ 超时 | ❌ 实测超时 |

## 配置

`search_api.py` 顶部配置区：`DEFAULT_TOP`（5）/ `MAX_TOP`（10）/ `SUMMARY_LEN`（150）/ `SERVE_PORT`（8085）/ `TIMEOUT`（8s）。

## 待接入（等用户统一装插件时再定）

- 触发方式：凯判断层如何识别"需要搜索"
- 结果注入：以什么素材标记注入生成层（kai.py 无 [SEARCH|...] 标记）
- 冷却与配额：单直播间频率上限
