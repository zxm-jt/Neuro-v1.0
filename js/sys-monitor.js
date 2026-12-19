// ============================================================================
// 【作用】贾维斯指挥中心 —— 系统状态采集器（零外部依赖）
//
// 给后台窗口提供"整台电脑"的实时状态，让它从"光环花瓶"变成能看能控的
// 指挥中心。所有数据都来自 Node 内置模块 + 系统自带命令，不引入任何 npm 依赖。
//
// 采集项：
//   · CPU      —— 总占用率 + 每核占用 + 型号/核数（os.cpus 两次采样求差）
//   · 内存     —— 总量 / 已用 / 百分比（os.totalmem / freemem）
//   · 磁盘     —— 各盘符总量/剩余/百分比（wmic logicaldisk）
//   · 网络     —— 上下行实时吞吐（os.networkInterfaces 累计差值）
//   · GPU      —— 型号 + 占用（wmic path win32_VideoController / nvidia-smi）
//   · 温度     —— CPU 温度（wmic MSAcpi_ThermalZoneTemperature，多数机器无 → 降级）
//   · 进程     —— 进程数 / 内存占用前 N 的进程（wmic process）
//
// 【为什么不用 systeminformation 包】这个项目刻意保持零外部依赖
//   （package.json 只有 electron + pixi），加包会增加安装/离线风险。
//   wmic/powershell 是 Windows 自带，够用。
//
// 【采集频率】CPU/内存/网络这类"瞬时值"每 2 秒采一次（太低频看不出波动）；
//   磁盘/GPU/温度/进程这类"慢变值"每 10 秒采一次，省 CPU。
// ============================================================================

const os = require('os')
const { exec } = require('child_process')

// 上次采样缓存（用于 CPU 的"差值"计算）
// （网络的累计计数器见文件下方 _netCounters / _netRate —— 2026-11-15 B10 重写）
let _lastCpu = null

// 慢变值缓存
let _slowCache = null
let _slowCacheTime = 0
const SLOW_INTERVAL = 30000   // 10s → 30s：磁盘/GPU/温度/进程都是慢变量，
                              // 30 秒完全够看。这一项直接决定"每分钟起几个
                              // PowerShell"（每条采集都要冷起一个 powershell.exe，
                              // 200~500ms CPU 峰值）。旧值 10s 意味着每分钟 30 个
                              // 进程，和 3D 渲染、retina 抓屏叠在一起就是
                              // "开着越久越卡"的持续来源。

// 【2026-11-29】各项独立 TTL：失败/无此硬件的项（多数机器的 ACPI 温度、
// 没有 N 卡时的 nvidia-smi）不要每轮重试。旧版每一项都跟着 10s 周期重跑，
// 采不到也照跑 —— 白起 PowerShell，纯浪费。
const _itemCache = {
    disk:  { v: null, t: 0, ttl: 60000 },
    gpu:   { v: null, t: 0, ttl: 120000 },
    temp:  { v: null, t: 0, ttl: 300000 },
    procs: { v: null, t: 0, ttl: 15000 },
}
async function _cachedItem(key, fn) {
    const c = _itemCache[key]
    const now = Date.now()
    if (c.t && now - c.t < c.ttl) return c.v
    let v = null
    try { v = await fn() } catch (e) { v = null }
    c.t = now
    // 失败也记时间：ttl 内不再重试（否则温度这种永远采不到的项会一直重跑）
    if (v !== null && v !== undefined) c.v = v
    return c.v
}

// CPU 历史（给前端画曲线用，主进程存最近 N 个点，直接塞 payload）
const _cpuHistory = []
const _memHistory = []
const _netHistory = []
const HISTORY_LEN = 60

function _execPowershell(script, timeout = 4000) {
    return new Promise((resolve) => {
        exec(script, {
            windowsHide: true,
            timeout,
            maxBuffer: 1024 * 1024,
            encoding: 'utf8'
        }, (err, stdout) => {
            if (err) return resolve('')
            resolve(stdout || '')
        })
    })
}

// 用 wmic 更轻量（比 powershell 快），但新系统可能没 wmic（被弃用）。
// 这里优先 wmic，失败降级 powershell。为简单可靠，统一走 powershell。
function _ps(cmd, timeout = 4000) {
    return _execPowershell(`powershell.exe -NoProfile -Command "${cmd}"`, timeout)
}

// ---------------------------------------------------------------------------
// CPU：两次采样求占用率
// ---------------------------------------------------------------------------
function _sampleCpu() {
    const cpus = os.cpus()
    let idle = 0, total = 0
    const perCore = []
    for (const c of cpus) {
        const ti = c.times
        const cIdle = ti.idle + (ti.irq || 0)
        const cTotal = ti.user + ti.nice + ti.sys + ti.idle + (ti.irq || 0)
        idle += cIdle
        total += cTotal
        perCore.push({ idle: cIdle, total: cTotal })
    }
    return { idle, total, perCore }
}

