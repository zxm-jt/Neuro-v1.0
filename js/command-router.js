// ============================================================================
// js/command-router.js —— 桌面控制（鼠标/键盘）指令的【校验 + 生成 + 路由】
// ============================================================================
//
// 【这个文件是干什么的】
// 她现在能替你在电脑上"动手"了 —— 移动鼠标、点击、敲键盘、打字。
// 这条链路是三段：
//
//   LLM ──[[TOOL:{"op":"mouse_click",...}]]──> 后端(agent_bridge.py)
//                                              │ 校验参数（白名单 + schema）
//                                              │ 不执行！只下发事件
//   后端 ──SSE {"desktop_cmd":{op,args,id}}──> 前端(本文件)
//                                              │ 重复/过期指令直接丢
//                                              │ ipcRenderer.invoke 交给主进程
//   主进程(main.js) ──内联 PowerShell + Win32──> 真的动鼠标键盘
//                    │ 结果回传
//   前端 ──POST {"desktop_cmd_result":{...}}──> 后端 → 回灌给 LLM → 她说人话
//
// 【为什么校验写三遍（后端 / 前端 / 主进程）】
// 渲染进程是可以被网页脚本影响的（虽然这里 nodeIntegration 开着），
// 后端收到的参数来自 LLM（会幻觉），主进程收到的参数来自渲染进程。
// 三层各校验一次，任何一层不过就拒 —— 少一层就等于把鼠标键盘交出去。
//
// 【硬约定】
//   A. 本文件【不能】在模块加载时 require('electron') —— 它会被纯 Node 单测
//      （tests/check_command_exec.js）直接 require，electron 一 require 就炸。
//      ipcRenderer 由调用方（app.js）注入。
//   B. 本文件【不能】直接执行任何系统命令 —— 它只【生成命令字符串】，
//      真正 spawn PowerShell 的只有 main.js。
//   C. 凡是"用户/模型给的自由文本"，一律 base64 后再进命令行，
//      绝不做字符串拼接（PowerShell 单引号 + 转义仍然可能被绕过）。
//
// ============================================================================

'use strict';

// ---------------------------------------------------------------------------
// §0  白名单与常量
// ---------------------------------------------------------------------------

// 允许的桌面操作。后端(agent_bridge.py)有一份完全相同的清单 —— 两边必须一致，
// 不一致时以【更严的那一边】为准（主进程会再校验一次）。
const DESKTOP_OPS = [
    'mouse_move',
    'mouse_click',
    'mouse_double_click',
    'mouse_scroll',
    'key_press',
    'type_text',
    'get_cursor_pos',
];

// 【2026-11-07】应用启动白名单 —— 与后端 backend/agent_bridge.py 的 LAUNCH_APPS 完全一致。
// launch_app 由【后端直接执行】（走 OPS 的 run_tool，不经桌面事件下发），
// 这里保留同一张表，供校验与展示层使用；两边不一致时以更严的一边为准。
// 【2026-11-30】不再硬编码本机用户名：从 USERPROFILE 动态取家目录。
// 这张表的 value 只用于展示/校验，实际启动由后端 agent_bridge.py 执行。
const _USER_HOME = process.env.USERPROFILE || process.env.HOME || 'C:\\Users\\<YOUR_USER>';
const LAUNCH_APP_MAP = {
    workbuddy: _USER_HOME + '\\AppData\\Local\\Programs\\WorkBuddy\\WorkBuddy.exe',
    '微信': 'C:\\Program Files (x86)\\Tencent\\WeChat\\WeChat.exe',
    wechat: 'C:\\Program Files (x86)\\Tencent\\WeChat\\WeChat.exe',
    edge: 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    '浏览器': 'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
    explorer: 'C:\\Windows\\explorer.exe',
    '资源管理器': 'C:\\Windows\\explorer.exe',
    // 【2026-11-15】DeepSeek Harness（本地 Electron 程序）
    'deepseek harness': _USER_HOME + '\\AppData\\Local\\Programs\\DeepSeek Harness\\DeepSeek Harness.exe',
    deepseek: _USER_HOME + '\\AppData\\Local\\Programs\\DeepSeek Harness\\DeepSeek Harness.exe',
    harness: _USER_HOME + '\\AppData\\Local\\Programs\\DeepSeek Harness\\DeepSeek Harness.exe',
};
const KNOWN_LAUNCH_NAMES = Object.keys(LAUNCH_APP_MAP);

const MAX_TYPE_TEXT_LEN = 500;   // type_text 上限（字符）

// 【作用】2026-11-08 聊天房 C++ 自主编码：房间动作清单。
// 与 DESKTOP_OPS 严格分开 —— 这些 op 不经 PowerShell、不模拟鼠标键盘，
// 代码原文通过 room-command IPC 直接写进 #cppeditor（空格/缩进/换行 100% 保真）。
// 必须与 backend/agent_bridge.py 的 ROOM_OPS 完全一致。
const ROOM_OPS = [
    'cpp_set_code',
    'cpp_get_code',
    'cpp_visual_inspect',
    'cpp_run',
    'cpp_debug',
];
const MAX_CPP_CODE_LEN = 20000;  // 单次注入代码上限（字符），防模型刷屏

const MAX_SCROLL_STEPS = 120;    // 一次滚动的格数上限
const MAX_COORD = 32767;         // 坐标粗筛上限（真实屏幕范围由主进程夹）
const MAX_KEYS_LEN = 64;         // key_press 的 keys 字符串长度上限

// 破坏性 / 不可逆的组合键 → 先问用户一句再动手。
// 为什么是这两个：
//   alt+f4      关掉前台窗口，未保存的内容可能直接没了（不可逆）。
//   shift+delete 永久删除选中的文件，绕过回收站（不可逆）。
// 其它键组合都可逆或无破坏性，没必要每次都打断用户问一句。
// 【写法必须按 comboKey 的规范序：先按字母排序】否则比对永远对不上。
const DESKTOP_CONFIRM_COMBOS = [
    'alt+f4',        // comboKey('alt+f4') -> 'alt+f4'
    'delete+shift',  // comboKey('shift+delete') -> 'delete+shift'
];

// 物理上就【发不出去】的组合键 → 直接拒，连"确认"都不给。
// 为什么：Windows 把 Ctrl+Alt+Del 保留给"安全注意序列"，
// SendKeys 根本送不进去。先问用户"要按 ctrl+alt+del 吗"、用户点确认、
// 然后系统毫无反应 —— 这是在骗用户，不如一开始就说做不到。
// 【写法必须按 comboKey 的规范序：先按字母排序】。
const DESKTOP_REJECT_COMBOS = [
    'alt+ctrl+del',      // comboKey('ctrl+alt+del')     -> 'alt+ctrl+del'
    'alt+ctrl+delete',   // comboKey('ctrl+alt+delete')  -> 'alt+ctrl+delete'
];

