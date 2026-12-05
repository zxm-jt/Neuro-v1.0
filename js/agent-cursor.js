const { spawn } = require('child_process')
const http = require('http')
const path = require('path')

const YIELD_WINDOW_MS = 2000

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

    let enabled = opts.enabled !== false   
    let lastCheckAt = 0
    let lastIdleMs = 0
    let checking = false
    const listeners = new Set()

    let position = { x: 80, y: 80 }
    let lastReportAt = 0
    let pendingReportTimer = null

    function getPosition() { return { x: position.x, y: position.y } }

    function reportToBackend() {
        const now = Date.now()
        const wait = 180 - (now - lastReportAt)
        if (wait > 0) {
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
        } catch (e) {   }
    }

    function setPosition(x, y) {
        if (!isFinite(Number(x)) || !isFinite(Number(y))) return getPosition()
        let nx = Math.round(Number(x))
        let ny = Math.round(Number(y))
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
            try { fn(getState()) } catch (e) {   }
        }
    }

    function getState() {
        return { enabled: enabled, yieldWindowMs: YIELD_WINDOW_MS, idleMs: lastIdleMs, position: getPosition() }
    }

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
        if (!force && now - lastCheckAt < 250) return lastIdleMs   
        checking = true
        lastCheckAt = Date.now()
        const v = await queryIdleMs()
        if (v != null) lastIdleMs = v
        checking = false
        return lastIdleMs
    }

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