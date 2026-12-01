# 音效库插件（楷插件 #2）

> 状态：v0.1 可用（2026-10-16 实测全绿）
> 定位：独立插件，**只做播放库 + API**，不包含网页面板（面板由项目组另行制作）。
> 不修改凯主程序（kai.py）任何代码；双触发：凯主程序 HTTP API 主动调用 / 人手操面板（待做）调用同一套 API。

## 依赖

```powershell
pip install pygame        # 已装 2.6.1（Python 3.13.13 实测）
```

## 音效素材

把音效文件放入 `sounds/` 目录，支持 `.wav / .mp3 / .ogg / .flac / .m4a`。
**文件名（去扩展名）即音效名**，例如放 `鼓掌.wav` → 调用名 `鼓掌`。

## 用法

### CLI（调试/手动）

```powershell
cd [本地路径]
python sfx_api.py list                  # 列出可用音效
python sfx_api.py play 鼓掌             # 播放一次（阻塞到播完）
python sfx_api.py bgm 背景音乐          # BGM 循环（Ctrl+C 退出）
python sfx_api.py stop 鼓掌             # 停止指定
python sfx_api.py stopall               # 停止全部音效（不含BGM）
python sfx_api.py bgmstop               # 停止 BGM
python sfx_api.py status                # 当前状态
```

### HTTP 服务（常驻，供凯/统筹页调用）

```powershell
python sfx_api.py --serve --port 8086
```

| 端点 | 说明 |
|---|---|
| `GET /health` | 探活 + mixer 状态 + 音效数 |
| `GET /list` | 可用音效列表 |
| `GET /play?name=鼓掌&volume=80` | 播放音效（**叠加**，volume 可选 0-100） |
| `GET /stop?name=鼓掌` | 停止指定音效 |
| `GET /stopall` | 停止全部音效（不含 BGM） |
| `GET /bgm?name=背景音乐` | 播放 BGM（循环） |
| `GET /bgm?action=stop` | 停止 BGM |
| `GET /volume?value=50` | 设主音量（0-100）；不带 value 则查当前 |
| `GET /status` | 当前在播音效 / BGM / 音量 |

## 设计要点

- **多通道叠加**（pygame.mixer，32 通道上限）：BGM 循环不中断，掌声/笑声可同时叠加——直播刚需，实测 `playing:[音效] + bgm:BGM` 并存 ✓
- **音量控制**：主音量统一管理，/play 可单次覆盖
- **独立进程**：不碰 kai.py；game_manager 规范（manifest control_port=8086, default_enabled=false）

## 已验证（2026-10-16）

- 音效扫描/列表 ✓、BGM 循环 ✓、音效叠加播放 ✓、停止/停止全部 ✓、音量调整 ✓、HTTP 全部端点 ✓
- 测试音效已清理，`sounds/` 为空，等你放素材

## 待接入（等装插件时定）

- 触发方式：凯判断层如何识别"要放音效"（同联网搜索，需主程序侧加调用点）
- 统筹网页（项目组另做）对 `/status` 轮询做播放状态展示