// 按键别名 → SendKeys 写法。
// 注意 SendKeys 的修饰键是 + ^ %，而我们的组合键用 "+" 分隔，
// 所以这里必须把别名映射成 {XXX} 形式，避免和分隔符打架。
const KEY_ALIASES = {
    enter: '{ENTER}', return: '{ENTER}', tab: '{TAB}', esc: '{ESC}', escape: '{ESC}',
    // 【2026-11-15 修】space 不能用 '{SPACE}'——.NET SendKeys 没有 {SPACE} 这个键名，
    // 会抛「关键字 SPACE 无效」异常（用户报"点击空格报错"的根因）。
    // 空格在 SendKeys 里就是字面空格字符 ' '，直接发即可。
    space: ' ', backspace: '{BACKSPACE}', delete: '{DELETE}', del: '{DELETE}',
    insert: '{INSERT}', home: '{HOME}', end: '{END}', pageup: '{PGUP}', pagedown: '{PGDN}',
    up: '{UP}', down: '{DOWN}', left: '{LEFT}', right: '{RIGHT}',
    f1: '{F1}', f2: '{F2}', f3: '{F3}', f4: '{F4}', f5: '{F5}', f6: '{F6}',
    f7: '{F7}', f8: '{F8}', f9: '{F9}', f10: '{F10}', f11: '{F11}', f12: '{F12}',
};

// 修饰键 → SendKeys 字符。
// SendKeys 文档规定的顺序是 shift(+) → ctrl(^) → alt(%)，顺序错了行为会怪。
const KEY_MODIFIERS = {
    ctrl: '^', control: '^', alt: '%', shift: '+',
};
const MODIFIER_ORDER = ['shift', 'ctrl', 'alt'];

// ---------------------------------------------------------------------------
// §1  纯函数：SendKeys 转义 / 组合键解析 / 参数校验
// ---------------------------------------------------------------------------

// 作用：把一段【普通文本】转成 SendKeys 能安全吃下的字符串。
//
// 【为什么必须转义】SendKeys 里 + ^ % ~ ( ) { } [ ] 都是控制符：
//   "+" = 按住 Shift，"^" = Ctrl，"%" = Alt，"~" = 回车，
//   "{...}" 是特殊键的写法。
//   用户让她"打一个 + 号"，不转义就变成"按下 Shift 然后松手"，屏幕上什么都没有。
//
// 【控制字符怎么办】\n \r \t 换成对应的 SendKeys 特殊键（回车/制表），
// 其余 C0 控制字符和 DEL 直接丢掉 —— 它们在 GUI 里没有任何意义，
// 留着反而可能被终端/编辑器解释成奇怪的东西。
//
// 返回：SendKeys 字符串（可直接喂给 SendKeys.SendWait）。
function escapeSendKeysLiteral(text) {
    const src = String(text == null ? '' : text);
    let out = '';
    for (const ch of src) {
        const code = ch.codePointAt(0);
        if (ch === '\n' || ch === '\r') { out += '{ENTER}'; continue; }
        if (ch === '\t') { out += '{TAB}'; continue; }
        if (code < 0x20 || code === 0x7f) { continue; }   // 其它控制字符丢弃
        switch (ch) {
            case '+': out += '{+}'; break;
            case '^': out += '{^}'; break;
            case '%': out += '{%}'; break;
            case '~': out += '{~}'; break;
            case '(': out += '{(}'; break;
            case ')': out += '{)}'; break;
            case '{': out += '{{}'; break;
            case '}': out += '{}}'; break;
            case '[': out += '{[}'; break;
            case ']': out += '{]}'; break;
            default: out += ch;
        }
    }
    return out;
}

// 作用：把 "ctrl+shift+s" 这种写法解析成 SendKeys 字符串。
// 返回 {ok, sendkeys, error, combo}。
//
// 【为什么只认白名单】组合键是自由文本，但它是【要真的按下去】的东西。
// 只接受：ctrl / control / alt / shift 四个修饰键 + 一个单字符键或已知键名。
// 其它一律拒绝 —— 不做"看起来像按键"的花样解析。
function parseKeyCombo(keys) {
    if (typeof keys !== 'string') {
        return { ok: false, error: 'keys 必须是字符串' };
    }
    const raw = keys.trim().toLowerCase();
    if (!raw) return { ok: false, error: 'keys 不能为空' };
    if (raw.length > MAX_KEYS_LEN) {
        return { ok: false, error: 'keys 太长了' };
    }
    const parts = raw.split('+');
    if (parts.some((p) => p === '')) {
        return { ok: false, error: 'keys 写法不对（多写了 +）' };
    }
    const keyToken = parts[parts.length - 1];
    const modTokens = parts.slice(0, -1);

    const mods = [];
    for (const m of modTokens) {
        if (!Object.prototype.hasOwnProperty.call(KEY_MODIFIERS, m)) {
            return { ok: false, error: '不支持的修饰键：' + m + '（只能用 ctrl / alt / shift）' };
        }
        const canon = m === 'control' ? 'ctrl' : m;
        if (!mods.includes(canon)) mods.push(canon);
    }

    let keyOut;
    if (Object.prototype.hasOwnProperty.call(KEY_ALIASES, keyToken)) {
        keyOut = KEY_ALIASES[keyToken];
    } else if (keyToken.length === 1 && /[a-z0-9]/.test(keyToken)) {
        keyOut = keyToken;
    } else {
        return { ok: false, error: '不认识的按键：' + keyToken };
    }

    // 修饰键按 shift → ctrl → alt 的固定顺序输出（SendKeys 文档要求的顺序）
    let prefix = '';
    for (const name of MODIFIER_ORDER) {
        if (mods.includes(name)) prefix += KEY_MODIFIERS[name];
    }
    return { ok: true, sendkeys: prefix + keyOut, error: null, combo: raw };
}

// 作用：把"修饰键 + 键"规范化成一个可比对的字符串（顺序无关）。
// 用于判断"这个组合键要不要先问用户 / 是不是根本发不出去"。
function comboKey(tokens) {
    const set = new Set(tokens.map((t) => (t === 'control' ? 'ctrl' : t)));
    return Array.from(set).sort().join('+');
}

