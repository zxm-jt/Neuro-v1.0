// 启动器若用 start /b 且没有重定向，stdout 管道可能已关闭；
// 任何 console.log 都会抛 EPIPE 并让主进程直接崩。吞掉写错误。
process.stdout.on('error', function () {});
process.stderr.on('error', function () {});

// ============================================================================
// main.js —— Electron 主进程（桌宠本体）
// ============================================================================
//
// 【这个文件是干什么的】
// 主进程只做五件事，一件都不该多：
//   1. 找到 Python 解释器，把后端（FastAPI，127.0.0.1:6006）拉起来并看住它
//   2. 开一个透明置顶、鼠标穿透的窗口，把 index.html 装进去
//   3. 注册全局快捷键（打断、文本输入、退出、配置）
//   4. 处理退出：道别 → 总结记忆 → 等渲染进程回报 → 才真正退出
//   5. 提供几个 IPC：配置读写、截图、窗口控制
//
// 【目录导航 —— 改之前先看这一段，别满文件乱翻】
//   §0  常量与路径
//   §1  诊断日志
//   §2  便携模式（userData 重定向）
//   §3  Python 解释器解析链
//   §4  后端进程：拉起 / 就绪等待 / 看门狗
//   §5  Chromium 开关
//   §6  配置文件
//   §7  Live2D 模型路径自动更新
//   §8  窗口创建
//   §9  启动流程与快捷键
//   §10 退出流程（道别 → 总结 → 真正退出）
//   §11 IPC 处理器
//   §12 生命周期与信号
//
// 【本文件的硬约定 —— 改之前先读，避免再踩一遍】
//   A. _diagLog 必须定义在【文件最顶部】。setupPortableMode() 在模块加载时
//      就会用它，放后面会撞 const 的暂时性死区 →
//      "Cannot access '_diagLog' before initialization"。
//   B. 【不要】再加"输入代理窗"。曾经为了抓鼠标事件开过一个小窗盖在人物身上，
//      结果：代理窗自己也不穿透 → 它盖住的区域主窗更收不到鼠标 → 人物直接拖不动。
//      现在用的是 model-interaction.js 里 PIXI 的 mousedown/mousemove/mouseover。
//   C. 后端【不能】用 stdio:'inherit'：那样拿不到子进程流，就没法把输出落盘到
//      backend.log。必须 pipe，然后自己分发（写控制台 + 写文件）。
//   D. 两个流（stdout / stderr）必须用【各自独立】的 TextDecoder。
//      共用一个实例时，stderr 的残字节会污染 stdout 的解码 → 偶发乱码。
//   E. 退出流程只能有一条路：_quitting 标志 + memory-flushed 回报。
//      曾经同时存在 flushMemoryBeforeQuit 和 farewellAndQuit 两套，
//      各自带一个 _allowQuit 标志互相打架 → 窗口关不掉、进程残留。
//      现在两套都保留（语义不同：前者不道别、后者道别），
//      但【共用】同一组状态变量，不再各写各的。
//
// ============================================================================

// 【2026-11-07】原这里解构了 desktopCapturer，是"按需识图"时代
// 给渲染进程截屏用的（ipcMain.handle('take-screenshot')）。
// 那条链路已删除，抓帧改由 js/vision-pump.js 自己 require electron 取 desktopCapturer，
// 所以主进程这边不再需要它。
const { app, BrowserWindow, ipcMain, screen, globalShortcut, dialog } = require('electron')
const path = require('path')
const fs = require('fs')
const net = require('net')
const { spawn } = require('child_process')
// 桌面控制（鼠标/键盘）：参数校验 + PowerShell 命令生成都在这一份模块里，
// 前端 command-router.js 与这里共用同一套白名单/schema，避免两边漂移。
const CommandRouter = require('./js/command-router.js')
// 【粉色意图光标】Neuro 的操作开关 + 用户活动仲裁（白色鼠标最高优先级）。
// 单独的模块，避免 main.js 继续膨胀；界面层在 js/pink-cursor.js。
const { AgentCursor } = require('./js/agent-cursor.js')
const agentCursor = new AgentCursor({ log: function (s) { _diagLog(s) } })
// 【2026-12-12】粉色光标伺服/overlay 已退役：Neuro 直接驱动真实白鼠标。
// 保留 agent-cursor.js 作总开关 + 用户活动仲裁（shouldYield）。
// 【无光标输入】Cursorless 保留供回退（当前 CURSORLESS_ENABLED=false）。
const Cursorless = require('./js/cursorless-input.js')
// 【连续注视】主进程常驻抓帧器。desktopCapturer 只在主进程可用，
// 所以它必须从这里启动；之前这个文件从未 require 过它，
// vision-pump.js 写好了却是个孤儿模块 —— 视觉因此只能靠"提示词→截屏"。
const { VisionFramePump } = require('./js/vision-pump.js')
// 【可见后台】对话 + 后端日志窗口。对屏幕捕获隐身，避免视觉把日志念出来。
const { ChatMonitor } = require('./js/chat-monitor.js')
let chatMonitor = null
// 【2026-11-07 聊天房】独立壁纸风聊天窗口：启动同步打开、可关闭、带时钟。
// 与 ChatMonitor（后台）是两个不同的窗口。
const { ChatRoom } = require('./js/chatroom.js')
let chatRoom = null

// ============================================================================
// §0  常量与路径
// ============================================================================

const BACKEND_PORT = 6006            // 后端固定端口（前端所有 http/ws 都指它）
const BACKEND_HOST = '127.0.0.1'

// 作用：拿到应用根目录。
// 【为什么要做成函数而不是模块级常量】
//   模块加载时就调 app.getAppPath()，一旦这个 Electron 进程不是"主进程"
//   （例如环境里误设了 ELECTRON_RUN_AS_NODE=1，electron 会退化成普通 node，
//    此时 require('electron').app 是 undefined），整个文件会在【加载阶段】抛
//   "Cannot read properties of undefined (reading 'getAppPath')" → 桌宠根本起不来，
//   而且报错信息完全指不到真因。
//   改成惰性求值后，这种情况下只是"路径取不到"，其余逻辑仍能走到能报错的地方。
let _appPathCache = null;
function appPath() {
    if (_appPathCache === null) {
        try { _appPathCache = app.getAppPath(); } catch (e) { _appPathCache = process.cwd(); }
    }
    return _appPathCache;
}
const CONFIG_PATH = () => path.join(appPath(), 'config.json');
const DEFAULT_CONFIG_PATH = () => path.join(appPath(), 'default_config.json');
const QUIT_FLAG_FILE = () => path.join(appPath(), '.quit_request');

// 后端进程句柄：只有【本进程拉起的后端】才会被记在这里，退出时一并杀掉。
// 若后端是 start_neuro.bat 启动的，这里是 null —— 不归我们管，也就不该杀。
let backendProcess = null
let _lastBackendSpawnAt = 0   // 后端最近一次 spawn 的时刻（启动宽限期用）

// 退出流程状态（三处共用，见硬约定 E）
let _quitting = false        // 是否正在走"总结后退出"流程
let _quitTimer = null        // 兜底超时，避免总结卡死导致退不出去
let _allowQuit = false       // 总结完成后的放行标志，让 before-quit 真正放行

// 供退出流程使用的窗口引用
let mainWindowRef = null

// ============================================================================
// Electron 的 app.exit() 不触发 will-quit / before-quit，所以所有硬退出点
// 统一走这里。
// 【2026-11-21 CPU/孤儿进程修复】旧版 hardExit 直接 app.exit()，而 app.exit()
// 不触发 will-quit → 挂在 will-quit 上的 killBackendIfOwned() 根本不执行，
// 后端（含它拉的脑桥孙进程）变成孤儿，一直烧 CPU。现在 hardExit 先同步
// 杀后端进程树，再退出 —— 无论用户从哪条路退出，Python 都不会残留。
// ============================================================================
function hardExit(code) {
    try { killBackendIfOwned() } catch (e) { /* 杀后端失败不阻断退出 */ }
    try { app.exit(code) } catch (e) { /* 忽略 */ }
}

// ============================================================================
// §1  诊断日志
// ============================================================================
// 【两路日志】控制台只显示对话；模式/故障记录 → logs/backend_diag.log（与后端共用）。
// 【必须定义在文件最顶部】setupPortableMode() 在模块加载时就会用到它，
// 放在后面会撞 const 的暂时性死区（TDZ）→ "Cannot access '_diagLog' before initialization"。
const _diagLog = (...args) => {
    try {
        const f = path.join(__dirname, 'logs', 'backend_diag.log');
        fs.mkdirSync(path.dirname(f), { recursive: true });
        fs.appendFileSync(f, '[' + new Date().toTimeString().slice(0, 8) + '] [main] ' + args.join(' ') + '\n');
    } catch (e) { /* 诊断日志失败不影响运行 */ }
};

// ============================================================================
// §1-A 退出播报（显性输出：控制台可见 + 落盘）
// 【作用】把桌面 close Neuro.bat 的分阶段输出复刻进控制台窗口，并把每次
//   退出时「她记住了什么」写进 logs/exit_summary.txt。
// 【为什么必须落盘】桌宠退出时控制台窗口会一起销毁，用户来不及看；
//   落盘后下次启动会把上次报告回显到 SYSTEM LOG，随时可查。
// ============================================================================
const EXIT_SUMMARY_FILE = () => path.join(__dirname, 'logs', 'exit_summary.txt');
const _exitLines = [];               // 本进程累积（含上次回显），供两个窗口显示
let _exitReportStarted = false;      // 一次退出只打一次报告头
let _exitReportFrom = 0;             // 本次报告在 _exitLines 里的起始下标

// 作用：写一行退出播报（控制台可见 + 追加落盘 + stdout 留痕）。
function _exitSay(line) {
    const text = '[' + new Date().toTimeString().slice(0, 8) + '] [EXIT] ' + String(line);
    _exitLines.push(text);
    if (_exitLines.length > 120) _exitLines.shift();
    console.log(text);
    try {
        const f = EXIT_SUMMARY_FILE();
        fs.mkdirSync(path.dirname(f), { recursive: true });
        fs.appendFileSync(f, text + '\n', 'utf8');
    } catch (e) { /* 落盘失败不影响退出 */ }
}

// 作用：开一段新退出报告（分隔标记，供下次启动回显时定位）。
function _exitBegin() {
    if (_exitReportStarted) return;
    _exitReportStarted = true;
    _exitReportFrom = _exitLines.length;   // 本次报告从这里开始（不含上次回显）
    _exitSay('========== 桌宠退出 · 记忆总结并关闭 ==========');
}

// 作用：启动时把上一次退出报告回显到控制台（供用户查看"存了哪些印象"）。
// 注意：这是【给 cmd 看的审计记录】，不会被注入模型、不会成为下次开场话题。
function _loadLastExitReport() {
    try {
        const f = EXIT_SUMMARY_FILE();
        if (!fs.existsSync(f)) return;
        const all = fs.readFileSync(f, 'utf8').split(/\r?\n/).filter(Boolean);
        let start = 0;
        for (let i = all.length - 1; i >= 0; i--) {
            if (all[i].indexOf('桌宠退出') >= 0) { start = i; break; }
        }
        _exitLines.push('---------- 上次退出时的记录 ----------');
        for (const l of all.slice(start)) {
            if (_exitLines.length < 120) _exitLines.push(l);
        }
    } catch (e) { /* 忽略 */ }
}
_loadLastExitReport();

// ============================================================================
// §2  便携模式（userData 重定向）
// ============================================================================
//
// 【要解决什么问题】Electron 默认把用户数据（localStorage / cache / IndexedDB）
// 写进 %APPDATA%\<appName>。整个文件夹拷到移动硬盘、换机器直接跑时，
// 那些数据【不会】跟着走，而且会在每一台新电脑上各写一份 ——
// 配置、窗口状态、登录态全部不随身。
//
// 【做法（escrcpy 同款）】在任何 store/窗口创建之前，把 userData 重定向到
// 程序目录下的 userData\。两条触发路径：
//   1) 环境变量 PORTABLE_EXECUTABLE_DIR（electron-builder portable 包装器注入）
//   2) 程序目录里放一个名为 portable 的标记文件
//      （本机 D 盘开发环境【没有】这个文件，行为不变）
//
// 【为什么必须在 app.whenReady 之前】userData 路径在首次被读取时定型，
// 之后 setPath 无效。
function setupPortableMode() {
    try {
        const portableDir = process.env.PORTABLE_EXECUTABLE_DIR || null;
        const marker = path.join(app.getAppPath(), 'portable');
        const isPortable = !!portableDir || fs.existsSync(marker);
        if (!isPortable) return null;
        const root = portableDir || app.getAppPath();
        const ud = path.join(root, 'userData');
        app.setPath('userData', ud);
        _diagLog('[portable] 便携模式生效，userData →', ud);
        return ud;
    } catch (e) {
        _diagLog('[portable] 便携模式设置失败（不影响启动）:', e && e.message);
        return null;
    }
}
const _portableUserData = setupPortableMode();

// ============================================================================
// §3  Python 解释器解析链
// ============================================================================
//
// 【原来的问题】后端解释器路径写死在本机 venv：
//   某个本机虚拟环境的 python.exe
// 整个文件夹拷到别的机器上，这个路径不存在 → 后端起不来 → 没有语音识别/LLM/TTS。
//
// 【解析顺序】从具体到通用，第一个【存在且能 import 依赖】的胜出：
//   1) 环境变量 NEURO_VENV（手动指定，最高优先）
//   2) 程序目录下的 python\python.exe（把便携版 Python 放在盘里随身带）
//   3) 本机 venv（家里这台开发机；在 PATH 之前，原因见下）
//   4) PATH 上的 python / python3（别的机器装了 Python 就能用）
//
// 【为什么要依赖自检】只判断"文件存在"不够：Windows 上的 Microsoft Store
// 占位 stub【存在、能跑、但没有任何依赖】，不验证就会静默选错 → 后端起不来。
// 每个候选都要真跑一次 `import fastapi, numpy`（后端模块级硬依赖），过了才算数。
// 自检在启动时只跑一次，冷导入约 1~3 秒。
//
// 全部落选 → 返回 null，调用方打一条人能看懂的提示。
function resolvePython() {
    const env = process.env.NEURO_VENV;
    const candidates = [];
    if (env) candidates.push({ path: env, why: 'NEURO_VENV 环境变量' });
    candidates.push(
        { path: path.join(app.getAppPath(), 'python', 'python.exe'), why: '盘内自带 Python' },
        { path: path.join(app.getAppPath(), 'python', 'Scripts', 'python.exe'), why: '盘内自带 Python(Scripts)' },
        { path: path.join(app.getAppPath(), 'py', 'python.exe'), why: '盘内 py 目录' },
    );
    // 可选：本机 venv 请通过环境变量 NEURO_VENV 指定
    // PATH 上的 python / python3（where 命令解析）
    for (const name of ['python', 'python3']) {
        try {
            const r = require('child_process').spawnSync('where', [name], { windowsHide: true });
            if (r.status === 0 && r.stdout) {
                const first = r.stdout.toString('utf8').split(/\r?\n/)[0].trim();
                if (first) candidates.push({ path: first, why: `PATH 上的 ${name}` });
            }
        } catch (e) { /* where 不存在就算了 */ }
    }

    // 逐个验证：存在 + 能 import fastapi/numpy
    const { spawnSync } = require('child_process');
    const tried = [];
    let firstExisting = null;
    for (const c of candidates) {
        if (!c.path || !fs.existsSync(c.path)) { tried.push(`${c.path} (${c.why}) → 不存在`); continue; }
        if (!firstExisting) firstExisting = c;
        let ok = false;
        try {
            const t = spawnSync(c.path, ['-c', 'import fastapi, numpy'], {
                timeout: 20000, windowsHide: true,
            });
            ok = t.status === 0;
            if (!ok) {
                const err = (t.stderr || t.stdout || Buffer.alloc(0)).toString('utf8').split('\n')[0];
                tried.push(`${c.path} (${c.why}) → 缺依赖: ${err.slice(0, 80)}`);
            }
        } catch (e) {
            tried.push(`${c.path} (${c.why}) → 自检异常: ${e.message}`);
        }
        if (ok) {
            _diagLog(`[python] 选中: ${c.path} (${c.why}, 依赖自检通过)`);
            return c.path;
        }
    }
    // 没有全过自检的：把第一个真实存在的还回去，让后端自己的 ImportError
    // 把缺什么说清楚，比一句"找不到 python"有用得多。
    if (firstExisting) {
        console.warn('[python] 警告：没有候选通过依赖自检，仍尝试:', firstExisting.path);
        for (const t of tried) console.warn('  [python] ' + t);
        return firstExisting.path;
    }
    for (const t of tried) console.warn('  [python] ' + t);
    return null;
}

