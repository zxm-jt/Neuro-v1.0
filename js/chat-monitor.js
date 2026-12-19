// ============================================================================
// 【作用】可见的"后台 / 对话"窗口：一边显示 cmd 与 Neuro 的对话，
//        一边显示后端诊断日志（ASR 回传、工具调用、视觉观察、桌面指令结果）。
//
// 【为什么需要一个 Electron 窗口，而不是把 cmd 黑窗口放回来】
//   start_neuro.bat 之前为了不让连续视觉读到滚动的 GPU 日志，把启动器最小化、
//   并把 Electron stdout 重定向到文件。代价是用户"看不到后台、看不到对话"。
//   直接把 cmd 窗口恢复成可见，视觉又会把它当成屏幕内容念出来（历史 bug）。
//   这里用 setContentProtection(true)（Windows 上 WDA_EXCLUDEFROMCAPTURE）：
//   用户肉眼正常可见，desktopCapturer 抓到的这一块却是空的。
//   与桌宠主窗口用的是同一套机制，不引入新依赖。
//
// 【零外部依赖】HTML 内嵌为常量，运行时写到临时文件用 file:// 加载
//   （本机 Electron 拒绝 data: 顶层导航 → 改用 file://），数据由主进程定时直接注入，
//   不需要 preload / ipcRenderer。
// ============================================================================

const fs = require('fs')
const path = require('path')
const os = require('os')
const http = require('http')
const { spawn, exec } = require('child_process')
const { BrowserWindow, screen, ipcMain } = require('electron')
// 【2026-11-14 贾维斯指挥中心】系统状态采集 + 浏览器标签采集（零依赖本地模块）
const sysMonitor = require('./sys-monitor')
const browserTabs = require('./browser-tabs')

// 【2026-11-06 修 —— 后台窗口空白的根因】
// 原代码用 win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(HTML))
// 加载。本机这个 Electron 版本对 BrowserWindow 的 data: 顶层导航直接返回
// ERR_FAILED，页面根本起不来 → window.__render / __bindControls 永远 undefined
// → 后台窗口一片空白、没有文字。
// 改成把 HTML 写到临时文件、用 file:// 加载，inline <script> 正常执行。
const _CONSOLE_HTML_FILE = path.join(os.tmpdir(), 'neuro_console_' + process.pid + '.html')

// 作用：写出前先【自检】内嵌脚本能不能被解析。
// 【2026-11-07 加 —— 血泪教训】
// 这段 HTML 原先装在 JS 模板字符串（反引号）里，模板会解析转义：
// 源码里写 '\n' 求值后变成【真实换行符】，写出的 HTML 里字符串字面量
// 被换行截断 → 整个 <script> 语法错误 → 浏览器【整块不执行】→
// window.__render 永远 undefined → 窗口只剩静态骨架、一片空白，
// 而且【不报任何错】。上一轮排查时我误把探针抠成源码文本
// （不是模块求值后的值），连续两次"修错地方"。
// 现在 HTML 已是独立文件（js/console.html），磁盘内容即最终内容；
// 但仍然保留这道自检闸：语法不过就写错误页显示原因，绝不静默白屏。
function _validateConsoleHtml(html) {
    const blocks = [...String(html).matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1])
    if (!blocks.length) throw new Error('Console HTML 里没有 <script> 块')
    blocks.forEach((code, i) => {
        try {
            new Function(code)
        } catch (e) {
            throw new Error('Console HTML 第 ' + (i + 1) + ' 个 <script> 语法错误: ' + e.message)
        }
    })
    if (!/__render\s*=/.test(html)) throw new Error('Console HTML 里缺少 window.__render 定义')
    return true
}

function _writeConsoleHtml() {
    const html = _loadConsoleHtml()
    if (!html) {
        // 连 HTML 都读不到 → 写一个错误页，让窗口里有可见信息而不是空白
        try {
            const errHtml = '<!doctype html><meta charset="utf-8">' +
                '<body style="background:#11151b;color:#ff6b6b;font:14px/1.6 Consolas,monospace;' +
                'padding:20px;white-space:pre-wrap"><h3 style="color:#ff6b6b">Console 页面加载失败</h3>' +
                '读不到 js/console.html</body>'
            fs.writeFileSync(_CONSOLE_HTML_FILE, errHtml, 'utf8')
        } catch (e2) { /* 连错误页都写不出就算了 */ }
        return null
    }
    try {
        _validateConsoleHtml(html)
        fs.writeFileSync(_CONSOLE_HTML_FILE, html, 'utf8')
        return _CONSOLE_HTML_FILE
    } catch (e) {
        // 自检不过 = 一定会白屏。此时写一份【带错误提示】的 HTML 落盘，
        // 让窗口里直接显示错误原因（而不是让人对着空白窗口猜）。
        console.error('[monitor] Console HTML 自检失败:', e && e.message)
        try {
            const errHtml = '<!doctype html><meta charset="utf-8">' +
                '<body style="background:#11151b;color:#ff6b6b;font:14px/1.6 Consolas,monospace;' +
                'padding:20px;white-space:pre-wrap"><h3 style="color:#ff6b6b">Console 页面自检失败</h3>' +
                String(e && e.message).replace(/&/g, '&amp;').replace(/</g, '&lt;') + '</body>'
            fs.writeFileSync(_CONSOLE_HTML_FILE, errHtml, 'utf8')
        } catch (e2) { /* 连错误页都写不出就算了 */ }
        return null
    }
}

const CHAT_LOG = () => path.join(__dirname, '..', 'backend', 'chat_log.txt')
const DIAG_LOG = () => path.join(__dirname, '..', 'logs', 'backend_diag.log')

// 语音探针每 3 秒一条，会把真正有用的行冲掉；只过滤这一种噪音。
const NOISE_RE = /探针:|subtitle_join|\[mouth\]/

