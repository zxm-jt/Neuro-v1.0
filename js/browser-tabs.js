// ============================================================================
// 【作用】贾维斯指挥中心 —— 浏览器标签页采集器（零外部依赖）
//
// 读取当前打开浏览器（Edge / Chrome）的所有标签页（标题 + URL），
// 让后台能"看到你正在浏览什么"。这是"贾维斯能感知整台电脑"的关键一环。
//
// 【实现原理】Chromium 系浏览器支持远程调试协议（CDP）。只要浏览器以
//   --remote-debugging-port=9222 启动，就能通过 http://127.0.0.1:9222/json
//   拿到所有标签页的 JSON 列表。但绝大多数用户没开这个端口。
//
// 【降级策略】三层尝试：
//   1. 探测已知调试端口（9222 / 9223）→ 直接拿标签 JSON（最准）
//   2. 读 Edge/Chrome 的「最近会话」快照文件（Session/Current Tabs）→ 拿标题
//   3. 拿不到 → 返回空列表（面板显示"未检测到浏览器调试端口"）
//
// 【说明】要启用标签页采集，需要浏览器用调试端口启动。这里提供一个
//   getLaunchHint() 告诉用户怎么开（一次性设置），以及 detect() 自动探测。
// ============================================================================

const http = require('http')
const fs = require('fs')
const path = require('path')
const os = require('os')

const DEBUG_PORTS = [9222, 9223, 9224, 9225]

// 探测的浏览器（进程名 → 用户数据目录候选）
const BROWSERS = [
    {
        name: 'Edge',
        process: 'msedge.exe',
        dataDirs: [
            path.join(os.homedir(), 'AppData', 'Local', 'Microsoft', 'Edge', 'User Data')
        ]
    },
    {
        name: 'Chrome',
        process: 'chrome.exe',
        dataDirs: [
            path.join(os.homedir(), 'AppData', 'Local', 'Google', 'Chrome', 'User Data')
        ]
    }
]

function _httpJson(url, timeout = 2000) {
    return new Promise((resolve) => {
        const req = http.get(url, { timeout }, (res) => {
            let data = ''
            res.on('data', (c) => data += c)
            res.on('end', () => {
                try { resolve(JSON.parse(data)) } catch (e) { resolve(null) }
            })
        })
        req.on('error', () => resolve(null))
        req.on('timeout', () => { req.destroy(); resolve(null) })
    })
}

// 1) 探测调试端口 → 拿标签列表
async function _detectDebugPort() {
    for (const port of DEBUG_PORTS) {
        const list = await _httpJson(`http://127.0.0.1:${port}/json`)
        if (list && Array.isArray(list)) {
            // /json 返回的是页面 target 列表（含 type: 'page'）
            const tabs = list
                .filter(t => t.type === 'page')
                .map(t => ({
                    title: t.title || '(无标题)',
                    url: t.url || '',
                    active: false
                }))
            if (tabs.length) return { browser: 'Chromium (调试端口 ' + port + ')', tabs }
        }
    }
    return null
}

// 2) 读会话快照文件（拿标题，URL 拿不到）
function _readSessionTabs() {
    for (const b of BROWSERS) {
        for (const dd of b.dataDirs) {
            // 读当前会话的 "Current Tabs"（UTF-16 编码，标题可提取）
            for (const profile of ['Default', 'Profile 1']) {
                const cur = path.join(dd, profile, 'Current Tabs')
                if (!fs.existsSync(cur)) continue
                try {
                    const buf = fs.readFileSync(cur)
                    // Current Tabs 是 UTF-16LE，标题以可读字符存储
                    const text = buf.toString('utf16le')
                    const titles = []
                    const re = /[\u4e00-\u9fa5A-Za-z0-9][^\u0000]{2,80}/g
                    let m, count = 0
                    while ((m = re.exec(text)) && count < 20) {
                        const t = m[0].trim()
                        if (t && t.length > 1 && !/^[\u0000-\u001f]+$/.test(t)) {
                            titles.push({ title: t, url: '', active: false })
                            count++
                        }
                    }
                    if (titles.length) return { browser: b.name + ' (会话快照)', tabs: titles }
                } catch (e) { /* 读不了就试下一个 */ }
            }
        }
    }
    return null
}

// 3) 检查浏览器进程是否在跑（用于提示）—— 异步，避免 execSync 阻塞事件循环
function _browserRunning() {
    const { exec } = require('child_process')
    return new Promise((resolve) => {
        exec(
            'powershell.exe -NoProfile -Command "Get-Process msedge,chrome -ErrorAction SilentlyContinue | Select-Object -ExpandProperty ProcessName -Unique"',
            { windowsHide: true, encoding: 'utf8', timeout: 3000 },
            (err, stdout) => {
                if (err) return resolve([])
                const names = (stdout || '').trim().split(/\s+/).filter(Boolean)
                resolve(names)
            }
        )
    })
}

// 主入口：返回 { detected: bool, browser: string, tabs: [...], hint: string }
async function detectTabs() {
    const viaPort = await _detectDebugPort()
    if (viaPort) {
        return { detected: true, ...viaPort, hint: '' }
    }
    const viaSession = _readSessionTabs()
    if (viaSession) {
        return { detected: true, ...viaSession, hint: '(标题来自会话快照，未开调试端口，无法获取 URL)' }
    }
    const running = await _browserRunning()
    return {
        detected: false,
        browser: '',
        tabs: [],
        hint: running.length
            ? '检测到 ' + running.join('/') + ' 在运行，但未开调试端口。' +
              '用「--remote-debugging-port=9222」启动浏览器即可实时读取标签页。'
            : '未检测到浏览器进程。'
    }
}

module.exports = { detectTabs, DEBUG_PORTS }