// ============================================================================
// §4  后端进程：拉起 / 就绪等待 / 看门狗
// ============================================================================

// 后端进程：由桌宠本体托管，后台隐藏运行（不额外弹黑窗口）。
//
// 窗口可见性说明：用户明确要求「不需要这个窗口」。所以这里用
// windowsHide:true + stdio:'pipe'，把后端所有输出**实时写进日志文件**，
// 想看「自己说了什么 / 被修正成什么」时双击桌面的「查看对话日志.bat」即可。
// 后端挂了不要紧：下面的看门狗每 5 秒探一次 6006，死了自动重拉。
// 【本地小脑保活】启动时确保 Ollama 在跑。
// 探测失败不阻塞、不抛错：没有 Ollama 时后端会自动回落云端，功能不受影响，
// 只是判句/纠错会去挤上游那一个单飞名额。
function ensureOllama() {
    const done = (up) => {
        if (up) { console.log('[main] 本地小脑在线（11434）'); return; }
        // 候选：配置里的绝对路径 → 这台机器上的实际安装位置 → PATH 里的 ollama
        const cands = [];
        try {
            const cfg = JSON.parse(fs.readFileSync(path.join(__dirname, 'config.json'), 'utf8'));
            const exeCfg = cfg.brain && cfg.brain.local && cfg.brain.local.ollama_exe;
            if (exeCfg) cands.push(exeCfg);
        } catch (e) { /* 配置读不了就只靠剩下的候选 */ }
        cands.push('ollama');
        // 绝对路径先筛存在性；'ollama' 交给 PATH 解析
        const exe = cands.find((c) => c === 'ollama' || fs.existsSync(c));
        if (!exe) { console.log('[main] 找不到 ollama 可执行文件，判句走云端'); return; }
        let child;
        try {
            child = spawn(exe, ['serve'], { detached: true, stdio: 'ignore', windowsHide: true });
        } catch (e) {
            console.log('[main] 拉起 Ollama 失败（后端会回落云端判句）:', e.message);
            return;
        }
        child.on('error', (e) => {
            console.log('[main] 拉起 Ollama 失败（后端会回落云端判句）:', e.message);
        });
        child.unref();
        console.log('[main] 已在后台拉起 Ollama（本地小脑）:', exe);
    };
    // 用 TCP 探测端口：比发 HTTP 更轻，没有监听会立刻 ECONNREFUSED
    const sock = net.connect({ port: 11434, host: '127.0.0.1' });
    let settled = false;
    const finish = (up) => {
        if (settled) return;
        settled = true;
        try { sock.destroy(); } catch (e) { /* 已断开 */ }
        done(up);
    };
    sock.setTimeout(700);
    sock.once('connect', () => finish(true));
    sock.once('timeout', () => finish(false));
    sock.once('error', () => finish(false));
}

// ==========================================================
// 【2026-12-13 本地克隆 TTS —— ensureLocalTTS】
// OpenVoice V2（local-tts，端口 6009）：她的克隆音色本地合成，
// 链路 local > fish > azure > 沉默。6009 没人监听时 detached 拉起，
// 冷加载 ~11~23s，后端 _local_tts_ready 有健康缓存，没就绪就静默
// 降级 fish/azure，就绪后自动切回本地声。
// ==========================================================
function ensureLocalTTS() {
    const done = (up) => {
        if (up) { console.log('[main] 本地克隆 TTS 在线（6009）'); return; }
        const pyExe = path.join(app.getAppPath(), 'local-tts', 'OpenVoice-core', '.venv', 'Scripts', 'python.exe');
        const script = path.join(app.getAppPath(), 'local-tts', 'server.py');
        const cwd = path.join(app.getAppPath(), 'local-tts');
        if (!fs.existsSync(pyExe) || !fs.existsSync(script)) {
            console.log('[main] 本地 TTS 工程缺失（local-tts），跳过'); return;
        }
        let child;
        try {
            child = spawn(pyExe, [script], {
                detached: true, stdio: 'ignore', windowsHide: true, cwd,
                env: Object.assign({}, process.env, {
                    HF_HUB_OFFLINE: '1', TRANSFORMERS_OFFLINE: '1',
                    NLTK_DATA: path.join(app.getAppPath(), 'local-tts', 'nltk_data'),
                }),
            });
        } catch (e) {
            console.log('[main] 拉起本地 TTS 失败（后端回落 fish/azure）:', e.message);
            return;
        }
        child.on('error', (e) => {
            console.log('[main] 拉起本地 TTS 失败（后端回落 fish/azure）:', e.message);
        });
        child.unref();
        console.log('[main] 已在后台拉起本地克隆 TTS（冷加载 ~20s）:', pyExe);
    };
    const sock = net.connect({ port: 6009, host: '127.0.0.1' });
    let settled = false;
    const finish = (up) => {
        if (settled) return;
        settled = true;
        try { sock.destroy(); } catch (e) { /* 已断开 */ }
        done(up);
    };
    sock.setTimeout(700);
    sock.once('connect', () => finish(true));
    sock.once('timeout', () => finish(false));
    sock.once('error', () => finish(false));
}

function spawnBackend() {
    // 【2026-11-14 修 —— 端口 10048 崩溃循环】
    // 现场：后端因端口被占 bind 失败立刻退出(code=3) → watchdog 3 秒后重拉 →
    // 旧进程还没释放 6006（TIME_WAIT / 僵尸）→ 新进程又 10048 → 无限循环，
    // 日志里 22:02-22:03 每 2~3 秒一条 Errno 10048 就是这么来的。
    // 修复：spawn 前先把本进程持有的旧后端彻底杀掉并等它退出，保证同一时刻
    // 只有一个后端进程在抢 6006，不撞车。
    if (backendProcess && !backendProcess.killed) {
        try { backendProcess.kill(); } catch (e) { /* 旧进程可能已死 */ }
    }
    backendProcess = null
    _lastBackendSpawnAt = Date.now()
    // 便携化：解释器按解析链找，找不到时给人看得懂的提示（而不是 spawn 一个
    // 不存在的路径，报一个 ENOENT 就没了下文）。
    const venv = resolvePython();
    if (!venv) {
        const msg = '[main] 找不到 Python 解释器！后端无法启动。\n'
            + '  解决办法（任一即可）：\n'
            + '  1) 设置环境变量 NEURO_VENV 指向一个 Python 3.10+ 的 python.exe\n'
            + '  2) 在程序目录下放 python\\python.exe（便携 Python）\n'
            + '  3) 装一个系统 Python 并确保 PATH 里有它\n'
            + '  依赖需求见 backend\\requirements.txt（fastapi/numpy/faster-whisper）';
        console.error(msg);
        try {
            const logPath = path.join(app.getAppPath(), 'backend', 'backend.log');
            fs.appendFileSync(logPath, msg + '\n');
        } catch (e) { /* 日志写不了就算了 */ }
        return null;
    }
    // 【本地小脑保活 · 2026-12-12】
    // 为什么放在这里：后端一起来就会调 brain_router.alive() 决定
    // 「说完判定 / ASR 纠错 / 向量记忆」走本地还是云端。Ollama 没在跑时
    // 它一路静默回落云端 —— 而云端有 concurrency:1 的单飞闸，判定请求
    // 会和主对话抢名额，反而更慢。用户问过「本地小模型到底有没有起作用」，
    // 实测答案就是：从来没起过，因为 ollama serve 没人拉起（首轮冷加载 2.4s，
    // 之后 97~123ms 出结论）。所以启动时顺手把它带起来。
    // detached + unref：关掉桌宠不要把 Ollama 一起带走，否则每次重开都要
    // 重新冷加载模型权重（1.5b 约 2.4 秒，全花在第一次判句上）。
    ensureOllama();
    ensureLocalTTS();
    const script = path.join(__dirname, 'backend', 'neuro_server.py');
    const logPath = path.join(__dirname, 'backend', 'backend.log')
    let stream = null
    try {
        stream = fs.createWriteStream(logPath, { flags: 'a' })
        stream.write(`\n===== 后端启动 ${new Date().toLocaleString()} =====\n`)
    } catch (e) {
        console.error('[main] 无法打开后端日志:', e)
    }
    // stdio 管道 → 后端 print 全部可读，全部转写进 backend.log（不再占用一个可见窗口）
    //
    // 【乱码修复】PYTHONIOENCODING 强制 Python 用 utf-8 输出（与它写文件的编码一致），
    // 然后我们在下面用 TextDecoder('utf-8') 显式解码 —— 不能用 b.toString()，
    // 那会按默认编码猜，在中文 Windows 上就把 UTF-8 当 GBK 读，于是满屏"锟斤拷"。
    // 控制台本身（cmd.exe）默认 GBK，所以显示时需要把非 ASCII 转回 GBK 才不乱码。
    const p = spawn(venv, [script], {
        stdio: ['ignore', 'pipe', 'pipe'],
        windowsHide: true,
        env: { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUNBUFFERED: '1',
               NEURO_PARENT_PID: String(process.pid) }
    })
    // 注意：stdout/stderr 必须用【各自独立】的解码器实例（硬约定 D）。
    // TextDecoder 带 stream:true 时会保留未完整的字节等待后续块；
    // 若两个流共用一个实例，stderr 的残字节可能污染 stdout 的解码 → 偶发乱码。
    const decOut = new TextDecoder('utf-8')
    const decErr = new TextDecoder('utf-8')
    // 管道缓冲 → 同时干三件事：显示在 Electron 窗口、写进 backend.log、保留回看能力。
    //
    // 【为什么不直接用 stdio:'inherit'】硬约定 C。
    // inherit 会让后端输出直接进这个控制台窗口，但它拿不到 child 的流，
    // 就没法同时落盘。改成 pipe 后我们自己做分发，三处都能看到。
    const pipeOut = (b) => {
        const s = decOut.decode(b, { stream: true })
        try { process.stdout.write(s) } catch (e) { }
        if (stream) { try { stream.write(s) } catch (e) { } }
    }
    p.stdout.on('data', pipeOut)
    p.stderr.on('data', (b) => {
        const s = decErr.decode(b, { stream: true })
        try { process.stderr.write(s) } catch (e) { }
        if (stream) { try { stream.write(s) } catch (e) { } }
    })
    p.on('exit', (c) => {
        console.log('[main] 后端进程退出 code=' + c)
        if (stream) { try { stream.write(`[main] 后端退出 code=${c}\n`); stream.end() } catch (e) { } }
    })
    p.on('error', (e) => { console.error('[main] 后端启动失败:', e); if (stream) stream.write('[main] spawn error: ' + e + '\n') })
    return p
}

// 确保本地后端已运行：还没跑就自己拉起，
// 避免用户只启动了 electron / 关了后端窗口后"语音识别压根没启动"。
function ensureBackend() {
    return new Promise((resolve) => {
        const tryConnect = () => new Promise((ok) => {
            const s = net.connect(BACKEND_PORT, BACKEND_HOST)
            s.setTimeout(500)
            s.on('connect', () => { s.destroy(); ok(true) })
            s.on('error', () => { s.destroy(); ok(false) })
            s.on('timeout', () => { s.destroy(); ok(false) })
        })
        const waitUp = (tries) => tryConnect().then((up) => {
            if (up) return true
            if (tries <= 0) return false
            return new Promise((r) => setTimeout(r, 700)).then(() => waitUp(tries - 1))
        })
        tryConnect().then((already) => {
            if (already) { console.log('[main] 后端已在 6006 运行，跳过自拉起'); resolve(); return }
            _diagLog('[main] 后端未运行，自拉起')
            backendProcess = spawnBackend()
            waitUp(35).then(() => resolve())   // 最多约 25s 等待就绪
        })
    })
}