// 作用：校验一条桌面指令，返回 {ok, op, args, error}。
//
// 【规则】
//   · op 必须在白名单里
//   · args 里出现【白名单没写的字段】→ 直接拒（ADR-005：未知字段不要编造）
//   · 坐标必须是整数且在粗筛范围内（真实屏幕范围主进程再夹一次）
//   · type_text 长度封顶、控制字符过滤
//   · 文本类参数只接受字符串，不接受数字/对象（避免模型把 {"text": {"a":1}} 塞进来）
//
// 【参数是归一化后的】——调用方拿到的 args 可以直接拿去执行，
// 不用再自己判断类型。
function validateDesktopCmd(cmd) {
    const fail = (error) => ({ ok: false, op: null, args: null, error: error });

    if (!cmd || typeof cmd !== 'object') return fail('指令格式不对');
    const op = String(cmd.op || '');
    if (!DESKTOP_OPS.includes(op)) return fail('不认识的桌面操作：' + op);

    const raw = (cmd.args && typeof cmd.args === 'object' && !Array.isArray(cmd.args)) ? cmd.args : {};
    const keys = Object.keys(raw);

    const only = (allowed) => {
        for (const k of keys) {
            if (!allowed.includes(k)) return '参数 ' + k + ' 不适用于 ' + op;
        }
        return null;
    };
    const isInt = (v) => typeof v === 'number' && Number.isInteger(v);
    const coord = (v) => isInt(v) && v >= 0 && v <= MAX_COORD;

    if (op === 'mouse_move') {
        const e = only(['x', 'y']);
        if (e) return fail(e);
        if (!coord(raw.x) || !coord(raw.y)) return fail('mouse_move 需要整数坐标 x 和 y');
        return { ok: true, op: op, args: { x: raw.x, y: raw.y }, error: null };
    }

    if (op === 'mouse_click' || op === 'mouse_double_click') {
        const e = only(['x', 'y', 'button']);
        if (e) return fail(e);
        const args = {};
        const hasX = raw.x !== undefined;
        const hasY = raw.y !== undefined;
        if (hasX !== hasY) return fail(op + ' 的 x 和 y 要么都给，要么都不给');
        if (hasX) {
            if (!coord(raw.x) || !coord(raw.y)) return fail(op + ' 的坐标必须是整数');
            args.x = raw.x; args.y = raw.y;
        }
        let button = 'left';
        if (raw.button !== undefined) {
            if (!['left', 'right', 'middle'].includes(raw.button)) {
                return fail('button 只能是 left / right / middle');
            }
            button = raw.button;
        }
        args.button = button;
        return { ok: true, op: op, args: args, error: null };
    }

    if (op === 'mouse_scroll') {
        // x/y 可选：给了就滚"她自己粉色光标下面"的窗口，不碰你的白色鼠标。
        const e = only(['amount', 'direction', 'x', 'y']);
        if (e) return fail(e);
        if (!isInt(raw.amount) || raw.amount < 1 || raw.amount > MAX_SCROLL_STEPS) {
            return fail('mouse_scroll 的 amount 必须是 1~' + MAX_SCROLL_STEPS + ' 的整数');
        }
        let direction = 'down';
        if (raw.direction !== undefined) {
            if (!['up', 'down', 'left', 'right'].includes(raw.direction)) {
                return fail('direction 只能是 up / down / left / right');
            }
            direction = raw.direction;
        }
        const args = { amount: raw.amount, direction: direction };
        if (raw.x !== undefined || raw.y !== undefined) {
            if (!coord(raw.x) || !coord(raw.y)) return fail('mouse_scroll 的坐标必须是整数');
            args.x = raw.x; args.y = raw.y;
        }
        return { ok: true, op: op, args: args, error: null };
    }

    if (op === 'key_press') {
        const e = only(['keys']);
        if (e) return fail(e);
        const parsed = parseKeyCombo(raw.keys);
        if (!parsed.ok) return fail(parsed.error);
        const canon = comboKey(parsed.combo.split('+'));
        if (DESKTOP_REJECT_COMBOS.includes(canon)) {
            return fail('组合键 ' + parsed.combo + ' 系统不允许被程序模拟，不做');
        }
        return {
            ok: true, op: op, args: { keys: parsed.combo }, error: null,
            needsConfirm: DESKTOP_CONFIRM_COMBOS.includes(canon),
            sendkeys: parsed.sendkeys,
        };
    }

    if (op === 'type_text') {
        const e = only(['text', 'im']);
        if (e) return fail(e);
        if (typeof raw.text !== 'string') return fail('text 必须是字符串');
        if (raw.text.length > MAX_TYPE_TEXT_LEN) {
            return fail('text 太长了（最多 ' + MAX_TYPE_TEXT_LEN + ' 字）');
        }
        // im: "zh" / "en" / "shift_en" / "auto"（缺省 auto：有汉字就 zh，否则 en）
        // 【2026-11-07】新增 shift_en：先按 Shift 切到英文输入法再直打英文，
        // 专治"她以为在打英文、实际 IME 还在中文态"。
        if (raw.im != null && !['zh', 'en', 'shift_en', 'auto'].includes(raw.im)) {
            return fail('im 只能是 zh / en / shift_en / auto');
        }
        return { ok: true, op: op, args: { text: raw.text, im: raw.im || 'auto' }, error: null };
    }

    // get_cursor_pos：没有参数
    const e = only([]);
    if (e) return fail(e);
    return { ok: true, op: op, args: {}, error: null };
}

// ---------------------------------------------------------------------------
// §2  纯函数：生成 PowerShell 命令行
// ---------------------------------------------------------------------------

// Win32 互操作代码（内联进 Add-Type，不落盘）。
// 【为什么自己定义 NPoint 而不用 System.Drawing.Point】
// 用 System.Drawing 会让 Add-Type 报"找不到引用程序集 System.Drawing"，
// 得额外加 -ReferencedAssemblies，命令更长更容易出错。自己定义一个
// 只有两个 int 的结构体，零依赖。
const PS_MOUSE_TYPE = 'using System;using System.Runtime.InteropServices;'
    + 'public class NCtl{public struct NPoint{public int X;public int Y;}'
    + '[DllImport("user32.dll")]public static extern bool SetCursorPos(int X,int Y);'
    + '[DllImport("user32.dll")]public static extern bool GetCursorPos(out NPoint p);'
    + '[DllImport("user32.dll")]public static extern void mouse_event(uint dwFlags,uint dx,uint dy,int dwData,UIntPtr dwExtraInfo);}';

// mouse_event 的常量（winuser.h）
const MOUSEEVENTF = {
    LEFTDOWN: 0x0002, LEFTUP: 0x0004,
    RIGHTDOWN: 0x0008, RIGHTUP: 0x0010,
    MIDDLEDOWN: 0x0020, MIDDLEUP: 0x0040,
    WHEEL: 0x0800, HWHEEL: 0x1000,
};
const WHEEL_DELTA = 120;   // 滚一格 = 120

