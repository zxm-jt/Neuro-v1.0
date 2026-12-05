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
    {
        const h = makeServo({ start: { x: 10, y: 10 } })
        const r = await h.servo.moveTo(400, 300)
        ok('直达目标坐标', r.ok === true && r.at.x === 400 && r.at.y === 300
            && h.getPos().x === 400 && h.getPos().y === 300, JSON.stringify(r))
    }

    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        const r = await h.servo.moveTo(9999, 9999)
        ok('越界钳制且回执说明', r.ok === true && r.clamped === true
            && r.at.x === 799 && r.at.y === 599 && /夹/.test(r.msg), JSON.stringify(r))
    }

    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        const p = h.servo.moveTo(500, 500)
        h.servo.cancel()
        const r = await p
        ok('取消生效', r.ok === false, JSON.stringify(r))
    }

    {
        const h = makeServo({ start: { x: 100, y: 100 } })
        const r = await h.servo.moveTo(105, 103)
        ok('短距离精确落位', r.ok === true && r.at.x === 105 && r.at.y === 103, JSON.stringify(r))
    }

    {
        const h = makeServo({ start: { x: 0, y: 0 } })
        await h.servo.moveTo(200, 200)
        ok('无视觉闭环（locate 零调用）', h.locateCalls() === 0, 'calls=' + h.locateCalls())
    }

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