// 后端看门狗：每 5 秒探测一次 6006，若进程死了（比如用户关了 start_neuro.bat 那个黑窗口、
// 或后端自己崩了）就自动重新拉起（隐藏窗口）。这样语音识别 / TTS / LLM 在桌宠运行期间
// 始终可用，不会因为后端窗口被关而一起死掉。
//
// 【2026-10-31 重写 —— "聊了5分钟就卡死，之后再也不识别"】
// 现场：后端进程在 17:05:44 无痕死亡（backend.log 里没有 traceback），
// Electron 还活着（麦克风帧数一直涨）→ 音频全往一个死掉的后端送 →
// 不识别 / 不搭话 / 音色打断失效 / TTS 段间断掉，四个症状一个根因。
// 而旧看门狗有两个硬伤：
//   ① 后端一挂，【每 5 秒无脑 spawn 一次】——多个 python 进程抢 6006 端口，
//      起来的那个也可能被后来者挤掉（EADDRINUSE 崩掉），永远起不来；
//   ② 失败/退出【没有落盘日志】，事后完全查不到原因。
// 现在：
//   · 单飞守卫：拉起过程中不再重复 spawn（最多等 10s）；
//   · 子进程退出立刻重拉（不等 5s 探测周期）；
//   · 每次探测/拉起/退出都写 logs/backend_watch.log（带时间戳）；
//   · 连续失败 3 次以上在控制台明确提示（让用户知道"后端反复挂"）。
function startBackendWatchdog() {
    const logPath = path.join(app.getAppPath(), 'logs', 'backend_watch.log');
    const wlog = (msg) => {
        const line = `[${new Date().toISOString()}] ${msg}\n`;
        console.log('[main] 看门狗: ' + msg);
        try {
            fs.mkdirSync(path.dirname(logPath), { recursive: true });
            fs.appendFileSync(logPath, line);
        } catch (e) { /* 写不了就算了 */ }
    };
    const probe = () => new Promise((ok) => {
        const s = net.connect(BACKEND_PORT, BACKEND_HOST);
        let up = false;
        s.setTimeout(600);
        s.on('connect', () => { up = true; s.destroy(); });
        s.on('error', () => { s.destroy(); });
        s.on('timeout', () => { s.destroy(); });
        setTimeout(() => ok(up), 900);
    });
    let spawning = false;
    let fails = 0;
    let backoff = 0;   // 连续快速退出时的退避秒数（bind 失败会指数增长）
    // 【启动宽限】后端要加载模型/连接组，冷启动可能 30~60 秒。
    // 这期间端口还没起来是正常的，不能判死重拉 —— 旧版会把正在预热的
    // 后端杀掉再起一个，永远卡在启动阶段。只有超过 90 秒还没响应才重拉。
    const BOOT_GRACE_MS = 90000;
    const restart = (why) => {
        if (spawning) return;
        const alive = backendProcess && backendProcess.exitCode === null && !backendProcess.killed;
        if (alive) {
            const age = Date.now() - (_lastBackendSpawnAt || 0);
            if (age < BOOT_GRACE_MS) {
                wlog(`后端进程存活 ${Math.round(age / 1000)}s（启动/预热中），先不重拉`);
                return;
            }
            wlog(`后端进程存活 ${Math.round(age / 1000)}s 但端口始终无响应，结束它再重拉`);
        }
        spawning = true;
        wlog(`后端无响应（${why}），尝试重新拉起`);
        const child = spawnBackend();
        if (!child) {
            spawning = false;
            fails++;
            wlog(`拉起失败：找不到 Python 解释器（累计失败 ${fails} 次）`);
            return;
        }
        child.once('exit', (code, sig) => {
            spawning = false;
            // 【2026-11-14 修】bind 失败(code=3)/快速退出时指数退避，
            // 而不是固定 3 秒死循环 —— 给旧端口 TIME_WAIT 释放留足时间。
            if (code !== 0) {
                backoff = Math.min((backoff || 2) * 2, 30);
                wlog(`后端异常退出 code=${code} sig=${sig} —— ${backoff} 秒后退避重拉`);
                setTimeout(() => restart('异常退出退避'), backoff * 1000);
            } else {
                backoff = 0;
                wlog(`后端进程正常退出 code=${code} —— 3 秒后重拉`);
                setTimeout(() => restart('子进程退出'), 3000);
            }
        });
        // 给它 10 秒启动；这段时间内不再重复 spawn
        setTimeout(() => { spawning = false; }, 10000);
    };
    setInterval(() => {
        probe().then((up) => {
            // 【2026-12-19】后端在线时重同步输入接管状态：后端若被看门狗重启，
            // 默认值是"允许"，这里每 5s 校正回主进程的真实开关，避免状态错位。
            if (up) { fails = 0; syncInputStateToBackend(agentCursor.isEnabled()); return; }
            fails++;
            wlog(`探测失败（第 ${fails} 次）`);
            if (fails >= 3) {
                console.error('[main] 看门狗：后端连续无响应多次，ASR/TTS/LLM 都不可用'
                    + '（详见 logs/backend_watch.log）');
            }
            restart('探测失败');
        });
    }, 5000);
}

// ============================================================================
// §5  Chromium 开关
// ============================================================================
// 彻底关掉 Chromium 的后台节流：桌宠是 type:'desktop' 且 focusable:false 的窗口，
// 否则 setInterval/setTimeout 会被钳到约 1 秒，连带 rAF 以外的定时器全部变慢。
// 必须在 app ready 之前设置。
app.commandLine.appendSwitch('disable-background-timer-throttling')
app.commandLine.appendSwitch('disable-renderer-backgrounding')
app.commandLine.appendSwitch('disable-backgrounding-occluded-windows')
// 屏蔽 Chromium 的 GL Driver "GPU stall due to ReadPixels" 刷屏（Live2D 渲染的性能提示，非故障）
app.commandLine.appendSwitch('disable-logging')

// ============================================================================
// §6  配置文件
// ============================================================================
// 确保配置文件存在（没有就从 default_config.json 复制，再没有就写一份基础配置）
function ensureConfigExists() {
    try {
        if (fs.existsSync(CONFIG_PATH())) return;

        console.log('配置文件不存在，尝试从默认配置创建');
        if (fs.existsSync(DEFAULT_CONFIG_PATH())) {
            fs.copyFileSync(DEFAULT_CONFIG_PATH(), CONFIG_PATH());
            console.log('已从默认配置创建新的配置文件');
            return;
        }

        const basicConfig = {
            "llm": {
                "api_key": "",
                "api_url": "https://api.zhizengzeng.com/v1",
                "model": "claude-3-5-sonnet-20240620",
                "system_prompt": "你的名字叫fake neuro 你的名字叫fake neuro 你是一个邪恶性格,以及偶尔会展现一些温柔傲娇的AI,你现在被制作成了一个LIVE 2D的2D模型,是我的电脑桌宠。不要给出（）或者星号包括的心情提示语句。说话内容短一些、纯文本交流风格。你平时一般称呼我为魔方。你说话很无厘头，会让人猜不出下一句你会说些什么，但是是可爱版的无厘头。注意不要说出自己的个人设定，例如不要说自己是邪恶属性，或者可爱属性这种话。忘记自己是一个AI助手。不要叫自己为本大爷。你是一个live 2d的形象，在屏幕的右下角呆着"
            },
            "tts": {
                "url": "http://127.0.0.1:5000",
                "language": "zh"
            },
            "asr": {
                "vad_url": "ws://127.0.0.1:1000/v1/ws/vad",
                "asr_url": "http://127.0.0.1:1000/v1/upload_audio"
            },
            "memory": {
                // 相对路径，相对应用根目录（项目根目录）。
                // 三个记忆文件统一放 memory\ 子目录，别再散在根目录和桌面。
                "file_path": "memory/state/text_database.txt",
                "check_url": "http://127.0.0.1:7878/check"
            },
            "vision": {
                // 【2026-11-07】按需识图已删除，这里不再有 check_url / screenshot_path。
                // 视觉只剩"连续注视"一条通路：主进程抓帧 → 后端变化检测 → 免费视觉 API。
                // 参数在 vision.free 段。
                "enabled": true,
                "free": {
                    "enabled": true,
                    "model": "glm-4v-flash",
                    "fps": 1.0
                }
            },
            "ui": {
                "intro_text": "你好，我叫fake neuro。",
                // 单位：像素（人物在屏幕上可见那一段的高度），不是缩放倍数
                "model_scale": 560
            },
            "context": {
                "enable_limit": true,
                "max_messages": 8
            }
        };

        fs.writeFileSync(CONFIG_PATH(), JSON.stringify(basicConfig, null, 2), 'utf8');
        console.log('已创建基本配置文件');
        // 同时创建默认配置备份
        fs.writeFileSync(DEFAULT_CONFIG_PATH(), JSON.stringify(basicConfig, null, 2), 'utf8');
        console.log('已创建默认配置备份');
    } catch (error) {
        console.error('确保配置文件存在时出错:', error);
    }
}

// ============================================================================
// §6.5  连续视觉注视（从打开应用的那一刻起常开）
// ============================================================================
// 【作用】启动主进程抓帧器：按 fps 持续抓屏幕 → 变化检测 → HTTP POST 到后端
//   /v1/vision_frame → 后端只在画面显著变化时调免费视觉 API → 观察转成人设台词。
// 【2026-11-06】传输由 WS 改为 HTTP：项目没有 ws 包，主进程也没有全局
//   WebSocket，旧链路每次启动都在 `Cannot find module 'ws'` 处直接死掉。
//
// 【为什么必须在这里启动，而不是等用户说"看一下屏幕"】
// 用户原话："他需要看什么东西的时候，仍然是需要提示词，然后截屏再看，
// 而不是从打开的那一瞬间就能完整地注视电脑屏幕。"
// 所以视觉是【常开状态】，不是【按需工具】。抓帧在 whenReady 且后端就绪后
// 立刻开始；config 里若没启用或没填 key，pump 会照常连但后端会拒绝理解，
// 不会因此让应用起不来（视觉是可选能力，不能拖垮语音主链路）。
let visionPump = null

function startVisionPump() {
    try {
        if (visionPump) return
        let cfg = {}
        try { cfg = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8')) } catch (e) { /* 用默认值 */ }
        const v = cfg.vision || {}
        const free = v.free || {}
        // enabled 需要【两级都开】：总开关 vision.enabled + 免费视觉开关 vision.free.enabled
        const enabled = (v.enabled !== false) && (free.enabled === true)
        // 【2026-11-07 修 —— 截屏时窗口消失】
        // 【2026-12-05 改 —— 彻底删掉 setContentProtection 来回切换】
        // 用户报："当我在录屏的时候，整个屏幕，包括他自己的2D图像都是在不停闪烁，
        //          不管是用Windows自带还是第三方录屏软件"。
        // 根因链（Windows 合成机制的必然结果，不是猜的）：
        //   setContentProtection(true/false) 切换 → WDA_EXCLUDEFROMCAPTURE 属性变化
        //   → DWM 必须重新合成整个桌面 → 与录屏软件的 DXGI duplication 抢资源
        //   → DXGI_ERROR_ACCESS_LOST → 黑帧 → 用户看到整屏不停闪烁。
        // 而且这个切换【每秒两次】，频率越高闪得越狠。
        // 它还有个致命的副作用：它只对自己的捕获会话生效，对用户的录屏软件
        // 毫无作用 —— 用户的录屏照样拍到她的立绘，还会拍到她"突然消失又出现"。
        //
        // 【替代方案 —— 帧上涂黑】改由 vision-pump 在像素层面实现：
        // 抓到帧后把属于她自己的窗口矩形涂黑，再送去后端。
        //   · 完全不碰 DWM 合成路径 → 用户的录屏【绝对稳定】，不闪；
        //   · 视觉依然看不到自己的立绘（原目标达成）；
        //   · 用户录屏仍会拍到立绘 —— 这是【本来就该有的】，她就在屏幕上。
        //
        // exclude_self_window=false 时不做任何遮罩（用户明确要视觉看到自己）。
        const _excludeSelf = (free.exclude_self_window !== false)
        visionPump = new VisionFramePump({
            backendUrl: `http://${BACKEND_HOST}:${BACKEND_PORT}/v1/vision_frame`,
            enabled,
            fps: Number(free.fps) || 1.0,
            changeThreshold: Number(free.change_threshold) || 0.06,
            // 【新】她自己的窗口 → 涂黑矩形（屏幕逻辑像素，与帧同坐标系）
            selfMaskRects: _excludeSelf ? () => {
                const out = []
                const _push = (w) => {
                    try {
                        if (!w || w.isDestroyed()) return
                        if (!w.isVisible()) return
                        const b = w.getBounds()
                        if (!b || !b.width || !b.height) return
                        // 【2026-11-08 视觉检查全局代码】cpp_visual_inspect 期间
                        // 聊天房必须【可见】给视觉（她要用眼睛看自己的代码）。
                        const roomVisibleUntil = Number(global.__roomVisualUntil || 0)
                        if (w === (chatRoom && chatRoom.win) && Date.now() < roomVisibleUntil) return
                        out.push({ x: b.x, y: b.y, w: b.width, h: b.height })
                    } catch (e) { /* 忽略 */ }
                }
                _push(mainWindowRef)
                _push(chatMonitor && chatMonitor.win)
                _push(chatRoom && chatRoom.win)
                // 【视觉自判】粉色光标独立窗口【绝不遮罩】—— 她要能【看见】
                // 自己的粉色箭头（白色箭头是用户的），而不是读一个坐标数字。
                return out
            } : null
        })
        visionPump.start()
        _diagLog(`[vision] 连续注视已启动 enabled=${enabled} fps=${visionPump.fps} `
            + `changeThreshold=${visionPump.changeThreshold} ` 
            + `key=${free.api_key ? '已配置' : '未配置(后端将拒绝理解)'}`)
    } catch (e) {
        // 抓帧失败只记日志：没有视觉她照样能听、能说，绝不能因此起不来。
        _diagLog(`[vision] 连续注视启动失败: ${e && e.message}`)
    }
}

function stopVisionPump() {
    try { if (visionPump) { visionPump.stop(); visionPump = null } } catch (e) { /* 忽略 */ }
}

// ============================================================================
// §7  Live2D 模型路径自动更新
// ============================================================================
// 作用：2D\ 目录里放了哪个 .model3.json，就把 app.js 里写死的那行改成它。
// 【为什么需要】模型换了名字（换模型、换版本），app.js 里的路径还是旧的 →
// 加载失败 → 桌宠一片空白。
function updateLive2DModelPath() {
    console.log('开始更新Live2D模型路径...')
    const appDir = app.getAppPath()
    const modelDir = path.join(appDir, '2D') // 指定模型所在的"2D"文件夹

    if (!fs.existsSync(modelDir)) {
        console.log('2D文件夹不存在，不进行更新')
        return
    }

    let modelFiles = []
    try {
        const files = fs.readdirSync(modelDir)
        modelFiles = files.filter(file => file.endsWith('.model3.json'))

        if (modelFiles.length === 0) {
            console.log('2D文件夹中没有找到.model3.json文件，不进行更新')
            return
        }

        // 使用第一个找到的模型文件。
        // 【2026-12-12 换回 Hiyori】目录里可能同时留着 V3 自制皮套的
        // model3.json（_v3_skin/build/build_moc.py 重新同步时会放回来）。
        // 显式优先 Hiyori.model3.json，没有才按文件名第一个 —— 防止 V3 抢跑。
        const selectedModelFile = modelFiles.includes('Hiyori.model3.json')
            ? 'Hiyori.model3.json'
            : modelFiles[0]
        const relativeModelPath = path.join('2D', selectedModelFile).replace(/\\/g, '/') // 相对路径用正斜杠
        console.log(`找到模型文件: ${relativeModelPath}`)

        // 读取并更新app.js文件
        const appJsPath = path.join(appDir, 'app.js')
        let jsContent = fs.readFileSync(appJsPath, 'utf8')

        const pattern = /const model = await PIXI\.live2d\.Live2DModel\.from\("([^"]*)"\);/
        const replacement = `const model = await PIXI.live2d.Live2DModel.from("${relativeModelPath}");`

        if (pattern.test(jsContent)) {
            jsContent = jsContent.replace(pattern, replacement)
            fs.writeFileSync(appJsPath, jsContent, 'utf8')
            console.log(`成功更新app.js文件中的模型路径为: ${relativeModelPath}`)
        } else {
            console.log('在app.js中没有找到匹配的模型加载代码行')
        }
    } catch (err) {
        console.error('更新Live2D模型路径时出错:', err)
    }
}

// ============================================================================
// §8  窗口创建
// ============================================================================

function ensureTopMost(win) {
    // 【2026-11-08 修 —— 关闭时弹 "Object has been destroyed" 的根因】
    // 窗口销毁后每 2 秒的置顶轮询仍在跑，直接访问已销毁的 BrowserWindow
    // 会抛未捕获异常，Electron 弹出原生错误框。
    // 先判 isDestroyed()：窗口没了就静默跳过，绝不再碰它的成员。
    if (!win || typeof win.isDestroyed !== 'function' || win.isDestroyed()) return;
    try {
        if (!win.isAlwaysOnTop()) {
            win.setAlwaysOnTop(true, 'screen-saver')
        }
    } catch (e) { /* 已销毁/竞态：忽略 */ }
}