// 作用：把任意字符串编码成 base64，用来塞进 PowerShell 命令行。
//
// 【为什么不用 PowerShell 单引号转义就够了】
// 单引号转义（' → ''）对付普通文本够用，但一旦文本里带上换行、
// 反引号、$ 之类，规则会变得很难验证。base64 只有 A-Za-z0-9+/=，
// 【从字符集上就不可能】逃出单引号字符串 —— 这是能一眼验的安全。
function base64Utf8(str) {
    return Buffer.from(String(str == null ? '' : str), 'utf8').toString('base64');
}

// 作用：生成鼠标类操作要用的 PowerShell 片段。
function psMousePrelude() {
    // $c 里含双引号（DllImport("user32.dll")），但整段被单引号包住，
    // 双引号在 PowerShell 单引号字符串里是普通字符 —— 不用额外转义。
    return "$ErrorActionPreference='Stop';"
        + "Add-Type -TypeDefinition '" + PS_MOUSE_TYPE + "';";
}

// 作用：生成键盘类操作要用的 PowerShell 片段。
// SendKeys 的字符串走 base64 传输（见 §1 的硬约定 C）。
function psKeyboardPrelude(sendkeysText) {
    const b64 = base64Utf8(sendkeysText);
    return "$ErrorActionPreference='Stop';"
        + "Add-Type -AssemblyName System.Windows.Forms;"
        + "$k=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + b64 + "'));"
        + "[System.Windows.Forms.SendKeys]::SendWait($k);"
        + "Write-Output 'SENT';";
}

// 作用：生成"剪贴板粘贴"型 type_text 的 PowerShell 片段。
//
// 【为什么要有它 —— 中文输入法（IME）的根因修复，2026-11-07】
// 旧版 type_text 一律走 SendKeys：英文没问题，但中文会被当前 IME 截获 ——
// 拼音候选窗一弹，SendKeys 的字符全喂给了候选窗而不是文本框，打出来
// 一堆乱码或者干脆什么都没有（就是"中英文会搞混"的元凶）。
// 修法：带汉字的文本改用【剪贴板 + Ctrl+V】——粘贴不经过 IME，
// 中文字符一个字都不会丢。剪贴板用 UTF-8 base64 传（硬约定 C 的传输
// 通道已经现成），写进 [Clipboard]::SetText 后模拟 Ctrl+V。
// 唯一副作用：用户剪贴板内容被覆盖 —— 但这是"打代码给消息栏"场景，
// 属可接受的代价（并且打完字 Ctrl+V 已经用掉，不会重复粘）。
//
// 返回：PowerShell 命令正文（可喂给 main.js 的 spawn -Command）。
function psClipboardPaste(text) {
    const b64 = base64Utf8(text);
    return "$ErrorActionPreference='Stop';"
        + "Add-Type -AssemblyName System.Windows.Forms;"
        + "$t=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('" + b64 + "'));"
        + "[System.Windows.Forms.Clipboard]::SetText($t);"
        + "Start-Sleep -Milliseconds 120;"
        + "[System.Windows.Forms.SendKeys]::SendWait('^v');"
        + "Start-Sleep -Milliseconds 80;"
        + "Write-Output 'PASTED';";
}

// 作用：判断一段文本是否需要走剪贴板（含 CJK 就粘贴，否则 SendKeys）。
function textNeedsClipboard(text) {
    return /[\u3400-\u9fff\uF900-\uFAFF]/.test(String(text == null ? '' : text));
}

// 作用：根据 im 参数 + 文本内容决定 type_text 的打字方式。
// 返回 'clipboard' | 'sendkeys' | 'shift_en'。
//   im:'zh'       → 强制剪贴板（中文）
//   im:'en'       → 强制 SendKeys（英文直打）
//   im:'shift_en' → 先按 Shift 确保英文输入法，再 SendKeys 直打
//                   （【2026-11-07 用户需求】"只需要按 shift 就可以切换了，
//                     需要通过视觉来校准目前是中文还是英文"）
//   im:'auto'/空  → 文本含汉字走剪贴板，否则 SendKeys
function resolveTypeMode(text, im) {
    if (im === 'zh') return 'clipboard';
    if (im === 'shift_en') return 'shift_en';
    if (im === 'en') return 'sendkeys';
    return textNeedsClipboard(text) ? 'clipboard' : 'sendkeys';
}

