// js/agent-cursor.js —— Neuro 的「粉色意图光标」主进程侧
// ============================================================================
// 职责（只做三件事，别扩张）：
//   1. 维护一个全局开关 enabled —— 关掉时 Neuro 不得操作鼠标键盘（你随时接管）
//   2. 检测「用户是否正在操作」（GetLastInputInfo，2 秒窗口）——白色最高优先级
//   3. 提供 shouldYield() 给 main.js 的 desktop-command handler 调用：
//      返回 true 表示"用户刚动过，本次让位，别执行"
//
// 为什么单独成模块：main.js 已经 1700+ 行，硬约定要求它别再膨胀；
// 渲染层的粉色指针在 js/pink-cursor.js，两者通过主进程 IPC 同步开关状态。
// ============================================================================

const { spawn } = require('child_process')
const http = require('http')
const path = require('path')

// 用户"刚操作过"的判定窗口（毫秒）。用户白色鼠标/键盘在这段时间内有输入，
// Neuro 就让位 —— 这是"白色最高优先级"的落地。
const YIELD_WINDOW_MS = 2000

// PowerShell：读 GetLastInputInfo，输出"最后一次输入距今多少毫秒"。
// 用 Environment.TickCount（32位毫秒）与 dwTime 相减，注意无符号回绕。
const PS_LAST_INPUT =
    "$ErrorActionPreference='Stop';"
    + "Add-Type -TypeDefinition 'using System;using System.Runtime.InteropServices;"
    + "public class LI{public struct LII{public uint cbSize;public uint dwTime;}"
    + "[DllImport(\"user32.dll\")]public static extern bool GetLastInputInfo(ref LII p);}"
    + "';"
    + "$p=New-Object LI+LII;$p.cbSize=[System.Runtime.InteropServices.Marshal]::SizeOf($p);"
    + "[void][LI]::GetLastInputInfo([ref]$p);"
    + "$t=[Environment]::TickCount;$d=$t-$p.dwTime;"
    + "if($d -lt 0){$d+=4294967296};"
    + "Write-Output ([uint32]$d)"

function AgentCursor(opts) {
    opts = opts || {}
    const log = typeof opts.log === 'function' ? opts.log : function () { }
    const psExe = opts.psExe || path.join(process.env.SystemRoot || 'C:\\Windows',
        'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')

    let enabled = opts.enabled !== false   // 默认开
    let lastCheckAt = 0
    let lastIdleMs = 0
    let checking = false
    const listeners = new Set()

    // Neuro 自己的粉色光标位置（与白色系统光标完全独立）。
    // 渲染层每次落位都会报上来；这里 throttled 同步给后端【执行层】。
    // 不喂给 LLM —— 她是靠视觉自己看见粉色箭头的。
    let position = { x: 80, y: 80 }
    let lastReportAt = 0
    let pendingReportTimer = null

    function getPosition() { return { x: position.x, y: position.y } }

    function reportToBackend() {
        const now = Date.now()
        const wait = 180 - (now - lastReportAt)
        if (wait > 0) {
            // 尾部补发：连续移动时最后一次坐标也必须到达后端，不能被节流吞掉
            if (pendingReportTimer) clearTimeout(pendingReportTimer)
            pendingReportTimer = setTimeout(function () {
                pendingReportTimer = null
                reportToBackend()
            }, wait)
            return
        }
        lastReportAt = now
        const p = getPosition()
        try {
            const body = JSON.stringify({ x: p.x, y: p.y })
            const req = http.request({
                host: '127.0.0.1', port: 6006, path: '/v1/agent_cursor',
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) },
            }, function (res) { try { res.resume() } catch (e) { } })
            req.on('error', function () { })
            req.write(body)
            req.end()
        } catch (e) { /* 后端没起来也不影响光标渲染 */ }
    }

    function setPosition(x, y) {
        if (!isFinite(Number(x)) || !isFinite(Number(y))) return getPosition()
        let nx = Math.round(Number(x))
        let ny = Math.round(Number(y))
        // 【2026-12-05 坐标钳制】粉色箭头画在全屏 overlay 的 canvas 上，
        // 坐标出界就画到屏幕外 → 用户看到"鼠标不见了"。
        // 主进程伺服已经夹过，这里再夹一次（后端上报路径也走这里）。
        const sz = (function () {
            try { return require('electron').screen.getPrimaryDisplay().size }
            catch (e) { return { width: 1920, height: 1080 } }
        })()
        const maxX = Math.max(0, (sz.width | 0) - 1)
        const maxY = Math.max(0, (sz.height | 0) - 1)
        if (nx < 0) nx = 0
        if (ny < 0) ny = 0
        if (nx > maxX) nx = maxX
        if (ny > maxY) ny = maxY
        position = { x: nx, y: ny }
        reportToBackend()
        return getPosition()
    }

    function emit() {
        for (const fn of listeners) {
            try { fn(getState()) } catch (e) { /* 一个监听出错不影响其它 */ }
        }
    }

    function getState() {
        return { enabled: enabled, yieldWindowMs: YIELD_WINDOW_MS, idleMs: lastIdleMs, position: getPosition() }
    }

    // 异步读"用户空闲毫秒数"。有 in-flight 合并，避免短时间内多次 spawn。
    // 失败时返回 null（未知），调用方按"不让位"处理，避免误锁死 Neuro。
    function queryIdleMs() {
        return new Promise(function (resolve) {
            const ps = spawn(psExe, ['-NoProfile', '-NonInteractive', '-Command', PS_LAST_INPUT],
                { windowsHide: true })
            let out = '', err = '', done = false
            const timer = setTimeout(function () { try { ps.kill() } catch (e) { } }, 3000)
            const finish = function (val) {
                if (done) return
                done = true
                clearTimeout(timer)
                resolve(val)
            }
            ps.stdout.on('data', function (d) { out += d.toString() })
            ps.stderr.on('data', function (d) { err += d.toString() })
            ps.on('error', function () { finish(null) })
            ps.on('close', function () {
                const n = parseInt(out.trim(), 10)
                finish(isNaN(n) ? null : n)
            })
        })
    }

    async function refreshIdle(force) {
        const now = Date.now()
        if (!force && checking) return lastIdleMs
        if (!force && now - lastCheckAt < 250) return lastIdleMs   // 节流
        checking = true
        lastCheckAt = Date.now()
        const v = await queryIdleMs()
        if (v != null) lastIdleMs = v
        checking = false
        return lastIdleMs
    }

    // 核心仲裁：关掉开关 → 让位；用户 2 秒内有输入 → 让位。
    async function shouldYield() {
        if (!enabled) return { yield: true, reason: 'disabled', idleMs: lastIdleMs }
        await refreshIdle(false)
        if (lastIdleMs >= 0 && lastIdleMs < YIELD_WINDOW_MS) {
            return { yield: true, reason: 'user-active', idleMs: lastIdleMs }
        }
        return { yield: false, reason: 'ok', idleMs: lastIdleMs }
    }

    function setEnabled(v) {
        enabled = !!v
        log('[agent-cursor] 开关 → ' + (enabled ? '开' : '关'))
        emit()
        return getState()
    }

    function toggle() { return setEnabled(!enabled) }

    return {
        shouldYield: shouldYield,
        refreshIdle: refreshIdle,
        getState: getState,
        setEnabled: setEnabled,
        toggle: toggle,
        getPosition: getPosition,
        setPosition: setPosition,
        isEnabled: function () { return enabled },
        onChange: function (fn) { listeners.add(fn); return function () { listeners.delete(fn) } }
    }
}

module.exports = { AgentCursor, YIELD_WINDOW_MS, PS_LAST_INPUT }