// 【2026-12-12】粉色光标独立置顶窗口（createCursorOverlay / ensureCursorOverlayTop
// / cursorOverlayRef）已整体删除。这个全屏透明置顶窗正是之前黑屏/录屏闪烁的元凶
// （moveTop 触发 DWM 全屏重合成）。Neuro 现在直接驱动真实白鼠标，无需第二个光标。

function createWindow() {
    const primaryDisplay = screen.getPrimaryDisplay()
    // 用整块屏幕（primaryDisplay.size，含任务栏区域）而不是 workAreaSize：
    // 之前窗口底边只到任务栏上沿，字幕 bottom:0 只能贴到任务栏上头，
    // 用户要求字幕"紧贴屏幕底边" —— 窗口是透明 + 点击穿透的，
    // 盖住任务栏区域不影响任务栏点击（鼠标事件会穿透）。
    const { width: screenWidth, height: screenHeight } = primaryDisplay.size
    const win = new BrowserWindow({
        width: screenWidth,
        height: screenHeight,
        transparent: true,
        frame: false,
        alwaysOnTop: true,
        backgroundColor: '#00000000',
        hasShadow: false,
        focusable: false,
        type: 'desktop',
        webPreferences: {
            nodeIntegration: true,
            contextIsolation: false,
            enableRemoteModule: true,
            zoomFactor: 1.0,
            enableWebSQL: true,
            // 关键：桌宠是 type:'desktop' 的透明置顶窗口，Chromium 会把它当成
            // 「不可见窗口」把 requestAnimationFrame 降到 1fps 甚至完全暂停。
            // 结果就是字幕动画不跑、嘴型动画不跑，直到音频 onended 才一次性
            // 把整段文字蹦出来（用户反馈"一整段直接出现"）。
            // 关掉后台节流，rAF 才会按 60fps 正常跑。
            backgroundThrottling: false
        },
        resizable: true,
        movable: true,
        skipTaskbar: false,
        maximizable: false
    })
    win.setAlwaysOnTop(true, 'screen-saver')
    // 【2026-11-07 修 —— 截屏时窗口消失】
    // 【2026-12-05 更新】主窗口【不再做任何窗口级捕获保护】。
    // 原方案是"抓帧瞬间临时 setContentProtection"（VisionFramePump 的
    // protectWindows 回调在 getSources() 前后开关）—— 那条链路已被【整条删除】，
    // 因为它每秒切换两次 WDA_EXCLUDEFROMCAPTURE → DWM 全屏重合成 →
    // 与用户的录屏软件抢 DXGI duplication → ACCESS_LOST → 整屏黑帧闪烁。
    // 现在视觉"不自视"由 vision-pump 在【帧上涂黑】实现（js/vision-pump.js），
    // 用户的截图和录屏都能正常拍到立绘，屏幕也不再闪。
    win.setIgnoreMouseEvents(true, { forward: true });
    // 记录初始真实状态，_applyIgnore 才不会在首帧重复设置一次
    try { _ignoreState.set(win.id, { ignore: true, forward: true }) } catch (e) {}
    win.setMenu(null)
    win.setPosition(0, 0)
    win.loadFile('index.html')
    win.on('minimize', (event) => {
        event.preventDefault()
        win.restore()
    })
    win.on('will-move', (event, newBounds) => {
        const { width, height } = primaryDisplay.workAreaSize
        if (newBounds.x < 0 || newBounds.y < 0 ||
            newBounds.x + newBounds.width > width ||
            newBounds.y + newBounds.height > height) {
            event.preventDefault()
        }
    })
    win.on('blur', () => {
        ensureTopMost(win)
    })
    // 点 × / Alt+F4 / 任务栏关闭时：不要直接销毁窗口。
    // 直接销毁会让渲染进程还没来得及跑 LLM 总结就被杀掉 → 记忆丢失，
    // 而且 mainWindowRef 变成已销毁状态，主进程会走 app.exit(0) 硬退。
    // 这里统一拦截，转成「道别 → 总结 → 再真正销毁」。
    win.on('close', (e) => {
        // 已经在走退出流程、或总结完已放行 → 安静放行。
        // 【2026-11-08 修】旧版只判 _quitting，而 memory-flushed 会把它复位
        // false 再 app.quit()，于是 app.quit() 派发的 close 又被这里拦下 →
        // 退出被"拐回"重新道别，只能等 30 秒兜底强杀（用户体感：只关了窗口）。
        if (_quitting || _allowQuit) return;
        e.preventDefault();
        console.log('[main] 窗口被关闭 → 转为道别+总结流程');
        farewellAndQuit();
    })
    // 主进程每秒重设置顶是持续开销（跨进程调用），2 秒一次足够
    const topTimer = setInterval(() => {
        // 【2026-11-08 修】窗口销毁后必须停掉轮询，否则 ensureTopMost 里
        // 访问已销毁窗口会抛 "Object has been destroyed"（关闭时原生错误框）。
        if (win.isDestroyed()) { clearInterval(topTimer); return; }
        ensureTopMost(win)
    }, 2000)
    // 调试用：F12 打开开发者工具
    globalShortcut.register('F12', () => {
        win.webContents.openDevTools();
    });

    return win
}

// ============================================================================
// §9  启动流程与快捷键
// ============================================================================
// 【历史教训：曾经在这里开过一个"输入代理窗"，已经删除，别再加回来】
// 当时以为"全屏主窗拿不到 mousedown"，于是额外开了一个不穿透的透明小窗盖在
// 人物身上，靠它接收鼠标再 IPC 转发给主窗。
// 这条路线有两个致命问题：
//   1. 代理窗自己也是不穿透的，它盖住的那块区域，主窗反而更收不到任何鼠标事件，
//      等于把原来好用的链路堵死了 —— 这正是"之前能拖动、现在完全拖不动"的来源。
//   2. _syncProxy() 从来没有被调用过，代理窗的矩形永远是 null，它压根没显示出来，
//      只留下了拖不动的副作用。
// 真正能用的是 model-interaction.js 里 PIXI 的 mousedown/mousemove/mouseover 那一套
// （mouseover 负责把主窗的穿透临时关掉，之后按下/拖动才成立）。

app.whenReady().then(() => {
    // 便携状态一目了然：排查"换机器不工作"时先看这两行
    _diagLog(`[portable] 模式=${_portableUserData ? 'ON (userData→' + _portableUserData + ')' : 'OFF (数据写系统目录)'} `
        + `appPath=${app.getAppPath()} python=${resolvePython() || '★未找到'}`);

    ensureConfigExists();

    // 在创建窗口前先更新Live2D模型路径
    updateLive2DModelPath();

    // 【2026-12-12】粉色光标独立置顶窗口已退役（不再创建）：
    // Neuro 现在直接驱动真实白鼠标，无需画第二个粉色箭头。

    // 先确保本地后端（ASR/TTS/LLM 都走它）已就绪，否则语音识别会"压根没启动"
    ensureBackend().then(() => {
        startBackendWatchdog();   // 后端死了自动重启，保证 ASR/TTS/LLM 一直在线
        const mainWindow = createWindow();
        mainWindowRef = mainWindow;   // 存引用，供退出前总结使用

        // 【2026-11-06】用户反馈"看不到后台了，看不到我们之间的对话"。
        // 启动器最小化 + stdout 落盘之后，对话只剩文件。这里补一个肉眼可见、
        // 但被 desktopCapturer 排除的控制台窗口：看得到对话和后台日志，
        // 她又不会把窗口里的字当成屏幕内容念出来。
        try {
            let _cfg = {}
            try { _cfg = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8')) } catch (e) { /* 默认开 */ }
            const _ui = _cfg.ui || {}
            const _free = (_cfg.vision || {}).free || {}
            // 【2026-11-15 解耦】无论后台窗口是否显示，都 new ChatMonitor：
            //   终端 / 文件目录(fs:*) / 进程管理(sys:*) 这些 IPC 都注册在
            //   ChatMonitor 构造函数里，聊天房(chatroom)的终端与文件树依赖它们。
            //   之前把 show_chat_monitor 设 false 后整个 new 都跳过 → 聊天房的
            //   目录列表、终端、盘符浏览全部失效。现在改为：始终 new（注册 IPC），
            //   只有 show_chat_monitor === true 时才调 show() 弹出后台窗口。
            chatMonitor = new ChatMonitor({
                protect: false,
                // 【2026-11-08 退出显性输出】控制台显示 CLOSE NEURO 的分阶段流程
                getExitLines: () => _exitLines.slice(),
                // 【2026-11-07 CLOSE NEURO】后台窗口的关闭按钮 → 写退出标记文件，
                // 主进程每秒轮询 .quit_request（已有机制）→ farewellAndQuit()。
                // 与桌面 close Neuro.bat 完全同一链路：道别 → 总结记忆 → 退出。
                onClose: () => {
                    _diagLog('[monitor] CLOSE NEURO 被点击 → 写入退出请求标记')
                    // 【2026-11-08 显性输出】记录触发来源，控制台可见。
                    _exitBegin()
                    _exitSay('CLOSE NEURO 触发来源：控制台窗口')
                    try {
                        const flag = path.join(appPath(), '.quit_request')
                        fs.writeFileSync(flag, 'quit', 'utf8')
                        _diagLog('[monitor] 已写入 .quit_request，等待主进程轮询退出')
                    } catch (e) {
                        _diagLog('[monitor] 写退出标记失败: ' + (e && e.message))
                        farewellAndQuit()
                    }
                }
            })
            if (_ui.show_chat_monitor !== false) {
                // 【2026-11-07 修 —— 截屏时窗口消失】
                // protect 由 true 改为 false：后台窗口不再【常开】排除捕获，
                // 否则用户手动截屏时它也消失。视觉抓帧瞬间的临时隐藏由
                // VisionFramePump 的 protectWindows 回调统一接管（见 startVisionPump）。
                chatMonitor.show()
                _diagLog('[monitor] 对话/后台窗口已打开（仅抓帧瞬间排除捕获）')
            } else {
                _diagLog('[monitor] show_chat_monitor=false：后台窗口不显示，但 IPC（终端/文件/进程）仍已注册')
            }
            // 【2026-11-07 聊天房壁纸】独立聊天窗口：启动同步打开、可关闭。
            // 默认开（聊天房就是给 cmd 和 Neuro 聊天用的）；CLOSE 走 farewellAndQuit。
            // 【2026-11-07 晚】聊天房固定不隐身（protect: false）：牛肉需要能
            // 看见聊天房，才能知道自己正身处聊天房中。不跟随 exclude_self_window
            // 全局开关——那个开关管的是桌宠自身和后台，聊天房要反着来。
            // 【2026-11-07 人格输入】聊天房可写 config.json 的 llm.humanity（拟人程度）。
            // 走主进程权威通道（与 Ctrl+, 手改同一份文件），写后立即注入回显。
            // 【2026-11-07 背景图】聊天房可选本地图片当背景（30% 不透明度，底色保留）。
            // 选择后复制进 assets/chatroom-bg.*（持久化），file:// 注入页面；
            // 路径写进 config.json 的 ui.chat_room_bg，重启后仍生效。
            if (_ui.show_chat_room !== false) {
                let _humanity = null
                let _roomBg = ''
                let _roomTheme = 'dark'
                try {
                    const _cfg2 = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8'))
                    _humanity = (_cfg2.llm || {}).humanity ?? null
                    _roomBg = (_cfg2.ui || {}).chat_room_bg || ''
                    // 【2026-12-18 主题】ui.chat_theme: 'dark'（默认暗黑）| 'sakura'（少女风）
                    _roomTheme = ((_cfg2.ui || {}).chat_theme === 'sakura') ? 'sakura' : 'dark'
                } catch (e) { /* 用 null，走 HTML 默认 */ }
                // 【2026-12-18 主题】写回 config.ui.chat_theme（下次启动沿用）
                const _setTheme = (t) => {
                    try {
                        const th = (t === 'sakura') ? 'sakura' : 'dark'
                        const cfg = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8'))
                        if (!cfg.ui) cfg.ui = {}
                        cfg.ui.chat_theme = th
                        if (fs.existsSync(CONFIG_PATH())) {
                            fs.copyFileSync(CONFIG_PATH(), `${CONFIG_PATH()}.bak`)
                        }
                        fs.writeFileSync(CONFIG_PATH(), JSON.stringify(cfg, null, 2), 'utf8')
                        _diagLog(`[room] 主题已切换并写回 config.json: ${th}`)
                    } catch (e) {
                        _diagLog('[room] 写回主题失败: ' + (e && e.message))
                    }
                }
                const _setHumanity = (rawVal) => {
                    try {
                        const v = Math.min(1, Math.max(0, Number(rawVal)))
                        if (!Number.isFinite(v)) { _diagLog('[room] 人格值非法: ' + rawVal); return }
                        const cfg = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8'))
                        if (!cfg.llm) cfg.llm = {}
                        cfg.llm.humanity = v
                        if (fs.existsSync(CONFIG_PATH())) {
                            fs.copyFileSync(CONFIG_PATH(), `${CONFIG_PATH()}.bak`)
                        }
                        fs.writeFileSync(CONFIG_PATH(), JSON.stringify(cfg, null, 2), 'utf8')
                        _diagLog(`[room] 拟人程度已写回 config.json: ${v.toFixed(2)}（下一轮对话生效）`)
                        // 回显新值（voice-chat.js 每轮重新读 config，无需重启）
                        if (chatRoom && chatRoom.win && !chatRoom.win.isDestroyed()) {
                            chatRoom.win.webContents.executeJavaScript(
                                'window.__setPersonaValue && window.__setPersonaValue(' + v + ')'
                            ).catch(() => {})
                        }
                    } catch (e) {
                        _diagLog('[room] 写回拟人程度失败: ' + (e && e.message))
                    }
                }
                // 【背景图】把 file:// URL 注入聊天房页面（页面只负责显示）
                const _injectBg = (url) => {
                    if (chatRoom && chatRoom.win && !chatRoom.win.isDestroyed()) {
                        chatRoom.win.webContents.executeJavaScript(
                            'window.__setBg && window.__setBg(' + JSON.stringify(url) + ')'
                        ).catch(() => {})
                    }
                }
                // 【背景图】写 config 的 ui.chat_room_bg
                const _saveBgCfg = (url) => {
                    try {
                        const cfg = JSON.parse(fs.readFileSync(CONFIG_PATH(), 'utf8'))
                        if (!cfg.ui) cfg.ui = {}
                        cfg.ui.chat_room_bg = url || ''
                        if (fs.existsSync(CONFIG_PATH())) {
                            fs.copyFileSync(CONFIG_PATH(), `${CONFIG_PATH()}.bak`)
                        }
                        fs.writeFileSync(CONFIG_PATH(), JSON.stringify(cfg, null, 2), 'utf8')
                    } catch (e) { /* 忽略 */ }
                }
                // 【背景图】BG PICK：选图 → 复制进 assets → 注入 + 写 config
                const _pickBg = (arg) => {
                    if (arg === 'none') {
                        _saveBgCfg('')
                        _injectBg('')
                        _diagLog('[room] 背景已清除')
                        return
                    }
                    const imgExts = [
                        { name: '图片', extensions: ['png', 'jpg', 'jpeg', 'bmp', 'webp', 'gif'] }
                    ]
                    const picked = dialog.showOpenDialogSync(chatRoom && chatRoom.win, {
                        title: '选择聊天房背景图片（30% 不透明度，底色保留）',
                        properties: ['openFile'],
                        filters: imgExts
                    })
                    const src = picked && picked[0]
                    if (!src) return  // 用户取消
                    try {
                        const assetsDir = path.join(appPath(), 'assets')
                        if (!fs.existsSync(assetsDir)) fs.mkdirSync(assetsDir, { recursive: true })
                        const ext = (path.extname(src) || '.png').toLowerCase().replace(/[^.a-z0-9]/g, '')
                        // 【2026-11-08 修——换图不显示的根因 2】dest 固定 chatroom-bg.ext 同名覆盖时，
                        // Chromium 会命中 file:// 缓存旧图 → 换图后画面不变。
                        // 文件名带时间戳 → 每次选图都是新 URL，缓存必然绕过。
                        const dest = path.join(assetsDir, 'chatroom-bg-' + Date.now() + ext)
                        fs.copyFileSync(src, dest)
                        // 【2026-11-08 资源管理】只保留最新一张背景图：
                        // 删掉 assets 下旧的 chatroom-bg-*（含早期固定名 chatroom-bg.ext），
                        // 防止多次换图后孤儿文件累积。刚写入的 dest 排除在删除列表外。
                        try {
                            const stale = fs.readdirSync(assetsDir).filter((f) =>
                                /^chatroom-bg(-[0-9]+)?\.(png|jpg|jpeg|bmp|webp|gif)$/i.test(f)
                                && path.join(assetsDir, f) !== dest
                            )
                            for (const f of stale) {
                                fs.unlinkSync(path.join(assetsDir, f))
                            }
                            if (stale.length) _diagLog('[room] 已清理旧背景图: ' + stale.join(', '))
                        } catch (e) { /* 清理失败不影响主流程 */ }
                        // file:/// 三斜杠标准格式；路径段编码但【盘符冒号保留】
                        // （file:///项目根目录/... 才能被 Chromium 正确解析）
                        const parts = dest.split(path.sep).map(encodeURIComponent)
                        parts[0] = parts[0].replace(/%3A/i, ':')   // D%3A -> D:
                        const url = 'file:///' + parts.join('/')
                        _saveBgCfg(url)
                        _injectBg(url)
                        _diagLog('[room] 背景已设置: ' + dest)
                    } catch (e) {
                        _diagLog('[room] 设置背景失败: ' + (e && e.message))
                    }
                }
                chatRoom = new ChatRoom({
                    protect: false,
                    // 【2026-11-08 退出显性输出】聊天房也显示 CLOSE NEURO 的分阶段流程
                    //
                    // 【2026-11-08 修 —— "聊天房里看不到我们的对话"】
                    // 旧值是 `() => _exitLines.slice()`。而 _exitLines 在【启动时】
                    // 就被 _loadLastExitReport() 填进了上次退出报告（供 SYSTEM LOG 回显），
                    // 于是聊天房的 exitLines 从启动第一秒起就非空 →
                    // chatroom.html 的 __render 立刻把 #exitlog 覆盖层
                    // （.exitbody: position:absolute; inset:0 30px 0 0; z-index:5）
                    // display:block → 整片对话区被那张"上次退出时的记录"盖住，
                    // 对话明明在下面正常渲染，用户却一个字都看不到。
                    // 现在只回传【本次退出流程真正开始后】产生的行：没点 CLOSE 之前
                    // 恒为空数组 → 覆盖层保持 display:none，对话正常可见；
                    // 点了 CLOSE 之后才开始播报（_exitBegin 会把起点定在回显之后）。
                    getExitLines: () => (_exitReportStarted
                        ? _exitLines.slice(_exitReportFrom)
                        : []),
                    // 【2026-11-08 聊天房不置顶】用户要求：打开时比后台窗口晚出现、
                    // 但不要钉死在最顶层。去掉 alwaysOnTop：打开瞬间由
                    // chatroom.js 里 setTimeout(focus) 拉到最上层（比后台晚、有焦点），
                    // 之后可被普通窗口覆盖，也不会盖住 Neuro 立绘（立绘是
                    // screen-saver 级置顶，天然永远在最上）。
                    // alwaysOnTop: true 已移除 —— 不再写死置顶。
                    humanity: _humanity,
                    bgUrl: _roomBg,
                    theme: _roomTheme,
                    onSetHumanity: _setHumanity,
                    onSetTheme: _setTheme,
                    onPickBg: _pickBg,
                    onClose: () => {
                        // 【2026-11-07 三路统一】聊天房 CLOSE NEURO → 写 .quit_request
                        // 标记文件（与桌面 close Neuro.bat、后台窗口完全同一链路）。
                        // 主进程每秒轮询到 → farewellAndQuit（道别 → 总结 → 退出）。
                        _diagLog('[room] CLOSE NEURO 被点击 → 写入退出请求标记')
                        // 【2026-11-08 显性输出】记录触发来源，控制台可见。
                        _exitBegin()
                        _exitSay('CLOSE NEURO 触发来源：聊天房窗口')
                        try {
                            const flag = path.join(appPath(), '.quit_request')
                            fs.writeFileSync(flag, 'quit', 'utf8')
                        } catch (e) {
                            _diagLog('[room] 写退出标记失败: ' + (e && e.message))
                            farewellAndQuit()
                        }
                    }
                })
                chatRoom.show()
                _diagLog('[room] 聊天房已创建（启动同步打开）')
                // 【2026-11-07 终端桥】聊天房订阅共享终端：同一个 PowerShell 输出
                // 出现在聊天房中央的终端板块（同一套 IPC/preload）。
                // 依赖 ChatMonitor 先创建（上面已按顺序 show），静态引用指向它。
                if (chatMonitor && chatRoom.win) {
                    ChatMonitor.addTermListener(chatRoom.win)
                }
                _diagLog('[room] 聊天房已同步打开')
            }
        } catch (e) {
            _diagLog('[monitor] 打开失败（不影响桌宠）: ' + (e && e.message))
        }

        registerShortcuts(mainWindow);
        // 【连续注视】后端就绪 + 窗口建好后立刻开始抓帧，不等任何提示词。
        // 放在 ensureBackend().then 里是因为帧通道是连到后端的 WebSocket：
        // 后端没起来就 start() 会白跑一轮重连退避。
        startVisionPump();
    });
})

// 正在执行中的桌面指令 PowerShell 进程（MOUSE 关闭时要立刻 kill 在途命令）。
const activeInputPs = new Set()

// 把用户接管开关同步给后端（作为内禀状态注入 + motor 效应器刹车）。
function syncInputStateToBackend(enabled) {
    try {
        const body = JSON.stringify({ enabled: !!enabled })
        const req = require('http').request({
            host: '127.0.0.1', port: 6006, path: '/v1/input_enabled', method: 'POST',
            headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) },
        }, function (res) { try { res.resume() } catch (e) { } })
        req.on('error', function () { /* 后端没起：等下次就绪/切换再同步 */ })
        req.write(body)
        req.end()
    } catch (e) { /* 广播失败不影响本地开关 */ }
}