// 作用：生成一条桌面指令对应的【内联 PowerShell 命令】。
//
// 【返回的是命令【正文】，不是完整命令行】
// 完整命令行由 main.js 负责：powershell -NoProfile -NonInteractive -Command "<正文>"。
// 拆开是因为"生成命令"是纯函数（好测），"怎么 spawn"是主进程的事（有 Electron 依赖）。
//
// 返回 {ok, command, error}。
function buildPowerShellCommand(op, args) {
    const bad = (error) => ({ ok: false, command: null, error: error });
    const a = args || {};

    if (op === 'mouse_move') {
        // 【2026-11-06 修 —— "移一下 → 看光标在哪 → 不够再修正"闭环】
        // 旧版只是把【同一个目标坐标】重复 SetCursorPos 4 次：若 DPI 虚拟化
        // / 多显示器偏移让实际落点系统性偏离，重复 4 次还是偏，永远 MISS。
        // 现在每轮都读回真实坐标：
        //   偏差 dx = target - readback → 下一轮设到 (target+dx, target+dy)
        //   （用补偿后的绝对坐标，不用 mouse_event 相对位移 —— 相对位移在
        //     DPI 下同样会被虚拟化，越补越乱）。
        // 阈值 12 逻辑像素（容 1px 抖动 + 视觉读图 ±8px），最多 3 轮，
        // 每轮间隔 150ms（等光标稳定）。最终输出结构化 VERIFY / MISS 带真实坐标，
        // 让上层能把"实际落在哪"回灌给 LLM，而不是笼统一句失败。
        return {
            ok: true,
            command: psMousePrelude()
                + "$tx=" + a.x + ";$ty=" + a.y + ";"
                + "$cx=$tx;$cy=$ty;$p=New-Object NCtl+NPoint;$hit=$false;"
                + "for($i=0;$i -lt 3;$i++){"
                + "[void][NCtl]::SetCursorPos($cx,$cy);"
                + "Start-Sleep -Milliseconds 150;"
                + "[void][NCtl]::GetCursorPos([ref]$p);"
                + "$dx=$tx-$p.X;$dy=$ty-$p.Y;"
                + "if([Math]::Abs($dx) -le 12 -and [Math]::Abs($dy) -le 12){$hit=$true;break}"
                + "$cx=$p.X+$dx;$cy=$p.Y+$dy;"
                + "}"
                + "if($hit){Write-Output ('VERIFY '+$p.X.ToString()+','+$p.Y.ToString())}"
                + "else{Write-Output ('MISS '+$p.X.ToString()+','+$p.Y.ToString())}",
            error: null,
        };
    }

    if (op === 'mouse_click' || op === 'mouse_double_click') {
        const down = { left: MOUSEEVENTF.LEFTDOWN, right: MOUSEEVENTF.RIGHTDOWN, middle: MOUSEEVENTF.MIDDLEDOWN }[a.button || 'left'];
        const up = { left: MOUSEEVENTF.LEFTUP, right: MOUSEEVENTF.RIGHTUP, middle: MOUSEEVENTF.MIDDLEUP }[a.button || 'left'];
        let s = psMousePrelude();
        if (typeof a.x === 'number' && typeof a.y === 'number') {
            // 【2026-11-06 修】点击前先走"移动 → 回读 → 偏差修正"闭环，
            // 旧版只 SetCursorPos 就点，坐标被 DPI 带偏也不自知 → 点错位置。
            // 校验没过就【不发 mouse_event】，宁可不点也不能点错地方。
            s += "$tx=" + a.x + ";$ty=" + a.y + ";"
                + "$cx=$tx;$cy=$ty;$p=New-Object NCtl+NPoint;$hit=$false;"
                + "for($i=0;$i -lt 3;$i++){"
                + "[void][NCtl]::SetCursorPos($cx,$cy);"
                + "Start-Sleep -Milliseconds 150;"
                + "[void][NCtl]::GetCursorPos([ref]$p);"
                + "$dx=$tx-$p.X;$dy=$ty-$p.Y;"
                + "if([Math]::Abs($dx) -le 12 -and [Math]::Abs($dy) -le 12){$hit=$true;break}"
                + "$cx=$p.X+$dx;$cy=$p.Y+$dy;"
                + "}"
                + "if($hit){"
                + "[NCtl]::mouse_event(" + down + ",0,0,0,[UIntPtr]::Zero);"
                + "[NCtl]::mouse_event(" + up + ",0,0,0,[UIntPtr]::Zero);";
            if (op === 'mouse_double_click') {
                s += "Start-Sleep -Milliseconds 60;"
                    + "[NCtl]::mouse_event(" + down + ",0,0,0,[UIntPtr]::Zero);"
                    + "[NCtl]::mouse_event(" + up + ",0,0,0,[UIntPtr]::Zero);";
            }
            s += "Write-Output ('VERIFY '+$p.X.ToString()+','+$p.Y.ToString())"
                + "}else{Write-Output ('MISS '+$p.X.ToString()+','+$p.Y.ToString())};";
        } else {
            // 没给坐标 = 点当前光标位置，不需要校验
            s += "[NCtl]::mouse_event(" + down + ",0,0,0,[UIntPtr]::Zero);"
                + "[NCtl]::mouse_event(" + up + ",0,0,0,[UIntPtr]::Zero);";
            if (op === 'mouse_double_click') {
                s += "Start-Sleep -Milliseconds 60;"
                    + "[NCtl]::mouse_event(" + down + ",0,0,0,[UIntPtr]::Zero);"
                    + "[NCtl]::mouse_event(" + up + ",0,0,0,[UIntPtr]::Zero);";
            }
            s += "Write-Output 'OK';";
        }
        return { ok: true, command: s, error: null };
    }

    if (op === 'mouse_scroll') {
        const amount = a.amount;
        const dir = a.direction || 'down';
        let flag = MOUSEEVENTF.WHEEL;
        let delta = amount * WHEEL_DELTA;
        if (dir === 'up') delta = amount * WHEEL_DELTA;
        else if (dir === 'down') delta = -amount * WHEEL_DELTA;
        else if (dir === 'left') { flag = MOUSEEVENTF.HWHEEL; delta = -amount * WHEEL_DELTA; }
        else if (dir === 'right') { flag = MOUSEEVENTF.HWHEEL; delta = amount * WHEEL_DELTA; }
        return {
            ok: true,
            command: psMousePrelude()
                + "[NCtl]::mouse_event(" + flag + ",0,0," + delta + ",[UIntPtr]::Zero);"
                + "Write-Output 'OK';",
            error: null,
        };
    }

    if (op === 'key_press') {
        const parsed = parseKeyCombo(a.keys);
        if (!parsed.ok) return bad(parsed.error);
        return { ok: true, command: psKeyboardPrelude(parsed.sendkeys), error: null };
    }

    if (op === 'type_text') {
        // 【2026-11-07 中英文切换修复】
        // 旧版无条件 SendKeys：中文被 IME 截获 → 乱码/打不出。
        // 现在按 im 参数 + 文本内容分流：
        //   含汉字 → 剪贴板 + Ctrl+V（绕开输入法，中文一个字不丢）
        //   纯英文 → SendKeys 直打（不需要动输入法）
        //   im:'shift_en' → 前面已按 Shift 切英文，这里直打英文
        const mode = resolveTypeMode(a.text, a.im);
        if (mode === 'clipboard') {
            return { ok: true, command: psClipboardPaste(a.text), error: null };
        }
        // sendkeys / shift_en：都是 SendKeys 直打英文（shift_en 的 Shift 切换
        // 已在 handleDesktopCmd 里做完 —— 视觉确认 + 按 Shift）
        return { ok: true, command: psKeyboardPrelude(escapeSendKeysLiteral(a.text)), error: null };
    }

    if (op === 'get_cursor_pos') {
        return {
            ok: true,
            command: psMousePrelude()
                + "$p=New-Object NCtl+NPoint;"
                + "[void][NCtl]::GetCursorPos([ref]$p);"
                + "Write-Output ($p.X.ToString()+','+$p.Y.ToString());",
            error: null,
        };
    }

    return bad('不认识的桌面操作：' + op);
}

// ---------------------------------------------------------------------------
// §3  指令 id 去重
// ---------------------------------------------------------------------------

// 作用：记住已经处理过的指令 id，重复的直接丢。
//
// 【为什么要去重】和"旧音频混进当前轮"是同一个教训：
// 同一条指令被投递两次，就会点两下。老音频是无害的，
// 多点一下可能是"确定"按钮 —— 所以这里必须挡。
//
// 顺便挡住【过期指令】：后端超时后可能才把指令送出来，
// 那时候用户早就换话题了，点下去只会点到莫名其妙的地方。
class SeenCommandIds {
    constructor(maxSize) {
        this.max = maxSize || 200;
        this.seen = new Set();
        this.order = [];
    }

    // 返回 true = 这是第一次见到（应该执行）；false = 重复/已满，丢掉。
    accept(id) {
        const key = String(id);
        if (!key) return false;
        if (this.seen.has(key)) return false;
        this.seen.add(key);
        this.order.push(key);
        while (this.order.length > this.max) {
            const old = this.order.shift();
            this.seen.delete(old);
        }
        return true;
    }
}

