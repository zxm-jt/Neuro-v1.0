// ============================================================================
// 【作用】聊天房壁纸窗口：Neuro 启动时同步打开，专门供 cmd 与 Neuro 聊天。
//        独立于 ChatMonitor（那是后台日志窗），这是一个"聊天房"——
//        参考壁纸风格（暗墨绿青灰 + 靛蓝钢蓝），带动态时钟 + CLOSE NEURO。
//
// 【与 ChatMonitor 的区别】
//    ChatMonitor = 后台：对话 + 后端诊断日志双栏，可见但被捕获排除。
//    ChatRoom    = 聊天房：只显示对话，壁纸化 UI，大标题 + 时钟，
//                 底部控制条含 CLOSE NEURO（关整个桌宠）。
//    两者独立窗口、独立生命周期，互不干扰。
//
// 【零依赖】HTML 独立文件（js/chatroom.html），file:// 加载；
//           document.title 当信令通道（pin / close）。
// ============================================================================

const fs = require('fs')
const path = require('path')
const os = require('os')
const http = require('http')
const { pathToFileURL } = require('url')
const { BrowserWindow, screen } = require('electron')

// 【2026-11-07】独立 HTML 文件，磁盘内容即最终内容（避开 data:/模板转义地雷）
const _ROOM_HTML_FILE = path.join(os.tmpdir(), 'neuro_room_' + process.pid + '.html')
const ROOM_HTML_PATH = path.join(__dirname, 'chatroom.html')
// 【2026-11-07 终端桥】preload：contextBridge 暴露 __neuroTerm（与后台同一份）
const TERM_PRELOAD = path.join(__dirname, 'console-preload.js')

// 作用：把 HTML 里的相对 src/href 引用改写成绝对 file:// URL。
// 【2026-12-05 修——STUDY 训练面板"train-panel.js 缺失或加载失败"根因】
// 本文件会被复制到 %TEMP%/neuro_room_<pid>.html 再 loadFile，页面里
// <script src="train-panel.js"> 是相对路径，浏览器从【临时目录取】→ 404
// → window.TrainPanel 没挂上 → STUDY 浮层报"未加载"。
// 改写后指向 js/ 目录里的真身文件，与加载哪个 HTML 副本无关。
// 只改 http(s)://、file://、data: 之外的相对引用；#锚点 不动。
function _absolutizeRelRefs(html, baseDir) {
    return String(html).replace(/(src|href)="([^"]+)"/g, (m, attr, ref) => {
        if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(ref) || ref.startsWith('/') || ref.startsWith('#')) return m
        return attr + '="' + pathToFileURL(path.resolve(baseDir, ref)).href + '"'
    })
}

// 作用：写出前自检内嵌脚本（血泪教训：HTML 模板转义会让 <script> 静默失效）
function _validateRoomHtml(html) {
    const blocks = [...String(html).matchAll(/<script>([\s\S]*?)<\/script>/g)].map(m => m[1])
    if (!blocks.length) throw new Error('ChatRoom HTML 里没有 <script> 块')
    blocks.forEach((code, i) => {
        try { new Function(code) }
        catch (e) { throw new Error('ChatRoom HTML 第 ' + (i + 1) + ' 个 <script> 语法错误: ' + e.message) }
    })
    if (!/__render\s*=/.test(html)) throw new Error('ChatRoom HTML 里缺少 window.__render 定义')
    return true
}

function _writeRoomHtml() {
    try {
        const html = fs.readFileSync(ROOM_HTML_PATH, 'utf8')
        _validateRoomHtml(html)
        // 【2026-12-05】复制到 %TEMP% 前把相对引用锚定回 js/ 真身（train-panel.js 404 修复）
        fs.writeFileSync(_ROOM_HTML_FILE, _absolutizeRelRefs(html, __dirname), 'utf8')
        return _ROOM_HTML_FILE
    } catch (e) {
        console.error('[room] ChatRoom HTML 准备失败:', e && e.message)
        try {
            const errHtml = '<!doctype html><meta charset="utf-8">' +
                '<body style="background:#0d1212;color:#a05050;font:14px/1.6 Consolas,monospace;' +
                'padding:20px;white-space:pre-wrap"><h3>ChatRoom 加载失败</h3>' +
                String(e && e.message).replace(/&/g, '&amp;').replace(/</g, '&lt;') + '</body>'
            fs.writeFileSync(_ROOM_HTML_FILE, errHtml, 'utf8')
        } catch (e2) { /* 忽略 */ }
        return _ROOM_HTML_FILE
    }
}

const CHAT_LOG = () => path.join(__dirname, '..', 'backend', 'chat_log.txt')
const SESSION_MARK_RE = /^\[.*\]\s*session:/