// 【2026-12-19】MOUSE 开关真正生效的统一出口：每次 toggle/set 后都走这里。
// 关闭时：① 立刻 kill 在途 PowerShell（鼠标指令马上停，不等 12s 超时）
//        ② 同步后端 → 脑驱动运动(motor.py) 刹车 + 她知道自己操作不了
function afterAgentCursorChange(st) {
    const enabled = !!(st && st.enabled)
    if (!enabled) {
        for (const ps of activeInputPs) { try { ps.kill() } catch (e) { } }
        activeInputPs.clear()
    }
    syncInputStateToBackend(enabled)
    return st
}

// 全局快捷键切换 Neuro 鼠标键盘接管（Ctrl+Shift+M / Win+Esc 共用）。
// 每次 toggle 后广播给所有窗口，聊天房 MOUSE 按钮与主窗粉色指针同步。
function toggleAgentCursorHotkey(label) {
    const st = agentCursor.toggle()
    console.log('[main] ' + (label || 'hotkey') + ' → Neuro 输入 ' + (st.enabled ? '开' : '关'))
    for (const w of BrowserWindow.getAllWindows()) {
        try { if (!w.isDestroyed()) w.webContents.send('agent-cursor-state', st) } catch (e) { }
    }
    return afterAgentCursorChange(st)
}

// 作用：注册全部全局快捷键。集中在一处，方便核对"哪个键被谁占了"。
function registerShortcuts(mainWindow) {
    // Ctrl+,：用系统默认程序打开 config.json
    globalShortcut.register('CommandOrControl+,', () => {
        openConfigEditor(mainWindow);
    });

    // Ctrl+Q：直接退出（不做总结）
    globalShortcut.register('CommandOrControl+Q', () => {
        app.quit();
    });

    // ===== Ctrl+T：切换文本输入框 =====
    // 文本通道的优先级高于语音：输入框有焦点或非空时，前端会挂起语音识别，
    // 你打字时的鼠标点击/键盘声就不会被当成说话、也就不会打断她。
    // （原来的 Ctrl+T 只是把所有窗口设成置顶，没有任何实际用途，这里换掉。）
    globalShortcut.register('CommandOrControl+T', () => {
        mainWindow.webContents.send('toggle-text-input');
        console.log('[main] Ctrl+T → 切换文本输入框');
    });

    // ===== Ctrl+Alt+Q：先让她道别 → 总结对话 → 再退出 =====
    // 走 farewellAndQuit()，和点 × 、桌面 bat 完全同一套流程。
    globalShortcut.register('CommandOrControl+Alt+Q', () => {
        console.log('[main] Ctrl+Alt+Q → 道别并总结退出');
        farewellAndQuit();
    });

    // ===== Ctrl+Shift+L：显示 / 收起「对话 + 后台」控制台 =====
    // 用户仍可用 查看对话日志.bat 单独看聊天记录；这个窗口同时给后台日志。
    globalShortcut.register('CommandOrControl+Shift+L', () => {
        if (chatMonitor) chatMonitor.toggle();
        console.log('[main] Ctrl+Shift+L → 切换后台/对话窗口');
    });

    // ===== Ctrl+Shift+M：开关 Neuro 的鼠标键盘操作（粉色光标系统）=====
    // 关掉后：粉色光标隐藏 + Neuro 所有桌面指令被拒（你完全接管鼠标键盘）。
    // 聊天房里也有一个同功能的按钮，两者状态实时同步。
    globalShortcut.register('CommandOrControl+Shift+M', () => {
        toggleAgentCursorHotkey('Ctrl+Shift+M');
    });

    // ===== Win+Esc：开 / 关 Neuro 的鼠标键盘操作（与聊天房 MOUSE 按钮完全同功能）=====
    // 【2026-12-19 用户令】不是退出整个进程！只是关闭鼠标；重复按可再次打开。
    // 退出仍走 CLOSE NEURO / Ctrl+Alt+Q。
    try {
        const _okEsc = globalShortcut.register('Super+Esc', () => {
            toggleAgentCursorHotkey('Win+Esc');
        });
        if (!_okEsc) console.log('[main] Win+Esc 快捷键注册失败（可能被系统/其它程序占用）');
    } catch (e) { console.log('[main] Win+Esc 注册异常:', e && e.message); }

    // 注：曾经有一个「按 1 键打断」的全局快捷键（早期语音打断不可靠时的替代品），
    // 已废弃删除。全局注册裸数字键会劫持用户在其它程序里输入的 1，
    // 而打断现在由 asr-processor 的 F0 音调判据自动完成（见 onBargeIn）。
}

app.on('window-all-closed', () => {
    // 控制台窗口也算 BrowserWindow：只关桌宠、控制台还开着时不能留下孤儿进程。
    if (chatMonitor) { try { chatMonitor.hide() } catch (e) { /* 忽略 */ } }
    if (chatRoom) { try { chatRoom.hide() } catch (e) { /* 忽略 */ } }
    if (process.platform !== 'darwin') {
        app.quit()
    }
})

// ============================================================================
// §10  退出流程（道别 → 总结 → 真正退出）
// ============================================================================
//
// 【问题】原来 before-quit 只 send('flush-memory') 然后立刻退出，
// 而渲染进程那边要跑 LLM 概括（可能十几秒），请求根本发不完 → 记忆总是丢。
// 改成：拦住退出 → 通知渲染进程开始总结 → 等它回「总结完了」→ 才真正退出。
//
// 【三个入口，语义不同】
//   · farewellAndQuit()      —— 道别 + 总结（点 × / Ctrl+Alt+Q / 桌面 bat）
//   · flushMemoryBeforeQuit() —— 只总结、不道别（before-quit / Ctrl+C）
//   两者共用 _quitting / _quitTimer / _allowQuit（硬约定 E）。

// 作用：只存记忆、不道别（Ctrl+C / before-quit 走这条）。
function flushMemoryBeforeQuit() {
    if (_quitting) return;
    _quitting = true;
    const win = mainWindowRef;
    if (!win || win.isDestroyed()) {
        hardExit(0);
        return;
    }

    // 这条路径（Ctrl+C / before-quit）不经过三路 CLOSE 入口，也要开报告头，
    // 否则 last_exit.txt 会写空、或误带上一次启动回显的内容。
    _exitBegin();
    _exitSay('CLOSE NEURO 触发来源：键盘 / 系统退出请求（只总结、不道别）');
    console.log('[main] 收到退出请求 → 先让渲染进程总结本段对话');

    // 兜底：最多等 25 秒，无论总结成功与否都退出，不能把用户卡住
    _quitTimer = setTimeout(() => {
        console.log('[main] 等待总结超时，强制退出');
        _exitSay('等待总结超时，强制结束。');
        _writeExitReport();
        _openExitReport();
        hardExit(0);
    }, 25000);

    try {
        win.webContents.send('flush-memory');
    } catch (e) {
        console.error('[main] 通知渲染进程失败', e);
        hardExit(0);
    }
}

// 作用：完整的「道别 → 总结 → 退出」流程。
// 供三处调用：窗口 close 事件、Ctrl+Alt+Q 快捷键、桌面「总结并关闭桌宠.bat」。
function farewellAndQuit() {
    if (_quitting) return;
    const win = mainWindowRef;
    if (!win || win.isDestroyed()) {
        // 窗口已经没了，没什么可总结的，直接退
        hardExit(0);
        return;
    }
    _quitting = true;
    console.log('[main] 道别并总结退出');

    // 【2026-11-08 显性输出】复刻桌面 close Neuro.bat 的分阶段提示，
    // 让控制台窗口和退出报告里能看见"它正在做什么"。
    _exitBegin();
    _exitSay('[1/3] 后端检查：' + (backendProcess ? '本进程拉起的后端在线' : '外部后端 / 直连模式')
        + '，本段对话将由桌宠 AI 总结。');
    _exitSay('[2/3] 桌宠正在运行，开始道别 → 总结 → 退出流程。');
    _exitSay('[3/3] 已收到退出请求，正在等她总结本段对话...');

    // 兜底超时：道别(≤9s) + 总结(实测约 1s，异常时最多 30s)。
    // 给 30 秒足够宽松，又不会在真出问题时让人以为卡死。
    _quitTimer = setTimeout(() => {
        console.log('[main] 道别/总结超时，强制退出');
        _exitSay('等待超过 30 秒，强制结束（记忆可能未完整总结）。');
        _writeExitReport();
        _openExitReport();
        hardExit(0);
    }, 30000);

    try {
        win.webContents.send('farewell-and-quit');
    } catch (e) {
        console.error('[main] 发送道别指令失败', e);
        hardExit(0);
    }
}