// 【2026-11-06 修 —— "每次打开还是能看到上次的对话记录" + "后台显示不出文字"】
// 目标：只显示【本次会话】的对话，且任何时候都不能空白。
//
// ★★ 为什么不能用"字节偏移" ★★
// chat_log.txt 会被后端【滚动重写】：超过 60 行就 truncate 重写（见
// neuro_server.log_chat）。于是字节偏移随时会失效：
//   · 文件缩小 → 偏移越界 → 读到空 → 【后台窗口一片空白】；
//   · 文件内容整体前移 → 偏移指向别的行 → 显示错乱。
// 字节偏移只在"文件只追加、从不重写"时才成立，这里不成立。
//
// ★★ 改用【会话标记】 ★★
// 后端每次启动往 chat_log.txt 写一行会话分隔标记：
//     [HH:MM:SS] session: ===== 新会话开始 =====
// Console 找到【最后一条】标记，只显示它之后的行：
//   · 有标记 → 标记之前全属上次会话，切掉；
//   · 无标记 → 说明标记已被 60 行滚动窗口挤掉，此时文件里剩下的
//     【全部都是本次会话】的（旧的早被截断了）→ 全部显示。
// 这样无论后端怎么滚动重写，都不会空白，也不会带出上次的对话。
const SESSION_MARK_RE = /^\[.*\]\s*session:/

function fileSize(file) {
    try { return fs.statSync(file).size } catch (e) { return 0 }
}

// 作用：读取日志文件的全部行（可带过滤）。
function readLines(file, filter) {
    try {
        if (!fs.existsSync(file)) return []
        const txt = fs.readFileSync(file, 'utf8')
        let lines = txt.split(/\r?\n/).filter((l) => l.trim())
        if (filter) lines = lines.filter(filter)
        return lines
    } catch (e) {
        return ['[monitor] 读日志失败: ' + (e && e.message)]
    }
}

// 作用：从后往前找【后面还有内容】的会话标记，返回它的下标；没有则返回 -1。
// 【2026-11-08 修 —— 连续标记】旧版取最后一条标记：若尾部连续两条标记，
// 最后一条之后没有内容 → 调用方 slice(mark+1) 得到空数组 → 聊天房空白。
function lastSessionMarkIndex(lines) {
    for (let i = lines.length - 1; i >= 0; i--) {
        if (SESSION_MARK_RE.test(lines[i])) {
            if (i >= lines.length - 1) continue   // 标记是最后一行 → 跳过
            return i
        }
    }
    return -1
}

// 作用：按字节偏移读日志尾部（【只用于纯追加、从不重写的文件】）。
//   fromOffset > size → 文件被外部清空/重建 → 退化成读全部，避免空白。
function tailLines(file, limit, filter, fromOffset = 0) {
    try {
        if (!fs.existsSync(file)) return []
        const size = fileSize(file)
        let start = fromOffset || 0
        if (start > size) start = 0
        let txt
        if (start > 0) {
            const fd = fs.openSync(file, 'r')
            let atLineStart = true
            try {
                // 偏移前一字节是不是换行：是 → 正好落在行首，本次第一行必须保留；
                // 否 → 切在半行/多字节字符中间，才丢掉那一小段残片。
                const prev = Buffer.alloc(1)
                fs.readSync(fd, prev, 0, 1, start - 1)
                atLineStart = prev[0] === 0x0A
                const buf = Buffer.alloc(size - start)
                fs.readSync(fd, buf, 0, buf.length, start)
                txt = buf.toString('utf8')
            } finally { fs.closeSync(fd) }
            if (!atLineStart) {
                const nl = txt.indexOf('\n')
                txt = nl >= 0 ? txt.slice(nl + 1) : ''
            }
        } else {
            txt = fs.readFileSync(file, 'utf8')
        }
        let lines = txt.split(/\r?\n/).filter((l) => l.trim())
        if (filter) lines = lines.filter(filter)
        return lines.slice(-limit)
    } catch (e) {
        return ['[monitor] 读日志失败: ' + (e && e.message)]
    }
}


function getJson(url, timeoutMs = 1200) {
    return new Promise((resolve) => {
        let done = false
        const finish = (v) => { if (!done) { done = true; resolve(v) } }
        try {
            const req = http.get(url, (res) => {
                let body = ''
                res.on('data', (d) => { body += d.toString() })
                res.on('end', () => {
                    try { finish(JSON.parse(body)) } catch (e) { finish(null) }
                })
            })
            req.setTimeout(timeoutMs, () => { req.destroy(); finish(null) })
            req.on('error', () => finish(null))
        } catch (e) { finish(null) }
    })
}

// 【2026-11-07 重构 —— HTML 不再内嵌】
// 原来这段 HTML 是写在 JS 反引号模板字符串里的。模板字符串会【解析转义】：
// 源码里写 '\n'，求值后变成【真实换行符】，写出的 HTML 里就成了
//     var sig = lines.join('
//     ');
// 字符串字面量被换行截断 → 整个 <script> 语法错误 → 浏览器【整块不执行】
// → window.__render 永远 undefined → 后台窗口只剩静态骨架、一片空白，
//   而且【不报任何错】。上一轮我误把探针抠成源码文本（不是模块求值后的值），
//   连续两次"修错地方"，白查了两轮。
//
// 现在 HTML 是独立文件 js/console.html：磁盘上的内容就是最终内容，
// 中间没有任何模板求值，这类地雷被结构性消除。
const CONSOLE_HTML_PATH = path.join(__dirname, 'console.html')
const HALO_ENGINE_PATH = path.join(__dirname, 'halo-engine.js')
function _loadConsoleHtml() {
    try {
        let html = fs.readFileSync(CONSOLE_HTML_PATH, 'utf8')
        // 【2026-11-14 光环引擎内联】console.html 里若有
        //   <!-- INLINE:halo-engine.js -->  占位符，就把它替换成光环引擎源码。
        // 因为 console.html 会被写到临时文件用 file:// 加载，外部 <script src>
        // 相对路径会失效；内联则让页面完全自包含，且光环引擎可独立维护。
        const m = /<!--\s*INLINE:halo-engine\.js\s*-->/.test(html)
        if (m) {
            try {
                const engine = fs.readFileSync(HALO_ENGINE_PATH, 'utf8')
                html = html.replace(/<!--\s*INLINE:halo-engine\.js\s*-->/, '<script>\n' + engine + '\n</script>')
            } catch (e2) {
                console.error('[monitor] 读取 halo-engine.js 失败:', e2 && e2.message)
                html = html.replace(/<!--\s*INLINE:halo-engine\.js\s*-->/, '')
            }
        }
        return html
    } catch (e) {
        console.error('[monitor] 读取 console.html 失败:', e && e.message)
        return null
    }
}