// ---------------------------------------------------------------------------
// §4  路由：SSE 事件 → 主进程 → 回传后端
// ---------------------------------------------------------------------------

// 作用：把一行 SSE 数据解析出来，找里面的 desktop_cmd。
// 返回解析后的对象；不是我们关心的事件返回 null。
function parseSseLine(line) {
    const t = String(line || '').trim();
    if (!t.startsWith('data:')) return null;
    const body = t.slice(5).trim();
    if (!body || body === '[DONE]') return null;
    let obj;
    try { obj = JSON.parse(body); } catch (e) { return null; }
    if (!obj || typeof obj !== 'object') return null;
    return obj;
}

// 作用：复制一份响应流，边读边找 desktop_cmd 事件；顺带认 room_cmd
// （聊天房 C++ 面板动作，第三参 onRoom 可选，不传时行为与旧版完全一致）。
// 只读，不改原流 —— 原流还要给 TTS 用。
async function pumpSseForDesktopCmds(response, onCmd, onRoom) {
    try {
        if (!response || !response.body || typeof response.body.getReader !== 'function') return;
        const reader = response.body.getReader();
        const decoder = new TextDecoder('utf-8');
        let buf = '';
        for (;;) {
            const { value, done } = await reader.read();
            if (done) break;
            buf += decoder.decode(value, { stream: true });
            let idx;
            while ((idx = buf.indexOf('\n')) >= 0) {
                const line = buf.slice(0, idx);
                buf = buf.slice(idx + 1);
                const obj = parseSseLine(line);
                if (obj && obj.desktop_cmd) {
                    try { onCmd(obj.desktop_cmd); } catch (e) { /* 单条失败不影响流 */ }
                }
                if (obj && obj.room_cmd && typeof onRoom === 'function') {
                    try { onRoom(obj.room_cmd); } catch (e) { /* 单条失败不影响流 */ }
                }
            }
        }
    } catch (e) {
        // 流被中断（用户打断 / 后端断开）—— 正常现象，不报错
    }
}