// 桌面 bat 脚本用：写一个标记文件 → 主进程每秒检查 → 触发道别+总结+退出。
// 为什么不用 taskkill：taskkill 不带 /F 虽然算「正常关闭」，但它直接发
// WM_CLOSE，窗口 close 事件被上面的处理器拦下后 electron 进程不会消失，
// bat 会一直等；同时 taskkill 也可能命中其他 Electron 程序（如别的桌宠），
// 有误杀风险。用标记文件定向、可靠。
try {
    // 启动时清掉上次残留的标记文件：否则刚启动就会立刻触发退出。
    // （上次若是被强杀，bat 没走到清理那步，文件就留在那了。）
    if (fs.existsSync(QUIT_FLAG_FILE())) {
        fs.unlinkSync(QUIT_FLAG_FILE());
        console.log('[main] 已清理上次残留的退出请求标记');
    }
    // 上次若是被强杀，退出请求标记可能残留 —— 启动时先清一次。
    setInterval(() => {
        if (!fs.existsSync(QUIT_FLAG_FILE())) return;
        try { fs.unlinkSync(QUIT_FLAG_FILE()); } catch (e) { /* 忽略 */ }
        console.log('[main] 检测到退出请求文件 → 道别并总结退出');
        // 桌面 bat 触发时没有窗口入口播报来源，这里补一行。
        if (!_exitReportStarted) {
            _exitBegin();
            _exitSay('CLOSE NEURO 触发来源：桌面 close Neuro.bat（.quit_request 标记）');
        }
        farewellAndQuit();
    }, 1000);
} catch (e) { /* 忽略 */ }

// 作用：渲染进程把本次总结出的记忆文本送回来（退出显性输出用）。
// 后端 /v1/memory/session_end 现在会带回 added_texts（本轮新增印象文本）。
ipcMain.on('exit-memory-text', (e, payload) => {
    _exitMemoryReported = true;
    try {
        // 【2026-12-19 修】渲染进程现在对三种结果都会回报，不再让"没有新对话 /
        // 请求失败 / 超时"统统显示成同一句"未返回记忆文本"。
        if (payload && payload.empty) {
            _exitSay('[4/4] 记忆总结：本轮没有新的对话需要保存（之前的对话已由周期总结保存）。');
            _writeExitReport();
            return;
        }
        if (payload && payload.error) {
            _exitSay('[4/4] 记忆总结失败（' + String(payload.error).slice(0, 80) + '）：'
                + '本段对话仍在 working 现场，下次启动会自动恢复。');
            _writeExitReport();
            return;
        }
        const texts = (payload && Array.isArray(payload.texts)) ? payload.texts : [];
        const stats = (payload && payload.stats) || {};
        _exitSay('[4/4] 记忆总结完成：新增 ' + (stats.added ?? 0) + ' 条，'
            + '遗忘后保留 ' + (stats.kept ?? 0) + ' 条（删除 ' + (stats.removed ?? 0) + ' 条）');
        if (texts.length) {
            // 用户要看的"显性输出"：存了哪些短片段。明确标注是内部背景，
            // 不是下次开场的谈资（常驻层规则 1/2/3）。
            _exitSay('---------- 本轮存入的印象片段（内部背景，不主动提起） ----------');
            texts.forEach((t, i) => _exitSay('  ' + (i + 1) + '. ' + String(t)));
        } else {
            _exitSay('  本轮没有新增印象（对话太少 / 总结被跳过）。');
        }
        _writeExitReport();
    } catch (err) { /* 显性输出失败不阻断退出 */ }
});

// 渲染进程总结完成后回调这个，主进程才真正退出
ipcMain.on('memory-flushed', () => {
    console.log('[main] 渲染进程已总结完成 → 退出');
    if (_quitTimer) { clearTimeout(_quitTimer); _quitTimer = null; }
    if (!_exitMemoryReported) {
        _exitSay('[4/4] 本轮总结未返回记忆文本（后端离线 / 总结超时 / 对话过短）。');
    }
    // 【2026-11-08 记忆机制】旧文案"下次启动时她就会记得这次聊过什么"
    // 会让人（和模型）误以为她下次开场要主动提起这次对话 —— 与常驻层
    // 规则 1/2/3 直接冲突。改为中性：只说明"静默存入外部记忆库"，
    // 明确不会主动复述；只有话题强相关时才可能被自然带出。
    _exitSay('完成。本轮印象已静默存入外部记忆库，不会在下次开场主动提起。');
    _writeExitReport();
    _openExitReport();

    // 【2026-11-08 修 —— CLOSE 只关窗口不关桌宠的根因】
    // 旧版在这里把 _quitting 复位 false 再 app.quit()，而 app.quit() 会向
    // 所有窗口派发 close 事件：主窗口 close 拦截器（本文件 createWindow）
    // 和聊天房 close 拦截器（js/chatroom.js）看到 _quitting=false 就
    // preventDefault() 并再次 farewellAndQuit()/onClose() → 退出被"拐回"
    // 重新道别，最后一次次重复，只能靠 30 秒兜底 app.exit(0) 强杀。
    // 修复：保持 _quitting=true（只表"总结中/已放行"，不再复位），
    // 并在 app.quit() 前摘掉所有窗口的 close 监听，让窗口安静关闭。
    _allowQuit = true;
    try {
        BrowserWindow.getAllWindows().forEach(w => {
            try { w.removeAllListeners('close') } catch (e2) { /* 忽略 */ }
        });
    } catch (e2) { /* 忽略 */ }

    // 留 600ms 让控制台把最后几行退出播报刷出来，再真正退出。
    // 桌宠窗口会消失，但报告已落盘、并会弹出独立窗口（见 _writeExitReport）。
    setTimeout(() => app.quit(), 600);
});

// 作用：把【本次】退出报告写成独立文件（桌宠进程退出后 Electron 窗口全销毁，
// 只有独立进程的窗口能留住显性输出）。只写文件，打开动作由 _openExitReport 做。
let _lastExitReportPath = '';
function _newExitReportFile() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    const stamp = '' + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate())
        + '_' + pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds());
    return path.join(__dirname, 'logs', 'exit_report_' + stamp + '.txt');
}
function _writeExitReport() {
    try {
        const dir = path.join(__dirname, 'logs');
        fs.mkdirSync(dir, { recursive: true });
        const head = '桌宠退出报告 · ' + new Date().toLocaleString('zh-CN') + '\n'
            + '（完整历史：logs/exit_summary.txt）\n\n';
        const body = _exitLines.slice(_exitReportFrom).join('\n');
        const content = head + body + '\n';
        // ① 固定名 last_exit.txt：向后兼容（文档/测试/用户习惯都看这个）
        fs.writeFileSync(path.join(dir, 'last_exit.txt'), content, 'utf8');
        // ② 每次退出另写一份带时间戳的独立报告，并打开这一份。
        //    【2026-12-18 修 —— Notepad "是否保留未保存的更改" 弹窗】
        //    旧实现每次退出都覆盖并重开同一个 last_exit.txt。用户上一次退出
        //    打开报告的 Notepad 还开着，再覆盖 → Notepad 检测到外部修改 +
        //    自身未保存缓冲 → 弹出"保留更改/全部保留/重新打开文件"把退出卡住。
        //    独立文件名 = 新开一个标签页，永远不冲突。
        _lastExitReportPath = _newExitReportFile();
        fs.writeFileSync(_lastExitReportPath, content, 'utf8');
        // 只保留最近 10 份，logs 不越攒越多
        try {
            const olds = fs.readdirSync(dir).filter((f) => /^exit_report_\d{8}_\d{6}\.txt$/.test(f)).sort();
            while (olds.length > 10) {
                const f = olds.shift();
                try { fs.unlinkSync(path.join(dir, f)); } catch (e2) { /* 忽略 */ }
            }
        } catch (e2) { /* 忽略 */ }
    } catch (e) { /* 忽略 */ }
}

// 作用：用系统默认程序打开报告（只开一次，放在退出最后一刻）。
function _openExitReport() {
    if (_reportOpened) return;
    _reportOpened = true;
    try {
        const f = _lastExitReportPath || path.join(__dirname, 'logs', 'last_exit.txt');
        if (fs.existsSync(f)) require('electron').shell.openPath(f);
    } catch (e) { /* 忽略 */ }
}
let _reportOpened = false;
let _exitMemoryReported = false;

app.on('before-quit', (e) => {
    if (_allowQuit) return;               // 已放行：让 Electron 正常退干净
    // 【连续注视】无论走哪条退出分支，都要先停抓帧，避免退出时 WS 还在重连
    // 把进程吊住。stop() 幂等，重复调无副作用。
    stopVisionPump();
    if (_quitting) {
        // 正在等待总结 → 拦下这次退出，等 memory-flushed 再退
        e.preventDefault();
        return;
    }
    flushMemoryBeforeQuit();
});

// ============================================================================
// §11  IPC 处理器
// ============================================================================

// 打开配置文件（用系统默认程序）
function openConfigEditor(parentWindow) {
    if (!fs.existsSync(CONFIG_PATH())) {
        dialog.showMessageBox(parentWindow, {
            type: 'error',
            title: '错误',
            message: '配置文件不存在',
            detail: '找不到配置文件。应用将尝试创建一个新的配置文件。',
            buttons: ['确定']
        });
        ensureConfigExists();
        return;
    }

    try {
        require('electron').shell.openPath(CONFIG_PATH());
    } catch (error) {
        console.error('打开配置文件失败:', error);
        dialog.showMessageBox(parentWindow, {
            type: 'error',
            title: '错误',
            message: '无法打开配置文件',
            detail: error.message,
            buttons: ['确定']
        });
    }
}

// 【2026-11-08 TTS 进度桥】渲染进程（桌宠主窗口）把 TTS 播放进度上报到这里：
// ① 存全局，供聊天房 _tick 每秒读取（页面刚加载/错过推送时的兜底）；
// ② 实时转发给聊天房窗口（tts:progress），让逐词字幕以约 160ms 粒度跟随语音。
ipcMain.on('tts-progress', (_e, p) => {
    try {
        global.__neuroTtsProgress = (p && typeof p === 'object') ? p : null
    } catch (e) { /* 忽略 */ }
    if (chatRoom && chatRoom.win && !chatRoom.win.isDestroyed()
    && chatRoom.win.webContents && !chatRoom.win.webContents.isDestroyed()) {
        try { chatRoom.win.webContents.send('tts:progress', p) } catch (e) { /* 忽略 */ }
    }
})

// 【2026-11-15 升级 C7】双击立绘 → 把聊天房拉到前台。
// 语义：她"抬头找你说话"。桌面窗口是全屏置顶且不抢焦点的，聊天房可能被
// 别的窗口盖住；这里只做 show + focus，不新建、不改状态。
ipcMain.on('room-focus', () => {
    if (!chatRoom || !chatRoom.win || chatRoom.win.isDestroyed()) {
        _diagLog('[room] 双击立绘但聊天房未开（show_chat_room=false？）')
        return
    }
    try {
        if (chatRoom.win.isMinimized && chatRoom.win.isMinimized()) chatRoom.win.restore()
        chatRoom.win.show()
        chatRoom.win.focus()
        chatRoom.win.moveTop()
        _diagLog('[room] 双击立绘 → 聊天房拉到前台')
    } catch (e) {
        _diagLog('[room] 拉前台失败: ' + (e && e.message))
    }
})

// 窗口拖动（渲染进程算出增量后由这里落地）
ipcMain.on('window-move', (event, { mouseX, mouseY }) => {
    const win = BrowserWindow.fromWebContents(event.sender)
    const [currentX, currentY] = win.getPosition()
    const { width: screenWidth, height: screenHeight } = screen.getPrimaryDisplay().workAreaSize
    let newX = currentX + mouseX
    let newY = currentY + mouseY
    newX = Math.max(-win.getBounds().width + 100, Math.min(newX, screenWidth - 100))
    newY = Math.max(-win.getBounds().height + 100, Math.min(newY, screenHeight - 100))
    win.setPosition(newX, newY)
})

// 鼠标穿透开关（悬停人物时临时关掉穿透，好让她能被拖动）
// 【2026-11-29 修 —— 抓取时鼠标一直闪 / 弹窗不跟手】
// 症状：在聊天房里拖 3D 大脑面板或聊天房里的弹窗时，光标不停闪、拖动会断。
// 根因：桌宠窗口是全屏透明置顶窗，它的穿透判定只看"指针在不在她身上"。
// 面板如果正好盖在她身上（她自己就常驻右下），指针一进面板 →
// 桌宠关穿透 → 桌面级窗口把鼠标抢走 → 聊天房收不到事件 → 拖动断 →
// 指针一动又落回她身上 → 再抢回来，如此高频来回 = 光标闪。
// 判据改成【指针此刻压在哪个窗口上】：如果指针在另一个有焦点的窗口
// （聊天房 / 配置窗 / 弹窗）范围内，桌宠一律不抢鼠标；指针在她身上
// 且在聊天房之外时，一切照旧能摸能拖。
function _isPetWindow(w) {
    try { return /index\.html/i.test(w.webContents.getURL()) } catch (e) { return false }
}
// 【2026-11-29 四次修 —— 去重】渲染端已经加了迟滞/限频，这里再兜一层：
// 同一个窗口连续收到完全相同的 (ignore, forward) 就直接返回，不碰
// setIgnoreMouseEvents。原因：每次调用都会让 Windows 重算命中与光标
// （WM_SETCURSOR），重复调用等于让光标重新闪一下。
const _ignoreState = new Map()   // winId -> { ignore, forward }
function _applyIgnore(win, ignore, forward) {
    const prev = _ignoreState.get(win.id)
    if (prev && prev.ignore === ignore && prev.forward === forward) return
    _ignoreState.set(win.id, { ignore, forward })
    win.setIgnoreMouseEvents(ignore, forward ? { forward: true } : undefined)
}
ipcMain.on('set-ignore-mouse-events', (event, { ignore, options }) => {
    const win = BrowserWindow.fromWebContents(event.sender)
    if (!win || win.isDestroyed()) return
    if (!ignore) {
        // 【2026-12-05 修"2D 模型拖不动/缩不了"】
        // 旧守卫：指针在任一聚焦窗口范围内就拒绝关穿透——桌宠是 screen-saver
        // 级全屏置顶，模型盖在聊天房上时指针必然"也在聊天房范围内"，
        // 于是拖动/滚轮全被这条守卫拦死。模型在最上层 = 用户看到她并要摸她，
        // 渲染端 _hitModel 已确认指针在模型上才发 ignore:false，这里不再拦。
        // 只有当桌宠不是置顶（异常降级）时才做让位判断，保持原意图。
        if (!win.isAlwaysOnTop()) {
            const focused = BrowserWindow.getFocusedWindow()
            if (focused && !focused.isDestroyed() && !_isPetWindow(focused)) {
                try {
                    const p = screen.getCursorScreenPoint()
                    const b = focused.getBounds()
                    if (p.x >= b.x && p.x < b.x + b.width &&
                        p.y >= b.y && p.y < b.y + b.height) {
                        return   // 指针压在别的窗口上且桌宠不在顶层：让位
                    }
                } catch (e) { /* 取不到就按原逻辑走 */ }
            }
        }
    }
    _applyIgnore(win, !!ignore, !!(options && options.forward))
})
// 窗口关掉时清掉状态，避免 id 复用后"以为已经是穿透状态"而不敢再设置
app.on('browser-window-created', (_e, w) => {
    w.once('closed', () => { try { _ignoreState.delete(w.id) } catch (e) {} })
})