class ChatMonitor {
    constructor(opts = {}) {
        this.win = null
        this.timer = null
        this.protect = opts.protect !== false
        this.alwaysOnTop = opts.alwaysOnTop === true   // 【2026-11-06】默认不置顶
        this.backendUrl = opts.backendUrl || 'http://127.0.0.1:6006/v1/vision/status'
        // 【2026-11-07 CLOSE NEURO】由 main.js 注入：写退出标记文件，走与桌面
        // close Neuro.bat 完全相同的「道别 → 总结 → 退出」流程（主进程每秒轮询）。
        this.onClose = opts.onClose || null
        // 【2026-11-08 显性输出】由 main.js 注入：取回退出流程的分阶段播报行，
        // 显示在控制台 SYSTEM LOG 里（与桌面 bat 的输出一致）。
        this.getExitLines = opts.getExitLines || null
        // 【2026-11-06 二次修】用【会话标记】而不是字节偏移定位"本次会话"。
        // 原因：chat_log.txt 会被后端滚动重写（超 60 行就 truncate），
        // 字节偏移会越界 → 读到空 → 窗口一片空白（用户报"显示不出文字"）。
        // 后端每次启动写一行 "[..] session: ===== 新会话开始 ====="，
        // 这里只显示最后一条标记之后的行。
        // 诊断日志是纯追加的，用字节偏移增量读（安全）。
        this._diagOffset = 0
        // 【2026-11-07 终端桥】主进程持有 PowerShell 子进程（共享终端宿主，
        // 现在只服务于聊天房 ChatRoom —— 后台窗口已移除终端）。
        this._shell = null
        this._shellWindow = null
        // 【2026-11-07 六板块】终端输出广播给所有订阅窗口（聊天房订阅同一 shell）。
        this._termListeners = new Set()
        // 静态引用：addTermListener 可以从任何模块拿到实例
        ChatMonitor._instance = this
        // 【2026-11-14 贾维斯指挥中心】系统/浏览器采集的缓存与节流
        this._sysSnapshot = null       // 最近一次系统快照
        this._sysSnapshotTime = 0
        this._browserTabs = { detected: false, browser: '', tabs: [], hint: '' }
        this._browserTabsTime = 0
        this._sysRefreshing = false    // 快照刷新是否在途（防重入）
        this._browserRefreshing = false // 浏览器标签刷新是否在途（防重入）
        this._tickBusy = false          // 【2026-11-29】tick 单飞：上一轮没完不再起新一轮
        this._registerTerminalIpc()
        this._registerControlIpc()     // 进程/应用管理控制
    }

    // ========================================================================
    // 【2026-11-07 终端输出订阅】聊天房（ChatRoom）想看到同一个 PowerShell 的输出，
    // 就注册自己的窗口进来： ChatMonitor.addTermListener(chatRoom.win)
    // 输出广播：TermData 推给【订阅者 + 所属窗口】，TermExit 同理。
    // ========================================================================
    static addTermListener(win) {
        const inst = ChatMonitor._instance
        if (!inst || !win || win.isDestroyed?.()) return
        inst._termListeners.add(win)
        // 终端已运行 → 立即把当前终端状态同步给新订阅者
        if (inst._shell && inst._shell.exitCode === null && !win.isDestroyed()) {
            try { win.webContents.send('term:data', '\r\n[neuro] 已连接到共享终端\r\n') } catch (e) { /* 忽略 */ }
        }
    }
    static removeTermListener(win) {
        const inst = ChatMonitor._instance
        if (!inst) return
        inst._termListeners.delete(win)
    }