// 作用：安装桌面指令路由。
//
// 【为什么用 fetch 包装而不是改 voice-chat.js 的 SSE 解析】
// js/voice-chat.js 正在被别的地方改，动它必然冲突。
// 而 fetch 包装是【只读旁路】：克隆一份响应流自己扫，原流原封不动给 TTS。
//
// 返回 {handleDesktopCmd, dispose}。
function installCommandRouter(opts) {
    const options = opts || {};
    const ipcRenderer = options.ipcRenderer || null;
    const backendUrl = String(options.backendUrl || 'http://127.0.0.1:6006/v2').replace(/\/+$/, '');
    const log = typeof options.log === 'function' ? options.log : function () { };
    // 【2026-11-08 工具结果回话】onSpoken(text) 由 app.js 注入：
    // 把后端"回灌结果"的 SSE 台词送进 TTS，让她执行完工具真的说一句，
    // 而不是只在聊天房/日志里留一行文本（用户反馈"调用工具时她就不说话了"）。
    const onSpoken = typeof options.onSpoken === 'function' ? options.onSpoken : null;
    // 【2026-11-08 鼠标操作视觉预检】后端校验端点。带坐标的鼠标类指令
    // 执行前，让视觉模型确认目标坐标处画面上是什么（防止点在空白/错位）。
    const visionVerifyUrl = String(options.visionVerifyUrl || '').trim();
    const maxAgeSeconds = options.maxAgeSeconds || 30;
    const seen = new SeenCommandIds(options.maxSeenIds || 200);

    // 最近一次 /chat/completions 请求的 body（去图后在 postResult 里复用，给回执带上人设/上下文）
    let lastChatBody = null;

    // 回传执行结果给后端，让 LLM 知道成没成功。
    // 【为什么要 POST 到 /v2/chat/completions】
    // 后端没有专门的"回执"接口，而 neuro_server.py 这轮不允许改。
    // /v2/chat/completions 会把整个 body 透传给 agent_bridge，
    // 所以 body 里带一个 desktop_cmd_result 字段，后端就能认出来。
    //
    // 【为什么要带上最近一次对话的 messages（去图）】
    // 否则后端拿到的只有一句空 system，LLM 会丢掉 Neuro 的人设，
    // 回执变成冷冰冰的通用助手腔。这里从旁路记录的最近一次 /chat/completions
    // 请求里取出"system 人设 + 最后一条纯文本 user 消息"，滤掉图片，
    // 让 LLM 既能保持人设、又能结合刚才的指令说一句"做好了"。
    // 【2026-11-15 元认知修复】id -> op，让回执自带 op。
    // 旧版后端只能靠内存表反查，一旦后端重启/回执迟到就查不到 → _SILENT_OPS
    // 判定失效，打进去的字又被她念一遍。按 id 存（不共享变量）避免并发串味。
    const _opById = new Map();

    async function postResult(id, ok, msg) {
        // 【2026-11-15 修 · 长对话遗忘】旧版把 messages 重建成「system + 最后
        // 一条 user」两条桩，整个对话历史（最多 60 条）全丢 —— 回执轮的模型
        // 看不到这一串操作的前因后果。现在保留完整裁剪后历史，只去掉内部 ts。
        let messages = [{ role: 'system', content: '' }];
        try {
            if (lastChatBody && Array.isArray(lastChatBody.messages)
                && lastChatBody.messages.length) {
                messages = lastChatBody.messages
                    .filter(function (m) { return m && (m.role === 'system' || m.role === 'user' || m.role === 'assistant'); })
                    .slice(-60)
                    .map(function (m) {
                        return { role: m.role, content: String(m.content || '') };
                    });
            }
        } catch (e) { /* 退化到空 system，不影响主流程 */ }
        const _op = _opById.get(id) || '';
        _opById.delete(id);
        if (_opById.size > 256) {   // 回执丢失时不泄漏
            const _oldest = _opById.keys().next().value;
            if (_oldest) _opById.delete(_oldest);
        }
        try {
            const resp = await fetch(backendUrl + '/chat/completions', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    stream: true,
                    messages: messages,
                    neuro_memory_mode: 'chat',
                    desktop_cmd_result: {
                        id: id, ok: !!ok, msg: String(msg || ''), op: _op,
                    },
                }),
            });
            // 【2026-11-08 工具结果回话】回灌 SSE 里 her 的台词要【真的念出来】。
            // 旧版这里只 fetch 不读流：后端生成了台词、日志也写了，但前端
            // 从没把它送进 TTS —— 这就是"调用工具时她不说话"。
            // 现在读流 + 把 delta.content 拼起来，流结束后整句交给 onSpoken。
            //
            // 【2026-11-21 自动链接闭环修复 —— "每一步都要重复几遍"的根因】
            // 旧版读流【只认 choices.delta.content（台词）】，完全无视后端回灌时
            // 下发的下一个 desktop_cmd 事件。于是"打开 DeepSeek → 点空格跳过动画
            // → 点输入框 → 打字 → 回车"这条任务链，每执行一步、回传结果后，
            // 后端明明下发了下一步的 desktop_cmd，却被前端这里丢弃 → 任务断死，
            // 用户必须再开口说"继续"才走下一步。现在读流时同时识别 desktop_cmd
            // 并交给 handleDesktopCmd 执行 → 全流程自动背靠背跑完，用户只说一句。
            if (resp && resp.ok && resp.body && typeof resp.body.getReader === 'function') {
                (async () => {
                    try {
                        const reader = resp.body.getReader();
                        const decoder = new TextDecoder('utf-8');
                        let buf = '';
                        let spoken = '';
                        for (;;) {
                            const { value, done } = await reader.read();
                            if (done) break;
                            buf += decoder.decode(value, { stream: true });
                            let idx;
                            while ((idx = buf.indexOf('\n')) >= 0) {
                                const line = buf.slice(0, idx);
                                buf = buf.slice(idx + 1);
                                const obj = parseSseLine(line);
                                // 自动链接：后端回灌时下发的下一步桌面指令，直接执行
                                if (obj && obj.desktop_cmd) {
                                    try { handleDesktopCmd(obj.desktop_cmd); } catch (e) { /* 单条失败不阻断 */ }
                                }
                                if (obj && obj.choices && obj.choices[0] && obj.choices[0].delta) {
                                    const c = obj.choices[0].delta.content;
                                    if (c) spoken += c;
                                }
                            }
                        }
                        if (spoken && onSpoken) onSpoken(spoken.trim());
                    } catch (e) { /* 流中断正常，不回话也不阻塞 */ }
                })();
            }
        } catch (e) {
            log('[desktop] 回传执行结果失败: ' + ((e && e.message) || e));
        }
    }

    // 作用：处理一条 desktop_cmd 指令。
    async function handleDesktopCmd(cmd) {
        if (!cmd || typeof cmd !== 'object') return;

        const id = String(cmd.id || '');
        if (!id) { log('[desktop] 指令没有 id，丢弃'); return; }

        // 【2026-11-15 修】记下 op，回执自带它（后端不必靠内存表反查）。
        _opById.set(id, String(cmd.op || ''));

        // 重复 id → 直接丢（见 SeenCommandIds 的说明）
        // 【2026-11-15 修】丢弃也必须回执 ok:false：旧版静默 return，后端已
        // 登记 id 且已推进任务 → id 成孤儿、step 假性完成、且没有回执就没有
        // 下一轮 LLM，任务链直接断死在这里。
        if (!seen.accept(id)) {
            log('[desktop] 重复指令已丢弃: ' + id);
            await postResult(id, false, 'dropped: duplicate command id');
            return;
        }

        // 过期指令（后端超时后才送到）→ 丢，别在用户已经换了话题后乱点
        const ts = Number(cmd.ts || 0);
        if (ts && (Date.now() / 1000 - ts) > maxAgeSeconds) {
            log('[desktop] 过期指令已丢弃: ' + id);
            await postResult(id, false, 'dropped: command expired');
            return;
        }

        const v = validateDesktopCmd(cmd);
        if (!v.ok) {
            log('[desktop] 指令校验失败: ' + v.error);
            await postResult(id, false, v.error);
            return;
        }

        // 【2026-11-08 鼠标操作前的视觉校验 —— "操作鼠标时，视觉能力确认
        // 鼠标到底在不在他要操作的那个位置上"】
        // PowerShell 的 GetCursorPos 只保证光标【物理上】落在目标坐标，
        // 但目标坐标处画面上到底是不是模型以为的那个按钮/输入框，得用
        // 眼睛看。这里在真正动鼠标之前，让视觉模型确认 (x,y) 处是什么。
        // 只有带坐标的鼠标类指令才校验；不带坐标（点当前位置）不需要。
        const _hasXY = (v.op === 'mouse_move' || v.op === 'mouse_click' || v.op === 'mouse_double_click')
            && typeof v.args.x === 'number' && typeof v.args.y === 'number';
        if (_hasXY && (options.visionVerifyUrl || '')) {
            try {
                const r = await fetch(options.visionVerifyUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ x: v.args.x, y: v.args.y }),
                });
                if (r.ok) {
                    const j = await r.json();
                    const txt = String((j && j.text) || '').trim();
                    // 视觉明确说那里是空白/桌面 → 拦截本次点击，别点在空白上。
                    // 但【不阻断】：记录进回执 msg，让 LLM 自己决定是否修正。
                    log('[desktop] 视觉预检 (' + v.op + ' ' + v.args.x + ',' + v.args.y + '): ' + txt.slice(0, 120));
                    v._visionText = txt;
                }
            } catch (e) {
                log('[desktop] 视觉预检失败（不阻断执行）: ' + ((e && e.message) || e));
            }
        }

        // 【2026-11-07 shift_en —— 先按 Shift 切到英文输入法再打英文】
        // 用户原话："他不懂得中英文切换，就是只需要按 shift 就可以切换了，
        // 需要通过视觉来校准，目前是中文还是英文。"
        // 实现：type_text 带 im:'shift_en' 时，先视觉确认当前 IME 是中文还是
        // 英文；若是中文（或视觉看不清），按一次 Shift 切英文；然后 SendKeys
        // 直打英文。Shift 切换由主进程执行（ipcRenderer.invoke('desktop-command')，
        // 走 key_press shift），视觉确认复用 /v1/vision/verify 通道（问输入法
        // 状态栏/语言栏在任务栏右下角，坐标为屏幕右下角区域）。
        if (v.op === 'type_text' && v.args.im === 'shift_en' && (options.visionVerifyUrl || '')) {
            try {
                const r = await fetch(options.visionVerifyUrl, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ ime: true }),
                });
                if (r.ok) {
                    const j = await r.json();
                    const txt = String((j && j.text) || '').trim();
                    log('[desktop] IME 视觉校准: ' + txt.slice(0, 120));
                    // 视觉说现在是中文 / 无法判断 → 按一次 Shift 切到英文
                    const looksChinese = /chinese|中文|zh|cn|拼音|pinyin/i.test(txt)
                        || !/english|英文|en|eng|ime\s*:\s*en/i.test(txt);
                    if (looksChinese && ipcRenderer && typeof ipcRenderer.invoke === 'function') {
                        try {
                            await ipcRenderer.invoke('desktop-command', {
                                op: 'key_press', args: { keys: 'shift' }, id: 'ime-switch-' + Date.now(),
                            });
                            log('[desktop] 已按 Shift 切换到英文输入法');
                        } catch (e) { /* 切换失败不阻断打字 */ }
                    }
                }
            } catch (e) {
                log('[desktop] IME 视觉校准失败（不阻断）: ' + ((e && e.message) || e));
            }
        }

        let res = null;
        try {
            if (ipcRenderer && typeof ipcRenderer.invoke === 'function') {
                res = await ipcRenderer.invoke('desktop-command', { op: v.op, args: v.args, id: id });
            } else {
                res = { ok: false, msg: '没有可用的主进程通道' };
            }
        } catch (e) {
            res = { ok: false, msg: '主进程执行异常: ' + ((e && e.message) || e) };
        }

        const ok = !!(res && res.ok);
        const msg = String((res && res.msg) || '');
        log('[desktop] ' + v.op + ' 执行' + (ok ? '成功' : '失败') + ': ' + msg.slice(0, 200));
        // 视觉预检结论随回执一起回后端：LLM 能看到"目标处是什么"，修正坐标
        await postResult(id, ok, v._visionText ? msg + ' | 视觉预检: ' + v._visionText : msg);
    }

    // 作用：处理一条 room_cmd（聊天房 C++ 面板动作）。
    // 【为什么必须独立一条链】桌面指令走 buildPowerShellCommand → SendKeys，
    // 而 C++ 代码里满是 {} + ^ % ~ () 这些 SendKeys 元字符，还有缩进空格、
    // 真实换行、反斜杠 —— 逐字敲必然损坏，且有 500 字符上限。
    // 这里走 room-command IPC，把代码原文当一个字符串整体交给主进程。
    async function handleRoomCmd(cmd) {
        if (!cmd || typeof cmd !== 'object') return;

        const id = String(cmd.id || '');
        if (!id) { log('[room] 指令没有 id，丢弃'); return; }
        if (!seen.accept(id)) { log('[room] 重复指令已丢弃: ' + id); return; }

        const ts = Number(cmd.ts || 0);
        if (ts && (Date.now() / 1000 - ts) > maxAgeSeconds) {
            log('[room] 过期指令已丢弃: ' + id);
            return;
        }

        const op = String(cmd.op || '');
        if (!ROOM_OPS.includes(op)) {
            log('[room] 不认识的房间操作: ' + op);
            await postResult(id, false, '不认识的房间操作：' + op);
            return;
        }

        const payload = {
            op: op,
            id: id,
            args: (cmd.args && typeof cmd.args === 'object') ? cmd.args : {},
            code: typeof cmd.code === 'string' ? cmd.code : '',
        };
        if (op === 'cpp_set_code' && payload.code.length > MAX_CPP_CODE_LEN) {
            await postResult(id, false, '代码太长了（最多 ' + MAX_CPP_CODE_LEN + ' 字符）');
            return;
        }

        let res = null;
        try {
            if (ipcRenderer && typeof ipcRenderer.invoke === 'function') {
                res = await ipcRenderer.invoke('room-command', payload);
            } else {
                res = { ok: false, msg: '没有可用的主进程通道' };
            }
        } catch (e) {
            res = { ok: false, msg: '主进程执行异常: ' + ((e && e.message) || e) };
        }

        const ok = !!(res && res.ok);
        const msg = String((res && res.msg) || '');
        log('[room] ' + op + ' 执行' + (ok ? '成功' : '失败') + ': ' + msg.slice(0, 200));
        await postResult(id, ok, msg);
    }

    // 包装 fetch，旁路扫描 SSE 里的 desktop_cmd / room_cmd 事件。
    const g = typeof window !== 'undefined' ? window : null;
    let restore = null;
    if (g && typeof g.fetch === 'function') {
        const origFetch = g.fetch.bind(g);
        g.fetch = async function (input, init) {
            const res = await origFetch(input, init);
            try {
                const url = typeof input === 'string' ? input : ((input && input.url) || '');
                const ct = (res.headers && res.headers.get && res.headers.get('content-type')) || '';
                if (ct.indexOf('text/event-stream') >= 0 && url.indexOf('/chat/completions') >= 0) {
                    // 记住这次请求带的人设/上下文，供执行结果回传时复用（去图）
                    try {
                        if (init && typeof init.body === 'string') {
                            const b = JSON.parse(init.body);
                            if (b && Array.isArray(b.messages)) lastChatBody = b;
                        }
                    } catch (e) { /* 解析失败不影响主流程 */ }
                    const copy = res.clone();
                    pumpSseForDesktopCmds(copy, handleDesktopCmd, handleRoomCmd);
                }
            } catch (e) { /* 旁路失败绝不能影响主流程 */ }
            return res;
        };
        restore = function () { g.fetch = origFetch; };
    }

    return {
        handleDesktopCmd: handleDesktopCmd,
        handleRoomCmd: handleRoomCmd,
        postResult: postResult,
        dispose: function () { if (restore) restore(); },
    };
}