function readLines(file, filter) {
    try {
        if (!fs.existsSync(file)) return []
        const txt = fs.readFileSync(file, 'utf8')
        let lines = txt.split(/\r?\n/).filter((l) => l.trim())
        if (filter) lines = lines.filter(filter)
        return lines
    } catch (e) {
        return []
    }
}
function lastSessionMarkIndex(lines) {
    // 【2026-11-08 修 —— 连续会话标记导致聊天房渲染 0 行】
    // 旧版从后往前找【最后一条】标记就返回：若日志尾部出现连续两条标记
    // （后端重启了两次、或上次启动写的空标记没被覆盖），最后一条之后
    // 没有任何内容 → slice(mark+1) 得到空数组 → 聊天房一片空白。
    // 现在改成找【后面还有内容】的标记：从后往前，跳过"自己就是最后一行"
    // 的标记，返回第一条"标记之后还有内容"的标记下标。
    for (let i = lines.length - 1; i >= 0; i--) {
        if (SESSION_MARK_RE.test(lines[i])) {
            if (i >= lines.length - 1) continue;   // 标记是最后一行（空标记）→ 跳过
            return i
        }
    }
    // 全是空标记（整个文件只有标记没有内容）→ 返回 -1，调用方显示全部
    return -1
}

// 【2026-11-21 二次修 —— 用户要求"对话框不显示上次聊天内容"】
// 上一版会额外带出上一段会话的尾部 8 行（"[上次会话] xxx"，前端染灰），
// 用户明确不要这种"接着刚才聊"：每次打开都应该是干净的一屏。
// 现在只显示【本条会话标记之后】的行；后端启动时已把旧日志归档并截断
// （neuro_server.mark_session_start），文件里本来就只剩本次会话。
// 没标记（后端还没起来 / 老日志）→ 什么都不显示，绝不回灌历史。
function buildRoomChat(lines) {
    const cur = lastSessionMarkIndex(lines)
    if (cur < 0) return []
    return lines.slice(cur + 1).filter((l) => !SESSION_MARK_RE.test(l)).slice(-60)
}
function getJson(url, timeoutMs = 1200) {
    return new Promise((resolve) => {
        let done = false
        const finish = (v) => { if (!done) { done = true; resolve(v) } }
        try {
            const req = http.get(url, (res) => {
                let body = ''
                res.on('data', (d) => { body += d.toString() })
                res.on('end', () => { try { finish(JSON.parse(body)) } catch (e) { finish(null) } })
            })
            req.setTimeout(timeoutMs, () => { req.destroy(); finish(null) })
            req.on('error', () => finish(null))
        } catch (e) { finish(null) }
    })
}

class ChatRoom {
    constructor(opts = {}) {
        this.win = null
        this.timer = null
        this.protect = opts.protect !== false
        this.alwaysOnTop = opts.alwaysOnTop === true
        this.backendUrl = opts.backendUrl || 'http://127.0.0.1:6006/v1/vision/status'
        // 关闭回调：由 main.js 注入 farewellAndQuit（CLOSE NEURO 走这条）
        this.onClose = opts.onClose || null
        // 【2026-11-07 人格输入】由 main.js 注入：把拟人程度写回 config.json
        this.onSetHumanity = opts.onSetHumanity || null
        // 当前拟人程度（主进程注入，did-finish-load 后回显到输入框）
        this.humanity = opts.humanity != null ? opts.humanity : null
        // 【2026-11-07 背景图】由 main.js 注入：弹出文件选择框并返回本地路径
        this.onPickBg = opts.onPickBg || null
        // 当前背景图（主进程注入，did-finish-load 后显示）
        this.bgUrl = opts.bgUrl || ''
        // 【2026-11-08 退出显性输出】取回退出流程播报，聊天房也能看见
        // [1/3]…[4/4] 和"她这次记住了什么"，而不是点完 CLOSE 就黑屏。
        this.getExitLines = opts.getExitLines || null
        // 【2026-12-18 主题系统】'dark'（默认暗黑墨绿）| 'sakura'（少女风）
        this.theme = (opts.theme === 'sakura') ? 'sakura' : 'dark'
        // 主题切换后写回 config（由 main.js 注入）
        this.onSetTheme = opts.onSetTheme || null
        // 数据面板缓存（避免 SSE 高频 tick 反复读盘/请求）
        this._dash = { at: 0, log: null, logSize: -1, mem: null, stat: null }
        this._opening = false
    }