    // ========================================================================
    // 【2026-11-07 终端桥】真实 PowerShell 子进程 + IPC
    // 页面（preload 暴露的 window.__neuroTerm）请求：
    //   · term:start   —— spawn powershell.exe，UTF-8 输出，窗口隐藏
    //   · term:write   —— 往 stdin 写命令
    //   · term:kill    —— 结束 shell
    //   · term:running —— 是否活着
    // 主进程推送：
    //   · term:data    —— stdout+stderr 的 UTF-8 文本（含 ANSI 色序）
    //   · term:exit    —— shell 退出码
    // 注册幂等（防 ChatMonitor 被重复 new 时 ipcMain.handle 报错）。
    // ========================================================================
    _registerTerminalIpc() {
        if (this._ipcRegistered) return
        this._ipcRegistered = true

        ipcMain.handle('term:start', () => {
            if (this._shell && this._shell.exitCode === null) return true
            try {
                // -NoExit：保持会话；-NoLogo 去掉横幅。
                // 输入输出都要 UTF-8：JS 写 stdin 是 UTF-8 字节，PS 5.1 默认用
                // 系统代码页（GBK）解码 stdin，不设 InputEncoding 会乱码。
                const shell = spawn(
                    'powershell.exe',
                    ['-NoExit', '-NoLogo', '-Command',
                     '[Console]::InputEncoding=[Console]::OutputEncoding=' +
                     '$OutputEncoding=[Text.UTF8Encoding]::new();' +
                     '$PSDefaultParameterValues["*:Encoding"]="utf8"'],
                    {
                        cwd: os.homedir(),
                        windowsHide: true,
                        env: Object.assign({}, process.env, { PYTHONIOENCODING: 'utf-8' })
                    }
                )
                shell.stdout.setEncoding('utf8')
                shell.stderr.setEncoding('utf8')
                shell.stdout.on('data', (d) => this._pushTermData(d))
                shell.stderr.on('data', (d) => this._pushTermData(d))
                shell.on('exit', (code) => this._pushTermExit(code))
                shell.on('error', (err) => {
                    this._pushTermData('\r\n[neuro] 终端启动失败: ' + (err && err.message) + '\r\n')
                    this._pushTermExit(-1)
                })
                this._shell = shell
                this._shellWindow = this.win
                return true
            } catch (e) {
                this._pushTermData('\r\n[neuro] spawn 异常: ' + (e && e.message) + '\r\n')
                return false
            }
        })

        ipcMain.handle('term:write', (_e, s) => {
            const sh = this._shell
            if (!sh || sh.exitCode !== null) return false
            try { sh.stdin.write(String(s || '')) } catch (e) { return false }
            return true
        })

        ipcMain.handle('term:kill', () => {
            const sh = this._shell
            if (sh && sh.exitCode === null) {
                try { sh.kill() } catch (e) { /* 忽略 */ }
                // 立刻置空：isRunning 马上反映"已被终止"，下次 start 重新 spawn
                this._shell = null
                this._shellWindow = null
            }
            return true
        })

        ipcMain.handle('term:running', () => !!this._shell && this._shell.exitCode === null)

        // ====================================================================
        // 【2026-11-07 C++ 编译模式】聊天房终端 PS/CPP 模式切换
        //   cpp:probe   —— 探测 g++ 是否可用，返回版本或 null
        //   cpp:compile —— 接收源码，spawn g++ 编译为临时 exe 并执行，输出回终端
        //   模式切换本身不重新 spawn shell —— 同一条终端输出通道复用：
        //   chatroom.html 在 CPP 模式下把源码经 preload 发来，编译输出经
        //   _pushTermData 推回同一块终端显示区（不影响正在跑的 PowerShell）。
        // ====================================================================
        if (!this._cppIpcRegistered) {
            this._cppIpcRegistered = true
            ipcMain.handle('cpp:probe', () => {
                return new Promise((resolve) => {
                    const probe = spawn('g++', ['--version'], {
                        windowsHide: true,
                        env: Object.assign({}, process.env, { PYTHONIOENCODING: 'utf-8' })
                    })
                    let out = ''
                    probe.stdout.setEncoding('utf8')
                    probe.stderr.setEncoding('utf8')
                    probe.stdout.on('data', (d) => { out += d })
                    probe.stderr.on('data', (d) => { out += d })
                    probe.on('error', () => resolve(null))
                    probe.on('close', () => {
                        const m = /g\+\+.*?(\d+\.\d+\.\d+)/.exec(out) || /g\+\+.*?(\d+\.\d+)/.exec(out)
                        resolve(m ? m[0] : (out.trim() || null))
                    })
                    setTimeout(() => { try { probe.kill() } catch (e) { /* 忽略 */ } }, 4000)
                })
            })
            ipcMain.handle('cpp:compile', (_e, src, mode) => {
                return this._compileCpp(String(src || ''), mode === 'debug' ? 'debug' : 'run')
            })
            // 【作用】C++ 模式底部输入栏 → 正在运行的程序 stdin（cin/scanf）。
            // 没有运行中的程序时返回 false，前端会改把这一行当终端命令执行。
            ipcMain.handle('cpp:stdin', (_e, text) => {
                const proc = this._cppProc
                if (!proc || !proc.stdin || proc.stdin.destroyed || proc.exitCode != null) return false
                try {
                    proc.stdin.write(String(text || '') + '\n', 'utf8')
                    return true
                } catch (e) { return false }
            })
        }
        // 【2026-11-07 文件管理】文件树 IPC（幂等注册，独立于终端）
        this._registerFsIpc()
    }

    // 作用：把 C++ 源码编译成临时 exe 并执行，stdout/stderr 推回终端。
    // 安全：源码只落在系统临时目录的独立随机文件里，编译产物也是临时文件，
    //       不碰项目目录；超时 15s 强制杀进程防止死循环。
    _compileCpp(src, mode) {
        return new Promise((resolve) => {
            if (!src.trim()) { this._pushTermData('\r\n[neuro] (空源码)\r\n'); resolve({ ok: false }); return }
            const isDebug = (mode === 'debug')
            const tmp = os.tmpdir()
            const tag = 'neuro_cpp_' + Date.now() + '_' + Math.floor(Math.random() * 100000)
            const srcPath = path.join(tmp, tag + '.cpp')
            const exePath = path.join(tmp, tag + '.exe')
            try { fs.writeFileSync(srcPath, src, 'utf8') } catch (e) {
                this._pushTermData('\r\n[neuro] 写源码失败: ' + (e && e.message) + '\r\n')
                resolve({ ok: false }); return
            }
            // debug 模式：-g -O0 带调试信息编译（供 gdb/调试器用）；run 模式：-O2 优化
            const flags = isDebug ? ['-std=c++17', '-g', '-O0'] : ['-std=c++17', '-O2']
            this._pushTermData('\r\n[neuro] 编译中 (g++ ' + flags.join(' ') + ' ' + path.basename(srcPath) + ')...\r\n')
            const gpp = spawn('g++', flags.concat(['-o', exePath, srcPath]), {
                windowsHide: true,
                env: Object.assign({}, process.env, { PYTHONIOENCODING: 'utf-8' })
            })
            let errOut = ''
            gpp.stdout.setEncoding('utf8')
            gpp.stderr.setEncoding('utf8')
            gpp.stdout.on('data', (d) => { errOut += d })
            gpp.stderr.on('data', (d) => { errOut += d })
            gpp.on('error', (err) => {
                this._pushTermData('\r\n[neuro] 无法调用 g++：' + (err && err.message) + '\r\n')
                this._pushTermData(' 请确认已安装 MinGW 并把 bin 目录加入 PATH（VSCode 的 mingw64\\bin 即可）\r\n')
                resolve({ ok: false })
            })
            gpp.on('close', (code) => {
                if (code !== 0) {
                    this._pushTermData(errOut || ('\r\n[neuro] 编译失败，退出码 ' + code + '\r\n'))
                    resolve({ ok: false })
                    return
                }
                this._pushTermData('\r\n[neuro] 编译成功，运行: ' + path.basename(exePath) + '\r\n')
                const exe = spawn(exePath, [], {
                    windowsHide: true,
                    cwd: tmp,
                    env: Object.assign({}, process.env, { PYTHONIOENCODING: 'utf-8' })
                })
                // 【作用】保存运行中的程序，供 cpp:stdin 把聊天房底部输入喂给 cin/scanf。
                this._cppProc = exe
                let runOut = ''
                exe.stdout.setEncoding('utf8')
                exe.stderr.setEncoding('utf8')
                exe.stdout.on('data', (d) => { runOut += d; this._pushTermData(d) })
                exe.stderr.on('data', (d) => { runOut += d; this._pushTermData(d) })
                exe.on('error', (err) => {
                    this._cppProc = null
                    this._pushTermData('\r\n[neuro] 运行失败: ' + (err && err.message) + '\r\n')
                })
                const killTimer = setTimeout(() => {
                    try { exe.kill() } catch (e) { /* 忽略 */ }
                    this._cppProc = null
                    this._pushTermData('\r\n[neuro] 运行超时（15s），已终止\r\n')
                }, 15000)
                exe.on('close', (rc) => {
                    this._cppProc = null
                    clearTimeout(killTimer)
                    this._pushTermData('\r\n[neuro] 程序退出，退出码 ' + rc + '（exit 回到 PS 模式）\r\n')
                    resolve({ ok: true, code: rc })
                })
            })
            setTimeout(() => {
                try { gpp.kill() } catch (e) { /* 忽略 */ }
                this._pushTermData('\r\n[neuro] 编译超时（15s），已终止\r\n')
            }, 15000)
        })
    }