function getCpu() {
    const now = _sampleCpu()
    if (!_lastCpu) {
        _lastCpu = now
        return { usage: 0, perCore: now.perCore.map(() => 0), model: os.cpus()[0]?.model || '', cores: os.cpus().length }
    }
    const dIdle = now.idle - _lastCpu.idle
    const dTotal = now.total - _lastCpu.total
    _lastCpu = now
    const usage = dTotal > 0 ? Math.max(0, Math.min(100, Math.round((1 - dIdle / dTotal) * 100))) : 0
    const perCore = now.perCore.map((c, i) => {
        const p = _lastCpu ? _lastCpu.perCore[i] : null
        if (!p) return 0
        const di = c.idle - p.idle
        const dt = c.total - p.total
        return dt > 0 ? Math.max(0, Math.min(100, Math.round((1 - di / dt) * 100))) : 0
    })
    return { usage, perCore, model: os.cpus()[0]?.model || '', cores: os.cpus().length }
}

// ---------------------------------------------------------------------------
// 内存
// ---------------------------------------------------------------------------
function getMem() {
    const total = os.totalmem()
    const free = os.freemem()
    const used = total - free
    return {
        total,
        used,
        free,
        percent: Math.round((used / total) * 100)
    }
}

// ---------------------------------------------------------------------------
// 网络：累计字节差值 → 实时吞吐
//
// 【2026-11-15 升级 B10 —— 原来恒为 0】
// 旧实现读 `itf.bytesReceived / itf.bytesSent`，但 Node 的
// os.networkInterfaces() **根本不提供流量计数**（只有地址/MAC/内部标记），
// 于是 rx/tx 永远是 0，曲线永远是平的（连"是不是真的没流量"都判断不了）。
// 现在改用 Windows 自带的 Get-NetAdapterStatistics 取累计计数器，
// 并且只在慢变采样（10s）里取，避免每 2s spawn 一个 PowerShell。
// ---------------------------------------------------------------------------
let _netCounters = null    // { rx, tx, at } 最近一次读到的累计字节
let _netRate = { rx: 0, tx: 0 }   // 最近一次算出的平均速率（字节/秒）

async function _readNetCounters() {
    // 冷启动第一次 spawn PowerShell 偶尔会超过默认 4s（模块刚加载、磁盘忙），
    // 所以这里给 6s 并重试一次：一次采不到不该让曲线一整天是平的。
    const cmd =
        "$a = Get-NetAdapterStatistics | Measure-Object -Property ReceivedBytes,SentBytes -Sum; " +
        "if ($a.Count -ge 2) { '{0},{1}' -f [int64]$a[0].Sum, [int64]$a[1].Sum } else { '0,0' }"
    for (let attempt = 0; attempt < 2; attempt++) {
        const out = await _ps(cmd, 6000)
        const m = /(\d+)\s*,\s*(\d+)/.exec(String(out || ''))
        if (m) return { rx: Number(m[1]), tx: Number(m[2]), at: Date.now() }
        if (attempt === 0) await new Promise((r) => setTimeout(r, 300))
    }
    return null
}

function getNet() {
    // 速率由 _refreshNetRate() 每 10s 刷新一次；两次采样之间沿用该值。
    // （不再每次 snapshot 都去 spawn PowerShell —— 那正是原来 10s 起 4~5 个进程的来源。）
    return { rx: _netRate.rx, tx: _netRate.tx }
}

// 在慢变采样里刷新一次计数器，并算出到上一采样点之间的平均速率（字节/秒）
async function _refreshNetRate() {
    const cur = await _readNetCounters()
    if (!cur) return
    if (_netCounters) {
        const dt = (cur.at - _netCounters.at) / 1000
        if (dt > 0) {
            const dRx = cur.rx - _netCounters.rx
            const dTx = cur.tx - _netCounters.tx
            // 计数器回绕/网卡重置 → 差值为负，视为 0，不要给出负数吞吐
            _netRate = {
                rx: dRx >= 0 ? dRx / dt : 0,
                tx: dTx >= 0 ? dTx / dt : 0,
            }
        }
    }
    _netCounters = cur
}

// ---------------------------------------------------------------------------
// 慢变值：磁盘 / GPU / 温度 / 进程
// ---------------------------------------------------------------------------
async function getSlow() {
    const now = Date.now()
    if (_slowCache && now - _slowCacheTime < SLOW_INTERVAL) return _slowCache
    const [disk, gpu, temp, procs] = await Promise.all([
        _cachedItem('disk', _getDisk),
        _cachedItem('gpu', _getGpu),
        _cachedItem('temp', _getTemp),
        _cachedItem('procs', _getTopProcesses)
    ])
    // 【B10】网络计数器与慢变值同频刷新（顺手多一条 PowerShell，不额外加频）
    try { await _refreshNetRate() } catch (e) { /* 采不到就保持上一轮速率 */ }
    _slowCache = { disk, gpu, temp, procs }
    _slowCacheTime = now
    return _slowCache
}

