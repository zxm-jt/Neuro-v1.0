const STEP_MS = 30;            
const MAX_ANIM_MS = 280;       

function PinkServo(opts) {
    opts = opts || {}
    const log = typeof opts.log === 'function' ? opts.log : function () { }
    const getPosition = typeof opts.getPosition === 'function' ? opts.getPosition : function () { return { x: 0, y: 0 } }
    const setPosition = typeof opts.setPosition === 'function' ? opts.setPosition : function () { }
    const broadcast = typeof opts.broadcast === 'function' ? opts.broadcast : function () { }
    const screenSize = typeof opts.screenSize === 'function' ? opts.screenSize : function () { return { width: 1920, height: 1080 } }
    const sleep = typeof opts.sleep === 'function'
        ? opts.sleep
        : function (ms) { return new Promise(function (r) { setTimeout(r, ms) }) }

    let current = null
    let currentSeq = 0

    function cancel() {
        if (current) {
            try { current.cancelled = true } catch (e) { }
        }
        current = null
    }

    function clampToScreen(x, y) {
        const sz = screenSize() || { width: 1920, height: 1080 }
        const maxX = Math.max(0, (sz.width | 0) - 1)
        const maxY = Math.max(0, (sz.height | 0) - 1)
        let nx = Math.round(Number(x))
        let ny = Math.round(Number(y))
        if (!isFinite(nx)) nx = 0
        if (!isFinite(ny)) ny = 0
        let clamped = false
        if (nx < 0) { nx = 0; clamped = true }
        if (ny < 0) { ny = 0; clamped = true }
        if (nx > maxX) { nx = maxX; clamped = true }
        if (ny > maxY) { ny = maxY; clamped = true }
        return { x: nx, y: ny, clamped: clamped }
    }

    async function moveTo(tx, ty) {
        cancel()
        const token = { cancelled: false, seq: ++currentSeq }
        current = token
        const isCancelled = function () { return token.cancelled }

        const target = clampToScreen(tx, ty)
        const from = getPosition()
        let cx = from.x
        let cy = from.y

        const dx = target.x - cx
        const dy = target.y - cy
        const dist = Math.sqrt(dx * dx + dy * dy)
        if (dist > 2) {
            const steps = Math.min(12, Math.max(1, Math.round(dist / 40)))
            for (let i = 1; i <= steps; i++) {
                if (isCancelled()) {
                    return { ok: false, msg: '移动被取消。', at: { x: cx, y: cy }, clamped: target.clamped }
                }
                cx = Math.round(from.x + dx * i / steps)
                cy = Math.round(from.y + dy * i / steps)
                setPosition(cx, cy)
                broadcast(cx, cy)
                if (steps > 1) await sleep(Math.min(STEP_MS, MAX_ANIM_MS / steps))
            }
        }

        setPosition(target.x, target.y)
        broadcast(target.x, target.y)

        const msg = target.clamped
            ? ('你给的坐标超出屏幕，已夹到 ' + target.x + ',' + target.y + '。光标现在在这个坐标。')
            : ('光标已移动到 ' + target.x + ',' + target.y + '。')

        return {
            ok: true,
            at: { x: target.x, y: target.y },
            clamped: target.clamped,
            msg: msg,
        }
    }

    return {
        moveTo: moveTo,
        cancel: cancel,
        clampToScreen: clampToScreen,
        isRunning: function () { return !!current && !current.cancelled },
        config: { STEP_MS: STEP_MS, MAX_ANIM_MS: MAX_ANIM_MS },
    }
}

module.exports = { PinkServo, STEP_MS, MAX_ANIM_MS }