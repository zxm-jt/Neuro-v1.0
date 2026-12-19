// tests/verify_servo_direct_move.js —— 坐标直移回归（pink-servo.js）
// ============================================================================
// 【2026-12-05 用户拍板】放弃拟人化向量运动 + 视觉闭环，改回「读坐标 → 直接 moveTo」。
// 断言组（共 6 条）：
//   1. 直接落到目标坐标
//   2. 越界坐标被钳制，回执如实说明
//   3. 取消中途生效
//   4. 短距离也精确落位
//   5. 不再调用 locate（无视觉闭环）
//   6. 回执含坐标层事实，不宣称"看见目标"
// 执行：node tests/verify_servo_direct_move.js
// ============================================================================
const { PinkServo } = require('../js/pink-servo.js')

let pass = 0, fail = 0
function ok(name, cond, detail) {
    if (cond) { pass++; console.log('  ✓ ' + name) }
    else { fail++; console.log('  ✗ ' + name + (detail ? ' -- ' + detail : '')) }
}

function makeServo(opts) {
    opts = opts || {}
    let pos = opts.start || { x: 0, y: 0 }
    const sets = []
    let locateCalls = 0
    const servo = PinkServo({
        getPosition: function () { return { x: pos.x, y: pos.y } },
        setPosition: function (x, y) { pos = { x: x, y: y }; sets.push({ x: x, y: y }) },
        broadcast: function () { },
        locate: async function () { locateCalls++; return { ok: true, at: { x: 0, y: 0 }, text: 'x' } },
        screenSize: function () { return opts.screen || { width: 800, height: 600 } },
        sleep: async function () { },
        log: function () { },
    })
    return {
        servo: servo, sets: sets, getPos: function () { return pos },
        locateCalls: function () { return locateCalls },
    }
}

async function main() {
    // 1. 直接落到目标坐标
    {
        const h = makeServo({ start: { x: 10, y: 10 } })
        const r = await h.servo.moveTo(400, 300)
        ok('直达目标坐标', r.ok === true && r.at.x === 400 && r.at.y === 300
            && h.getPos().x === 400 && h.getPos().y === 300, JSON.stringify(r))
    }

    // 2. 越界钳制
    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        const r = await h.servo.moveTo(9999, 9999)
        ok('越界钳制且回执说明', r.ok === true && r.clamped === true
            && r.at.x === 799 && r.at.y === 599 && /夹/.test(r.msg), JSON.stringify(r))
    }

    // 3. 取消
    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        const p = h.servo.moveTo(500, 500)
        h.servo.cancel()
        const r = await p
        ok('取消生效', r.ok === false, JSON.stringify(r))
    }

    // 4. 短距离精确落位
    {
        const h = makeServo({ start: { x: 100, y: 100 } })
        const r = await h.servo.moveTo(105, 103)
        ok('短距离精确落位', r.ok === true && r.at.x === 105 && r.at.y === 103, JSON.stringify(r))
    }

    // 5. 不再调用 locate
    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        await h.servo.moveTo(200, 200)
        ok('无视觉闭环（locate 零调用）', h.locateCalls() === 0, 'calls=' + h.locateCalls())
    }

    // 6. 回执只说坐标层事实
    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        const r = await h.servo.moveTo(50, 60)
        ok('回执不宣称看见目标', r.ok === true && /50/.test(r.msg)
            && !/眼睛|看见|确认.*按钮|vision/i.test(r.msg), r.msg)
    }

    console.log('\n' + pass + ' passed, ' + fail + ' failed')
    process.exit(fail ? 1 : 0)
}

main().catch(function (e) { console.error(e); process.exit(1) })