    show() {
        if (this.win && !this.win.isDestroyed()) {
            this.win.show()
            // 【2026-11-08 打开瞬间拉到最上层（不钉死）】复用已存在窗口时同样
            // 一次性 focus：让它出现在其他窗口之上、拿到焦点，但保持不置顶。
            this._focusOnce()
            return
        }
        // 【2026-11-07 关闭规则统一】重建窗口时复位状态：点 × 仍应触发关闭桌宠
        this._quitting = false
        this._forceClose = false
        const disp = screen.getPrimaryDisplay()
        const area = disp.workArea || { x: 0, y: 0, width: 1280, height: 720 }
        // 【2026-11-14 左下角锚点放大】用户要的视觉：窗口从屏幕【左下角】出现，
        // 慢慢放大边界直到覆盖全屏工作区。不再用 win.maximize()（那是"瞬间闪到
        // 中间"的来源），改成 show:false + 初始左下角小窗口 + _animateOpen 放大。
        const w = Math.min(1240, Math.round(area.width * 0.82))
        const h = Math.min(900, Math.round(area.height * 0.82))
        const win = new BrowserWindow({
            width: w,
            height: h,
            x: area.x + Math.round((area.width - w) / 2),
            y: area.y + Math.round((area.height - h) / 2),
            title: 'Neuro Chat Room',
            backgroundColor: '#efe3e9',
            alwaysOnTop: this.alwaysOnTop,
            skipTaskbar: false,
            resizable: true,
            // 【2026-11-14 流浪地球式窗口】去掉系统标题栏，改成无边框 + 页面自绘标题栏。
            // 鼠标滑到顶部才显示自绘标题栏。
            frame: false,
            // 【2026-11-14】动画期间不显示，_animateOpen 里再 show()，避免
            // 先闪一帧最大尺寸再缩回去。
            show: false,
            webPreferences: {
                nodeIntegration: false,
                contextIsolation: true,
                // 【2026-12-18 界面缩放】两套主题的显示倍率（原来 1.0 字体偏大/偏挤）
                zoomFactor: this._zoomFor(this.theme),
                // 【2026-11-07 终端桥】加载 preload：页面里 window.__neuroTerm 可用
                preload: TERM_PRELOAD
            }
        })
        // 【2026-11-08 不置顶】主窗口传 alwaysOnTop:false（已移除置顶）。
        // 窗口按普通层级创建，打开瞬间由 _focusOnce() 拉到最上层，
        // 之后可被普通窗口覆盖；也不会盖住 Neuro 立绘（立绘是
        // screen-saver 级置顶，天然永远在聊天房之上）。
        //
        // 【2026-11-14 左下角锚点放大】从屏幕左下角一个小矩形开始，
        // 以左下角为锚点，用 easeOutCubic 慢慢放大边界到铺满工作区。
        // 不用 setOpacity（那是 Windows frameless 窗口闪烁的根源）。
        const targetW = area.width
        const targetH = area.height
        // 起始：左下角的小矩形（约 18% 尺寸，太小会让每帧缩放幅度过剧烈）
        const startW = Math.max(240, Math.round(targetW * 0.18))
        const startH = Math.max(180, Math.round(targetH * 0.18))
        // 初始位置：放在左下角（右下角对齐工作区左下锚点）
        win.setBounds({
            x: area.x,
            y: area.y + area.height - startH,
            width: startW,
            height: startH
        })
        win.show()
        this._animateOpen(win, area, startW, startH)
        // 注：不再调用 setAlwaysOnTop(true) —— 聊天房不再钉死置顶。
        // 保留 this.alwaysOnTop 参数化能力：若将来要手动开，改 main.js 传 true。
        // 【2026-11-07 关闭规则统一】点 × 关闭聊天房窗口 ≠ 关桌宠。
        // 原来 ChatRoom 没有 close 拦截，点 × 只关了聊天房窗口、桌宠本体还活着
        // （用户反馈"对话框消失了但 neuro 并没有消失"）。
        // 现在和主窗口同一套规则：拦截 → onClose()（主进程转 farewellAndQuit，
        // 与桌面 close Neuro.bat 完全一致的「道别 → 总结对话 → 退出」流程）。
        win.on('close', (e) => {
            // hide()/window-all-closed 程序化关闭走 _forceClose 放行，不触发退出流程
            if (this._quitting || this._forceClose) return
            e.preventDefault()
            this._quitting = true
            if (this.onClose) this.onClose()
            else win.destroy()   // 没有注入回调时退回默认：直接销毁
        })
        // 信令：humanity（拟人程度写回）、pin（置顶切换）、close（关闭整个桌宠）、
        //       bg（背景图选择/清除）
        win.on('page-title-updated', (e, title) => {
            // 【2026-11-07 修 —— 背景图无法更改/关闭的根因】
            // __send 生成的 title 带时间戳后缀（"bg:pick:1699..."），
            // 旧正则把整个"pick:1699..."塞进 m[2] → _pickBg 收到
            // "none:1699..." ≠ "none" → BG NONE 永远清不掉背景；
            // 这里把 m[2] 先剥掉时间戳，只留纯命令参数。
            const m = /^__NEURO_ROOM__:(humanity|pin|close|bg|theme):(.+)$/.exec(String(title || ''))
            if (m) {
                e.preventDefault()
                // 剥掉尾部时间戳（"pick:1699" → "pick"），保留纯参数
                const _arg = String(m[2]).replace(/:\d+$/, '')
                if (m[1] === 'humanity') {
                    if (this.onSetHumanity) this.onSetHumanity(_arg)
                } else if (m[1] === 'pin') {
                    win.setAlwaysOnTop(_arg === '1', 'floating')
                } else if (m[1] === 'close') {
                    // 【2026-11-07 关闭规则统一】CLOSE 按钮 → 关整个桌宠。
                    // 置 _quitting 让随后的 app.quit() 能正常关掉本窗口（不 preventDefault），
                    // 再调 onClose → 写 .quit_request 标记文件 → 主进程轮询 →
                    // farewellAndQuit（道别→总结→退出，与桌面 bat 完全相同）。
                    // 【2026-11-07 补】信令分支只调 onClose 不关窗：若 onClose 里
                    // farewellAndQuit 因主窗口异常直接 app.exit(0)，本窗口会被强杀没问题；
                    // 但若 onClose 缺失或抛错，窗口会残留。兜底：onClose 调用后主动关窗，
                    // 让 close 拦截看到 _quitting=true 放行，双保险。
                    this._quitting = true
                    if (this.onClose) {
                        try { this.onClose() } catch (e2) { /* 忽略 */ }
                    }
                    // 【2026-11-08 修 —— "点完只关了窗口、桌宠还在"的体感来源】
                    // 旧版 onClose 后立刻 win.close()，聊天房瞬间消失，用户既
                    // 看不到退出流程，也会误以为"只关了窗口、没关桌宠"。
                    // 现在保留窗口，由主进程每秒注入 [1/3]…[4/4] 播报；
                    // 总结完成后主进程摘掉所有 close 监听并 app.quit()，
                    // 聊天房随整个桌宠一起安静关闭。
                    // 兜底：若 onClose 缺失（没注入回调），仍直接销毁避免残留。
                    if (!this.onClose && this.win && !this.win.isDestroyed()) {
                        try { this.win.destroy() } catch (e2) { /* 忽略 */ }
                    }
                } else if (m[1] === 'bg') {
                    // 【2026-11-07 背景图】BG PICK / BG NONE → 主进程处理（读文件→file:// 注入）
                    // 传剥掉时间戳后的纯参数（'pick' / 'none'）
                    if (this.onPickBg) this.onPickBg(_arg)
                } else if (m[1] === 'theme') {
                    // 【2026-12-18 主题切换】页面按钮 → 主进程：换肤 + 换窗口布局 + 写回配置
                    const t = (_arg === 'sakura') ? 'sakura' : 'dark'
                    this.applyTheme(t, true)
                    if (this.onSetTheme) { try { this.onSetTheme(t) } catch (e) { /* 忽略 */ } }
                }
            }
        })
        // 【2026-12-05】原来这里常开 setContentProtection(true)（WDA_EXCLUDEFROMCAPTURE），
        // 让聊天房对【所有捕获】不可见 —— 用户的录屏软件也拍不到它，
        // 而且它会让 DWM 维持一条"排除捕获"的合成路径。
        // 现在视觉"不自视"改由 vision-pump 在【帧上涂黑】实现（js/vision-pump.js），
        // 不再需要窗口级的捕获排除 —— 这里【移除】，用户的录屏能正常拍到聊天房。
        win.setMenu(null)
        const htmlFile = _writeRoomHtml()
        if (htmlFile) win.loadFile(htmlFile)
        win.webContents.once('did-finish-load', () => {
            // 【2026-11-08 焦点修复】页面加载完成后再拉一次 z 序：loadFile 完成前的
            // focus() 常被忽略，这一下才是"窗口真的出现在最上层"的时机。
            try { win.moveTop(); win.focus() } catch (e) { /* 忽略 */ }
            try { win.webContents.executeJavaScript('window.__bindControls && window.__bindControls()') }
            catch (e) { /* 忽略 */ }
            // 【2026-12-18 界面缩放】按主题设页面缩放倍率（与主题一起生效）
            try { win.webContents.setZoomFactor(this._zoomFor(this.theme)) } catch (e) { /* 忽略 */ }
            // 【2026-12-18 主题】按 config 注入权威主题（localStorage 先防闪）
            try {
                win.webContents.executeJavaScript(
                    'window.__setTheme && window.__setTheme(' + JSON.stringify(this.theme) + ', false)')
            } catch (e) { /* 忽略 */ }
            // 回显当前拟人程度到输入框（有值才注入，避免覆盖 HTML 默认）
            if (this.humanity != null) {
                try {
                    win.webContents.executeJavaScript(
                        'window.__setPersonaValue && window.__setPersonaValue(' + Number(this.humanity) + ')')
                } catch (e) { /* 忽略 */ }
            }
            // 【2026-11-07 背景图】注入已保存的背景（file:// 或空串=纯色）
            if (this.bgUrl) {
                try {
                    win.webContents.executeJavaScript(
                        "window.__setBg && window.__setBg(" + JSON.stringify(this.bgUrl) + ")")
                } catch (e) { /* 忽略 */ }
            }
        })
        win.on('closed', () => {
            this.win = null
            // 【2026-11-07 终端桥】窗口销毁 → 退出终端广播订阅
            try {
                const { ChatMonitor } = require('./chat-monitor.js')
                ChatMonitor.removeTermListener(win)
            } catch (e) { /* 忽略 */ }
        })
        this.win = win
        this._tick()
        // 【2026-11-15 升级 C10b】SSE 断线重连已确认生效（指数退避 500ms→15s 封顶），
        // 轮询从 1s 放宽到 10s 作对账兜底，省 CPU；SSE 正常时聊天房由事件驱动即时刷新。
        this.timer = setInterval(() => this._tick(), 10000)
        this._startChatStream()
        this._focusOnce()
    }

