// ============================================================================
// 【作用】后台终端窗口的安全桥：页面（contextIsolation 下）通过这个 preload
//        拿到 window.__neuroTerm，从而在【主进程】里操作真实的 PowerShell 子进程。
//
// 【为什么需要它】
//   窗口本身 nodeIntegration:false + contextIsolation:true，页面里没有 require、
//   没有 ipcRenderer。这里用 contextBridge 暴露最小 API：
//     · start()           启动 PowerShell（幂等）
//     · write(str)        往 stdin 写命令
//     · kill()            终止 shell
//     · isRunning()       是否活着
//     · onData(cb)        订阅 stdout+stderr（UTF-8 文本，含 ANSI 序列）
//     · onExit(cb)        shell 退出时回调
//   所有 IPC 都走 ipcRenderer.invoke / ipcRenderer.on，页面拿不到原始通道。
// ============================================================================

const { contextBridge, ipcRenderer } = require('electron')

let _dataCb = null
let _exitCb = null

ipcRenderer.on('term:data', (_e, chunk) => {
    if (_dataCb && typeof _dataCb === 'function') {
        try { _dataCb(String(chunk)) } catch (e) { /* 页面回调出错不影响主进程 */ }
    }
})

ipcRenderer.on('term:exit', (_e, code) => {
    if (_exitCb && typeof _exitCb === 'function') {
        try { _exitCb(code) } catch (e) { /* 忽略 */ }
    }
})

contextBridge.exposeInMainWorld('__neuroTerm', {
    start: () => ipcRenderer.invoke('term:start'),
    write: (s) => ipcRenderer.invoke('term:write', String(s)),
    kill: () => ipcRenderer.invoke('term:kill'),
    isRunning: () => ipcRenderer.invoke('term:running'),
    onData: (cb) => { _dataCb = cb },
    onExit: (cb) => { _exitCb = cb }
})

// ============================================================================
// 【2026-11-07 C++ 编译模式 + 文件管理】聊天房专用桥
//   __neuroCpp.probe()      —— 探测 g++ 版本（无则返回 null）
//   __neuroCpp.compile(src) —— 编译并运行 C++ 源码，输出经 term:data 回显
//                              （第二参 mode:'debug' 用 -g -O0 编译，否则 -O2）
//   __neuroFs.list(dir)     —— 列目录（缺省=桌面）
//   __neuroFs.mkdir(d,n)    —— 新建文件夹
//   __neuroFs.delete(d,n)   —— 删除（进回收站）
//   __neuroFs.open(d,n)     —— 系统默认程序打开
//   __neuroFs.root()        —— 打开文件夹选择框（返回选中目录）
// 与 __neuroTerm 共用同一个 contextBridge，安全模型一致（无 node 权限）。
// ============================================================================
contextBridge.exposeInMainWorld('__neuroCpp', {
    probe: () => ipcRenderer.invoke('cpp:probe'),
    compile: (src, mode) => ipcRenderer.invoke('cpp:compile', String(src), mode === 'debug' ? 'debug' : 'run'),
    // 【作用】把 C++ 模式下底部输入栏的一行文本喂给正在运行的程序 stdin。
    // 返回 false 表示当前没有运行中的 C++ 程序（调用方会改走 PowerShell）。
    stdin: (text) => ipcRenderer.invoke('cpp:stdin', String(text))
})
contextBridge.exposeInMainWorld('__neuroFs', {
    list: (dir) => ipcRenderer.invoke('fs:list', dir || ''),
    mkdir: (dir, name) => ipcRenderer.invoke('fs:mkdir', dir || '', String(name)),
    delete: (dir, name) => ipcRenderer.invoke('fs:delete', dir || '', String(name)),
    open: (dir, name) => ipcRenderer.invoke('fs:open', dir || '', String(name)),
    read: (dir, name) => ipcRenderer.invoke('fs:read', dir || '', String(name)),
    root: () => ipcRenderer.invoke('fs:root'),
    drives: () => ipcRenderer.invoke('fs:drives')
})

// ============================================================================
// 【2026-11-08 TTS 进度桥】主进程把桌宠 TTS 播放进度实时推给聊天房，
// 聊天房用它驱动逐词字幕同步（见 chatroom.html 的 __applyTtsProgress）。
// 进度对象：{ text, total, revealed, playing }
// ============================================================================
let _ttsCb = null
ipcRenderer.on('tts:progress', (_e, p) => {
    if (_ttsCb && typeof _ttsCb === 'function') {
        try { _ttsCb(p) } catch (e) { /* 页面回调出错不影响主进程 */ }
    }
})
contextBridge.exposeInMainWorld('__neuroTts', {
    onProgress: (cb) => { _ttsCb = cb }
})

