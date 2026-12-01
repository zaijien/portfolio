# 杀戮尖塔2 插件（sts2）— 阶段1：状态面板 + 人工手操

楷的插件 #4。目录名 `sts2` = 插件 ID（`game_manager.py list` 与统筹页里都用它）。
本插件端口 **8091**；上游是 [STS2 AI Agent](http[本地路径]) 的 MOD。

---

## 一、上游契约（**从 MOD 实物抠出来的，不是猜的**）

出处：Steam 创意工坊 `2868840/3796486050/STS2AIAgent.dll`（v0.16.2），
本地路径 `[本地路径]`。

> MOD 自己的原话：
> 中文「本机 HTTP API 始终可用：**GET /health /state ，POST /action**。MCP 打开后才会在
> 同一端口暴露 `/mcp`。**地址以本页复制为准，不要写死 8080 或 8765**。」
> 英文 "The local HTTP API is always available: GET /health and /state, POST /action.
> /mcp appears on the same port only after MCP is turned on. Copy the address from this
> page instead of hardcoding 8080 or 8765."

| 接口 | 说明 |
|---|---|
| `GET /health` | 便宜、随时可调。字段：`service, mod_version, protocol_version, game_version, status, api_host, api_port, process_id, instance_role, mcp_enabled, mcp_url, play_running, play_phase, stop_kind, session_requests, companion_*` |
| `GET /state` | **原始**载荷。MOD 文档口径："roughly 4,000-9,500 tokens"，且**在游戏线程上重建** |
| `POST /action` | 请求体：`{action, card_index, target_index, option_index, x, y, tool, reason, raw_state}`；响应：`{action, status, stable, previous, state}`；出错：`{error:{code, message, details:{field, submitted, valid_field, valid_indices, locked, available_actions}, retryable, status_code}}` |

**动作名绝不硬编码。** MOD 的 skill 原文：「Only invoke actions that are present in
`available_actions`.」动作目录随屏幕变（战斗/地图/商店/事件/选牌…），由 `/state` 动态给出。
所以本插件只做**透传**：调用方给名字，插件负责发出去并把错误原样带回。
**也不做中文映射**（"下一首/暂停"式映射表就是"猜契约"）。

---

## 二、端口是运行时挑的 —— 本插件怎么找它

DLL 里："Unable to bind a loopback HTTP port **starting at** {0}, including dynamically
selected ports." → 从起始端口往上找第一个能用的。

**实测吻合**：2026-10-16 那台机器上 kai(8080/8081) + 插件(8082–8087) 全占着 →
它落到了 **8088**；而 MOD 的示例配置里写的是 8080。**所以端口逐次会话可能不同，写死必错。**

本插件的做法（`upstream.py`）：

1. `mc_config.json` 的 `upstream_base` 若**人工填了** → 用它（最高优先）
2. 否则**从 8080 往上扫 60 个端口**，用 `/health` 的指纹自证身份
   （判据：有 `api_port`，或有 `service`+`play_running` —— **不依赖 `service` 的具体取值**）
3. 命中后缓存 30s；连不上就重扫
4. **跳过自己的端口**（读同目录 `manifest.json` 的 `control_port`）
   —— 否则桥接会自己探自己，还会在客户端提前断开时往 `control_api.log` 吐 BrokenPipe traceback，
   而那个文件正是统筹页「日志」面板读的东西

`/health` 自带 `api_host` / `api_port`，**它会自己报告地址**，所以人工填也能校准。

---

## 三、`/health` 与 `/status` 的分工（别弄混）

| 接口 | 什么时候返回什么 | 依据 |
|---|---|---|
| `/health` | **插件进程活着**就 200。游戏没开、MOD 没起，**也必须是 200** | `hub.py` 的 `probe()`：`/health` 拿得到 = online。非 200 会被判"离线"→ 整块操作面板被禁 |
| `/status` | 只读**便宜的** `/health`，报 "MOD 在不在 / 什么阶段"。找不到时**照常 200**，`waiting=true` + `note` | 统筹页每几秒轮询一次；拿 `/state` 当轮询源等于每隔几秒往游戏线程砸一份几万字的快照 |