    // 【2026-11-14 流浪地球式打开动画 —— 左下角锚点放大】
    // 用户要的视觉：窗口从【屏幕左下角】出现，以左下角为锚点，
    // 慢慢放大边界，直到覆盖整个工作区。不再是"从中心向四周"展开，
    // 也不再"右下角瞬间闪到中间"。
    // 实现要点：
    //   · 锚点 = (area.x, area.y + area.height) —— 工作区左下角
    //   · 每一帧：右下角固定不动，左上角向左上扩张 → 边界自然"从左下放大到全屏"
    //   · easeOutCubic 缓动，33ms/帧（30fps），不用 setOpacity（那是 Windows
    //     frameless 窗口闪烁的根源）。
    _animateOpen(win, area, startW, startH) {
        // 目标矩形按当前主题决定（当前两套主题都铺满工作区；保留按主题分尺寸的能力）
        const target = this._themeBounds(this.theme)
        const sx = area.x
        const sy = area.y + area.height - startH
        const DUR = 520   // ms：慢一点，才有"慢慢放大边界"的观感
        const t0 = Date.now()
        this._opening = true
        const ease = (p) => 1 - Math.pow(1 - p, 3)   // easeOutCubic
        const step = () => {
            if (!win || win.isDestroyed()) return
            const p = Math.min(1, (Date.now() - t0) / DUR)
            const e = ease(p)
            try {
                win.setBounds({
                    x: Math.round(sx + (target.x - sx) * e),
                    y: Math.round(sy + (target.y - sy) * e),
                    width: Math.round(startW + (target.width - startW) * e),
                    height: Math.round(startH + (target.height - startH) * e)
                })
            } catch (err) { /* 窗口已关就停 */ }
            if (p < 1) {
                setTimeout(step, 33)
            } else {
                // 动画结束 → 按当前主题落位（暗黑=铺满工作区并最大化；少女=同尺寸不缩小）
                this._opening = false
                this._applyThemeLayout(this.theme, false)
                this._focusOnce()
            }
        }
        step()
    }

