// entry.js — 网易云音乐API 插件入口（game_manager 规范：node entry 启动）
//
// 【启动契约】game_manager.py 只跑 `node entry.js`，**不带任何参数**。
//   所以这里必须**默认进 HTTP 常驻模式**，否则插件会以 CLI 模式跑完即退、端口不监听
//   （2026-10-16 踩过的坑：三个插件 start 后都不 LISTENING，就是这个原因）。
//   端口从同目录 manifest.json 的 control_port 读 —— 保证"声明的端口"就是"真监听的端口"。
//   想手动跑 CLI：`node entry.js 关键词` 或 `python netease_api.py 关键词`，参数会原样透传。
const { spawn } = require('child_process');
const fs = require('fs');
const path = require('path');

const PY = process.env.PYTHON || 'python';
const SCRIPT = path.join(__dirname, 'netease_api.py');
const args = process.argv.slice(2);

function manifestPort() {
  try {
    const m = JSON.parse(fs.readFileSync(path.join(__dirname, 'manifest.json'), 'utf8'));
    const p = parseInt(m.control_port, 10);
    if (p > 0) return p;
  } catch (e) { /* manifest 缺失/坏了 → 交给脚本自己的默认端口 */ }
  return 0;
}

let runArgs = args;
if (args.length === 0) {
  const port = manifestPort();
  runArgs = port ? ['--serve', '--port', String(port)] : ['--serve'];
  console.log('[entry] 无参数 → HTTP 常驻模式 ' + runArgs.join(' '));
} else {
  console.log('[entry] CLI 透传模式 ' + args.join(' '));
}

const child = spawn(PY, [SCRIPT, ...runArgs], { stdio: 'inherit' });
child.on('exit', (code) => process.exit(code || 0));