所以：**`/status` 永不拉 `/state`**；完整状态由面板的「读当前状态」按钮按需拉。

游戏没开时的口径（决策者要求）——**"等待中"**，不是报错：

```json
{"ok": false, "waiting": true,
 "error": "等待中：扫了 8080..8139 都没找到 MOD 服务",
 "hint": "游戏没开 / 没带 Mod 启动。开了之后面板会自动认出它"}
```

---

## 四、本插件自己的接口

| 接口 | 说明 |
|---|---|
| `/health` `/status` | 契约（见上） |
| `/state` | 读原始状态，统一信封 `{"ok":true,"state":{…}}` |
| `/act?action=&card_index=&target_index=&option_index=&reason=` | **唯一动作出口**，动作名透传 |
| `/play?card_index=&target_index=` | `act` 的快捷方式（`play_card`） |
| `/end_turn` | `act` 的快捷方式 |

参数缺失一律 **400**（有效信号：统筹页的能力探测把"400 也算有这个接口"，只有 404 才是"没这接口"；
不过本插件在 manifest 里声明了 `actions`，hub 会**完全跳过探测**，不会误触发副作用接口）。

---

## 五、文件

| 文件 | 职责 | 要改吗 |
|---|---|---|
| `manifest.json` | 清单 + 4 个面板动作（state / play_card / end_turn / act） | 不用 |
| `entry.js` | 入口，无参进 HTTP 常驻，端口读 manifest | 不用 |
| `mc_config.json` | `upstream_base`（**默认留空 = 自动扫端口**）、`upstream_timeout` | 一般不用 |
| `bridge.py` | 契约 + 动作转发 | 不用 |
| `upstream.py` | 上游适配层（契约出处与踩坑都写在文件头） | 不用 |
| `control_api.log` | 运行日志（`game_manager` 把 stdout/stderr redirect 到这） | 自动生成 |

---

## 六、跑起来

```bash
python bridge.py --selftest          # 离线自检，不连上游
python bridge.py --serve --port 8091 # 手动起 HTTP

python game_manager.py list
python game_manager.py start sts2    # 面板按钮等价于 start + --force
python game_manager.py stop  sts2
python game_manager.py config sts2   # 看配置（键名含 api_key/secret/_token 自动打码）
```

统筹页 `htt[本地路径]` 会自动扫出卡片，**不用改 `hub.py` / `index.html` /
`game_manager.py` 一行**。

**游戏那边的启动顺序**（MOD 的 README）：Steam → **带 Mod 启动** → 接受不受信任提示 →
完全退出再开 → 在 Mods 里打开 **STS2 AI Agent** → 再重启一次 → 按 **F8**。

---

## 七、阶段划分

| 阶段 | 内容 | 动 kai.py 吗 |
|---|---|---|
| **1（当前）** | 插件目录 + 状态面板 + 人工手操 | 不动 |
| 2 | 自动游玩 / 模型接入 | 不动（见下，**大概率不需要我们写决策层**） |
| 3 | 直播联动：楷能感知这局 / 弹幕参与 | **要**（`_EP1_PLUGIN_TARGETS` + 判断层 prompt 的 target 闭集 + `_plugin_calls_from_plan` 加分支） |

阶段1 的能力边界：**观众在弹幕里指挥出牌，楷现在完全不知道有这局游戏。**

### 阶段2 的重要发现：MOD **自带**决策层

`%APPDATA%\STS2AIAgent\settings.json` 里就有端点/模型配置（`endpoints` / `models` /
`conversationModelId` / `hotkey` / `mcpEnabled` / `mcpPort`…），MOD 的 UI 也有
「端点」「模型」「角色绑定」页，README 第 6 步就是"填模型网址、模型名字、Key"。