    // ==================================================================
    // 【2026-12-18 主题系统】暗黑 / 少女：换肤 + 主题切换不动窗口尺寸
    //   · dark   = 铺满整个工作区
    //   · sakura = 同样铺满工作区（不再用 86%×88% 小窗：用户反馈整个界面被缩小）
    // ==================================================================
    applyTheme(theme, animate) {
        const t = (theme === 'sakura') ? 'sakura' : 'dark'
        this.theme = t
        const win = this.win
        if (!win || win.isDestroyed()) return
        try {
            win.webContents.executeJavaScript(
                'window.__setTheme && window.__setTheme(' + JSON.stringify(t) + ', false)')
        } catch (e) { /* 忽略 */ }
        // 【2026-12-18 界面缩放】换主题同时换缩放倍率（暗黑 0.86 / 少女 0.88）
        try { win.webContents.setZoomFactor(this._zoomFor(t)) } catch (e) { /* 忽略 */ }
        if (this._opening) return   // 开场动画中，不抢边界
        this._applyThemeLayout(t, animate !== false)
    }

    // 【2026-12-18 界面缩放】两套主题的页面缩放倍率。
    // 用户反馈「字体太大 / 缩放倍率太大」：从 1.0 降到 0.86（暗黑）/ 0.88（少女）。
    // 用 webContents.setZoomFactor（Chromium 整页缩放）：字体、间距、侧栏宽度一起等比缩小，
    // 窗口仍铺满工作区，vh/vw 布局（少女立绘等）也一起适配。
    _zoomFor(theme) {
        return theme === 'sakura' ? 0.88 : 0.86
    }

    _themeBounds(theme) {
        // 【2026-12-18 改】两套主题都铺满整个工作区：之前少女态用 86%×88% 悬浮卡片窗，
        // 用户反馈「切少女风整个界面都缩小了」—— 统一满工作区，只换皮肤不缩内容。
        // 仍按主题返回，便于以后给某套主题单独定制位置/尺寸（x,y,width,height 工作区坐标）。
        let area
        try {
            const wb = this.win && !this.win.isDestroyed() ? this.win.getBounds() : null
            area = (wb ? screen.getDisplayMatching(wb) : screen.getPrimaryDisplay()).workArea
        } catch (e) { area = null }
        if (!area || !area.width) area = { x: 0, y: 0, width: 1280, height: 720 }
        void theme
        return { x: area.x, y: area.y, width: area.width, height: area.height }
    }

    _applyThemeLayout(theme, animate) {
        const win = this.win
        if (!win || win.isDestroyed()) return
        const target = this._themeBounds(theme)
        const finish = () => {
            if (!win || win.isDestroyed()) return
            try {
                win.setBounds(target)
                if (theme === 'dark' && !win.isMaximized()) win.maximize()
            } catch (e) { /* 忽略 */ }
        }
        let cur
        try { cur = win.getBounds() } catch (e) { return }
        // 最大化状态下不能直接动画改边界：先还原
        try { if (win.isMaximized() && theme === 'sakura') win.unmaximize() } catch (e) { /* 忽略 */ }
        const same = Math.abs(cur.x - target.x) < 4 && Math.abs(cur.y - target.y) < 4 &&
            Math.abs(cur.width - target.width) < 4 && Math.abs(cur.height - target.height) < 4
        if (!animate || same) { finish(); return }
        const t0 = Date.now(), DUR = 340
        const ease = (p) => 1 - Math.pow(1 - p, 3)
        const from = { x: cur.x, y: cur.y, width: cur.width, height: cur.height }
        const step = () => {
            if (!win || win.isDestroyed()) return
            const p = Math.min(1, (Date.now() - t0) / DUR)
            const e = ease(p)
            try {
                win.setBounds({
                    x: Math.round(from.x + (target.x - from.x) * e),
                    y: Math.round(from.y + (target.y - from.y) * e),
                    width: Math.round(from.width + (target.width - from.width) * e),
                    height: Math.round(from.height + (target.height - from.height) * e)
                })
            } catch (err) { return }
            if (p < 1) setTimeout(step, 16)
            else finish()
        }
        step()
    }

