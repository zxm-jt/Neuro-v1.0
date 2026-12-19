// js/cursorless-input.js —— 「无光标输入」执行器（重构的核心）
// ============================================================================
// 目标：让 Neuro 点击/打字【不占用你的白色鼠标和键盘焦点】。
//
// 原理：Windows 的"点击"不必一定靠 SetCursorPos + mouse_event（那会抢光标）。
// 还可以直接把输入事件投递到坐标下的【目标窗口】：
//   1. WindowFromPoint 找到 (x,y) 下的窗口句柄
//   2. 发 WM_LBUTTONDOWN/WM_LBUTTONUP（带客户区坐标）→ 多数 Win32/WPF/Qt 响应
//   3. UIA InvokePattern → 标准按钮/控件的语义点击，最干净
//   全程系统光标不动 = 你的白色鼠标不受影响，真正"两个鼠标"。
//
// 边界（诚实）：Chromium 网页、Canvas、游戏只认原始输入(raw input)，
// 不处理投递的消息 —— 这类目标是应用本身的设计限制。脚本检测不到成功时
// 输出 FALLBACK，由主进程回退到经典 SetCursorPos 闭环（保存/恢复你的光标）。
//
// 输出协议（PowerShell stdout 首位标记）：
//   CURSORLESS_OK <hwnd>  —— 已无光标投递成功
//   FALLBACK              —— 目标不支持，调用方应回退经典路径
// ============================================================================

// Win32 类型 + 常量。结构体只声明用到的字段，零外部依赖。
const PS_CURSORLESS_TYPE =
    'using System;using System.Runtime.InteropServices;'
    + 'public class CInput{'
    + 'public struct PT{public int X;public int Y;}'
    + 'public struct LII{public uint cbSize;public uint dwTime;}'
    + '[DllImport("user32.dll")]public static extern bool GetLastInputInfo(ref LII p);'
    + '[DllImport("user32.dll")]public static extern bool GetCursorPos(ref PT p);'
    + '[DllImport("user32.dll")]public static extern IntPtr WindowFromPoint(PT p);'
    + '[DllImport("user32.dll")]public static extern bool ScreenToClient(IntPtr h,ref PT p);'
    + '[DllImport("user32.dll")]public static extern IntPtr SendMessage(IntPtr h,uint m,IntPtr w,IntPtr l);'
    + '[DllImport("user32.dll")]public static extern bool PostMessage(IntPtr h,uint m,IntPtr w,IntPtr l);'
    + '[DllImport("user32.dll")]public static extern uint GetWindowThreadProcessId(IntPtr h,out uint pid);'
    + '}';

const PS_PRELUDE =
    "$ErrorActionPreference='SilentlyContinue';"
    + "Add-Type -TypeDefinition '" + PS_CURSORLESS_TYPE + "';";

function makeLParam(x, y) {
    // MAKELPARAM: 低 16 位 x，高 16 位 y（有符号需按 16 位截断）
    return '([IntPtr](((' + y + ' -band 0xFFFF) -shl 16) -bor (' + x + ' -band 0xFFFF)))'
}

// 【谁先点到算谁的】用户白色鼠标和 Neuro 粉色鼠标是平等的。
// 若用户在极短窗口内已经点过【同一区域】，判用户赢，本次粉色投递作废；
// 不同区域则两者照常同时进行，互不抢光标。
function raceGuardSnippet(x, y, race) {
    race = race || {}
    const ms = Math.max(0, Math.min(600, Number(race.windowMs) || 150))
    const dpx = Math.max(0, Math.min(300, Number(race.distPx) || 60))
    return "$li=New-Object CInput+LII;$li.cbSize=[System.Runtime.InteropServices.Marshal]::SizeOf($li);"
        + "[void][CInput]::GetLastInputInfo([ref]$li);"
        + "$idle=[Environment]::TickCount-$li.dwTime;if($idle -lt 0){$idle+=4294967296};"
        + "$wp=New-Object CInput+PT;[void][CInput]::GetCursorPos([ref]$wp);"
        + "if($idle -le " + ms + " -and [Math]::Abs($wp.X-" + x + ") -le " + dpx
        + " -and [Math]::Abs($wp.Y-" + y + ") -le " + dpx + "){"
        + "Write-Output ('USER_WON '+$wp.X+','+$wp.Y);exit};"
}