**所以"决策层用 GLM"大概率是：把 MOD 的「端点」指向智谱的 OpenAI 兼容端点 + 填模型名，
它自己就会自动游玩 —— 不需要我们在插件里再写一个决策循环，也不需要把 key 给插件。**

`mcpEnabled` 打开后，同一端口会多一个 `/mcp`（streamable HTTP），工具面比 REST 更省：
`get_game_state` 返回的**紧凑视图**比原始 `/state` 小一个数量级。REST 只有"原始大载荷"，
这是阶段1 只用 REST 的代价。

### 阶段3 的硬规则（决策者的口味："抽风可以但菜不行"）

**棋力与台词必须分家。** 决策要么用严格工具调用 schema，要么拿 `available_actions` 当
白名单；模型给的招不合法 → 走代码兜底，**绝不把非法指令发给游戏**。台词是第二个、
不承担正确性的输出。这样"抽风"最多体现在嘴上，不会表现在牌上。

---

## 八、让本地 llama 进「Jev 执行层」：`jev_shim.py`

mod 的双层决策是 **Jev 操作 + LLM 规划**。Jev 在 mod 里是
**TypeSafe System One**（`http[本地路径]`，模型 `jev-latest`，
另有置信度阈值 `0.35` 低于则回退给 LLM、默认 90 秒超时）。

| 槽位 | 路径 | 本地 llama 能否直接进 |
|---|---|---|
| 端点 / 模型（对话 / **游玩模型**） | `/chat/completions`（DLL 里确认） | ✅ **原生就行，零改造** |
| Jev 执行层 | `/v1/systemone`（专有，另有 `/v1/models`） | ❌ 路径对不上 |

**做法：不改 mod 的 DLL，加一层垫片。** 因为 `jevBaseUrl` 本来就开放可配 ——
零改动、可回退、**不会被 Steam 创意工坊更新冲掉**（改 DLL 会被覆盖）。
license 是 AGPLv3，改是允许的，但没必要。

```bash
# 转发到本地 llama（Ollama 默认 11434；llama.cpp 的 llama-server 自己填端口）
python jev_shim.py --port 8770 --upstream htt[本地路径] --model 你的模型名

# 只想先看 mod 发什么（不转发）
python jev_shim.py --port 8770 --dry-run
```

然后把 mod 的 **F8 →「Jev 执行层」**：
`Base URL` = `htt[本地路径]`，`API Key` 填**任意非空值**
（mod 会检查"未配置 Jev API Key"，空值直接不给用），模型名保持 `jev-latest` 即可
（垫片会把它改写成 `--model` 给的真实名字）。

**它做三件事**：对 mod 冒充 `/v1/systemone` + `/v1/models`；把请求转发到你的 OpenAI 兼容端点
（自动避免 `/v1/v1/...` 重复）；**两个方向全部落盘** `jev_shim_log.jsonl`。

**⚠️ 未确认的地方（重要）**：Jev 的**响应**形状我没有确认 ——
DLL 里只有类型名（`JevResponse` / `JevAnswer` / `JevDecision` / `JevUsage` / `SystemOnePath`），
而 .NET 反序列化用的是元数据名、不是字符串字面量，静态挖不到；你机器上又只有 .NET **运行时**
没有 SDK，装不了反编译工具。所以**第一次运行拿到的是证据，不是"应该能跑"**：

- 通了 → 直接就能用；
- mod 报错 → `jev_shim_log.jsonl` 里有它的原始请求 + 我们回的东西，缺什么一眼可见。

**建议的顺序：先做零成本的单层验证**（把 llama 填进「游玩模型」跑一局）。
理由：那个人口是原生支持的，而且它顺带验证了**llama 的 tool calling 能不能过 mod 的检测**
（mod 里有 `ProbeToolCallingAsync` / `LlmToolProbeUnsupportedException`，
不会调工具的模型会被它自己拒掉）。**如果这一步过不了，Jev 垫片做得再对也没用** ——
执行层同样要求可靠的工具调用。