    // 【2026-11-08 打开瞬间拉到最上层（不再钉死置顶）】
    // 用户要求：聊天房打开时比后台窗口晚出现、在最上层有焦点，
    // 但不要 alwaysOnTop 写死。这里只做一次性 focus：创建/重新打开后把
    // 焦点拉到聊天房 → 它出现在其他窗口之上；此后失去焦点即被
    // 正常覆盖，也不会盖住 Neuro 立绘（立绘是 screen-saver 级置顶）。
    _focusOnce() {
        // 【2026-11-08 焦点修复】原来只 180ms 后 focus 一次，常被后台窗口抢回焦点。
        // 关键：Windows 前台锁定下，focus() 常被系统拒绝（只在任务栏闪一下），
        // 并不改变 z 序。必须配 moveTop()（不需要前台权限）把窗口真正提到最上层。
        // 分四档延迟（180 / 600 / 1200 / 2200ms）反复执行，覆盖后台窗口
        // maximize / loadFile / did-finish-load 各个可能抢焦点的时机。
        [180, 600, 1200, 2200].forEach((delay) => {
            setTimeout(() => {
                if (this.win && !this.win.isDestroyed()) {
                    try { this.win.moveTop() } catch (e) { /* 不支持就只靠 focus */ }
                    try { this.win.focus() } catch (e) { /* 忽略 */ }
                }
            }, delay)
        })
    }

    hide() {
        if (this.timer) { clearInterval(this.timer); this.timer = null }
        // 【C10b】聊天房关掉 → SSE 长连接也断掉，别留一个悬挂的 http 请求
        this._stopChatStream()
        // 程序化关闭（window-all-closed / 切窗）应直接关掉窗口，
        // 不触发「点 × 即关桌宠」的退出流程 → 置 _forceClose 放行
        this._forceClose = true
        if (this.win && !this.win.isDestroyed()) this.win.close()
        this.win = null
    }

    toggle() {
        if (this.win && !this.win.isDestroyed()) this.hide(); else this.show()
    }

    // ==========================================================
    // 【2026-11-15 升级 C10b】对话流 SSE 订阅
    // ==========================================================
    // 后端每写一行 chat_log 就通过 /v1/chat_stream 推出来。这里用 Node 的
    // http.get 长连接消费它，收到就"立刻 tick 一次"，仍然复用 _tick() 里那套
    // 渲染逻辑（不新增页面 API，页面上没改一行代码）。
    // 断线自动退避重连；聊天房窗口销毁时一并关掉连接。
    _startChatStream() {
        // 注意：不能直接复用 _stopChatStream() —— 它会把 _sseClosed 置 true，
        // 那样退避重连里的 scheduleRetry 就永远不重连了（踩过）。
        this._sseClosed = false
        if (this._sseTimer) { clearTimeout(this._sseTimer); this._sseTimer = null }
        if (this._sseReq) { try { this._sseReq.destroy() } catch (e) {} this._sseReq = null }
        const url = String(this.backendUrl || '').replace(/\/v1\/vision\/status$/, '') +
            '/v1/chat_stream?tail=0'
        const scheduleRetry = () => {
            if (this._sseClosed) return
            const wait = Math.min(15000, 500 * Math.pow(2, (this._sseRetry = (this._sseRetry || 0) + 1)))
            this._sseTimer = setTimeout(() => this._startChatStream(), wait)
        }
        try {
            const http = require('http')
            const req = http.get(url, { headers: { Accept: 'text/event-stream' } }, (res) => {
                if (res.statusCode !== 200) {
                    res.resume()
                    scheduleRetry()
                    return
                }
                this._sseRetry = 0
                res.setEncoding('utf8')
                let buf = ''
                res.on('data', (chunk) => {
                    buf += chunk
                    let idx
                    while ((idx = buf.indexOf('\n\n')) >= 0) {
                        const block = buf.slice(0, idx)
                        buf = buf.slice(idx + 2)
                        if (!block.startsWith('data: ')) continue   // 心跳/注释
                        this._tickSoon()                            // 有新对话 → 立刻刷
                    }
                })
                res.on('end', scheduleRetry)
                res.on('error', scheduleRetry)
            })
            req.on('error', scheduleRetry)
            req.setTimeout(120000, () => { try { req.destroy() } catch (e) {} })
            this._sseReq = req
        } catch (e) {
            scheduleRetry()
        }
    }