async function _getDisk() {
    // powershell 一条命令列出所有逻辑盘（含空间）
    const out = await _ps(
        "Get-CimInstance Win32_LogicalDisk -Filter 'DriveType=3' | " +
        "Select-Object DeviceID,Size,FreeSpace | ConvertTo-Json -Compress"
    )
    if (!out) return []
    try {
        let arr = JSON.parse(out.trim())
        if (!Array.isArray(arr)) arr = [arr]
        return arr.filter(d => d.Size).map(d => ({
            drive: d.DeviceID,
            total: Number(d.Size),
            free: Number(d.FreeSpace),
            used: Number(d.Size) - Number(d.FreeSpace),
            percent: d.Size ? Math.round(((Number(d.Size) - Number(d.FreeSpace)) / Number(d.Size)) * 100) : 0
        }))
    } catch (e) {
        return []
    }
}

async function _getGpu() {
    // 优先 nvidia-smi（N 卡有准确占用），否则 wmic 拿型号
    const nv = await _execPowershell(
        'nvidia-smi --query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu --format=csv,noheader,nounits', 3000)
    if (nv && nv.trim()) {
        const parts = nv.trim().split(',').map(s => s.trim())
        if (parts.length >= 3) {
            return {
                name: parts[0],
                util: parseInt(parts[1]) || 0,
                memUsed: parts[2] ? parseInt(parts[2]) : null,
                memTotal: parts[3] ? parseInt(parts[3]) : null,
                temp: parts[4] ? parseInt(parts[4]) : null
            }
        }
    }
    // 无 N 卡 → wmic 拿型号（无占用率）
    const wm = await _ps("(Get-CimInstance Win32_VideoController | Select-Object -First 1 Name).Name")
    if (wm && wm.trim()) {
        return { name: wm.trim(), util: null, memUsed: null, memTotal: null, temp: null }
    }
    return { name: '未知 GPU', util: null, memUsed: null, memTotal: null, temp: null }
}

async function _getTemp() {
    // 大多数台式机主板不暴露 ACPI 温度，这里只尝试，失败返回 null
    const out = await _ps(
        "(Get-CimInstance MSAcpi_ThermalZoneTemperature -Namespace root/wmi -ErrorAction SilentlyContinue | " +
        "Select-Object -First 1 CurrentTemperature).CurrentTemperature", 3000)
    const v = parseInt(out)
    if (v && v > 0) {
        // ACPI 温度单位是 0.1 开尔文
        return Math.round((v / 10) - 273.15)
    }
    return null
}

async function _getTopProcesses() {
    // 内存占用前 12 的进程 + 进程总数，合并成【一条】PowerShell 命令，
    // 少 spawn 一个 powershell.exe 进程，降低采集卡顿。
    const out = await _ps(
        "$ps = Get-Process; " +
        "[PSCustomObject]@{ total = $ps.Count; top = ($ps | Sort-Object WorkingSet64 -Descending | " +
        "Select-Object -First 12 ProcessName,Id,@{N='Mem';E={[math]::Round($_.WorkingSet64/1MB)}}) } " +
        "| ConvertTo-Json -Depth 3 -Compress"
    )
    if (!out) return { total: 0, top: [] }
    try {
        const obj = JSON.parse(out.trim())
        const total = obj.total || 0
        let top = obj.top || []
        if (!Array.isArray(top)) top = [top]
        return { total, top: top.map(p => ({ name: p.ProcessName, pid: p.Id, mem: p.Mem })) }
    } catch (e) {
        return { total: 0, top: [] }
    }
}

// ---------------------------------------------------------------------------
// 组装完整快照（供 chat-monitor.js 的 _tick 调用）
// ---------------------------------------------------------------------------
async function snapshot() {
    const cpu = getCpu()
    const mem = getMem()
    const net = getNet()
    const slow = await getSlow()

    // 维护历史曲线
    _cpuHistory.push(cpu.usage)
    _memHistory.push(mem.percent)
    _netHistory.push(Math.round(net.rx / 1024) + Math.round(net.tx / 1024))  // KB/s
    if (_cpuHistory.length > HISTORY_LEN) _cpuHistory.shift()
    if (_memHistory.length > HISTORY_LEN) _memHistory.shift()
    if (_netHistory.length > HISTORY_LEN) _netHistory.shift()

    return {
        cpu,
        mem,
        net,
        disk: slow.disk,
        gpu: slow.gpu,
        temp: slow.temp,
        procs: slow.procs,
        uptime: Math.round(os.uptime()),
        loadavg: os.loadavg ? os.loadavg() : null,
        history: {
            cpu: _cpuHistory,
            mem: _memHistory,
            net: _netHistory
        }
    }
}

// _readNetCounters / _refreshNetRate 一并导出：只给测试脚本用，
// 便于在没有真实流量的机器上验证"计数器确实读到了数字"。
module.exports = { snapshot, getCpu, getMem, getNet, getSlow, _readNetCounters, _refreshNetRate }