// ---------------------------------------------------------------------------
// 导出
// ---------------------------------------------------------------------------
// 【注意】这里没有 require('electron') —— 见文件头硬约定 A。
// ipcRenderer 由 app.js 注入。
module.exports = {
    DESKTOP_OPS: DESKTOP_OPS,
    ROOM_OPS: ROOM_OPS,
    MAX_CPP_CODE_LEN: MAX_CPP_CODE_LEN,
    DESKTOP_CONFIRM_COMBOS: DESKTOP_CONFIRM_COMBOS,
    DESKTOP_REJECT_COMBOS: DESKTOP_REJECT_COMBOS,
    MAX_TYPE_TEXT_LEN: MAX_TYPE_TEXT_LEN,
    MAX_SCROLL_STEPS: MAX_SCROLL_STEPS,
    MAX_COORD: MAX_COORD,
    KEY_ALIASES: KEY_ALIASES,
    escapeSendKeysLiteral: escapeSendKeysLiteral,
    textNeedsClipboard: textNeedsClipboard,
    resolveTypeMode: resolveTypeMode,
    parseKeyCombo: parseKeyCombo,
    comboKey: comboKey,
    validateDesktopCmd: validateDesktopCmd,
    base64Utf8: base64Utf8,
    buildPowerShellCommand: buildPowerShellCommand,
    SeenCommandIds: SeenCommandIds,
    parseSseLine: parseSseLine,
    pumpSseForDesktopCmds: pumpSseForDesktopCmds,
    installCommandRouter: installCommandRouter,
};