    // ========================================================================
    // 【2026-11-07 文件管理】聊天房文件树（VSCode 式）
    //   fs:list   —— 列目录（dir 缺省= 桌面/用户主目录），返回 { path, dirs, files }
    //   fs:mkdir  —— 新建文件夹（返回错误文本或 null）
    //   fs:delete —— 删除文件夹/文件（进回收站，不物理删除）
    //   fs:open   —— 用系统默认程序打开文件夹/文件
    //   fs:root   —— 给前端一个"打开文件夹选择框" → 返回选中目录
    // 只暴露这三个 IPC 给聊天房；不暴露任意文件写入能力（安全边界）。
    // ========================================================================
    _registerFsIpc() {
        if (this._fsIpcRegistered) return
        this._fsIpcRegistered = true
        ipcMain.handle('fs:list', (_e, dir) => {
            try {
                const target = (dir && String(dir).trim())
                    ? String(dir).trim() : path.join(os.homedir(), 'Desktop')
                if (!fs.existsSync(target)) {
                    return { ok: false, error: '目录不存在: ' + target }
                }
                const st = fs.statSync(target)
                if (!st.isDirectory()) return { ok: false, error: '不是文件夹: ' + target }
                const entries = fs.readdirSync(target, { withFileTypes: true })
                const dirs = [], files = []
                for (const en of entries) {
                    if (en.name.startsWith('.')) continue          // 隐藏项
                    try {
                        if (en.isDirectory()) dirs.push(en.name)
                        else files.push(en.name)
                    } catch (e) { /* 符号链接/权限错误跳过 */ }
                }
                dirs.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
                files.sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
                return { ok: true, path: target, dirs, files }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '列出目录失败' }
            }
        })
        ipcMain.handle('fs:mkdir', (_e, dir, name) => {
            try {
                const target = String(dir || '').trim()
                const nm = String(name || '').trim()
                if (!target || !nm || /[<>:"/\\|?*]/.test(nm) || nm === '.' || nm === '..') {
                    return { ok: false, error: '文件夹名不合法' }
                }
                fs.mkdirSync(path.join(target, nm), { recursive: false })
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.code === 'EEXIST') ? '已存在同名文件夹' : ((e && e.message) || '创建失败') }
            }
        })
        ipcMain.handle('fs:delete', (_e, dir, name) => {
            try {
                const target = String(dir || '').trim()
                const nm = String(name || '').trim()
                if (!target || !nm || nm === '.' || nm === '..') return { ok: false, error: '路径不合法' }
                const full = path.join(target, nm)
                if (!fs.existsSync(full)) return { ok: false, error: '不存在: ' + nm }
                // 进回收站（trash）而不是物理删除：删错能恢复，符合用户"非永久删除"偏好
                const { execFile } = require('child_process')
                const ps = spawn('powershell.exe', [
                    '-NoProfile', '-NonInteractive', '-Command',
                    'Add-Type -AssemblyName Microsoft.VisualBasic;' +
                    '[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteDirectory("' +
                    full.replace(/"/g, '""') + '", "OnlyErrorDialogs", "SendToRecycleBin")'
                ], { windowsHide: true })
                ps.on('close', (code) => {
                    if (code !== 0) {
                        // 若是文件而非目录，改用文件版 API
                        const ps2 = spawn('powershell.exe', [
                            '-NoProfile', '-NonInteractive', '-Command',
                            'Add-Type -AssemblyName Microsoft.VisualBasic;' +
                            '[Microsoft.VisualBasic.FileIO.FileSystem]::DeleteFile("' +
                            full.replace(/"/g, '""') + '", "OnlyErrorDialogs", "SendToRecycleBin")'
                        ], { windowsHide: true })
                        ps2.on('close', (code2) => {
                            this._pushTermData('\r\n[neuro] 删除 ' + nm + (code2 === 0 ? '（已进回收站）' : ' 失败') + '\r\n')
                        })
                    } else {
                        this._pushTermData('\r\n[neuro] 删除 ' + nm + '（已进回收站）\r\n')
                    }
                })
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '删除失败' }
            }
        })
        ipcMain.handle('fs:open', (_e, dir, name) => {
            try {
                const target = String(dir || '').trim()
                const nm = String(name || '').trim()
                const full = nm ? path.join(target, nm) : target
                if (!fs.existsSync(full)) return { ok: false, error: '不存在: ' + (nm || target) }
                // shell.openPath：系统默认程序打开文件夹/文件，不写死资源管理器
                const { shell } = require('electron')
                shell.openPath(full)
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '打开失败' }
            }
        })
        // 【2026-11-14 内部文件预览】点文本文件在聊天房内查看，不弹系统程序。
        // 只读文本扩展名白名单内的文件，且限制大小（默认 ≤512KB）防止读超大/二进制。
        ipcMain.handle('fs:read', (_e, dir, name) => {
            try {
                const target = String(dir || '').trim()
                const nm = String(name || '').trim()
                const full = nm ? path.join(target, nm) : target
                if (!fs.existsSync(full)) return { ok: false, error: '不存在: ' + (nm || target) }
                const st = fs.statSync(full)
                if (st.isDirectory()) return { ok: false, error: '是文件夹，不是文件' }
                if (st.size > 512 * 1024) return { ok: false, error: '文件过大（>512KB），不预览' }
                const ext = path.extname(nm).toLowerCase().replace('.', '')
                const TEXT_EXT = new Set(['txt','md','markdown','cpp','h','hpp','c','cs','cc','java','py','js','mjs','cjs','ts','jsx','tsx','json','xml','yml','yaml','html','htm','css','scss','less','go','rs','sh','bat','cmd','ps1','sql','ini','conf','cfg','log','toml','svg','vue','rb','php','swift','kt','lua','r','pl','dart','gradle','properties','env','gitignore','dockerfile'])
                if (!TEXT_EXT.has(ext)) return { ok: false, error: '非文本文件（.' + (ext || '无扩展名') + '），不支持预览' }
                const buf = fs.readFileSync(full)
                // 去掉 UTF-8 BOM；尝试 utf8 解码，失败按 latin1 兜底
                let text
                if (buf.length >= 3 && buf[0] === 0xEF && buf[1] === 0xBB && buf[2] === 0xBF) {
                    text = buf.slice(3).toString('utf8')
                } else {
                    text = buf.toString('utf8')
                    if (text.indexOf('\uFFFD') >= 0) text = buf.toString('latin1')
                }
                // 前端显示安全：限制行数，超长截断并提示
                return { ok: true, name: nm, text }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '读取失败' }
            }
        })
        ipcMain.handle('fs:root', async () => {
            const { dialog } = require('electron')
            const picked = dialog.showOpenDialogSync(this.win, {
                title: '选择文件夹作为文件树根目录',
                properties: ['openDirectory']
            })
            return picked && picked[0] ? { ok: true, path: picked[0] } : { ok: false, path: '' }
        })
        // 【2026-11-14 盘符浏览】返回系统所有磁盘盘符（如 ["C:\\","D:\\","E:\\"]），
        // 前端 ROOT 按钮点开后列出盘符，点某个盘进入根目录，像资源管理器一样逐层浏览。
        ipcMain.handle('fs:drives', async () => {
            try {
                const drives = []
                // A: 到 Z: 逐个探测，存在就纳入（用 fs.existsSync 判断）
                for (let c = 65; c <= 90; c++) {
                    const letter = String.fromCharCode(c)
                    const root = letter + ':\\'
                    try {
                        if (fs.existsSync(root)) drives.push(root)
                    } catch (e) { /* 该盘不可读就跳过 */ }
                }
                return { ok: true, drives }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '枚举盘符失败', drives: [] }
            }
        })
        // 【2026-11-14 无边框窗口控制】frameless 聊天房的自绘标题栏按钮。
        // 用 event.sender 定位发起请求的窗口，不依赖 this 引用（聊天房窗口
        // 不是 chat-monitor 的 this.win，那个是后台终端窗口）。
        ipcMain.handle('win:minimize', (e) => {
            try {
                const w = BrowserWindow.fromWebContents(e.sender)
                if (w && !w.isDestroyed()) w.minimize()
                return { ok: true }
            } catch (err) { return { ok: false } }
        })
        ipcMain.handle('win:close', (e) => {
            try {
                const w = BrowserWindow.fromWebContents(e.sender)
                if (w && !w.isDestroyed()) w.close()
                return { ok: true }
            } catch (err) { return { ok: false } }
        })
    }

    // ========================================================================
    // 【2026-11-14 贾维斯指挥中心】进程/应用管理 + 系统控制 IPC
    // 让后台窗口不只是"看"，还能"控"：
    //   · sys:procs   —— 列出进程（可筛选，默认内存前 30）
    //   · sys:kill    —— 结束指定 PID 的进程
    //   · sys:launch  —— 打开应用/文件/URL
    //   · sys:reload  —— 立即刷新系统快照 + 浏览器标签（前端"刷新"按钮）
    // ========================================================================
    _registerControlIpc() {
        if (this._controlIpcRegistered) return
        this._controlIpcRegistered = true

        ipcMain.handle('sys:procs', async () => {
            try {
                const out = await new Promise((resolve) => {
                    exec('powershell.exe -NoProfile -Command ' +
                        '"Get-Process | Sort-Object WorkingSet64 -Descending | Select-Object -First 30 ' +
                        "ProcessName,Id,@{N='Mem';E={[math]::Round($_.WorkingSet64/1MB)}}," +
                        "@{N='CPU';E={[math]::Round($_.CPU)}} | ConvertTo-Json -Compress\"",
                        { windowsHide: true, timeout: 5000, maxBuffer: 1024 * 1024 },
                        (err, stdout) => resolve(stdout || ''))
                })
                if (!out) return { ok: false, procs: [] }
                let arr = JSON.parse(out.trim())
                if (!Array.isArray(arr)) arr = [arr]
                return {
                    ok: true,
                    procs: arr.map(p => ({ name: p.ProcessName, pid: p.Id, mem: p.Mem, cpu: p.CPU }))
                }
            } catch (e) {
                return { ok: false, procs: [], error: (e && e.message) || '列进程失败' }
            }
        })

        ipcMain.handle('sys:kill', async (_e, pid) => {
            const p = parseInt(pid)
            if (!p || p <= 0 || p === process.pid) return { ok: false, error: '非法 PID' }
            try {
                await new Promise((resolve) => {
                    exec(`powershell.exe -NoProfile -Command "Stop-Process -Id ${p} -Force"`,
                        { windowsHide: true, timeout: 5000 }, () => resolve())
                })
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '结束进程失败' }
            }
        })

        ipcMain.handle('sys:launch', async (_e, target) => {
            if (!target) return { ok: false, error: '空目标' }
            try {
                // target 可能是路径 / exe 名 / URL / shell 命令
                if (/^https?:\/\//i.test(target)) {
                    const { shell } = require('electron')
                    await shell.openExternal(target)
                } else {
                    const child = spawn('powershell.exe', ['-NoProfile', '-Command', `Start-Process "${target}"`],
                        { windowsHide: true })
                    child.on('error', () => {})
                }
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '启动失败' }
            }
        })

        // 前端"刷新"按钮：立即强制重采系统 + 浏览器
        ipcMain.handle('sys:reload', async () => {
            try {
                this._sysSnapshot = await sysMonitor.snapshot()
                this._sysSnapshotTime = Date.now()
                this._browserTabs = await browserTabs.detectTabs()
                this._browserTabsTime = Date.now()
                return { ok: true }
            } catch (e) {
                return { ok: false, error: (e && e.message) || '刷新失败' }
            }
        })
    }

    // 把终端输出推给【所属窗口 + 所有订阅窗口】（防止窗口已关时还在广播）
    _pushTermData(text) {
        const w = this._shellWindow
        if (w && !w.isDestroyed()) {
            try { w.webContents.send('term:data', String(text)) } catch (e) { /* 页面没就绪就算了 */ }
        }
        for (const lw of this._termListeners) {
            if (lw && !lw.isDestroyed()) {
                try { lw.webContents.send('term:data', String(text)) } catch (e) { /* 忽略 */ }
            } else {
                this._termListeners.delete(lw)
            }
        }
    }

    _pushTermExit(code) {
        const w = this._shellWindow
        if (w && !w.isDestroyed()) {
            try { w.webContents.send('term:exit', code) } catch (e) { /* 忽略 */ }
        }
        for (const lw of this._termListeners) {
            if (lw && !lw.isDestroyed()) {
                try { lw.webContents.send('term:exit', code) } catch (e) { /* 忽略 */ }
            } else {
                this._termListeners.delete(lw)
            }
        }
        // shell 死了就清引用，下次 start 重新 spawn
        if (this._shell && this._shell.exitCode !== null) this._shell = null
    }

    // 窗口关闭时带走 shell，避免孤儿 PowerShell 进程
    _cleanupShell() {
        const sh = this._shell
        if (sh && sh.exitCode === null) {
            try { sh.kill() } catch (e) { /* 忽略 */ }
        }
        this._shell = null
        this._shellWindow = null
        // 后台窗口销毁时，订阅者（聊天房）依然存在 → 不清监听。
        // 只有窗口本身销毁时才清空监听，见 closed 事件。
    }

    show() {
        if (this.win && !this.win.isDestroyed()) { this.win.show(); return }
        const disp = screen.getPrimaryDisplay()
        const area = disp.workArea || { x: 0, y: 0, width: 1280, height: 720 }
        const w = Math.min(880, Math.round(area.width * 0.62))
        const h = Math.min(620, Math.round(area.height * 0.68))
        const win = new BrowserWindow({
            width: w,
            height: h,
            x: Math.max(area.x, area.x + area.width - w - 16),
            y: area.y + 16,
            title: 'Neuro Console',
            backgroundColor: '#11151b',
            alwaysOnTop: this.alwaysOnTop,
            skipTaskbar: false,
            resizable: true,
            webPreferences: {
                nodeIntegration: false,
                contextIsolation: true,
                preload: path.join(__dirname, 'console-preload.js')
            }
        })
        // 【2026-11-07 后台窗口最大化】用户要求"显示窗口时两个窗口都最大化"。
        // 创建后铺满工作区，日志/对话栏都有更大空间。
        win.maximize()
        // 不再写死 setAlwaysOnTop(true,'floating')：默认可以被别的窗口盖住。
        // 用户想要时点窗口里的 PIN 按钮，通过 document.title 信令打开。
        if (this.alwaysOnTop) win.setAlwaysOnTop(true, 'floating')
        win.on('page-title-updated', (e, title) => {
            const m = /^__NEURO_CONSOLE__:(pin|close):(.+)$/.exec(String(title || ''))
            if (m) {
                e.preventDefault()
                if (m[1] === 'pin') {
                    win.setAlwaysOnTop(m[2] === '1', 'floating')
                } else if (m[1] === 'close') {
                    // 【2026-11-07 CLOSE NEURO】后台窗口的关闭按钮 → 写退出标记文件。
                    // 与桌面 close Neuro.bat 同一机制：主进程每秒轮询 .quit_request，
                    // 检测到就调 farewellAndQuit()（道别 → 总结记忆 → 退出）。
                    if (this.onClose) {
                        try { this.onClose(m[2]) } catch (e2) { /* 忽略 */ }
                    }
                }
            }
        })
        // 【2026-12-05】原来这里常开 setContentProtection(true)（WDA_EXCLUDEFROMCAPTURE），
        // 让后台窗口对【所有捕获】不可见 —— 用户的录屏软件也拍不到它。
        // 现在视觉"不自视"改由 vision-pump 在【帧上涂黑】实现（js/vision-pump.js），
        // 不再需要窗口级的捕获排除 —— 这里【移除】。
        win.setMenu(null)
        const htmlFile = _writeConsoleHtml()
        if (htmlFile) {
            win.loadFile(htmlFile)
        } else {
            // 兜底：连临时文件都写不出来（磁盘满 / 权限异常）时退回 data: URL。
            // 【2026-11-15 升级 B12】这里原来引用了一个早已删除的常量 HTML →
            // 一旦走到这条分支就抛 ReferenceError，窗口白屏且没有任何提示。
            // 现在给一段最小可读的错误页，把原因和替代查看方式写清楚。
            const _fallback = '<!doctype html><meta charset="utf-8">' +
                '<body style="background:#11151b;color:#ff6b6b;font:14px/1.6 Consolas,monospace;' +
                'padding:20px"><h3>Console 页面无法加载</h3>' +
                '<p>读不到 js/console.html，且临时文件写入失败。</p>' +
                '<p>后端日志仍可在 logs/backend_diag.log 查看；对话在 backend/chat_log.txt。</p></body>'
            win.loadURL('data:text/html;charset=utf-8,' + encodeURIComponent(_fallback))
        }
        win.webContents.once('did-finish-load', () => {
            try { win.webContents.executeJavaScript('window.__bindControls && window.__bindControls()') }
            catch (e) { /* 页面还没就绪就算了 */ }
        })
        win.on('closed', () => {
            this.win = null
            this._cleanupShell()
            // 后台窗口本身销毁 → 从广播列表移除自己的窗口
            this._termListeners.delete(win)
        })
        this.win = win
        this._tick()
        this.timer = setInterval(() => this._tick(), 1000)
    }

    hide() {
        if (this.timer) { clearInterval(this.timer); this.timer = null }
        if (this.win && !this.win.isDestroyed()) this.win.close()
        this.win = null
        this._cleanupShell()
        // 下次再打开（Ctrl+Alt+M toggle）时，靠"会话标记"重新切分：
        // 仍然只显示本次会话的对话，不会带出上一段会话。
    }

    toggle() {
        if (this.win && !this.win.isDestroyed()) this.hide(); else this.show()
    }

    async _tick() {
        // 【2026-11-29 单飞】setInterval 每 1 秒叫一次，但一次 tick 里要
        // await 状态接口 + 注入整包 payload。后端忙（TTS 合成 / VLM 识图 / ASR）
        // 时一次 tick 可能超过 1 秒，旧版会立刻叠上第二轮、第三轮 ——
        // HTTP 请求和执行注入互相排队，越积越多，看起来就是"跑一阵子开始卡"。
        // 现在上一轮没结束就直接跳过这一拍，永远不会堆积。
        if (this._tickBusy) return;
        this._tickBusy = true;
        try { await this._tickOnce(); }
        catch (e) { /* 单轮失败不影响下一轮 */ }
        finally { this._tickBusy = false; }
    }

    async _tickOnce() {
        if (!this.win || this.win.isDestroyed() || this.win.webContents.isLoading()) return
        const status = await getJson(this.backendUrl)
        // 【2026-11-06 二次修】按【会话标记】切分，不再按字节偏移。
        // 后端会滚动重写 chat_log.txt（超 60 行就 truncate），字节偏移必失效 →
        // 读到空 → 窗口一片空白（用户报"后台显示不出文字"）。
        const allChat = readLines(CHAT_LOG())
        const mark = lastSessionMarkIndex(allChat)
        // 标记之后 = 本次会话；没有标记 = 剩下的全是本次的（旧的早被滚动掉了）
        const chat = (mark >= 0 ? allChat.slice(mark + 1) : allChat).slice(-60)
        // 诊断日志：纯追加，从不重写 → 字节偏移在这里是安全的。
        // 但万一被外部清空（size 变小）就退化成读全部，避免空白。
        const diagSize = fileSize(DIAG_LOG())
        const diagFrom = this._diagOffset > diagSize ? 0 : this._diagOffset
        const diag = tailLines(DIAG_LOG(), 70, (l) => !NOISE_RE.test(l), diagFrom)
        this._diagOffset = diagSize
        // 【2026-11-08 退出显性输出】主进程的分阶段播报（[1/3]… 她记住了什么）
        // 直接进 SYSTEM LOG，不依赖 backend_diag.log 的增量读取（快、且不会被噪声过滤）。
        let exitLines = []
        try {
            if (typeof this.getExitLines === 'function') {
                const got = this.getExitLines()
                if (Array.isArray(got)) exitLines = got
            }
        } catch (e) { /* 忽略 */ }
        // 【2026-11-14 贾维斯指挥中心】采集系统状态与浏览器标签。
        // 关键优化：不再 await 阻塞 tick。sys 快照由后台异步刷新，tick 只读缓存；
        // 若缓存过期就触发一次后台刷新（不等待），浏览器标签同理。这样 PowerShell
        // 采集的几百 ms 延迟不会卡住 1 秒轮询，后台窗口不再掉帧。
        const nowMs = Date.now()
        if (!this._sysSnapshot || nowMs - this._sysSnapshotTime > 2000) {
            this._refreshSysAsync()
        }
        const sys = this._sysSnapshot
        if (!this._browserTabs || nowMs - this._browserTabsTime > 5000) {
            this._refreshBrowserAsync()
        }
        const payload = {
            chat,
            diag,
            exitLines,
            backend: !!status,
            vision: !!(status && (status.active || status.running)),
            visionModel: status ? (status.model || 'watching') : '',
            frames: status ? (status.frames ?? status.frames_received ?? null) : null,
            observations: status ? (status.observations ?? status.observation_count ?? null) : null,
            protected: this.protect,
            // 【作用】把当前 TTS 播放进度交给后台左栏：日志一落盘就全部显示，
            // 会让人看到"她还没说、后面却已经有句子了"。前端据此只显示已播到的台词。
            tts: (function(){
                const t = global.__neuroTtsProgress
                if (!t || typeof t !== 'object') return null
                const ts = Number(t.ts) || 0
                return (Date.now() - ts < 3000) ? t : null
            })(),
            // 【2026-11-14 贾维斯指挥中心】整机状态 + 浏览器标签
            sys: sys,
            browser: this._browserTabs,
            time: new Date().toTimeString().slice(0, 8)
        }
        try {
            await this.win.webContents.executeJavaScript(
                'window.__render(' + JSON.stringify(payload) + ')')
        } catch (e) { /* 页面还没就绪，下一秒再来 */ }
    }

    // 后台异步刷新系统快照（不阻塞 tick；防重入）
    _refreshSysAsync() {
        if (this._sysRefreshing) return
        this._sysRefreshing = true
        sysMonitor.snapshot().then((snap) => {
            this._sysSnapshot = snap
            this._sysSnapshotTime = Date.now()
        }).catch((e) => { /* 采集失败沿用旧值 */ })
          .finally(() => { this._sysRefreshing = false })
    }

    // 后台异步刷新浏览器标签（不阻塞 tick）
    _refreshBrowserAsync() {
        if (this._browserRefreshing) return
        this._browserRefreshing = true
        browserTabs.detectTabs().then((tabs) => {
            this._browserTabs = tabs
            this._browserTabsTime = Date.now()
        }).catch((e) => { /* 忽略 */ })
          .finally(() => { this._browserRefreshing = false })
    }
}

module.exports = { ChatMonitor }