    _stopChatStream() {
        this._sseClosed = true
        if (this._sseTimer) { clearTimeout(this._sseTimer); this._sseTimer = null }
        if (this._sseReq) { try { this._sseReq.destroy() } catch (e) {} this._sseReq = null }
        if (this._tickSoonTimer) { clearTimeout(this._tickSoonTimer); this._tickSoonTimer = null }
    }

    // 合并连续到达的行（她说一句会拆成多行）→ 80ms 内只刷一次，避免狂刷 DOM。
    _tickSoon() {
        if (this._tickSoonTimer) return
        this._tickSoonTimer = setTimeout(() => {
            this._tickSoonTimer = null
            this._tick().catch(() => { /* 忽略：下一次轮询兜底 */ })
        }, 80)
    }

    // ==================================================================
    // 【2026-12-18 数据甲板】后台运行日志 / 上下文记忆 / 运行数据
    //   日志：logs/backend_diag.log 尾部 26 行（文件大小没变就复用）
    //   记忆：memory/resident.json 事实 + memories.json 最近片段 + intent.json 意向
    //   运行：backend / vision / 果蝇脑桥 / 运动效应器 / 吃味学习 / 训练面板
    // ==================================================================
    _buildDash(status, motor, train) {
        const now = Date.now()
        const cache = this._dash
        // ---- 1) 运行日志（tail） ----
        try {
            const lp = path.join(__dirname, '..', 'logs', 'backend_diag.log')
            const st = fs.statSync(lp)
            if (st.size !== cache.logSize || !cache.log) {
                const fd = fs.openSync(lp, 'r')
                const len = Math.min(st.size, 20 * 1024)
                const buf = Buffer.alloc(len)
                fs.readSync(fd, buf, 0, len, st.size - len)
                fs.closeSync(fd)
                let lines = buf.toString('utf8').split(/\r?\n/).filter((l) => l.trim())
                if (len < st.size) lines = lines.slice(1)   // 首行可能是半行
                cache.log = lines.slice(-26)
                cache.logSize = st.size
            }
        } catch (e) { if (!cache.log) cache.log = [] }

        // ---- 2) 上下文记忆（最多 4 秒读一次） ----
        if (!cache.mem || now - (cache.memAt || 0) > 4000) {
            const mem = { facts: [], snippets: [], intent: '', count: 0, factsTotal: 0 }
            try {
                const root = path.join(__dirname, '..', 'memory')
                try {
                    const r = JSON.parse(fs.readFileSync(path.join(root, 'resident.json'), 'utf8'))
                    const fsx = Array.isArray(r.facts) ? r.facts : []
                    mem.factsTotal = fsx.length
                    mem.facts = fsx.slice(-3).map((s) => String(s).slice(0, 160))
                } catch (e) { /* 忽略 */ }
                try {
                    const m = JSON.parse(fs.readFileSync(path.join(root, 'memories.json'), 'utf8'))
                    const fr = Array.isArray(m.fragments) ? m.fragments : []
                    mem.count = fr.length
                    mem.snippets = fr.slice(-3).reverse().map((f) => ({
                        ts: String(f.ts || '').slice(5, 16),
                        text: String(f.text || '').slice(0, 80)
                    }))
                } catch (e) { /* 忽略 */ }
                try {
                    const it = JSON.parse(fs.readFileSync(path.join(root, 'intent.json'), 'utf8'))
                    const cur = it.current || {}
                    if (cur.label) {
                        mem.intent = cur.label + ' · ' + Math.round((Number(cur.strength) || 0) * 100) + '%'
                    }
                } catch (e) { /* 忽略 */ }
            } catch (e) { /* 忽略 */ }
            cache.mem = mem
            cache.memAt = now
        }

        // ---- 3) 运行数据 ----
        const rows = []
        const add = (k, v, tone) => rows.push({ k, v: String(v), tone: tone || '' })
        add('BACKEND', status ? 'online :6006' : 'offline', status ? 'ok' : 'off')
        const watching = !!(status && (status.active || status.running))
        add('VISION', (watching ? (status.model || 'watching') : 'idle') +
            ' · frames ' + ((status && (status.frames ?? status.frames_received)) ?? '--') +
            ' / obs ' + ((status && (status.observations ?? status.observation_count)) ?? '--'),
            watching ? 'ok' : 'dim')
        const brain = (motor && motor.brain) || {}
        add('FLY-BRAIN', brain.available ? 'bridge live :6007' : 'bridge offline', brain.available ? 'ok' : 'off')
        if (brain.motor && Object.keys(brain.motor).length) {
            const mo = brain.motor
            const fmt = (x) => (typeof x === 'number' ? x.toFixed(2) : String(x))
            add('MOTOR', 'vx ' + fmt(mo.vx) + ' vy ' + fmt(mo.vy) + ' gain ' + fmt(mo.gain) +
                ' click ' + fmt(mo.click) + ' rclick ' + fmt(mo.rclick) + ' scroll ' + fmt(mo.scroll), 'hi')
        } else {
            add('MOTOR', 'no drive state', 'dim')
        }
        const eff = (motor && motor.effector) || {}
        if (eff && !eff.err) {
            add('EFFECTOR', (eff.running ? 'running' : 'stopped') +
                ' · move ' + (eff.moved ?? 0) + ' · click ' + (eff.clicked ?? 0) +
                ' · rclick ' + (eff.rclicked ?? 0) + ' · scroll ' + (eff.scrolled ?? 0),
                eff.running ? 'ok' : 'dim')
            const last = eff.last || {}
            const lk = Object.keys(last)
            if (lk.length) {
                const bits = lk.map((k) => {
                    const v = last[k]
                    return k + '=' + (typeof v === 'number' ? v.toFixed(2) : String(v).slice(0, 14))
                })
                add('LAST-ACT', bits.slice(0, 4).join(' '), '')
            }
        } else if (eff && eff.err) add('EFFECTOR', String(eff.err).slice(0, 60), 'off')
        try {
            const ul = (train && train.ui_learn) || (motor && motor.outcomes) || {}
            const bk = ul.by_kind || {}
            const kinds = Object.keys(bk)
            if (kinds.length) {
                add('TASTE', kinds.map((k) => k + ' ' + (bk[k].n ?? 0) + '(甜' +
                    (bk[k].sweet ?? 0) + '/淡' + (bk[k].bland ?? 0) + ')').join(' · ').slice(0, 90), 'hi')
            } else {
                add('TASTE', ul.running ? 'learning…' : 'idle', 'dim')
            }
        } catch (e) { add('TASTE', 'n/a', 'dim') }
        if (train && train.ok !== false) {
            const stx = train.stats || {}
            add('TRAIN', (train.active ? 'on' : 'off') + ' · ' + (train.mode || '--') +
                ' · hit ' + (stx.hit ?? 0) + ' / wrong ' + (stx.wrong ?? 0) +
                ' / timeout ' + (stx.timeout ?? 0), train.active ? 'ok' : 'dim')
        } else add('TRAIN', 'unavailable', 'dim')
        add('MEMORY', (cache.mem.factsTotal || 0) + ' facts · ' + (cache.mem.count || 0) +
            ' fragments' + (cache.mem.intent ? ' · intent ' + cache.mem.intent : ''), '')
        return { log: cache.log || [], mem: cache.mem || null, stat: rows }
    }