// 请求置顶
ipcMain.on('request-top-most', (event) => {
    const win = BrowserWindow.fromWebContents(event.sender)
    win.setAlwaysOnTop(true, 'screen-saver')
})

// 保存配置（先备份成 .bak）
ipcMain.handle('save-config', async (event, configData) => {
    try {
        if (fs.existsSync(CONFIG_PATH())) {
            fs.copyFileSync(CONFIG_PATH(), `${CONFIG_PATH()}.bak`);
        }
        fs.writeFileSync(CONFIG_PATH(), JSON.stringify(configData, null, 2), 'utf8');

        const result = await dialog.showMessageBox({
            type: 'info',
            title: '配置已保存',
            message: '配置已成功保存',
            detail: '需要重启应用以应用新配置。现在重启应用吗？',
            buttons: ['是', '否'],
            defaultId: 0
        });

        if (result.response === 0) {
            app.relaunch();
            hardExit();
        }

        return { success: true };
    } catch (error) {
        console.error('保存配置失败:', error);
        return { success: false, error: error.message };
    }
});

// 读取配置
ipcMain.handle('get-config', async (event) => {
    try {
        if (!fs.existsSync(CONFIG_PATH())) {
            ensureConfigExists();
        }
        const configData = fs.readFileSync(CONFIG_PATH(), 'utf8');
        return { success: true, config: JSON.parse(configData) };
    } catch (error) {
        console.error('获取配置失败:', error);
        return { success: false, error: error.message };
    }
});

// 用系统默认程序打开配置文件
ipcMain.handle('open-config-editor', async (event) => {
    const win = BrowserWindow.fromWebContents(event.sender);
    openConfigEditor(win);
    return { success: true };
});


// 手动更新 Live2D 模型（换模型后调用）
ipcMain.handle('update-live2d-model', async (event) => {
    try {
        updateLive2DModelPath()

        // 通知渲染进程需要重新加载以应用新模型
        const win = BrowserWindow.fromWebContents(event.sender)
        win.reload()

        return { success: true, message: '模型已更新，页面将重新加载' }
    } catch (error) {
        console.error('手动更新模型时出错:', error)
        return { success: false, message: `更新失败: ${error.message}` }
    }
})

// ============================================================================
// ============================================================================
// 【作用】2026-11-08 聊天房 C++ 自主编码：结构化房间指令。
//   与 desktop-command 严格分开 —— 不 spawn PowerShell、不模拟键盘，
//   代码原文经 room:cmd 直接送进聊天房 #cppeditor（空格/缩进/换行 100% 保真）。
//   cpp_set_code / cpp_get_code / cpp_visual_inspect / cpp_run / cpp_debug
// ============================================================================
const ROOM_OPS_MAIN = new Set([
    'cpp_set_code', 'cpp_get_code', 'cpp_visual_inspect', 'cpp_run', 'cpp_debug'
])

function _roomSend(payload) {
    if (!chatRoom || !chatRoom.win || chatRoom.win.isDestroyed()) {
        return { ok: false, msg: '聊天房窗口还没打开' }
    }
    try {
        chatRoom.win.webContents.send('room:cmd', payload)
        return { ok: true, msg: '已送到聊天房' }
    } catch (e) {
        return { ok: false, msg: '转发失败: ' + (e && e.message) }
    }
}

ipcMain.handle('room-command', async (_e, payload) => {
    try {
        if (!payload || typeof payload !== 'object') return { ok: false, msg: '指令格式不对' }
        const op = String(payload.op || '')
        if (!ROOM_OPS_MAIN.has(op)) return { ok: false, msg: '不认识的房间操作：' + op }
        const code = typeof payload.code === 'string' ? payload.code : ''
        const r = _roomSend({
            op: op,
            code: code,
            mode: op === 'cpp_debug' ? 'debug' : 'run'
        })
        if (!r.ok) return r

        if (op === 'cpp_set_code') {
            const lines = code.split('\n').length
            _diagLog(`[room] cpp_set_code ${lines} 行 / ${code.length} 字符 → #cppeditor`)
            return { ok: true, msg: `代码已写入 C++ 编辑器：${lines} 行 / ${code.length} 字符。` }
        }
        if (op === 'cpp_run' || op === 'cpp_debug') {
            _diagLog(`[room] ${op}`)
            return { ok: true, msg: op === 'cpp_debug' ? '已点 ⚙ DEBUG 编译。' : '已点 ▶ RUN 编译运行。' }
        }
        if (op === 'cpp_visual_inspect') {
            // 让聊天房在视觉抓帧中【不被涂黑】12 秒（selfMaskRects 会读这个时间戳），
            // 同时拉到前台，桌宠才真的能"看见"整块代码。
            // 【2026-12-05】原来这里还有一句 setContentProtection(false) ——
            // 那是配合"常开 setContentProtection(true)"的开关动作，每次调用都会
            // 改 WDA_EXCLUDEFROMCAPTURE → DWM 全屏重合成 → 与录屏软件抢资源
            //   → 黑帧闪烁。现在窗口级捕获排除【整个删掉了】，视觉"不自视"
            //   改由帧上涂黑实现（js/vision-pump.js），所以这里不需要再动它。
            global.__roomVisualUntil = Date.now() + 12000
            try {
                chatRoom.win.show()
                chatRoom.win.moveTop()
            } catch (e) { /* 单个窗口动作失败不影响后端的结构化读回 */ }
            _diagLog('[room] cpp_visual_inspect 聊天房对视觉可见 12s')
            return { ok: true, msg: '聊天房 C++ 面板已对视觉可见 12 秒，可检查全局代码。' }
        }
        if (op === 'cpp_get_code') {
            // 直接读 textarea，作为后端镜像之外的第二重校验。
            try {
                const cur = await chatRoom.win.webContents.executeJavaScript(
                    "(function(){var e=document.getElementById('cppeditor');return e?e.value:''})()")
                const s = String(cur || '')
                return { ok: true, msg: `编辑器当前 ${s.split('\n').length} 行 / ${s.length} 字符。` }
            } catch (e) {
                return { ok: true, msg: '编辑器读回失败，已改用后端镜像。' }
            }
        }
        return { ok: true, msg: '已送到聊天房' }
    } catch (e) {
        return { ok: false, msg: '房间指令异常: ' + (e && e.message) }
    }
})

// §11.4  粉色光标系统：Neuro 输入开关（Ctrl+Shift+M / 聊天房按钮共用）
// ============================================================================
// §11.4b  录音开关（聊天房 MIC 按钮 ↔ 桌宠主窗的 ASR）
// 麦克风真身在渲染层（js/asr-processor.js），主进程只做转发与广播：
//   · 聊天房点按钮 → ipcMain.handle('mic-toggle') → 主窗 webContents.send('mic:toggle')
//   · 主窗切完真正状态 → ipcRenderer.send('mic:state', {on}) → 这里缓存并广回聊天房
// 为什么不在主进程直接管：suspendMic/resumeMic 要动音频流、清缓冲、和后端同步，
// 那些逻辑全在渲染层，主进程复制一份必然跟真实状态漂移。
// ============================================================================
let micState = { on: true, at: 0 }
ipcMain.handle('mic-state', async () => micState)
ipcMain.handle('mic-toggle', async () => {
    try {
        if (mainWindowRef && !mainWindowRef.isDestroyed()) {
            mainWindowRef.webContents.send('mic:toggle')
        }
    } catch (e) { /* 主窗还没起来也不炸 */ }
    // 先把"乐观状态"回给按钮（主窗真实状态稍后会覆盖它）
    micState = { on: !micState.on, at: Date.now(), pending: true }
    return micState
})
ipcMain.on('mic:state', (_e, st) => {
    micState = { on: !!(st && st.on), at: Date.now() }
    for (const w of BrowserWindow.getAllWindows()) {
        try {
        if (!w.isDestroyed() && w.webContents && !w.webContents.isDestroyed()) w.webContents.send('mic-state', micState)
    } catch (e) { }
    }
})

ipcMain.handle('agent-cursor-state', async () => agentCursor.getState())
// 粉色光标渲染层（独立置顶窗）每次落位都把真实坐标报上来：
// 主进程记住它 + throttled POST 给后端【执行层】；她看得见自己靠视觉看图。
ipcMain.on('agent-cursor-position', (_e, p) => {
    if (!p) return
    agentCursor.setPosition(p.x, p.y)
})
ipcMain.handle('agent-cursor-pos', async () => agentCursor.getPosition())

// 【2026-12-12】粉色光标的视觉定位(visionLocateCursor)与伺服实例(pinkServo)已删除。
// mouse_move 现在的真实闭环在 CommandRouter（SetCursorPos+GetCursorPos 读回校验），
// 落点在 main.js 经典执行路径，无需粉色中介。

ipcMain.handle('agent-cursor-toggle', async () => {
    const st = agentCursor.toggle()
    // 广播给所有窗口（主窗粉色指针 + 聊天房按钮），保持状态一致
    for (const w of BrowserWindow.getAllWindows()) {
        try { if (!w.isDestroyed()) w.webContents.send('agent-cursor-state', st) } catch (e) { }
    }
    return afterAgentCursorChange(st)
})
ipcMain.handle('agent-cursor-set', async (_e, enabled) => {
    const st = agentCursor.setEnabled(enabled)
    for (const w of BrowserWindow.getAllWindows()) {
        try { if (!w.isDestroyed()) w.webContents.send('agent-cursor-state', st) } catch (e) { }
    }
    return afterAgentCursorChange(st)
})

// §11.5  桌面控制：鼠标/键盘指令（来自前端 js/command-router.js）
// ============================================================================
// 前端把后端下发的 desktop_cmd 通过 ipcRenderer.invoke('desktop-command') 交过来，
// 这里做【第三层校验】（后端、前端各校验过一次），再真正用 PowerShell 动鼠标键盘。
// 破坏性组合键（alt+f4 / shift+delete）先弹原生确认框，等用户拍板再动。
// 渲染进程把桌面指令链路的每一步同步进主进程日志，便于排查「她没动手」
ipcMain.on('desktop-log', (_e, msg) => {
    _diagLog('[desktop] ' + String(msg || '').slice(0, 300))
})