// ============================================================================
// 【作用】2026-11-08 聊天房 C++ 自主编码桥：主进程把 room:cmd 推给本窗口，
//   页面据此把代码原文写进 #cppeditor / 切 C++ 模式 / 编译 / 放开视觉检查。
//   代码不经过 PowerShell SendKeys，也不经过 [[TOOL:{...}]] 的 JSON 正则，
//   所以空格、缩进、真实换行、{ }、引号、中文注释全部原样保留。
// 与 __neuroTerm / __neuroCpp / __neuroTts 共用同一个 contextBridge。
// ============================================================================
let _roomCb = null
ipcRenderer.on('room:cmd', (_e, p) => {
    if (_roomCb && typeof _roomCb === 'function') {
        try { _roomCb(p) } catch (e) { /* 页面回调出错不影响主进程 */ }
    }
})
contextBridge.exposeInMainWorld('__neuroRoom', {
    onCmd: (cb) => { _roomCb = cb }
})

// ============================================================================
// 【2026-11-14 无边框窗口控制桥】聊天房窗口改成 frameless 后，页面自绘标题栏
//   需要最小化/关闭窗口的能力（拖动用 -webkit-app-region:drag，无需 IPC）。
//   minimize() —— 最小化窗口
//   close()    —— 关闭聊天房窗口（会走主进程 close 拦截 → 关整个桌宠的退出流程）
// ============================================================================
contextBridge.exposeInMainWorld('__neuroWin', {
    minimize: () => ipcRenderer.invoke('win:minimize'),
    close: () => ipcRenderer.invoke('win:close')
})

// ============================================================================
// 【2026-11-14 贾维斯指挥中心桥】系统控制能力
//   procs()      —— 列出进程（内存前 30）
//   kill(pid)    —— 结束进程
//   launch(tgt)  —— 打开应用/文件/URL
//   reload()     —— 立即刷新系统快照 + 浏览器标签
// 后台窗口页面（contextIsolation 下）通过 window.__neuroSys 调用。
// ============================================================================
contextBridge.exposeInMainWorld('__neuroSys', {
    procs: () => ipcRenderer.invoke('sys:procs'),
    kill: (pid) => ipcRenderer.invoke('sys:kill', pid),
    launch: (target) => ipcRenderer.invoke('sys:launch', String(target)),
    reload: () => ipcRenderer.invoke('sys:reload')
})

// ============================================================================
// 【粉色光标系统桥】一键开关 Neuro 的鼠标键盘操作（Ctrl+Shift+M 同功能）
//   state()       —— 读当前状态 { enabled, yieldWindowMs, idleMs }
//   toggle()      —— 切换开关
//   set(v)        —— 直接设开关
//   onState(cb)   —— 订阅主进程广播的状态变化（快捷键切换时同步按钮）
// ============================================================================
contextBridge.exposeInMainWorld('__neuroCursor', {
    state: () => ipcRenderer.invoke('agent-cursor-state'),
    toggle: () => ipcRenderer.invoke('agent-cursor-toggle'),
    set: (v) => ipcRenderer.invoke('agent-cursor-set', !!v),
    onState: (cb) => ipcRenderer.on('agent-cursor-state', (_e, st) => {
        if (typeof cb === 'function') cb(st)
    })
})

// ============================================================================
// 【2026-12-04 STUDY 训练面板嵌入聊天房】桥
//   聊天房是 contextIsolation 页面（没有 require/ipcRenderer），而训练面板的
//   两件事必须走主进程：
//     bounds()         —— 'train-bounds'：本窗口内容区屏幕坐标（格子→屏幕换算）
//     desktopCommand() —— 'desktop-command'：执行脑的决策（注入鼠标/键盘）
//   与独立训练窗 js/train-panel.html 的 require('electron') 等价，安全模型一致。
// ============================================================================
contextBridge.exposeInMainWorld('__neuroTrain', {
    bounds: () => ipcRenderer.invoke('train-bounds'),
    desktopCommand: (v) => ipcRenderer.invoke('desktop-command', v)
})

// ============================================================================
// 【2026-12-12 录音开关桥】聊天房右上角的 MIC 按钮
//   状态真身在桌宠主窗（ASR/麦克风都在那边），这里只做转发：
//     state()     —— 读主进程缓存的最新状态 { on, at }
//     toggle()    —— 请求主窗反转录音状态（主窗切完会用 mic-state 广播回来）
//     onState(cb) —— 订阅状态变化，用来画 LED
// ============================================================================
contextBridge.exposeInMainWorld('__neuroMic', {
    state: () => ipcRenderer.invoke('mic-state'),
    toggle: () => ipcRenderer.invoke('mic-toggle'),
    onState: (cb) => ipcRenderer.on('mic-state', (_e, st) => {
        if (typeof cb === 'function') cb(st)
    })
})
