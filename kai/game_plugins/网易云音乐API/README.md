# 网易云音乐点歌插件（VIP 原版）

楷直播系统水友点歌工具：弹幕点歌 → 纯后台播放 VIP 原版完整音质。

## 文件说明

| 文件 | 作用 |
|---|---|
| `netease_player.py` | **播放内核**：搜索→拿VIP URL→下载→后台播放；双队列（观众插队/正常队列）。**逻辑不动** |
| `netease_api.py` | **HTTP 层**（game_manager/统筹页/楷主程序都调这一层）：`/health` `/status` `/command` `/queue` `/next` `/pause` `/resume` `/stop` |
| `manifest.json` | 插件声明（`control_port=8084`、`entry`、能力声明 `actions`）—— 统筹页据此自动生成卡片与操作面板 |
| `entry.js` | node 入口（game_manager 规范） |
| `netease_cookie.json` | VIP 登录态 cookie（手机号 [号码已脱敏] 网易云） |
| `get_cookie.py` | cookie 过期后重新获取：启动调试 Edge 登录网页版后运行本脚本抠 cookie |
| `weapi_login.py` | 备用登录：短信验证码 + 加密接口登录（IP 风控时可能 -460） |

## 用法

### 命令行（内核直调，排障用）

```bash
python netease_player.py "点歌 成都"              # 观众点歌（插队最前）
python netease_player.py "点歌 海阔天空" --normal  # 正常播放
python netease_player.py "下一首" / "暂停" / "继续" / "停止" / "队列"
python netease_player.py --status
```

### HTTP（**推荐**：楷主程序与统筹页都走这一层）

```bash
python netease_api.py --serve --port 8084      # 常驻服务（game_manager 用的就是它）
python netease_api.py "点歌 晴天"              # CLI 单次调用，同样透传内核
python netease_api.py --status
```

| 接口 | 说明 |
|---|---|
| `GET /health` | 探活（含播放内核是否加载成功） |
| `GET /command?cmd=点歌%20晴天` | **透传** `handle()`：点歌/下一首/暂停/继续/停止/队列都走这里 |
| `GET /status` | 当前状态 + 队列（正在播 / 观众插队队列 / 正常队列） |
| `GET /queue`、`/next`、`/pause`、`/resume`、`/stop` | 上述文本命令的 REST 别名 |

`Kernel_loaded=false` 的常见原因：不在 Windows 上跑（内核用 `ctypes.windll.winmm` 的 MCI，
非 Windows 无 `ctypes.windll`）。这时 HTTP 层**照常起来**，只是操作会返回"播放内核未加载"。

### 启停

```bash
python ../game_manager.py start 网易云音乐API --force    # 插件 ID = 目录名
python ../game_manager.py stop  网易云音乐API
```

## 接入楷（模块方式）

```python
import netease_player as np
r = np.handle("点歌 晴天", priority=True)   # 观众点歌 → 插队
r = np.handle("播放 晴天", priority=False)  # 正常队列
# r = {ok, action, song, msg, queue, ...}
```

- `priority=True` = 观众点歌（插入优先队列，最前播放）
- `priority=False` = 正常播放（正常 FIFO）
- 播完自动切下一首；切歌/暂停/继续/停止全支持
- 歌曲缓存自动清理（只留最近 5 首），纯后台无声播放

## Cookie 维护

网易云 cookie 一般 30 天+有效，掉了之后：

1. 启动调试 Edge：`msedge.exe --remote-debugging-port=9222 --remote-allow-origins=* --user-data-dir=[本地路径] http[本地路径]`
2. 在窗口里手机号登录（[号码已脱敏]）
3. 运行 `python get_cookie.py` → 自动保存 cookie

## 已知限制

- 网易云无周杰伦版权（腾讯独占），点周杰伦会提示无版权
- 播放需先下载（1~2 秒出声），防盗链不允许直接流播
- 接口登录有 IP 风控（-460），网页版+get_cookie 是最稳通道