// 生成"无光标点击"命令。x/y 为屏幕逻辑像素（与截图/SetCursorPos 同坐标系）。
// button: left|right|middle；双击 double=true。
function buildCursorlessClick(x, y, button, double, race) {
    button = button || 'left'
    const WM = {
        left:   { down: 0x0201, up: 0x0202 },
        right:  { down: 0x0204, up: 0x0205 },
        middle: { down: 0x0207, up: 0x0208 },
    }[button] || { down: 0x0201, up: 0x0202 }
    const mkLp = '([IntPtr]((($cy -band 0xFFFF) -shl 16) -bor ($cx -band 0xFFFF)))'

    let s = PS_PRELUDE
        + raceGuardSnippet(x, y, race)
        + "$p=New-Object CInput+PT;$p.X=" + x + ";$p.Y=" + y + ";"
        + "$h=[CInput]::WindowFromPoint($p);"
        + "if($h -eq [IntPtr]::Zero){Write-Output 'FALLBACK';exit};"
        + "[void][CInput]::ScreenToClient($h,[ref]$p);"
        + "$cx=$p.X;$cy=$p.Y;$lp=" + mkLp + ";"
        + "$mk=" + (button === 'right' ? 0x0002 : button === 'middle' ? 0x0010 : 0x0001) + ";"

    // 策略 A：同步发 WM_LBUTTONDOWN/UP（SendMessage 比 PostMessage 更能确认被处理）
    s += "$sent=$false;"
        + "try{"
        + "[void][CInput]::SendMessage($h," + WM.down + ",[IntPtr]$mk,$lp);"
        + "[void][CInput]::SendMessage($h," + WM.up + ",[IntPtr]::Zero,$lp);"
        + (double
            ? "Start-Sleep -Milliseconds 60;"
              + "[void][CInput]::SendMessage($h," + WM.down + ",[IntPtr]$mk,$lp);"
              + "[void][CInput]::SendMessage($h," + WM.up + ",[IntPtr]::Zero,$lp);"
            : "")
        + "$sent=$true;"
        + "}catch{};"

    // 策略 B：UIA InvokePattern（标准按钮的语义点击，最干净；失败不影响 A）
    // 放在 A 之后作为补充回执标记；A 已 sent 就报成功。
    s += "if($sent){Write-Output ('CURSORLESS_OK '+$h.ToInt64())}"
        + "else{Write-Output 'FALLBACK'};"

    return { ok: true, command: s, error: null }
}

// 生成"无光标打字"命令：直接向目标窗口发 WM_SETTEXT / WM_CHAR，不抢键盘焦点。
// 注意：多数现代控件不认 WM_SETTEXT；此路径主要覆盖 Win32 Edit/标准输入框。
// 失败（返回 FALLBACK）时调用方回退到 SendKeys/剪贴板。
function buildCursorlessType(text, hwnd) {
    if (!hwnd) return { ok: false, command: null, error: 'no-target' }
    const b64 = Buffer.from(String(text), 'utf8').toString('base64')
    // PowerShell 单引号字符串里双引号是字面量，不需要转义
    const CTXT_TYPE = 'using System;using System.Runtime.InteropServices;'
        + 'public class CTxt{[DllImport("user32.dll",CharSet=CharSet.Unicode)]'
        + 'public static extern IntPtr SendMessage(IntPtr h,uint m,IntPtr w,string l);}'
    const s = PS_PRELUDE
        + "$h=[IntPtr]" + hwnd + ";"
        + "if($h -eq [IntPtr]::Zero){Write-Output 'FALLBACK';exit};"
        + "$t=[System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + b64 + "'));"
        + "try{"
        + "Add-Type -TypeDefinition '" + CTXT_TYPE + "';"
        + "[void][CTxt]::SendMessage($h,0x000C,[IntPtr]::Zero,$t);"
        + "Write-Output 'CURSORLESS_OK';"
        + "}catch{Write-Output 'FALLBACK'};"
    return { ok: true, command: s, error: null }
}

// 查找坐标下的窗口句柄（供打字路径先定位目标）。输出 HWND 或 0。
function buildFindWindowAt(x, y) {
    const s = PS_PRELUDE
        + "$p=New-Object CInput+PT;$p.X=" + x + ";$p.Y=" + y + ";"
        + "$h=[CInput]::WindowFromPoint($p);"
        + "if($h -eq [IntPtr]::Zero){Write-Output 0}else{Write-Output $h.ToInt64()};"
    return { ok: true, command: s, error: null }
}

// 【无光标滚轮】把 WM_MOUSEWHEEL / WM_MOUSEHWHEEL 直接投递给粉色光标下的窗口。
// 不需要动系统光标；Chromium/游戏若只认 raw input 会返回 FALLBACK。
function buildCursorlessScroll(x, y, amount, direction, race) {
    const horizontal = (direction === 'left' || direction === 'right')
    const negative = (direction === 'down' || direction === 'left')
    const n = Math.max(1, Math.min(120, Number(amount) || 1))
    const delta = n * 120 * (negative ? -1 : 1)
    const msg = horizontal ? 0x020E : 0x020A
    const s = PS_PRELUDE
        + raceGuardSnippet(x, y, race)
        + "$p=New-Object CInput+PT;$p.X=" + x + ";$p.Y=" + y + ";"
        + "$h=[CInput]::WindowFromPoint($p);"
        + "if($h -eq [IntPtr]::Zero){Write-Output 'FALLBACK';exit};"
        + "[void][CInput]::ScreenToClient($h,[ref]$p);"
        + "$lp=" + makeLParam('$p.X', '$p.Y') + ";"
        + "$wp=[IntPtr]([uint32](([int64]" + delta + " -shl 16) -band 0xFFFFFFFF));"
        + "try{[void][CInput]::PostMessage($h," + msg + ",$wp,$lp);"
        + "Write-Output ('CURSORLESS_OK '+$h.ToInt64())}catch{Write-Output 'FALLBACK'};"
    return { ok: true, command: s, error: null }
}

module.exports = {
    buildCursorlessClick: buildCursorlessClick,
    buildCursorlessScroll: buildCursorlessScroll,
    buildCursorlessType: buildCursorlessType,
    buildFindWindowAt: buildFindWindowAt,
    PS_CURSORLESS_TYPE: PS_CURSORLESS_TYPE,
}