    async _tick() {        if (!this.win || this.win.isDestroyed() || this.win.webContents.isLoading()) return
        const status = await getJson(this.backendUrl)
        const base = String(this.backendUrl || '').replace(/\/v1\/vision\/status$/, '')
        let motor = null, train = null
        if (status) {
            const [m, t] = await Promise.all([
                getJson(base + '/v1/motor/status', 1200),
                getJson(base + '/v1/train/status', 1200)
            ])
            motor = m; train = t
        }
        const allChat = readLines(CHAT_LOG())
        const chat = buildRoomChat(allChat)
        // 【2026-12-18 数据甲板】后台运行日志 / 上下文记忆 / 运行数据
        const dash = this._buildDash(status, motor, train)
        // 【2026-11-08 退出显性输出】主进程的分阶段播报，聊天房同步可见。
        let exitLines = []
        try {
            if (typeof this.getExitLines === 'function') {
                const got = this.getExitLines()
                if (Array.isArray(got)) exitLines = got
            }
        } catch (e) { /* 忽略 */ }
        const payload = {
            chat,
            exitLines,
            backend: !!status,
            vision: !!(status && (status.active || status.running)),
            visionModel: status ? (status.model || 'watching') : '',
            frames: status ? (status.frames ?? status.frames_received ?? null) : null,
            observations: status ? (status.observations ?? status.observation_count ?? null) : null,
            dash,
            time: new Date().toTimeString().slice(0, 8),
            // 【2026-11-07 逐词打字机·打断停驻】最近一次打断的时间戳。
            // 聊天房用它冻结正在逐词揭示的台词（用户打断 → 停在那词）。
            interruptAt: (typeof global.__neuroLastInterruptAt === 'number')
                ? global.__neuroLastInterruptAt : 0,
            // 【2026-11-08 TTS 同步】当前 TTS 播放进度，仅作"页面刚加载/错过推送"的兜底。
            // 实时更新走 main.js 的 tts:progress 推送（约 120ms 粒度）。
            // 【新鲜度过滤 2026-11-08 二修】2000ms→800ms：与页面 __applyTtsProgress
            // 的 1200ms 阈值对齐且更严格。旧版 2 秒窗口让上一轮的"轮末终态"
            // 在静默期被每秒轮询反复套用到新台词，造成"整段先出来再逐词"。
            // 这里只是兜底，实时链路走 tts:progress 推送，收紧不影响正常播放。
            tts: (function(){
                const t = global.__neuroTtsProgress
                if (!t || typeof t !== 'object') return null
                const ts = Number(t.ts) || 0
                return (Date.now() - ts < 800) ? t : null
            })()
        }
        try {
            await this.win.webContents.executeJavaScript(
                'window.__render(' + JSON.stringify(payload) + ')')
        } catch (e) { /* 页面还没就绪，下一秒再来 */ }
    }
}

module.exports = { ChatRoom }