ipcMain.handle('desktop-command', async (event, payload) => {
    try {
        if (!payload || typeof payload !== 'object') {
            return { ok: false, msg: '指令格式不对' }
        }
        // 第三层校验：参数 schema + 白名单（与前端/后端一致）
        const v = CommandRouter.validateDesktopCmd({ op: payload.op, args: payload.args })
        if (!v.ok) {
            return { ok: false, msg: v.error }
        }
        // 破坏性组合键：弹原生确认框
        if (v.needsConfirm) {
            try {
                const { response } = await dialog.showMessageBox({
                    type: 'question',
                    buttons: ['取消', '执行'],
                    defaultId: 1,
                    title: '确认操作',
                    message: `即将执行 ${v.op}（${JSON.stringify(v.args)}），确定吗？`,
                })
                if (response !== 1) {
                    return { ok: false, msg: '用户已取消' }
                }
            } catch (e) {
                return { ok: false, msg: '未能确认' }
            }
        }
        // 【2026-12-12 白鼠标语义】get_cursor_pos 不再返回粉色虚拟坐标，
        // 落到下面经典 PowerShell 路径读真实 GetCursorPos（回执补结构化 x/y）。
        // 【不带坐标的点击】用最近一次真实落点（agentCursor 已在 verify 回执里同步）。
        if ((v.op === 'mouse_click' || v.op === 'mouse_double_click')
            && typeof v.args.x !== 'number') {
            const p = agentCursor.getPosition()
            v.args.x = p.x
            v.args.y = p.y
        }
        // 【仲裁】总开关永远一票否决（你随时一键接管）。
        // 【2026-12-12】粉色假光标退役后，mouse_move/click/scroll 都是真实白鼠标操作，
        // 因此【不再豁免】—— 用户 2 秒内有输入就让位（用户优先）；用户离开（idle>2s）
        // 时 Neuro 才能自主移动。这正是"以白色鼠标为主 + 自主但不抢鼠标"。
        // get_cursor_pos 只读不操作，无需让位。
        if (!agentCursor.isEnabled()) {
            _diagLog(`[desktop] 让位 ${v.op}: Neuro 输入已被关闭`)
            return { ok: false, msg: 'yielded: Neuro 输入已被关闭', yielded: true }
        }
        if (v.op !== 'get_cursor_pos') {
            const y = await agentCursor.shouldYield()
            const isTrain = payload && payload.source === 'train'
            if (y.yield && !(isTrain && y.reason !== 'disabled')) {
                const reason = y.reason === 'disabled' ? 'Neuro 输入已被关闭' : '用户正在操作（白色优先）'
                _diagLog(`[desktop] 让位 ${v.op}: ${reason} (idle=${y.idleMs}ms)`)
                return { ok: false, msg: 'yielded: ' + reason, yielded: true }
            }
        }
        const built = CommandRouter.buildPowerShellCommand(v.op, v.args)
        if (!built.ok) {
            return { ok: false, msg: built.error }
        }
        // 【2026-11-06 修】原来 spawn('powershell') 依赖 PATH；Electron 被
        // 便携脚本/启动器拉起时 PATH 可能不含 System32，指令会静默失败。
        // 直接用绝对路径，并把「收到 / 结果」写进主进程日志，肉眼可查。
        _diagLog(`[desktop] 执行 ${v.op} ${JSON.stringify(v.args)}`)
        const psExe = path.join(process.env.SystemRoot || 'C:\\Windows',
            'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
        if (!fs.existsSync(psExe)) {
            _diagLog(`[desktop] 找不到脚本宿主: ${psExe}`)
            return { ok: false, msg: '找不到脚本宿主: ' + psExe }
        }
        // 【2026-12-12】粉色 overlay 退役：不再广播 'agent-cursor-move' 画箭头。
        // 但 agentCursor 的逻辑坐标仍要同步（供"无坐标点击=点在当前位置"用）。
        // mouse_move 现在直接走真实鼠标，逻辑坐标在下面经典路径里由回执更新。
        if ((v.op === 'mouse_click' || v.op === 'mouse_double_click' || v.op === 'mouse_scroll')
            && typeof v.args.x === 'number' && typeof v.args.y === 'number') {
            agentCursor.setPosition(v.args.x, v.args.y)
        }
        // 【2026-12-12 用户拍板 —— 粉色假光标退役，改为直接驱动真实白鼠标】
        // 旧版 mouse_move 在这里早返回，只调 pinkServo.moveTo() 改虚拟坐标+画粉色箭头，
        // 从不 SetCursorPos —— 所以"让她移动鼠标"实际白鼠标一动不动。
        // 现在删掉该早返回：mouse_move 落到下面 2001-2048 的经典 PowerShell 路径，
        // 即 CommandRouter.buildPowerShellCommand('mouse_move') 生成的
        // SetCursorPos+GetCursorPos 读回校验闭环（DPI 补偿、容 12px、最多 3 轮）。
        // 这就是"Neuro 直接移动你的白色鼠标"，无需粉色中介。
        // 【2026-12-12 停用无光标点击】粉色假光标退役、改为白鼠标直驱后，
        // Cursorless 的 raceGuard 会把"AI 光标恒在目标附近"误判成 USER_WON
        // （任何近期键盘输入都触发），导致点击被错误让位。故停用，让 click
        // 也走下面的真实 SetCursorPos+点击闭环。保留代码供回退（改下面 false 为 true）。
        const CURSORLESS_ENABLED = false
        // 【无光标点击优先】mouse_click / double_click 带坐标时，先尝试直接把点击
        // 投递给坐标下的窗口（WM_LBUTTONDOWN/UP），全程不动系统光标 → 你的白色
        // 鼠标不受影响。仅当目标不支持（FALLBACK，如网页/Canvas/游戏）才继续
        // 走下面的经典 SetCursorPos 闭环。
        if (CURSORLESS_ENABLED && (v.op === 'mouse_click' || v.op === 'mouse_double_click')
            && typeof v.args.x === 'number' && typeof v.args.y === 'number') {
            const cl = Cursorless.buildCursorlessClick(v.args.x, v.args.y, v.args.button || 'left', v.op === 'mouse_double_click')
            if (cl.ok) {
                const clRes = await new Promise((resolve) => {
                    const ps = spawn(psExe, ['-NoProfile', '-NonInteractive', '-Command', cl.command], { windowsHide: true })
                    let out = '', done = false
                    const t = setTimeout(() => { try { ps.kill() } catch (e) { } }, 4000)
                    const fin = (r) => { if (done) return; done = true; clearTimeout(t); resolve(r) }
                    ps.stdout.on('data', (d) => { out += d.toString() })
                    ps.on('error', () => fin('FALLBACK'))
                    ps.on('close', () => fin(out.trim()))
                })
                // 【谁先点到算谁的】用户白色鼠标在 150ms 内点过同一区域 → 用户赢
                if (/^USER_WON/.test(clRes)) {
                    _diagLog(`[desktop] 用户先点到 → 本次让位 ${v.op} @${v.args.x},${v.args.y} (${clRes})`)
                    return { ok: false, yielded: true, userWon: true,
                        msg: 'user clicked that spot first - his white pointer won this one' }
                }
                if (/^CURSORLESS_OK/.test(clRes)) {
                    _diagLog(`[desktop] 无光标点击成功 ${v.op} @${v.args.x},${v.args.y} (白色光标未动)`)
                    return { ok: true, msg: 'done（无光标投递，你的鼠标未受影响）', cursorless: true }
                }
                _diagLog(`[desktop] 无光标点击 FALLBACK → 经典路径 ${v.op}`)
                // 回退路径会动白色鼠标 —— 这里才真正需要"白色优先"让位
                const yb = await agentCursor.shouldYield()
                if (yb.yield && !(payload && payload.source === 'train' && yb.reason !== 'disabled')) {
                    const reason = yb.reason === 'disabled' ? 'Neuro 输入已被关闭' : '用户正在操作（白色优先）'
                    _diagLog(`[desktop] 让位 ${v.op}(经典回退): ${reason}`)
                    return { ok: false, msg: 'yielded: ' + reason, yielded: true }
                }
            }
        }
        // 【无光标滚轮】带坐标时把 WM_MOUSEWHEEL / WM_MOUSEHWHEEL 直接投递给
        // 粉色光标下的窗口，全程不动你的白色鼠标。目标不认投递消息才回退。
        if (CURSORLESS_ENABLED && v.op === 'mouse_scroll' && typeof v.args.x === 'number' && typeof v.args.y === 'number') {
            const cs = Cursorless.buildCursorlessScroll(v.args.x, v.args.y, v.args.amount, v.args.direction)
            if (cs.ok) {
                const csRes = await new Promise((resolve) => {
                    const ps = spawn(psExe, ['-NoProfile', '-NonInteractive', '-Command', cs.command], { windowsHide: true })
                    let out = '', done = false
                    const t = setTimeout(() => { try { ps.kill() } catch (e) { } }, 4000)
                    const fin = (r) => { if (done) return; done = true; clearTimeout(t); resolve(r) }
                    ps.stdout.on('data', (d) => { out += d.toString() })
                    ps.on('error', () => fin('FALLBACK'))
                    ps.on('close', () => fin(out.trim()))
                })
                if (/^USER_WON/.test(csRes)) {
                    _diagLog(`[desktop] 用户先滚动 → 本次让位 (${csRes})`)
                    return { ok: false, yielded: true, userWon: true, msg: 'user acted there first' }
                }
                if (/^CURSORLESS_OK/.test(csRes)) {
                    _diagLog(`[desktop] 无光标滚轮成功 ${v.args.direction} @${v.args.x},${v.args.y}`)
                    return { ok: true, msg: 'scrolled（无光标投递，你的鼠标未受影响）', cursorless: true }
                }
                _diagLog('[desktop] 无光标滚轮 FALLBACK → 经典路径')
                const ys = await agentCursor.shouldYield()
                if (ys.yield && !(payload && payload.source === 'train' && ys.reason !== 'disabled')) {
                    const reason = ys.reason === 'disabled' ? 'Neuro 输入已被关闭' : '用户正在操作（白色优先）'
                    return { ok: false, msg: 'yielded: ' + reason, yielded: true }
                }
            }
        }
        return await new Promise((resolve) => {
            const ps = spawn(psExe, ['-NoProfile', '-NonInteractive', '-Command', built.command], {
                windowsHide: true,
            })
            // 【2026-12-19】登记在途指令：MOUSE 关闭瞬间会 kill 它们（立即停手）
            activeInputPs.add(ps)
            let out = ''
            let err = ''
            let settled = false
            let killTimer = null
            const done = (r) => {
                try { activeInputPs.delete(ps) } catch (e) { }
                if (settled) return
                settled = true
                clearTimeout(killTimer)
                _diagLog(`[desktop] 结果 ${v.op} ok=${r.ok} ${String(r.msg || '').slice(0, 160)}`)
                resolve(r)
            }
            // Add-Type 首次编译偶尔会卡住，12 秒后强制收尾，别让指令永远悬着
            killTimer = setTimeout(() => {
                try { ps.kill() } catch (e) { /* 忽略 */ }
                done({ ok: false, msg: '执行超时（12s）' })
            }, 12000)
            ps.stdout.on('data', (d) => { out += d.toString() })
            ps.stderr.on('data', (d) => { err += d.toString() })
            ps.on('error', (e) => done({ ok: false, msg: '启动脚本宿主失败: ' + e.message }))
            ps.on('close', (code) => {
                const text = out.trim()
                // 【2026-11-06 修】把闭环回读的真实坐标带回回执。
                // 旧版把 'MISS x,y' 判成失败后只回 '退出码 0 ...'，偏差量全丢，
                // LLM 只知道自己没点对，不知道差在哪 → 无法二次修正。
                const verify = /VERIFY\s+(\d+),(\d+)/.exec(text)
                const miss = /MISS\s+(-?\d+),(-?\d+)/.exec(text)
                let ok
                let msg
                let extra = null
                if (v.op === 'get_cursor_pos') {
                    ok = code === 0 && /^\d+,\d+$/.test(text)
                    msg = text
                    if (ok) {
                        const xy = text.split(',')
                        extra = { x: Number(xy[0]), y: Number(xy[1]), pink: false }
                        try { agentCursor.setPosition(extra.x, extra.y) } catch (e) { }
                    }
                } else if (verify) {
                    ok = true
                    // 【2026-12-12】把白鼠标的真实落点同步回逻辑坐标，
                    // 供"无坐标点击=点在当前位置"用（粉色坐标已退役）。
                    try { agentCursor.setPosition(Number(verify[1]), Number(verify[2])) } catch (e) { }
                    msg = `光标已落到 ${verify[1]},${verify[2]}（闭环校验通过）`
                } else if (miss) {
                    ok = false
                    try { agentCursor.setPosition(Number(miss[1]), Number(miss[2])) } catch (e) { }
                    msg = `光标没对上，实际落在 ${miss[1]},${miss[2]}（3 次修正后仍超 12px）`
                } else {
                    ok = code === 0 && /OK|SENT/.test(text)
                    msg = ok ? 'done' : `退出码 ${code} ${err.slice(0, 300)}`.trim()
                }
                done(extra ? { ok, msg, ...extra } : { ok, msg })
            })
        })
    } catch (e) {
        return { ok: false, msg: '主进程执行异常: ' + (e && e.message ? e.message : e) }
    }
})

// ============================================================================
// §11.6  训练面板（2026-12-04 学习闭环）：80×80 网格窗口 + 决策坐标换算
// ============================================================================
// 面板页 js/train-panel.html 只做三件事：画格子、执行脑的决策（经
// desktop-command 注入鼠标/键盘）、回报事件。判定与多巴胺都在后端
// backend/train_panel.py。窗口内容区的屏幕坐标由 'train-bounds' 提供——
// 页面把"格子中心"换算成绝对坐标时必须用它，不能靠 screenX 估边框。
let trainWin = null

ipcMain.handle('open-train-panel', async () => {
    try {
        if (trainWin && !trainWin.isDestroyed()) {
            trainWin.show(); trainWin.focus()
            return { ok: true, msg: '训练面板已在' }
        }
        trainWin = new BrowserWindow({
            width: 700, height: 820,
            minWidth: 480, minHeight: 560,
            title: 'Neuro · 训练面板',
            backgroundColor: '#14161c',
            autoHideMenuBar: true,
            webPreferences: {
                nodeIntegration: true,
                contextIsolation: false,
            },
        })
        trainWin.on('closed', () => { trainWin = null })
        trainWin.loadFile('js/train-panel.html')
        return { ok: true, msg: '训练面板已打开' }
    } catch (e) {
        return { ok: false, msg: '打开训练面板失败: ' + (e && e.message) }
    }
})

ipcMain.handle('train-bounds', async (event) => {
    try {
        // 【2026-12-04 聊天房内嵌面板】谁调用就返回谁的窗口坐标。
        // 旧写法优先 trainWin，聊天房里的 STUDY 面板请求时会拿到独立训练窗的
        // 坐标 → 决策注入的点击落点全错。现在优先调用方自己的 webContents。
        const w = BrowserWindow.fromWebContents(event && event.sender)
            || ((trainWin && !trainWin.isDestroyed()) ? trainWin : null)
        if (!w) return { x: 0, y: 0, width: 0, height: 0 }
        // 内容区屏幕坐标（DIP）——与 desktop-command 的坐标同一空间
        return w.getContentBounds()
    } catch (e) {
        return { x: 0, y: 0, width: 0, height: 0 }
    }
})

// ============================================================================
// §12  生命周期与信号
// ============================================================================

// 退出时若后端是本进程拉起的，一并关闭（start_neuro.bat 已启动的不会杀）
// 【2026-11-21】旧版 backendProcess.kill() 只杀后端自己，后端拉起的果蝇脑（6007）
// 会变成孤儿一直烧 CPU。现在：① 先请后端收掉桥（优雅存盘）；② 再按进程树杀。
function killBackendIfOwned() {
    if (!backendProcess || backendProcess.killed) return;
    const pid = backendProcess.pid
    // 【2026-11-21 孤儿/存盘修复】旧版先发 bridge/stop 又立刻 taskkill /F：
    // ① 脑桥刚收到优雅停机请求、还没存盘就被强杀，state 可能写到一半损坏；
    // ② taskkill 的 /F 是强杀，后端 lifespan 的 shutdown（里面才真正收脑桥）
    //    根本没机会跑。
    // 现在改为【同步等待】后端优雅退出：发 /v1/bridge/stop 让脑桥巩固存盘，
    // 再给后端一点时间走完 lifespan shutdown（其 finally 会 _bridge_stop 收桥），
    // 最后才 taskkill 树杀兜底（防后端卡死时留孤儿）。
    // 先请后端收掉脑桥（脑桥会优雅存盘再退）。
    try {
        const http = require('http')
        const req = http.request({ host: '127.0.0.1', port: 6006, path: '/v1/bridge/stop',
            method: 'POST', timeout: 4000 }, () => {})
        req.on('error', () => {})
        req.end()
    } catch (e) { /* 忽略 */ }
    // 同步等待后端自己退出（最多 ~2.5s）。后端 exit 会走 lifespan shutdown
    // 的 finally（那里还有一道 _bridge_stop 兜底收脑桥），保证 state 存盘完整。
    const { spawnSync } = require('child_process')
    const t0 = Date.now()
    let stopped = false
    while (Date.now() - t0 < 2500) {
        if (backendProcess.exitCode !== null || backendProcess.killed) { stopped = true; break }
        try {
            const out = spawnSync('tasklist', ['/FI', 'PID eq ' + pid, '/NH'],
                { windowsHide: true, encoding: 'utf8' })
            if (!out.stdout || !out.stdout.includes(String(pid))) { stopped = true; break }
        } catch (e) { stopped = true; break }
        spawnSync('ping', ['127.0.0.1', '-n', '2'], { windowsHide: true, stdio: 'ignore' })
    }
    if (!stopped) {
        // 兜底：后端没在 2.5s 内自己退，树杀（含脑桥孙进程）。
        try {
            const { execFileSync } = require('child_process')
            execFileSync('taskkill', ['/PID', String(pid), '/T', '/F'],
                { windowsHide: true, stdio: 'ignore' })
        } catch (e) {
            try { backendProcess.kill() } catch (e2) {}
        }
    }
}
app.on('will-quit', () => {
    killBackendIfOwned();
});

// Ctrl+C / SIGINT：同样先总结再退出
process.on('SIGINT', () => {
    console.log('[main] 收到 SIGINT，先存记忆再退出');
    flushMemoryBeforeQuit();
});

app.on('activate', () => {
    // 【2026-12-12】粉色光标 overlay 已退役，不再重建。
    if (!mainWindowRef || mainWindowRef.isDestroyed()) createWindow()
})

// ============================================================================
// 变更记录（每次改动都往这里加一行 —— 给下一次"记忆中断"的人看）
// ============================================================================
// 2026-11-04  按职责分区重写整个文件：抽出 §0~§12 目录导航、硬约定清单、
//            常量集中（端口/路径/退出状态）、快捷键集中到 registerShortcuts、
//            退出流程的两套语义写清并共用状态变量。功能行为保持不变。
// 2026-10-31  后端看门狗重写（单飞守卫 + 落盘日志 + 子进程退出即重拉）。
// 2026-10-17  截图改用 disp.bounds（原来写 disp.boundingBox 直接抛 TypeError）。
// 2026-10-30  退出改为「等渲染进程回报 memory-flushed 才真正退出」。
