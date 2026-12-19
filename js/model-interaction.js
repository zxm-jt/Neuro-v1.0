const { ipcRenderer } = require('electron');
const { normalizeEmotionKey, pickFallbackGroup } = require('./emotion-keys.js');
const {
    EXPRESSIONS, EXPRESSION_KEYS, ALL_PARAM_IDS, getExpression, flattenParams,
    blendExpressions, microForSignal,
} = require('./expression-map.js');
const { MOTION_BIAS, ACCIDENT_P, planMotion } = require('./motion-policy.js');

// ==========================================================
// 【本轮重定义 —— 用户要"露出到腰部"，不是到胯部】
//
// 原来叫 HIP_RATIO（胯部），语义是"人物上升到位后，胯部贴在屏幕下沿"。
// 用户看到的是【露出来的部分到哪儿】，而胯部以下一大截全在屏幕外，
// 所以他说"上衣的量太高"—— 露到胯确实太多了。
//
// 【人体分段比例（从头顶往下量，0=头顶，1=脚底）】
//   头顶→下巴   0.00~0.13
//   下巴→胸部   0.13~0.28
//   胸部→腰部   0.28~0.38
//   腰部→胯部   0.38~0.50
//   胯部→膝盖   0.50~0.72
//   膝盖→脚底   0.72~1.00
//
// 【取值】0.42 —— 落在"腰部→胯部"中间，正好露出上半身到腰。
//
// ★【本轮回滚 —— 别再用改这个数来上移人物】
//   上一轮我把它从 0.42 改成 0.30 想让人物上移，结果【连带把人物放大了】：
//   缩放公式是「整身 = 露出高度 / VISIBLE_END_RATIO」，
//   分母一变，同一份可见高度会推出更大的整身 → scale 变大 → 人也变大了。
//   "露出多少"和"露出部分停在哪"是两件事，必须解耦。
//   现在：露出多少 = VISIBLE_END_RATIO（0.42，同时决定大小）
//         停在哪   = CORNER_Y_OFFSET（独立偏移，纯位置，不影响大小）。
// 想调大小改 VISIBLE_END_RATIO，想调位置改 CORNER_Y_OFFSET。
const VISIBLE_END_RATIO = 0.42;   // 可见部分的终点（腰）

// 【本轮新增】人物在"右下角"基准位置之上的额外上移量（像素）。
//
// 【为什么必须独立于 VISIBLE_END_RATIO】
//   位置 y = winH - dispH*VISIBLE_END_RATIO - CORNER_Y_OFFSET
//   偏移是【绝对像素】且【在缩放公式之外】，所以：
//     - 改它 → 人物纯上移，大小、缩放、判定框之外的任何量都不变；
//     - 改 VISIBLE_END_RATIO → 大小和位置一起变（会牵连 scale）。
// 用户诉求是"位置再高一些"，所以用这个。
//
// 【取值】0 → 90px。实测窗口高 663px 时，90px 约等于屏高 13.6%，
// 视觉上是明显的一截但不夸张。想更靠上继续加（150~200 也很安全，
// 因为 y 有 `if (y < 0) y = 0` 兜底，绝不会把头顶顶出屏幕外）。
const CORNER_Y_OFFSET = 90;

// 人物「露出部分」（头顶→腰）最多占屏幕高度的百分之多少。
//
// 【为什么要有这个上限】config.ui.model_scale 是【绝对像素】，
// 而窗口大小会变（dpr=2 时，1080p 屏幕的 CSS 高度只有 540~660px）。
// 实测踩坑：model_scale=560 在 663px 高的窗口里 → 占屏高 84%，
// 用户报"人物又太大了"。
//
// 【本轮 0.62 → 0.45 —— 用户报"模型大小太大"】
//
// 【实测数据】窗口 994x663，按 VISIBLE_END_RATIO=0.42 倒推：
// | 比例 | 露出高度 | 占屏高 | 【头部高度】 | 整身/画布 |
// |------|---------|--------|-------------|-----------|
// | 0.35 | 232px| 35% | 72px | 56% |
// | 0.40 | 265px    | 40%    | 82px       | 63%       |
// | **0.45** | **298px** | **45%** | **92px** | **71%** | ★ 选定
// | 0.50 | 332px    | 50%    | 103px      | 79%       |
// | 0.62 | 411px    | 62%    | 127px      | 98%       | ← 上一版，太大
//
// 【为什么用「头部高度」当评判标准】
// 用户说"模型太大"，指的不是她多高，而是【脸占多少屏】。
// 0.62 时头部 127px = 屏高 19%，一个头占掉近五分之一屏，
// 视觉上就是"巨大"；0.45 时 92px = 屏高 14%，是常见桌宠的比例。
//
// 想改直接改这个数；或在 config.json 里调 ui.model_scale（两者取小的）。
const MAX_VISIBLE_RATIO = 0.45;

// 入场动画参数
// 上升总时长(ms)。历史：1800 → 900 → 1050。
// 【为什么又加回 150ms】RISE_FROM_RATIO 连加两次（0.30→0.38→0.60），
// 行程从 190px 涨到约 390px。时长不变的话上升速度跟着翻倍，
// "从桌底探头"会变成"窜上来"。1050ms × easeOutQuart 下，
// 屏幕外那段仍只花约两成时间，露头后一路减速停住。
const RISE_DURATION = 1050;

// 起点 = 屏幕底边(innerHeight)再往下「几个身位」。
//
// 【本轮 1.0 → 0.30 —— 用户报"人物上移的量比较高"】
// 原值 1.0 意味着起点在屏幕底边下方【整整一个身位】。
// 实测人物显示高约 636px（见 hit_test.log 的 model.height × scale），
// 于是要移动 636px 才到位 —— 而屏幕上真正露出来的只有最后 636px 里的一小段，
// 大部分行程都是【看不见的空跑】，观感就是"人物从很下面猛地窜上来"、
// "上移量很大"。
//
// 【为什么 0.30 够用】只要起点【低于头顶】即可 —— 人物全身在屏幕外，
// 动画一开始仍然不会凭空出现。0.30 个身位 ≈ 190px，已经远大于
// "头顶到屏幕底边"所需的高度，人物确实从桌底下探出来，而不是半路现形。
//
// 【历史沿革 —— 用户三次要求加大，别再自作聪明往下调】
//   0.30（初版）→ 0.38（"再高一点点"）→ 0.60（"还是太少"）
// 前两轮的注释写着">0.5 会空跑过多"——那是我的审美，不是用户的。
// 用户两次明确要求加大，说明他要的就是"从桌子底下很深的地方探出来"
// 这个戏剧性。屏幕外的行程本来就是设计的一部分（看不见的空跑），
// 不是缺陷。别再以"空跑"为由往下调。
// 约束只有一个：起点必须低于头顶（人物全身在屏幕外，不会半路现形）。
// 0.60 个身位 ≈ 390px（按显示高 636px 算），起点在屏幕底边下方
// 390px，全身必在屏幕外，安全。
const RISE_FROM_RATIO = 0.60;

// 模型交互控制器类
class ModelInteractionController {
    // 【2026-11-15 升级 C8】构造函数接受 config。
    // 旧版没有参数，而 init() 里却读 `this.config.ui.idle_fidget` ——
    // this.config 永远是 undefined，于是 config 里写 ui.idle_fidget=true
    // 也【永远不生效】（静默失效，最难查的那种）。
    // 现在：显式传 config；没传就退回 config-loader 读一份（渲染层有 fs 权限）。
    constructor(config = null) {
        if (config) {
            this.config = config;
        } else {
            try {
                this.config = require('./config-loader.js').configLoader.load() || {};
            } catch (e) {
                this.config = {};
            }
        }
        this.model = null;
        this.app = null;
        this.emotion = null;        // 当前情绪词（驱动表情参数）
        this._exprParams = {};      // 当前表情展开后的「参数 id → 数值」（每帧写入用）
        this._exprHoldTimer = null; // 表情保持到时后回落中性的定时器
        this._lastMotion = null;        // 上一次播的动作 {group, idx, at}
        this._lastMotionEmotionKey = null;  // 上一次"决定动作"时的情绪键（用于去重，避免一句话里动作刷屏）
        this._idleRestoreTimer = null;  // 情绪动作播完→回 Idle 的定时器
        this.interactionWidth = 0;
        this.interactionHeight = 0;
        this.interactionX = 0;
        this.interactionY = 0;
        this.isDragging = false;
        this.dragOffset = { x: 0, y: 0 };
        this._userPinned = false;   // 用户手动拖过 → 不再自动贴角（否则一 resize 就被拽回去）
        this._lastWin = { w: 0, h: 0 };
        this._riseRAF = null;   // 入场上升动画的 requestAnimationFrame 句柄
        this._restY = null;     // 静止时的 Y（上升动画终点 / 贴角目标）
        this._dispW = 0;        // 当前显示宽高（贴角计算用）
        this._dispH = 0;
        // —— 口型（说话时的张嘴幅度）——
        // 【2026-10-16 真 bug 修复】用户报"她说话时口型不会改变"。
        // 根因：motion 曲线是在 Live2D 的【渲染调用内部】应用的
        // （cubism4.es.js:4970，_render 里 internalModel.update → draw），
        // 我们在独立 rAF 里 setParameterValueById 写的值，
        // 每次渲染前都被 motion 曲线覆盖 → 永远画不进去。
        // 现在改为：setMouthOpenY 只存值，真正写入挂在
        // _installLiveParamHook 包装的 internalModel.update 里
        // （曲线应用后、draw 前），见那里的详细说明。
        this._mouthValue = null;   // 当前嘴型目标值 0~1（null=没有在说话）
        this._mouthUntil = 0;      // 喂值有效期截止（performance.now 时基）
        // 【关键】窗口坐标 → PIXI 全局坐标 的换算系数。
        // app.js 用 RENDER_SCALE（dpr 上限 1.5）建画布，canvas 宽 = innerWidth * 1.5，
        // 而 stage / model 的全局坐标都建立在【画布像素】上。
        // window 的 mouse/wheel 事件给的是【窗口坐标】，两者差这个倍数。
        // 不换算 → 判定框整体偏出去 → 拖不动+缩不了。
        // init() 里按真实 renderer 尺寸算出来，resize 时同步更新。
        this._coordScale = 1;
    }

    // 初始化模型和应用
    init(model, app) {
        this.model = model;
        this.app = app;
        // 【坐标换算系数恒为 1】app.js 已改为resolution + autoDensity，
        // renderer.width 就是窗口 CSS 尺寸，与 model.x/y 和鼠标事件同系。
        // 详见 updateCoordScale 的说明（那里面有这段反复弯路的原因记录）。
        this.updateCoordScale();
        this.updateInteractionArea();
        this.setupInteractivity();
        // 口型写入挂到 Live2D 渲染管线内部（必须在模型就绪后）。
        // 【为什么必须在里面】见 _installLiveParamHook 的注释——
        // motion 曲线在渲染内部应用，外写参数永远被覆盖。
        this._installLiveParamHook();
        // 表情参数挂到渲染管线内部（必须在模型就绪后）。
        // 【为什么必须在里面】motion 曲线在渲染内部应用，
        // 外写参数永远被覆盖 —— 详见 _installExpressionHook 的长注释。
        this._installExpressionHook();
        // 【2026-12-12 动作可见性】库内 breath/focus 按 Hiyori ±30 量纲写参数，
        // 加到 V3 的 ±8/±10/±1 上直接 clamp 饱和，把 motion 曲线淹掉。
        this._tuneLibraryChannels();
        // 空闲小动作：她没人理的时候也会自己动一动（挠头/张望/哼歌）。
        // 【为什么加】情绪动作只在"她开口"时触发，而用户原话是
        // "表情以及动作定义再宽松一点，目前看起来似乎是不容易触发这些"——
        // 光靠对话触发，静置时她就成了定格画。见 scheduleIdleFidget。
        // 空闲随机小动作：【已按用户要求关闭】"动作还是要依赖情感来实现，
        // 随机做动作看起来太假了"——情绪动作（开口时按内容触发）保留，
        // 随机 fidget 太假，默认不再启用。想恢复：config ui.idle_fidget=true。
        if (this.config && this.config.ui && this.config.ui.idle_fidget === true) {
            this.scheduleIdleFidget();
        }
    }

    // 作用：算出【窗口坐标 → PIXI 全局坐标】的换算系数。
    //
    // 【本轮起恒为 1】
    // app.js 现在用 `resolution + autoDensity` 建PIXI：
    //     resolution: RESOLUTION       // 后备缓冲倍率（清晰度）
    //     autoDensity: true            // canvas 的 CSS 尺寸自动 = width/height
    //     width/height: innerWidth/innerHeight
    // 于是 canvas 的 CSS 尺寸 == 窗口尺寸（不溢出），
    // renderer.width 返回的也是 CSS 尺寸 →
    // model.x/y、mouse/wheel 的 clientX/Y 三者同系，不需要换算。
    //
    // 【历史 —— 这段弯路值得记下来】
    // 我曾用 `width: innerWidth * RENDER_SCALE` 造画布（为了清晰度），
    // 那个做法会让 canvas 的 CSS 尺寸 = 1491px（属性值），
    // 被塞进 994px 的窗口 → 溢出裁切 → 【用户看到"人物飞到屏幕中心"】。
    // 正确做法就是改成 resolution（后备缓冲）+ autoDensity（CSS 尺寸）。
    // 之前的每一次"修正"（改判定框比例、改用 getBounds、加坐标换算、
    // 给 resize 乘倍率）都建立在"画布比窗口大"这个错误前提上。
    updateCoordScale() {
        this._coordScale = 1;
    }

    // 更新交互区域大小和位置
    updateInteractionArea() {
        if (!this.model) return;

        // ==========================================================
        // 【本轮定稿 —— 不再手算，不再 getBounds】
        //
        // 前几版反复错在同一个地方：我一直在猜 model.x/y 和 model.width 的语义。
        // 现在事实明确了（Live2DModel 继承 PIXI.Container）：
        //   · model.x / model.y  —— 锚点（也是左上角，因为 anchor 默认 0,0），
        //     与 model.width/height 【配套】，两者同在【画布物理坐标系】
        //   · model.width/height —— PIXI getter，返回【已含scale】的世界尺寸
        //
        // 所以判定框就是「左上角 + 显示尺寸」，和 layoutToCorner 用的完全一致。
        // 不需要 getBounds（模型未加载完时它会返回 (0,0) + 原始尺寸，反而更糟），
        // 也不需要换算 —— 因为 _hitModel 那边会把鼠标坐标换算到同一坐标系。
        //
        // 【为什么取 92%】人物四周有透明留白，按整块矩形判会显得"指着旁边的空处
        // 也算指着"，鼠标移出去时穿透关不掉。收 8% 边是经验值。
        // ==========================================================
        const dispW = this.model.width || 1;
        const dispH = this.model.height || 1;
        const w = dispW * 0.92;
        const h = dispH * 0.92;
        this.interactionWidth = w;
        this.interactionHeight = h;
        this.interactionX = this.model.x + (dispW - w) / 2;
        this.interactionY = this.model.y + (dispH - h) / 2;
    }

    // 设置交互性
    setupInteractivity() {
        if (!this.model) return;
        
        this.model.interactive = true;

        // 覆盖原始的containsPoint方法，自定义交互区域
        const originalContainsPoint = this.model.containsPoint;
        //
        // 【本轮：改成走 _hitModel，理由有三】
        // 1) _hitModel 会做【窗口坐标 → PIXI 全局坐标】的换算；
        //    containsPoint 收的是 PIXI 全局坐标，直接比会差 1.5 倍
        //    （app.js 用 RENDER_SCALE=1.5 建画布，见 updateCoordScale）。
        // 2) _hitModel 带【右下角兜底】，判定框离谱时仍然生效。
        // 3) 原来这里直接拿 point 比 interactionX/Y，
        //    而 _hitModel(x,y) 本来就接受 PIXI 全局坐标（内部只做 x*s），
        //    —— 等一下：_hitModel 的入参约定是【窗口坐标】，
        //    这里传 PIXI 坐标会再乘一次 s。所以要用一个【不做换算】的版本。
        //
        // 【所以拆成两个】_hitRaw = PIXI 全局坐标判定（给 PIXI 事件用）
        //              _hitModel = 窗口坐标判定（给 window 事件用，内部换算后调 _hitRaw）
        this.model.containsPoint = (point) => this._hitRaw(point.x, point.y);

        // 鼠标按下事件（★ 原来能拖动的就是这一套，请勿再改成 window 层）
        this.model.on('mousedown', (e) => {
            // window.pointerdown 已经开拖了：别重复设 offset、别重复发 IPC。
            if (this.isDragging) return;
            const point = e.data.global;
            if (this.model.containsPoint(point)) {
                // 用户要拖了 → 立刻停掉入场上升动画，避免两个动画抢同一个 y
                if (this._riseRAF) {
                    cancelAnimationFrame(this._riseRAF);
                    this._riseRAF = null;
                    this.model.alpha = 1;
                }
                this.isDragging = true;
                this.dragOffset.x = point.x - this.model.x;
                this.dragOffset.y = point.y - this.model.y;
                ipcRenderer.send('set-ignore-mouse-events', { ignore: false });
                // 【保留的唯一一处修复】手动摆过位置后，resize 不再把她拽回右下角
                this._userPinned = true;
            }
        });

        // 鼠标移动事件
        this.model.on('mousemove', (e) => {
            if (this.isDragging) {
                const newX = e.data.global.x - this.dragOffset.x;
                const newY = e.data.global.y - this.dragOffset.y;
                this.model.position.set(newX, newY);
                // 拖动后把静止位置同步为当前位置，否则 resize / 再次入场会被拽回老地方
                this._restY = newY;
                this.updateInteractionArea();
            }
        });

        // 全局鼠标释放事件
        window.addEventListener('mouseup', () => {
            if (this.isDragging) {
                this.isDragging = false;
                setTimeout(() => {
                    // 【2026-11-29】统一走 _setPenetration：它自带去重/迟滞，
                    // 不会和 mousemove 那条路径互相打架（以前这里直接发 IPC，
                    // 会和 mouseover/mouseout 叠成连续两次切换 → 光标闪）。
                    const p = this._lastPointerPos
                        || this.app.renderer.plugins.interaction.mouse.global;
                    if (typeof this._setPenetration === 'function') {
                        this._setPenetration(_hitWithHysteresis(p.x, p.y), 'mouseup');
                    } else if (!this.model.containsPoint(p)) {
                        ipcRenderer.send('set-ignore-mouse-events', {
                            ignore: true,
                            options: { forward: true }
                        });
                    }
                }, 100);
            }
        });

        // 鼠标悬停事件 —— 整条交互链的【起点】
        //
        // 窗口默认 setIgnoreMouseEvents(true, {forward:true})，穿透状态下只有 mousemove
        // 会被转发进页面，mousedown / click 收不到。
        // 就是靠这里的 mouseover 把穿透关掉，之后的按下/拖动才成立。
        //
        // ==========================================================
        // 【本轮补的关键兜底 —— mouseover 在穿透状态下根本不触发】
        // 历史教训里写过"我一度把它换成 window 层实现、后来删掉穿透切换，
        // 结果完全拖不动"。但真正的事实是：
        //   PIXI 的 mouseover 是【交互插件】派发的，它要求先收到真实的
        //   mousemove/mouseover；而窗口在穿透状态下【只转发 mousemove】，
        //   mouseover 事件本身不进来 → 这个"起点"永远不触发 → 穿透关不掉。
        // 所以这里额外加一条 window层的 mousemove 检测（穿透时它能被转发）：
        // 鼠标进入人物区域 → 关穿透；离开 → 开穿透。
        // PIXI 的 mouseover 保留，两条并存、互为备份。
        // ==========================================================
        // ==========================================================
        // 【2026-11-29 三次修 —— 光标"移动时一直闪"】
        //
        // 【症状】鼠标正常移动（不是拖面板）时光标不停闪，靠近她附近更明显。
        //
        // 【根因一：一次穿越发 3 次 IPC】
        //   指针进入她 → window.mousemove 发 ignore:false
        //             → 窗口开始收事件 → PIXI mouseover 再发 ignore:false
        //   指针离开她 → window.mousemove 发 ignore:true
        //             → 窗口停止收事件 → Chromium 补发 mouseout → 再发 ignore:true
        //   每一次 setIgnoreMouseEvents 都会让 Windows 重算一次光标
        //   （WM_SETCURSOR → 重建光标），连发就等于连闪。
        //
        // 【根因二：判定框边缘抖动】
        //   她有空闲动作（呼吸/轻微摆动），判定框会跟着动几像素；
        //   指针停在边缘时每帧都可能"进/出"翻转 → 高频闪烁。
        //
        // 【根因三：mouseout 不改内部状态】
        //   旧代码 mouseout 只发 IPC、不改 _penetrationOn，
        //   于是内部状态和真实状态脱钩（后续 on===flag 直接 return，
        //   再也关不掉穿透），只能靠别的路径歪打正着救回来。
        //
        // 【修法】所有路径走同一个 _setPenetration，并且：
        //   · 迟滞：进用原矩形，出用放大 10px 的矩形 → 边缘不再抖
        //   · 去重：状态没变就一个字节都不发
        //   · 限频：只给"关穿透"120ms（进 / 拖动必须立刻，否则事件被吞）
        // ==========================================================
        const HIT_EXIT_PAD = 10;      // 出去要比进来多走 10px，形成死区
        const PEN_MIN_GAP_MS = 120;   // 两次切换的最小间隔
        let _penetrationOn = false;
        let _penLastAt = 0;
        let _penSwitches = 0;         // 诊断用：累计真实切换次数
        let _penTimer = null;         // 限频期间的"合并执行"定时器
        let _penPending = null;       // 限频期间攒下的最新意图

        // 是否命中（带迟滞）。已在她身上时判定框放大 10px，避免边缘翻转。
        const _hitWithHysteresis = (winX, winY) => {
            if (!_penetrationOn) return this._hitModel(winX, winY);
            const pad = HIT_EXIT_PAD;
            const x0 = this.interactionX - pad;
            const y0 = this.interactionY - pad;
            const x1 = this.interactionX + this.interactionWidth + pad;
            const y1 = this.interactionY + this.interactionHeight + pad;
            return winX >= x0 && winX <= x1 && winY >= y0 && winY <= y1;
        };

        // 真正发 IPC（带去重）。只在状态确实变了才发。
        const _applyNow = (on) => {
            if (on === _penetrationOn) return false;
            _penetrationOn = on;
            _penLastAt = Date.now();
            _penSwitches++;
            try { window.__penSwitchCount = _penSwitches; } catch (e) { /* 忽略 */ }
            if (on) {
                ipcRenderer.send('set-ignore-mouse-events', { ignore: false });
            } else {
                ipcRenderer.send('set-ignore-mouse-events', {
                    ignore: true,
                    options: { forward: true }
                });
            }
            return true;
        };

        const _setPenetration = (on, why) => {
            if (on === _penetrationOn) return false;
            // 拖动中只允许"上"，不允许"下"（否则拖动会被吃掉）
            if (!on && this.isDragging) { _penPending = null; return false; }
            const wait = PEN_MIN_GAP_MS - (Date.now() - _penLastAt);
            // 进（ignore:false）必须立刻生效 —— 它决定 mousedown / wheel 能不能
            // 到达页面；限频只给"出"（那才是光标闪烁的来源）。否则刚移上去就
            // 点击的那一帧会被窗口吞掉，表现就是"拖不动 / 滚轮没反应"。
            if (wait > 0 && !on && !this.isDragging) {
                // 【限频 + 合并】不能简单 return —— 那样"进入后立刻点击"会丢事件
                // （穿透没关掉 → mousedown 落在桌面上）。这里把最新意图攒下来，
                // 到期执行一次，既不多发 IPC，也保证最终状态一定正确。
                _penPending = on;
                if (!_penTimer) {
                    _penTimer = setTimeout(() => {
                        _penTimer = null;
                        const want = _penPending;
                        _penPending = null;
                        if (want !== null) _applyNow(want);
                    }, wait);
                }
                return false;
            }
            _penPending = null;
            return _applyNow(on);
        };

        this._setPenetration = _setPenetration;

        window.addEventListener('mousemove', (e) => {
            // 记住真实指针坐标：拖动收尾 / 自愈巡检都用它，
            // 不再依赖 PIXI interaction.mouse.global（甩出窗口后它是陈旧值）。
            this._lastMouseAt = Date.now();
            this._lastPointerPos = { x: e.clientX, y: e.clientY };
            // 拖动中不切换穿透，否则会把鼠标事件吃掉、拖动中断
            if (this.isDragging) return;
            _setPenetration(_hitWithHysteresis(e.clientX, e.clientY), 'mousemove');
        });

        // PIXI 的 mouseover/mouseout 只作为"确认信号"，不再各自发 IPC。
        // 它们能触发的场景 window.mousemove 一定已经处理过；这里只补一个
        // 兜底（比如窗口刚从后台回来、指针没动但焦点变了）。
        this.model.on('mouseover', () => {
            if (this.model.containsPoint(this.app.renderer.plugins.interaction.mouse.global)) {
                _setPenetration(true, 'mouseover');
            }
        });

        this.model.on('mouseout', () => {
            // 注意：这里【必须】把状态一起改掉（旧代码只发 IPC 不改状态，
            // 导致内部以为还在她身上，之后再也关不掉穿透）。
            _setPenetration(false, 'mouseout');
        });

        // ==========================================================
        // 【2026-11-29 五次修 —— "2D 模型拖不动、滚轮也缩不了"】
        //
        // 这两个症状其实是【同一个前提失效】：鼠标事件根本进不了这个页面。
        //   桌宠窗口默认 setIgnoreMouseEvents(true, { forward: true })，
        //   穿透状态下只有 mousemove 会被转发；mousedown / wheel 都要靠
        //   【关掉穿透】之后才能到达。而关穿透的唯一入口是 window.mousemove
        //   里的命中判定。
        //
        //   于是只要有一次失手，就会永久停摆：
        //     · 拖动途中 mouseup 丢了（指针甩出窗口 / 划过别的窗口 /
        //       焦点被抢）→ this.isDragging 卡在 true
        //     → window.mousemove 里 `if (this.isDragging) return` 直接短路
        //     → 再也不切穿透 → 拖不动、也永远收不到 wheel。
        //
        // 三道保险：
        //   ① ① window 层 pointer 拖拽 + setPointerCapture：
        //      拖动一旦开始就抓住指针，甩出窗口/划过别的窗口都还能收到
        //      move/up（PIXI 的 mousemove 做不到，它依赖画布命中）。
        //   ② 收尾口子开够：pointerup / pointercancel / window blur /
        //      document mouseup（capture 阶段）都会结束拖动。
        //   ③ 穿透自愈巡检：每 600ms 比一次"实际命中 vs 当前穿透状态"，
        //      不一致就纠正 —— 丢了的事件最多影响 0.6 秒，不会永久卡死。
        // ==========================================================
        const _canvasEl = () => document.getElementById('canvas') || this.app.view;
        this._dragStartedAt = 0;

        const _dragEndClean = (why) => {
            if (!this.isDragging) return;
            this.isDragging = false;
            this._dragEndedAt = Date.now();
            const p = this._lastPointerPos
                || this.app.renderer.plugins.interaction.mouse.global;
            _setPenetration(_hitWithHysteresis(p.x, p.y), 'dragend:' + (why || ''));
        };
        this._dragEndClean = _dragEndClean;

        window.addEventListener('pointerdown', (e) => {
            if (e.button !== 0 || this.isDragging) return;
            // 别抢 DOM 控件（输入框、按钮、下拉）
            const tg = e.target;
            if (tg && /^(INPUT|TEXTAREA|BUTTON|SELECT|A)$/.test(tg.tagName || '')) return;
            if (!this._hitModel(e.clientX, e.clientY)) return;
            this._lastPointerPos = { x: e.clientX, y: e.clientY };
            try { _canvasEl().setPointerCapture(e.pointerId); } catch (err) { /* 忽略 */ }
            this.isDragging = true;
            this.dragOffset.x = e.clientX - this.model.x;
            this.dragOffset.y = e.clientY - this.model.y;
            this._userPinned = true;
            this._dragStartedAt = Date.now();
            if (this._riseRAF) {
                cancelAnimationFrame(this._riseRAF);
                this._riseRAF = null;
                this.model.alpha = 1;
            }
            ipcRenderer.send('set-ignore-mouse-events', { ignore: false });
        });

        window.addEventListener('pointermove', (e) => {
            if (!this.isDragging) return;
            this._lastPointerMoveAt = Date.now();
            this._lastPointerPos = { x: e.clientX, y: e.clientY };
            const nx = e.clientX - this.dragOffset.x;
            const ny = e.clientY - this.dragOffset.y;
            this.model.position.set(nx, ny);
            this._restY = ny;                 // resize / 再次入场不要被拽回老地方
            this.updateInteractionArea();
        });

        window.addEventListener('pointerup', () => _dragEndClean('pointerup'));
        window.addEventListener('pointercancel', () => _dragEndClean('pointercancel'));
        window.addEventListener('blur', () => _dragEndClean('blur'));
        // capture 阶段挂在 document 上：即使事件被某个元素吞掉也能收到
        document.addEventListener('mouseup', () => _dragEndClean('mouseup'), true);
        document.addEventListener('visibilitychange', () => {
            if (document.hidden) _dragEndClean('hidden');
        });

        // 看门狗：正常人不会按住 20 秒不松手。卡死时强制收尾。
        this._dragWatchdog = setInterval(() => {
            if (!this.isDragging) return;
            if (Date.now() - (this._dragStartedAt || 0) > 20000) {
                this._logEmotion('拖动 20s 未收到松手事件 → 强制收尾（防穿透卡死）');
                _dragEndClean('watchdog');
            }
        }, 2000);

        // 穿透自愈巡检：只在"最近 1 秒内确实收到过 mousemove"时判定，
        // 否则 PIXI 里的鼠标坐标是陈旧的，会拿旧位置来回纠正 → 反而抖。
        this._penHealTimer = setInterval(() => {
            if (this.isDragging) return;
            if (Date.now() - (this._lastMouseAt || this._lastPointerMoveAt || 0) > 1000) return;
            const p = this._lastPointerPos
                || this.app.renderer.plugins.interaction.mouse.global;
            // 这里也必须带迟滞，否则指针停在判定框外 10px 内时，
            // 自愈会和 mousemove 的迟滞判定打架，光标又开始闪。
            const hit = _hitWithHysteresis(p.x, p.y);
            if (hit !== _penetrationOn) _setPenetration(hit, 'self-heal');
        }, 600);

        // 鼠标点击事件
        //
        // ==========================================================
        // 【2026-11-15 升级 C7 —— 摸头 / 双击】
        // 以前点哪儿都是同一个 TapBody，人物没有"被摸头"的反应。
        // 现在按位置分两种：
        //   · 点【头部】= 摸头：轻动作 + 随机害羞/开心表情（表情由 TTS 之外
        //     的入口驱动，跟她说话时那套表情回落逻辑共用）；
        //   · 点【身上】= 原来的 TapBody，行为不变。
        // 另外：350ms 内点两下 = 双击 → 把聊天房拉到前台（她"抬头找你说话"）。
        // ==========================================================
        let _lastClickAt = 0;
        this.model.on('click', (e) => {
            if (!this.model.containsPoint(this.app.renderer.plugins.interaction.mouse.global)
                || !this.model.internalModel) return;
            const point = e && e.data && e.data.global
                ? e.data.global
                : this.app.renderer.plugins.interaction.mouse.global;

            // 双击判定要在"普通点击"之前，否则第一下已经播了 TapBody
            const now = Date.now();
            if (now - _lastClickAt < 350) {
                _lastClickAt = 0;
                try { ipcRenderer.send('room-focus'); } catch (err) { /* 忽略 */ }
                this._logEmotion('双击 → 拉聊天房到前台');
                return;
            }
            _lastClickAt = now;

            const head = this._isHeadHit(point.x, point.y);
            try {
                if (head) {
                    // 摸头：轻动作 + 表情（用现成的表情管线，3 秒后自然回落）
                    this.model.motion('TapBody', 0, 3);
                    this._scheduleIdleRestore('TapBody');
                    const _pool = ['blush', 'happy', 'shy', 'gentle_smile'];
                    const _pick = _pool[Math.floor(Math.random() * _pool.length)];
                    this.applyEmotion(_pick);
                    this._headPats = (this._headPats || 0) + 1;
                    this._logEmotion(`摸头(第 ${this._headPats} 次) → ${_pick}`);
                    // 交给上层做音效（app.js 可选接；没接也不影响）
                    if (typeof this.onHeadPat === 'function') {
                        try { this.onHeadPat(this._headPats, _pick); } catch (err) { /* 忽略 */ }
                    }
                } else {
                    // 【踩过的坑】这里原来写 motion("Tap")，但 model3.json 注册的组名是
                    // "TapBody"，而 startRandomMotion 找不到该组会直接 return false
                    // → 点击其实一直没有动作。
                    // 另外原来没传 priority，会走 undefined 优先级，行为不可预期。
                    // TapBody(m04) 同样是 Loop=true，播完不会自己停，所以也要排恢复。
                    this.model.motion('TapBody', 0, 3);   // FORCE（原 NORMAL(2) 在情绪动作期间被 reserve 拒）
                    this._scheduleIdleRestore('TapBody');
                }
                // 模型没有表情文件(Expressions)，expression() 无效，不再调用
            } catch (err) { /* 忽略 */ }
        });

        // 鼠标滚轮事件（缩放功能）
        //
        // ==========================================================
        // 【本轮重写 —— 缩放的正确做法：绕【锚点】缩放，不重新贴角】
        // 旧写法的问题：每次缩放后都调 layoutToCorner()，
        // 于是【她会被强行拉回右下角】，覆盖掉你刚拖好的位置 ——
        // 表现出来就是"缩放一下位置就跳了/偏移了"。
        //
        // 【正确逻辑】
        //   缩放 = 只改 scale，【不动 model.x/y】。
        //   PIXI 的 x/y 是锚点位置，模型是以它为中心按 scale 放大的，
        //   所以不碰x/y 的话，放大/缩小天然就是"以她现在的位置为中心呼吸"。
        //   只有当用户【从没拖过】（!_userPinned）才重新贴角，
        //   保证她依然在右下角。
        // ==========================================================
        // 【本轮对齐 _ref/ 原版的中心补偿】
        // 原版在缩放后做了这件事，我没做：
        //     oldWidth = model.width / scaleChange
        //     deltaWidth = model.width - oldWidth
        //     model.x -= deltaWidth / 2
        //     model.y -= deltaHeight / 2
        // 【为什么必须有】model.x/y 是【锚点】，模型绕它缩放。
        // 如果锚点固定在"可见区域左上角"，放大时人物会朝右下角"长"出去，
        // 视觉上就是【缩放时位置偏移】。减去一半的增量 = 让【人物中心】保持不动。
        // 我前几轮只改 scale、没做这个补偿，于是放大时人物明显漂移。
        const zoomBy = (factor) => {
            const cur = this.model.scale.x;
            const next = cur * factor;
            const base = this._baseScale || cur;
            // 上下限相对【初始缩放】算，不能相对当前值 —— 否则每滚一次
            // 就重新收缩一次，永远缩不回去也放不大。
            if (next < base * 0.3 || next > base * 3.0) return;

            const oldW = this.model.width || 1;
            const oldH = this.model.height || 1;
            this.model.scale.set(next);
            // 缩放后的新尺寸 - 旧尺寸 = 增量
            const newW = this.model.width || 1;
            const newH = this.model.height || 1;
            // 锚点各退一半增量 → 人物中心保持不动（与原版一致）
            this.model.x -= (newW - oldW) / 2;
            this.model.y -= (newH - oldH) / 2;

            // 从没手动拖过 → 保持贴右下角；拖过了 → 留在原地别动
            if (!this._userPinned) this.layoutToCorner();
            this.updateInteractionArea();
        };

        window.addEventListener('wheel', (e) => {
            e.preventDefault();
            // 判定命中用 1.1 的步进；没命中也允许缩放（这个窗口里只有她），
            // 但步进小一点，免得误滚时一下放太大。
            if (this._hitModel(e.clientX, e.clientY)) {
                zoomBy(e.deltaY > 0 ? 0.9 : 1.1);
            } else {
                zoomBy(e.deltaY > 0 ? 0.95 : 1.05);
            }
        }, { passive: false });

    // 窗口大小改变事件
    //
    // 【本轮配合 app.js 的 resolution + autoDensity】
    // autoDensity 生效时，renderer.resize(w, h) 传【CSS 像素】即可：
    // renderer 内部会 × resolution 得到后备缓冲尺寸，
    // 并把 canvas 的 CSS 尺寸也同步成 w×h。
    // 【不要再乘任何倍率】之前这里乘 _canvasRatio，是因为当时 app.js
    // 用 `width: innerWidth * RENDER_SCALE` 造画布（画布真的比窗口大）；
    // 换成 resolution 之后画布 CSS 尺寸 == 窗口尺寸，倍率不再需要。
    window.addEventListener('resize', () => {
        if (!this.app || !this.app.renderer) return;
        const w = window.innerWidth, h = window.innerHeight;

        // 【为什么必须先判尺寸是否真变】
        // Electron 的无边框透明窗口会频繁触发 resize，很多时候宽高根本没变。
        // 原来每次都无条件 layoutToCorner() → 用户刚拖好的位置被瞬间拽回右下角。
        const changed = (w !== this._lastWin.w || h !== this._lastWin.h);
        this._lastWin = { w, h };

        this.app.renderer.resize(w, h);
        this.app.stage.position.set(w / 2, h / 2);
        this.app.stage.pivot.set(w / 2, h / 2);

        // 只有【尺寸真的变了】且【没在拖动】且【用户没手动摆过位置】才重新贴角
        if (this.model && changed && !this.isDragging && !this._userPinned) {
            this.layoutToCorner();
        }
        this.updateInteractionArea();
    });
    }

    // 命中判定。
    //
    // 【坐标系 —— 本轮起统一为窗口坐标】
    // app.js 已恢复原版写法 stage.position.set(window.innerWidth/2, ...)，
    // 于是 model.x/y 就是【窗口 CSS 像素】，与 mouse/wheel 的 clientX/clientY
    // 完全同一坐标系，【不需要任何换算】（_coordScale 恒为 1）。
    // 【历史 —— 绕了四轮的弯路，留作教训】
    // 我曾把 app.js 改成 renderer.width/2，让 model.x/y 变成画布物理像素，
    // 与 CSS 像素差 RENDER_SCALE 倍 → 判定框整体偏出去 → 拖不动 + 缩不了。
    // 之后我连续做错了四个"修正"：改判定框比例(60%/92%)、改用 getBounds、
    // 加 _coordScale 换算、给 resize 乘倍率 —— 全是在错误前提上打补丁。
    // 真相在原版压缩包 _ref/js/model-interaction.js 里一行就写着。
    // 【教训】当同一个问题反复出现，说明前提假设错了，别继续加补丁，去找参照物。
    //
    // 【C7】这个点是不是落在"头上"（给摸头用）。
    //
    // 【为什么不用 Live2D 的 HitAreas】查过 2D/Hiyori.model3.json：
    // 只注册了一个 HitArea（"Body"），没有 Head 区域 —— 模型作者没做。
    // 所以用判定框的上部做一个近似：横向中间 44%、纵向最上面 34%。
    // 判据只影响"点一下是摸头还是拍身体"，误差不可怕；可怕的是判到人物
    // 外面去（那会把桌面点击吃掉），所以必须先过 _hitRaw。
    _isHeadHit(gx, gy) {
        if (!this._hitRaw(gx, gy)) return false;
        const w = this.interactionWidth || 0;
        const h = this.interactionHeight || 0;
        if (w <= 0 || h <= 0) return false;
        const x0 = this.interactionX + w * 0.28;
        const x1 = this.interactionX + w * 0.72;
        const y1 = this.interactionY + h * 0.34;
        return gx >= x0 && gx <= x1 && gy >= this.interactionY && gy <= y1;
    }

    // 【兜底】人物永远贴在右下角（layoutToCorner），把这一片也算作指着人物。
    // 模型加载中/尺寸变化时判定框可能偏出去，有这层兜底，
    // "明明在右下角却拖不动"就不会发生。
    _hitRaw(gx, gy) {
        if (gx >= this.interactionX &&
            gx <= this.interactionX + this.interactionWidth &&
            gy >= this.interactionY &&
            gy <= this.interactionY + this.interactionHeight) {
            return true;
        }
        // 【2026-11-15 升级 B11 —— 兜底区域不能吃桌面点击】
        // 旧兜底：`gx >= W*0.60 && gy >= H*0.50` 一律算命中 →
        //   右下 40%×50% 的鼠标穿透被永久关掉，那片区域的桌面图标、
        //   任务栏、别的窗口全都点不动（用户体感"右下角失灵"）。
        // 现在只在【模型已经在、但判定框还没算出来】这一瞬兜底，
        // 并且范围收紧到人物真正贴角的那一小块。
        const W = window.innerWidth, H = window.innerHeight;
        if (!this.model) return false;
        if (this.interactionWidth > 0 && this.interactionHeight > 0) return false;
        return (gx >= W * 0.66 && gy >= H * 0.56);
    }

    // window 事件的鼠标坐标 → PIXI 全局坐标。
    // 【现在两者同系，直接传即可】
    _hitModel(x, y) {
        return this._hitRaw(x, y);
    }

    // 设置嘴部动画（说话时由 tts-processor 的 analyser 每帧调用）。
    //
    // 【2026-10-16 修复 —— "她说话时口型不会改变"的根因与解法】
    //
    // 【根因】pixi-live2d-display 的渲染流程（cubism4.es.js）：
    //   Live2DModel._render(renderer) {
    //       this.internalModel.update(deltaTime, elapsedTime);  // ← :4970
    //       this.internalModel.updateTransform(...);
    //       this.internalModel.draw(renderer.gl);               // ← 画！
    //   }
    // 而 internalModel.update → motionManager.update() 会把【正在播放的
    // motion 的曲线】应用到参数上。Hiyori 的 10 个 motion 文件里有 9 个
    // 动画了 ParamMouthOpenY（情绪动作播放期间尤其明显）。
    // 也就是说：motion 曲线是在【渲染调用内部、draw 之前】应用的。
    // 旧代码在独立 rAF 里 setParameterValueById —— 写在渲染之外，
    // 下一帧渲染时 motion 曲线重新覆盖 → 我们的值永远画不进去。
    // 表面现象：她说话时嘴完全不动（或只跟着 motion 自己的曲线动）。
    //
    // 【解法】把写入移到渲染管线内部：包装 internalModel.update，
    // 原 update 跑完（曲线已应用）立刻写我们的值，紧接着就是
    // updateTransform + draw —— 这一帧画出去的就是我们的值。
    // 这也是唯一可靠的位置：ticker 回调、独立 rAF 都在渲染之外，
    // 都躲不过"下一次渲染被曲线覆盖"。
    //
    // 【为什么有 400ms 新鲜期】不说话时把嘴还给 motion：情绪动作
    // （Cheer/Think 等）自带嘴型曲线，被我们的旧值（比如闭合的 0）
    // 一直摁住的话，动作表情会缺一块。说话时 tts-processor 每帧喂值，
    // 新鲜期不断续；说完 400ms 后放手，motion 曲线恢复主导。
    setMouthOpenY(v) {
        if (!this.model) return;
        // 夹到 0~1：ParamMouthOpenY 的合法范围（旧代码夹到 3.0，
        // 那是另一个参数的范围，Live2D 的 MouthOpenY 超过 1 无意义）。
        this._mouthValue = Math.max(0, Math.min(1.0, +v || 0));
        this._mouthUntil = this._now() + 400;
        // 兜底直写一份：hook 还没装上（模型刚加载、还没渲染过）时
        // 也尽量生效；hook 装上后真正每帧生效的是 _applyLiveParams。
        this._setEmotionParam('ParamMouthOpenY', this._mouthValue);
    }

    // 统一时基：测试里可以替换 performance.now 来验证新鲜期逻辑
    _now() {
        return (typeof performance !== 'undefined' && performance.now) ? performance.now() : Date.now();
    }

    // 作用：把"每帧参数写入"挂进 Live2D 渲染管线。
    // 【位置为什么是这里】见 setMouthOpenY 的长注释：motion 曲线在
    // _render 内部、draw 之前应用，只有在 internalModel.update 之后、
    // draw 之前写入，值才会被画出去。包装 update 是最小侵入点——
    // 不改库、不抢 ticker 顺序、不管谁调用 update 都生效。
    _installLiveParamHook() {
        const im = this.model && this.model.internalModel;
        if (!im || typeof im.update !== 'function' || im._neuroLiveHook) {
            // 【诊断】嘴不动的排查钩子：hook 没装上时值写不进渲染管线
            if (!this._hookLog) {
                this._hookLog = true;
                console.log('[mouth] LiveParam hook 未安装: internalModel=',
                    !!im, 'update=', im && typeof im.update,
                    '已装过=', !!(im && im._neuroLiveHook));
            }
            return;
        }
        if (!this._hookLog) {
            this._hookLog = true;
            console.log('[mouth] LiveParam hook 已安装（嘴型写入渲染管线）');
        }
        const orig = im.update.bind(im);
        im.update = (dt, now) => {
            orig(dt, now);
            try {
                this._applyLiveParams();
            } catch (e) {
                // 口型写入失败绝不能炸掉渲染 —— 但也不能完全静默
                if (!this._warnedLive) {
                    this._warnedLive = true;
                    console.warn('[口型] 写入失败:', e && (e.message || e));
                }
            }
        };
        im._neuroLiveHook = true;
    }

    // 渲染管线内每帧调用（紧跟 motion 曲线之后、draw 之前）。
    _applyLiveParams() {
        if (this._mouthValue === null || this._mouthValue === undefined) return;
        if (this._now() >= this._mouthUntil) return;   // 新鲜期已过 → 把嘴还给 motion
        this._setEmotionParam('ParamMouthOpenY', this._mouthValue);
    }

    // ---- 情绪词 → Live2D 表情（Hiyori 无表情文件，用参数驱动）----
    //
    // 【踩过的坑 / 参数名必须与模型完全一致】
    // 这个模型是【左右分开】的参数，之前写成ParamBrowY / ParamEyeSmile
    // （少了 L/R）在 model 里根本不存在，而 _setEmotionParam 里 try-catch
    // 把它静默吞掉了 —— 结果19 种情绪的眉毛和笑眼【全部无效】，
    // 只有嘴型/脸红在动，看起来就像"表情只有一半"。
    //
    // 已从 2D/motions/*.motion3.json 反查确认，模型里真实存在的是：
    //   ParamBrowLY / ParamBrowRY左右眉毛高低
    //   ParamBrowLAngle / ParamBrowRAngle   眉毛角度（ angry/ worried 主要靠它）
    //   ParamBrowLForm  / ParamBrowRForm    眉毛形状（ 平眉/ 皱眉）
    //   ParamEyeLSmile  / ParamEyeRSmile     笑眼
    //   ParamMouthForm 嘴型   ParamCheek 脸红
    // 下面全部用真实 id，且眉毛左右两侧一起设（否则会一只眉高一眉眉低）。
    _EMO_PARAMS = ALL_PARAM_IDS;

    // 情绪→参数。用 bL/bR/bA/bF 分别表示 browL/Y、browR/Y、browAngle、browForm，
    // 由_setEmotionParam 展开成左右两份（模型是分开的，写代码不用写两遍）。
    //
    // ★【2026-11-04】这份表【搬到 js/expression-map.js 了】——
    //   表情目录（表情长什么样 + 参数 + 动作组）现在只有一份，
    //   前后端共用同一套规范键，不会再出现"后端发了标签、前端不认识"。
    //   这里保留 _EMO_MAP / _EMO_MOTION 两个名字只是为了兼容旧调用方，
    //   实际内容从目录派生。
    get _EMO_MAP() {
        const out = {};
        for (const key of EXPRESSION_KEYS) {
            const e = EXPRESSIONS[key];
            out[key] = e.params || {};
        }
        return out;
    }

    // 情绪 → 肢体动作组（model3.json 里注册的 Motion 分组）。
    //
    // 【为什么需要它】这个模型没有表情文件(Expressions)，参数只能画出
    // 眉毛/嘴/脸红这类【局部】变化，缺少身体动作，于是情绪看起来"只动了一半"。
    // 模型实际带了 10 个 motion，之前只注册了 Idle 和 TapBody 两个，
    // 剩下 8 个（m02/m03/m05~m10）完全闲置 —— 现在按情绪分组接上。
    //
    // 分类依据：短促(1.6~2.1s) 适合活跃情绪，舒缓(4~6s) 适合温柔/低落；
    // 生气用幅度最大的 m06/m05 —— 生气本来就该"动静大"，不动反而显得假。
    // 强度主要仍由表情目录里的参数决定，motion 只是让情绪更"有身体"。
    get _EMO_MOTION() {
        const out = {};
        for (const key of EXPRESSION_KEYS) {
            out[key] = EXPRESSIONS[key].motion || 'Gentle';
        }
        return out;
    }

    // 同一个动作组短时间内不要重复播（情绪词可能连着出现好几个同类的）
    _MOTION_COOLDOWN_MS = 2600;

    // 情绪动作播放上限：到了就强制回到 Idle。
    //
    // 【为什么必须显式恢复】这个模型的每个 motion3.json 里 Meta.Loop 都是 true，
    // 而 pixi-live2d 在循环模式下 CubismMotion 不会置 finished（时间会 wrap 回绕），
    // 于是动作会一直重复播下去，不会自动回到待机。
    // 之前只注册 Idle/TapBody 时看不出来（Idle 本来就该循环），
    // 一旦把 m02~m10 接进情绪，就会出现"她做完生气动作后一直循环重复"。
    // 所以这里按情绪给一个播放时长上限，到点强制回 Idle。
    //
    // 【2026-12-12 对齐 V3 时长】→【同日换回 Hiyori，恢复 Hiyori m0x 时长】
    // Hiyori m0x 均为 Loop=true，不会自然结束，靠这里的上限强制回 Idle：
    //   m09=1.6s / m07=1.9s,m08=2.1s / m10=4.17s,m02=5.93s
    //   m03=4.2s / m06=5.37s,m05=8.57s / m04=4.43s
    // 上限取「播完整段就收」，生气/点击故意截短（利落、不占着不放）。
    _MOTION_MAX_MS = {
        Angry: 3200,    // 生气要利落，太长显得撒泼（m06 原长 5.37s，截断）
        Cheer: 2200,    // m07=1.9s / m08=2.1s，播完整正好
        Think: 1800,    // m09=1.6s
        Gentle: 4200,   // m10=4.17s / m02=5.93s，留够舒展时间
        Sad: 4400,      // m03=4.2s
        TapBody: 2600,  // m04=4.43s，点击反馈要短促，别占着不放
    };
    _MOTION_MAX_MS_DEFAULT = 3000;

    applyEmotion(name, opts) {
        if (!this.model) return;
        // 【本轮放宽】后端/前端给的情绪词先过一遍规范化：
        //   [cheerful] / happily / furious / 开心 … 都折到表情目录里的真实键上。
        // 原来是 `this._EMO_MAP[key] ? key : null` 的严格相等 ——
        // 差一个后缀整个表情就没了，用户观感就是"做不出表情"。
        const raw = String(name || '').toLowerCase();
        const key = normalizeEmotionKey(raw);
        this.emotion = key;
        // 【2026-11-21 微表情】opts.modifiers 显式指定；opts.signal 则用该情境的
        // 默认微表情组合。都没有 → 清空 modifier，表情参数原样输出（旧行为）。
        // 只碰表情状态，不动动作/TTS/文本任何逻辑。
        const signal = opts && opts.signal;
        const mods = (opts && opts.modifiers) || microForSignal(signal);
        this._exprModifiers = (mods && (!Array.isArray(mods) || mods.length)) ? mods : null;
        if (opts && typeof opts.modifierWeight === 'number' && isFinite(opts.modifierWeight)) {
            this._exprModifierWeight = Math.min(1, Math.max(0, opts.modifierWeight));
        }
        const expr = key ? getExpression(key) : null;
        // 【诊断】打这一行就能看出是"情绪不认识"还是"动作组映射缺失"
        this._logEmotion(`applyEmotion(${raw}) `
            + `→规范键=${key || '★无'} `
            + `表情="${(expr && expr.face) || '★无'}" `
            + `参数数=${expr ? Object.keys(expr.params || {}).length : 0} `
            + `动作组=${(key && this._EMO_MOTION[key]) || '★无(将回退)'}`);
        this._applyEmotionNow();
        // 【本轮重构 —— 表情与动作解耦】
        // 表情（脸）永远做；动作改为【概率性 + 不重复 + 偶尔错配】，
        // 由 js/motion-policy.js 的 planMotion 决定。详见 _decideMotion。
        this._decideMotion(key || 'neutral', opts || {});
        // 【表情回落】目录里每个表情都带一个 hold（保持多久），
        // 到点自动回中性 —— 否则上一次的表情会一直挂在她脸上，
        // 下一句话的表情就"贴不上去了"（用户看到的"表情永远是那一个"）。
        this._scheduleExpressionHold(key);
    }

    // 【2026-11-21】设置/清除微表情叠加（只改脸，不触发动作或 TTS）。
    // modifiers: 微表情键数组 / 单个键 / 字段增量对象；传 null 清空。
    setExpressionModifiers(modifiers, weight) {
        this._exprModifiers = (modifiers && (!Array.isArray(modifiers) || modifiers.length))
            ? modifiers : null;
        if (typeof weight === 'number' && isFinite(weight)) {
            this._exprModifierWeight = Math.min(1, Math.max(0, weight));
        }
        this._applyEmotionNow();
    }

    // 作用：按"表情→动作"的解耦策略决定要不要播动作、播哪个组。
    //   · 表情（脸）已经在 _applyEmotionNow 里写好了，这里只管身体动作；
    //   · 同一情绪连续出现 → 不再重摇（避免一句话里动作刷屏）；
    //   · 中性 → 不加动作；
    //   · 否则按 MOTION_BIAS 掷骰：不中=只做脸不做动作；
    //     中=默认播配套组，ACCIDENT_P 概率故意换成随机组（错配惊喜）。
    // opts.rng：可注入随机源（单测用），默认 Math.random。
    _decideMotion(key, opts) {
        const rng = (typeof opts.rng === 'function') ? opts.rng : Math.random;
        const mm = this.model && this.model.internalModel
            && this.model.internalModel.motionManager;
        const defs = mm && mm.definitions;
        const avail = [];
        if (defs) {
            for (const g of Object.keys(defs)) {
                if (g !== 'Idle' && Array.isArray(defs[g]) && defs[g].length) avail.push(g);
            }
        }
        const plan = planMotion(key, {
            lastKey: this._lastMotionEmotionKey || null,
            canonicalGroup: (key && this._EMO_MOTION[key]) || null,
            availableGroups: avail,
            rng,
        });
        // 情绪切换过才更新"上次决定动作的情绪"，避免同一情绪反复掷骰
        if (plan.changed) this._lastMotionEmotionKey = key;
        if (plan.play && plan.group) {
            this._playMotionGroup(plan.group, 'emo:' + key, { emotionKey: key });
        }
        return plan;
    }

    // 作用：表情保持到时后自动回落到中性。
    _scheduleExpressionHold(key) {
        if (this._exprHoldTimer) { clearTimeout(this._exprHoldTimer); this._exprHoldTimer = null; }
        const expr = key ? getExpression(key) : null;
        if (!expr) return;
        const ms = expr.hold || 3000;
        this._exprHoldTimer = setTimeout(() => {
            this._exprHoldTimer = null;
            // 只在"还是这个表情"时才回落（中间换过别的表情就别动它）
            if (this.emotion !== key) return;
            this._logEmotion(`  · ${key} 保持 ${ms}ms 到 → 回落中性`);
            this.emotion = 'neutral';
            this._applyEmotionNow();
        }, ms);
    }

    // 情绪认不出来时的兜底：从模型【真实存在】的动作组里随机挑一个。
    // 【为什么不静默跳过】静默跳过的结果就是用户看到的"没动作"，
    // 而他无法区分是程序没跑还是判断错了。宁可动作不贴情绪，
    // 也要让她每次开口都有身体反应。
    _playFallbackMotion(raw) {
        const mm = this.model.internalModel && this.model.internalModel.motionManager;
        const g = pickFallbackGroup(mm && mm.definitions, null);
        if (!g) { this._logEmotion(`  · ${raw} 折不了且模型无可用组，跳过`); return; }
        this._logEmotion(`  · ${raw} 无对应组 → 回退播放 ${g}`);
        this._playMotionGroup(g, 'fallback');
    }

    // 情绪 → 播放对应 Motion 分组里的一个动作（组内轮换，不重样）。
    _playEmotionMotion(key) {
        const group = this._EMO_MOTION[key];
        // 【诊断】这里是最容易静默失败的地方：
        //   group 为空      → 该情绪没配动作组
        //   internalModel空→ 模型没加载完
        //   n === 0         → 组名在 model3.json 里不存在（motion() 会 return false）
        // 三种情况原来都是静默 return，所以"动作没播"完全看不出原因。
        if (!group) {
            this._logEmotion(`  · ${key} 无动作组映射 → 回退随机组`);
            return this._playFallbackMotion(key);
        }
        if (!this.model || !this.model.internalModel) {
            this._logEmotion(`  · ${key}/${group} 模型未就绪，跳过`);
            return;
        }
        // ================================================================
        // 【本轮修复 —— 这就是"表情动作一直不播"的根因】
        //
        // emotion.log 每一条都写着：
        //   ★ onEmotionCallback 抛错:
        //     Cannot read properties of undefined (reading 'motions')
        //
        // 【根因】我原来读的是 `internalModel.data.motions[group]`，
        // 而这个路径【根本不存在】。
        //
        // 【正确的路径 —— 来自库自己的实现】
        // node_modules/pixi-live2d-display/dist/cubism4.es.js:4884
        //     motion(group, index, priority) {
        //         return this.internalModel.motionManager
        //                    .startMotion(group, index, priority);
        //     }
        // 往上追 motionManager（:4139 setupMotions）：
        //     this.motionGroups[group] = []
        //     for (const g of Object.keys(this.definitions)) ...
        // 而 this.definitions = settings.motions（L5260）。
        //
        // 【所以正确写法是 motionManager.definitions[group]】
        // —— 我之前凭空写了个 .data.motions，属于【自造 API】。
        //
        // 【教训】用不存在的API 时，最直接的表现就是这类
        // "Cannot read properties of undefined"，而它抛在 try 里，
        // 于是整个 applyEmotion 中断 → 表情参数也没设上→ 动作也没播，
        // 表面看就是"功能完全没开"。
        // ================================================================
        const mm = this.model.internalModel.motionManager;
        const defs = mm && mm.definitions ? mm.definitions[group] : null;
        const n = defs && defs.length ? defs.length : 0;
        if (!n) {
            const allGroups = (mm && mm.definitions) ? Object.keys(mm.definitions) : [];
            this._logEmotion(`  ★ ${group} 组不存在或为空 → 回退随机组。`
                + `模型实际有的组: [${allGroups.join(', ')}]`);
            return this._playFallbackMotion(key + '/' + group);
        }
        this._playMotionGroup(group, key);
    }

    // 真正播放一个动作组（冷却检查 → 组内轮换 → NORMAL 优先级 → 到点回 Idle）。
    //   why: 仅用于日志（情绪键 / 'fallback' / 'fidget'）
    //   opts: { cooldownMs, maxMs } —— 小动作用更短的冷却与时长
    _playMotionGroup(group, why, opts = {}) {
        if (!group) return;
        if (!this.model || !this.model.internalModel) {
            this._logEmotion(`  · ${why}/${group} 模型未就绪，跳过`);
            return;
        }
        const now = Date.now();
        const cooldown = (opts.cooldownMs != null) ? opts.cooldownMs : this._MOTION_COOLDOWN_MS;
        if (this._lastMotion && this._lastMotion.group === group
            && now - this._lastMotion.at < cooldown) {
            this._logEmotion(`  · ${group} 冷却中(${cooldown}ms)，跳过`);
            return;   // 冷却中，避免同一动作反复叠加
        }
        const mm = this.model.internalModel.motionManager;
        const defs = mm && mm.definitions ? mm.definitions[group] : null;
        const n = defs && defs.length ? defs.length : 0;
        if (!n) {
            this._logEmotion(`  ★ ${group} 组不存在或为空（回退链末端），跳过`);
            return;
        }
        // 同组内轮换，不连着播同一个
        const idx = (this._lastMotion && this._lastMotion.group === group)
            ? (this._lastMotion.idx + 1) % n
            : Math.floor(Math.random() * n);
        try {
            // priority=3 (FORCE)：
            // 【为什么必须是 FORCE 而不是 NORMAL(2)】—— 这是"动作看着不播"的第二个根因。
            // 库的 MotionState.reserve() 有两条硬规则（cubism4.es.js:3953）：
            //   ① group===currentGroup && index===currentIndex → 直接拒绝（同一个动作已在播）
            //   ② priority < 3 时：priority <= currentPriority → 拒绝
            // 也就是说【NORMAL(2) 打断不了另一个 NORMAL(2)】。
            // 而情绪动作全部用 NORMAL → 上一段情绪动作还在播（模型的 motion
            // Meta.Loop=true，播完不会停）→ 下一段情绪动作【一律被拒】。
            // 现场日志就是这么写的：
            //   → 已播放 Gentle[0] (共2个)
            //   ★ motion(Gentle[1]) 返回 false   ← 组名对、文件也对，就是被 reserve 拒了
            // FORCE(3) 才能保证"每次情绪变化都真的动起来"。
            //
            // 【IDLE(1) 更不能用】reserve() 对 IDLE 有硬性限制：
            // 只要 currentPriority !== 0（即已有任何动作在播），IDLE 动作就【直接被拒绝】。
            //
            // 【为什么以前没发现】不 await 时 promise 被丢弃、异常变成
            // unhandledrejection，于是"被拒绝"这件事在控制台完全看不见。
            // 【必须 await 这个 promise】库的实现（:4187）是 async 的：
            // 先 await loadMotion(...) 把 .motion3.json 读进来，才真正 state.start()。
            // 不 await 的话 promise 被丢弃、异常变成 unhandledrejection，
            // "被拒绝 / 加载失败"这件事在控制台完全看不见。
            const p = this.model.motion(group, idx, 3);
            // 标记「动作新鲜期」：期间表情让位，不再把动作自带的脸/头曲线钉死
            const maxMs = (opts.maxMs != null) ? opts.maxMs
                : (this._MOTION_MAX_MS[group] || this._MOTION_MAX_MS_DEFAULT);
            this._motionFreshUntil = Date.now() + maxMs;
            this._motionFreshGroup = group;
            if (p && typeof p.then === 'function') {
                p.then((ok) => {
                    if (ok === false) {
                        this._logEmotion(`  ★ motion(${group}[${idx}]) 返回 false`
                            + `（组名对但文件加载失败？看后端/控制台的 loadMotion 报错）`);
                        return;
                    }
                    this._logEmotion(`  → 已播放 ${group}[${idx}] (共${n}个) [${why}]`);
                }).catch((e) => {
                    this._logEmotion(`  ★ motion(${group}[${idx}]) 异步失败:`
                        + `${e && (e.message || e)}`);
                });
            } else {
                this._logEmotion(`  → 已调用 motion(${group}[${idx}]) (共${n}个) [${why}]`);
            }
            this._lastMotion = { group, idx, at: now };
            this._scheduleIdleRestore(group, opts.maxMs);
        } catch (e) {
            // 分组名写错 / 该组为空时不要打断对话，但必须留痕
            this._logEmotion(`  ★ motion(${group}) 同步抛错: ${e && e.message}`);
        }
    }

    // ==========================================================
    // 【本轮新增 —— 空闲小动作（fidget）】
    // 用户原话：「表情以及动作定义再宽松一点，目前看起来似乎是不容易
    // 触发这些」。情绪动作只在【她开口】时播，静置时她是定格画。
    // 真人没人理的时候也会挠头、张望、哼歌 —— 所以加一个低频定时器：
    // 每 18~42 秒检查一次，满足条件就播一个短动作。
    // 【三道闸】① 她在说话时不播（setSpeakingChecker，app.js 挂 ttsProcessor.isPlaying）
    //           ② 最近 6s 内播过动作就不播（避免和情绪动作叠加变抽搐）
    //           ③ 只用很短的动作时长（2.6s）+ 独立冷却（4s）
    // 【为什么用 pickFallbackGroup】小动作没有"正确组"之说，
    // 从模型真实存在的组里随机挑一个非 Idle 的就行。
    // ==========================================================
    setSpeakingChecker(fn) {
        this._speakingChecker = (typeof fn === 'function') ? fn : null;
    }

    scheduleIdleFidget() {
        if (this._fidgetTimer) clearTimeout(this._fidgetTimer);
        // 18s ~ 42s 随机：固定周期像钟摆，随机才像人
        const delay = 18000 + Math.random() * 24000;
        this._fidgetTimer = setTimeout(() => {
            this._fidgetTimer = null;
            try { this._maybeFidget(); } catch (e) { /* 不影响主循环 */ }
            this.scheduleIdleFidget();
        }, delay);
    }

    _maybeFidget() {
        if (!this.model || !this.model.internalModel) return;
        if (this._speakingChecker && this._speakingChecker()) return;   // 她在说，不抢
        const now = Date.now();
        if (this._lastMotion && now - this._lastMotion.at < 6000) return;
        const mm = this.model.internalModel.motionManager;
        const g = pickFallbackGroup(mm && mm.definitions,
            this._lastMotion && this._lastMotion.group);
        if (!g) return;
        this._logEmotion(`[fidget] 空闲小动作 → ${g}`);
        this._playMotionGroup(g, 'fidget', { cooldownMs: 4000, maxMs: 2600 });
    }

    // 动作播到上限时长后强制回到 Idle（见 _MOTION_MAX_MS 的说明）。
    // maxMsOverride：小动作（fidget）传更短时长，避免一个张望占太久。
    _scheduleIdleRestore(group, maxMsOverride) {
        if (this._idleRestoreTimer) clearTimeout(this._idleRestoreTimer);
        const ms = (maxMsOverride != null) ? maxMsOverride
            : (this._MOTION_MAX_MS[group] || this._MOTION_MAX_MS_DEFAULT);
        this._idleRestoreTimer = setTimeout(() => {
            this._idleRestoreTimer = null;
            if (!this.model || !this.model.internalModel) return;
            try {
                // 用 FORCE(3) 而不是 IDLE(1)：
                // IDLE 优先级在"已有动作在播"时会被 reserve() 直接拒绝，
                // 那样就回不去待机了。FORCE 才能确保覆盖掉正在循环的动作。
                this.model.motion('Idle', 0, 3);
            } catch (e) { /* 忽略 */ }
        }, ms);
    }

    clearEmotion() {
        this.emotion = null;
        if (this._exprHoldTimer) { clearTimeout(this._exprHoldTimer); this._exprHoldTimer = null; }
        this._resetEmotionParams();
    }

    _applyEmotionNow() {
        // ★【2026-11-04】改成"按表情目录展开 → 写该表情定义的参数"。
        // 旧版只认 8 个字段（眉毛三项 + 笑眼 + 嘴型 + 脸红），
        // 所以【睁眼、视线、头俯仰、头歪斜、耸肩、身体转】全都写不了，
        // 目录里定义的 look_down（视线向下）/ starry_eyes（星星眼）
        // 这类表情就少了最关键的那两笔。
        const expr = this.emotion ? getExpression(this.emotion) : null;
        let flat = flattenParams(expr);
        // 【2026-11-21】微表情叠加：没有 modifier 时 flat 原样，行为与改动前一致。
        if (this._exprModifiers) {
            flat = blendExpressions(flat, this._exprModifiers,
                (typeof this._exprModifierWeight === 'number') ? this._exprModifierWeight : 0.45);
        }
        const prev = this._exprParams || {};
        // 【清掉上一个表情写过、这次不写的参数】
        // 只清"上次写过"的 —— 不能每次把所有参数都写 0：
        //   那样 neutral 会把她脸上的所有表情抹平（扑克脸），
        //   motion 自带的眉毛/眼神动画也会被压掉。
        for (const id of Object.keys(prev)) {
            if (!(id in flat)) this._setEmotionParam(id, 0);
        }
        for (const id of Object.keys(flat)) {
            this._setEmotionParam(id, flat[id]);
        }
        // 记住"本帧要写什么"，每帧重写时用（见 _installExpressionHook）
        this._exprParams = flat;
        // 目标版本号：可选平滑过渡用它检测"表情换了"（默认关闭时无副作用）
        this._exprTargetVersion = (this._exprTargetVersion || 0) + 1;
    }

    _resetEmotionParams() {
        for (const p of this._EMO_PARAMS) this._setEmotionParam(p, 0);
        this._exprParams = {};
    }

    // 作用：把「表情参数」挂进 Live2D 渲染管线，每帧写一次。
    //
    // ★★★ 这是"表情做不出来"的真正修法 ★★★
    //
    // 【为什么必须在渲染管线里写】
    // 实测（解析 2D/motions/*.motion3.json）：这个模型的 10 个 motion
    // 【每一个】都动画了全部表情参数 —— 眉毛、脸红、笑眼、嘴型、眼球、头角度，
    // 连待机动作 m01 都在动。连"画表情"这件事本身，都是被 motion 曲线顶掉的：
    //     pixi-live2d-display 的顺序（dist/cubism4.es.js:5416）：
    //         motionManager.update(coreModel)   ← motion 曲线写参数（绝对值）
    //         model.saveParameters()
    //         eyeBlink / focus / physics / pose
    //         model.update()                    ← 这一刻的参数才画出去
    //     在渲染之外调 setParameterValueById → 下一帧就被 motion 整个覆盖。
    //     这就是为什么以前"参数写了、表情没出来"：值从来没活到过被绘制的那一刻。
    //
    // 【为什么用 afterMotionUpdate 事件，而不是包 update()】
    // 包 update() 的话，我们的写入发生在 model.update()【之后】——
    // 那一帧已经画完了，只能影响下一帧；而下一帧 motion 又会把我们覆盖掉，
    // 于是对"motion 也在动的参数"（眉毛/头角度/脸红）永远无效。
    // afterMotionUpdate 恰好在【motion 曲线应用之后、model.update() 之前】，
    // 是唯一能保证"这一帧画出去的就是我们的表情"的位置。
    //
    // 【为什么写绝对值而不是叠加】
    // motion 用的是绝对值写入，下一帧会整个盖掉我们的叠加量；
    // 而对 motion 不管的参数（如 ParamCheek 若某个 motion 不带），
    // 叠加会逐帧累加（0 → 2 → 4 → 8）直接爆掉。
    // 所以：绝对值写入 + 每帧都写全量（没写的字段一律写 0），天然不累积。
    _installExpressionHook() {
        const im = this.model && this.model.internalModel;
        if (!im || typeof im.on !== 'function') {
            console.warn('[表情] afterMotionUpdate 钩子未安装：internalModel 不可用');
            return;
        }
        if (im._neuroExprHook) return;
        im.on('afterMotionUpdate', () => {
            try {
                this._applyExpressionParams();
                // ★【2026-11-05 修 —— "做表情的时候嘴皮子不动"】
                // 【症状】她不说话时嘴能动；一旦切到某个情绪表情（Cheer/Think/
                //   Gentle/Sad/Angry…），说话时嘴就完全不动了。
                // 【实测根因】反查 2D/motions/*.motion3.json 的曲线目标：
                //   Idle (m01)      → 【不】动画 ParamMouthOpenY
                //   其余 9 个 motion → 【都】动画 ParamMouthOpenY（写的是绝对值）
                //   情绪动作一旦播放，它的曲线每帧把口型参数整个盖掉。
                // 【为什么原来会中招】口型此前写在【包装 update 的收尾】里，
                //   即 internalModel.update() 返回之后 —— 而库里的顺序是：
                //     motionManager.update() → afterMotionUpdate → saveParameters
                //     → … → model.update()【参数在这里烘焙成顶点】→ loadParameters
                //   我们的口型落在【烘焙之后】，本帧画不出去；
                //   下一帧 motion 曲线又先写一遍 → 我们的值永远被覆盖。
                //   待机 Idle 不动画该参数，所以平时能动 —— 这才让症状看起来
                //   "随机"，其实是【只在做表情时发作】。
                // 【修法】把口型也写进 afterMotionUpdate：它在 motion 曲线【之后】、
                //   model.update() 烘焙【之前】写入 → 这一帧画出去的就是我们的口型，
                //   情绪动作的嘴型曲线被我们盖住（我们想要的是"说话时的嘴"优先）。
                this._applyLiveParams();
            } catch (e) {
                if (!this._warnedExpr) {
                    this._warnedExpr = true;
                    console.warn('[表情] 每帧写入失败:', e && (e.message || e));
                }
            }
        });
        im._neuroExprHook = true;
        this._logEmotion('[表情] afterMotionUpdate 钩子已安装（表情参数每帧生效）');
    }

    // 【2026-12-12 动作可见性】库内 breath/focus 按 Hiyori ±30 量纲写参数，
    // 加到 V3 的 ±8/±10/±1 上直接 clamp 饱和，把 motion 曲线淹掉。
    // 两件事：①关掉自动呼吸 ②鼠标视线增益降到 1/5，并在 bake 前最后校正。
    //
    // 【2026-12-12 换回 Hiyori】①② 只对 V3 自制皮套（NeuroV3.moc3）生效。
    // Hiyori 本身就是 ±30 量纲 —— 库的默认增益就是为它调的，压了反而变呆。
    _tuneLibraryChannels() {
        const im = this.model && this.model.internalModel;
        if (!im || im._neuroTuned) return;
        im._neuroTuned = true;

        const mocName = String((im.settings && im.settings.moc) || '');
        const isV3Skin = /neurov3/i.test(mocName);
        this._logEmotion(`[tune] moc=${mocName || '未知'} → ${isV3Skin ? 'V3 压制模式' : 'Hiyori 原生模式(不动库增益)'}`);

        // ① 库的 Breath 每帧写 ParamAngleX/Z/BodyAngleX（Hiyori 增益）。
        //    V3 量程小，直接被顶到饱和 → 动作看不见。空参数 = 不自动呼吸。
        if (isV3Skin) {
            try {
                if (im.breath && typeof im.breath.setParameters === 'function') {
                    im.breath.setParameters([]);
                    this._logEmotion('[tune] 库自动呼吸已关闭（原先淹没 V3 动作曲线）');
                }
            } catch (e) { /* 老版本库没有 breath 就跳过 */ }

            // ② Focus（鼠标视线）写 ParamAngleX/Z/BodyAngleX，增益同样按 ±30 设计。
            //    动作新鲜期内直接不写（绝对值会把 motion 曲线整段盖掉），
            //    平时把入参（-1..1）压到 1/5，等效 ±6/±6/±2，仍在 V3 量程内。
            try {
                const fc = im.focusController;
                if (fc && typeof fc.updateFocus === 'function') {
                    const orig = fc.updateFocus.bind(fc);
                    fc.updateFocus = (x, y) => {
                        if (this._motionFreshUntil && Date.now() < this._motionFreshUntil) return;
                        const k = 0.2;
                        orig((x || 0) * k, (y || 0) * k);
                    };
                    this._logEmotion('[tune] 鼠标视线：动作期让位 + 平时增益 1/5');
                }
            } catch (e) { /* 忽略 */ }
        }

        // ③ bake 前最后校正：focus/physics 在 afterMotionUpdate 之后还会写参，
        //    把表情/口型再补一遍（只补非动作让位参数），保证这一帧画出去的是我们的值。
        try {
            const cm = im.coreModel;
            if (cm && typeof cm.update === 'function' && !cm._neuroBakeWrap) {
                cm._neuroBakeWrap = true;
                const origBake = cm.update.bind(cm);
                cm.update = () => {
                    try {
                        this._applyExpressionParams();
                        this._applyLiveParams();
                    } catch (e) { /* 不阻断渲染 */ }
                    return origBake();
                };
                this._logEmotion('[tune] bake 前最后写入钩子已安装');
            }
        } catch (e) { /* 忽略 */ }
    }

    // 渲染管线内每帧调用：把当前表情的参数再写一遍。
    //
    // 【2026-11-21 可选平滑过渡】默认 0ms = 完全保持旧的硬切行为（既有测试
    // 正是按"一次写完就是目标值"断言的）。把 config.ui.expression_smooth_ms
    // 设为 180 或直接设 this._exprSmoothMs = 180 即可开启：
    //   · 插值复用【已有的 afterMotionUpdate 每帧钩子】，不新起 rAF/setTimeout，
    //     因此不会泄漏帧循环，也不会碰 TTS 的口型写入（那是 _applyLiveParams）。
    //   · 目标变化时重置起点，用 this._now() 的统一时基做线性插值。
    //
    // 【2026-12-12 动作让位】动作新鲜期内跳过 motion 正在动画的参数
    // （头角/眼/眉/嘴型/视线），只保留 cheek/bF 等静态项 + 口型（说话优先）。
    // 否则表情每帧绝对写入会把动作自带的脸部曲线钉死，动作只剩身体在动。
    _MOTION_OWNED_PARAMS = new Set([
        'ParamAngleX', 'ParamAngleY', 'ParamAngleZ',
        'ParamEyeLOpen', 'ParamEyeROpen', 'ParamEyeBallX', 'ParamEyeBallY',
        'ParamBrowLY', 'ParamBrowRY', 'ParamBrowLAngle', 'ParamBrowRAngle',
        'ParamMouthForm', 'ParamEyeLSmile', 'ParamEyeRSmile',
    ]);
    _applyExpressionParams() {
        const target = this._exprParams || {};
        const cm = this.model.internalModel.coreModel;
        // 动作新鲜期：motion 曲线在管脸部，表情别抢（口型除外，见 _applyLiveParams）
        const motionFresh = this._motionFreshUntil && Date.now() < this._motionFreshUntil;
        let smoothMs = this._exprSmoothMs;
        if (smoothMs == null) {
            const ui = (this.config && this.config.ui) || {};
            smoothMs = ui.expression_smooth_ms || 0;
            this._exprSmoothMs = smoothMs;
        }
        if (!smoothMs) {
            // 默认路径：和改动前逐字一致（多了动作让位过滤）
            for (const id of Object.keys(target)) {
                if (motionFresh && this._MOTION_OWNED_PARAMS.has(id)) continue;
                cm.setParameterValueById(id, target[id]);
            }
            return;
        }

        const now = this._now();
        if (!this._exprRender) this._exprRender = Object.assign({}, target);
        if (this._exprRenderedVersion !== this._exprTargetVersion) {
            this._exprRenderedVersion = this._exprTargetVersion;
            this._exprTransitionStart = now;
        }
        const t = Math.min(1, Math.max(0, (now - this._exprTransitionStart) / smoothMs));
        const ids = {};
        for (const id of Object.keys(this._exprRender)) ids[id] = true;
        for (const id of Object.keys(target)) ids[id] = true;
        const out = {};
        for (const id of Object.keys(ids)) {
            const from = this._exprRender[id] || 0;
            const to = target[id] || 0;
            out[id] = from + (to - from) * t;
        }
        this._exprRender = (t >= 1) ? Object.assign({}, target) : out;
        for (const id of Object.keys(out)) {
            if (motionFresh && this._MOTION_OWNED_PARAMS.has(id)) continue;
            cm.setParameterValueById(id, out[id]);
        }
    }

    // 一次设左右两个参数（模型把左边和右边拆成两个独立参数）。
    _setPair(leftId, rightId, v) {
        this._setEmotionParam(leftId, v);
        this._setEmotionParam(rightId, v);
    }

    _setEmotionParam(id, v) {
        try {
            const cm = this.model.internalModel.coreModel;
            cm.setParameterValueById(id, v);
        } catch (e) {
            // 【不要静默吞掉】参数名写错是这个 bug 的根源，静默 catch 会让它
            // 永远查不出来。至少在控制台留一条痕，方便一眼看出哪个参数无效。
            if (!this._warnedParams) this._warnedParams = new Set();
            if (!this._warnedParams.has(id)) {
                this._warnedParams.add(id);
                console.warn('[表情] 模型无此参数(检查拼写):', id);
            }
        }
    }

    // 作用：把表情/动作链路日志写进 logs/emotion.log
    // 【为什么必须有】用户报"表情和动作仍然没被调用"，
    // 而这套逻辑前面有 5 层：SSE事件 → setRoundEmotion → setEmotion
    // → onEmotionCallback → applyEmotion → _playEmotionMotion → motion()。
    //渲染进程 console 不落盘，断在哪一层只能靠加日志逐层确认，
    //否则又是"猜一通然后改错地方"。
    _logEmotion(msg) {
        const line = `[${new Date().toISOString()}] ${msg}`;
        try {
            const fs = require('fs');
            const p = require('path');
            const dir = p.join(__dirname, '..', 'logs');
            if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
            fs.appendFileSync(p.join(dir, 'emotion.log'), line + '\n');
        } catch (e) { /* 忽略 */ }
    }

    // 作用：按「目标可见高度(像素)」计算缩放，并把人物摆好。
    //
    // ==========================================================
    // 【本轮按用户要求"照原来的逻辑重写" —— 但有一个事实必须先钉死】
    //
    //  关键事实：Live2DModel 继承 PIXI.Container，
    //  model.width / model.height 是【PIXI DisplayObject 的 getter】，
    //  返回【已经乘过 scale 和 transform】的世界尺寸。
    //
    //  → 所以旧代码 `model.width * scale.x` 是【重复乘了一次 scale】。
    //    scale=0.2 时它算出的只有真实值的 0.2 倍 → 人物被当成极小，
    //    layoutToCorner 每次贴角都算错 → 【用户说的"缩放总是偏移"】。
    //
    //  → 正确用法：model.width / model.height 【直接用】，绝不再乘 scale。
    // ==========================================================
    setupInitialModelProperties(scaleOrHeight) {
        if (!this.model || !this.app) return;

        // 目标可见高度 = 胯部以上那一段留在屏幕里的像素高度
        const targetH = (typeof scaleOrHeight === 'number' && scaleOrHeight > 20)
            ? scaleOrHeight
            : 320;

        // ---- 第一步：先取「未缩放」的原始尺寸 ----
        // 临时 scale=1，此时 model.width/height 就是 Live2D 原始尺寸。
        this.model.scale.set(1);
        this.model.getBounds(true);            // 触发一次 bounds 重算
        const rawW = this.model.width || 1;
        const rawH = this.model.height || 1;
        if (rawH <= 1) return;                 // 模型还没加载好，下次再试

        // ---- 第二步：反推需要的 scale ----
        // 可见高度 = 整身高度 × 胯部比例 → 反推整身高度
        let fullH = targetH / VISIBLE_END_RATIO;

        // ==========================================================
        // 【本轮修正 —— 用户报"模型大小太大"】
        //
        // 【实测到的矛盾】（logs/hit_test.log + 算一遍）
        //     露出(头顶→腰) = 411px
        //     整身显示      = 979px   ← 是窗口(663px)的 148%！
        // 也就是说：我按"整身 = 露出 / 0.42"倒推出的scale，
        // 把她【整个放大到 979px】，只露出上面 42%。
        // 头身比在 Live2D 里通常 1:6~1:7，头顶→腰约占整身 0.30~0.38，
        // 用 0.42 倒推天然会把整身撑大 1/0.42 ≈ 2.4 倍 → 【人物太大】。
        //
        // 【本轮做法：不再倒推整身，直接用「露出高度」定 scale】
        //     scale = 露出高度 / (原始高度 × VISIBLE_END_RATIO)
        // 这与上面数值上等价，但【上限那一步】原来写错了量纲：
        //     maxScale = (canvasH * 0.92) / (rawH * VISIBLE_END_RATIO)
        // 分子用画布高、分母除以 0.42 → 上限被放大 2.4 倍 → 979px 畅通无阻。
        // 正确应该是【整身不超过画布高】：
        //     maxScale = (canvasH * 0.98) / rawH
        //
        // 【最终公式】
        //     露出高度 = min(model_scale, 屏幕高 × MAX_VISIBLE_RATIO)
        //     整身高度 = 露出高度 / VISIBLE_END_RATIO
        //     scale    = 整身高度 / 原始高度，并受「整身 ≤ 画布高 98%」约束
        const winH = window.innerHeight || 1080;
        const canvasH = (this.app.renderer && this.app.renderer.height) || winH;
        const targetVisible = Math.min(targetH, winH * MAX_VISIBLE_RATIO);
        fullH = targetVisible / VISIBLE_END_RATIO;

        let scale = fullH / rawH;

        // 【安全上限 —— 整身不超过画布高度】
        // 【本轮修正】原来误写成/(rawH * VISIBLE_END_RATIO)，等于把上限
        // 放大 1/0.42 ≈ 2.4 倍，979px 的整身就是这么放行的。
        // 约束的对象是【整身】，所以分母只能有 rawH。
        const maxScale = (canvasH * 0.98) / rawH;
        if (scale > maxScale) scale = maxScale;

        this.model.scale.set(scale);
        // 【缩放上下限的基准】滚轮缩放按它算 0.3x~3x。
        // 缺这一句，滚轮每按一次就把上下限重算一次，永远缩不回去。
        this._baseScale = scale;

        this.layoutToCorner();
        console.log(`[Live2D] 缩放=${scale.toFixed(3)} 原始尺寸=${Math.round(rawW)}x${Math.round(rawH)} `
            + `当前显示=${Math.round(this.model.width)}x${Math.round(this.model.height)} `
            + `可见(头顶→腰)=${Math.round(this.model.height * VISIBLE_END_RATIO)}px `
            + `位置=(${Math.round(this.model.x)},${Math.round(this.model.y)}) `
            + `画布=${this.app.renderer.width}x${this.app.renderer.height} `
            + `窗口=${window.innerWidth}x${window.innerHeight}`);
        this.updateInteractionArea();
        this._dumpHitTest();
    }

    // 作用：把命中判定的关键数字写到 logs/hit_test.log
    // 【为什么必须写文件】渲染进程的 console.log 在 Electron GUI 模式下不落盘，
    // 用户看不到 —— 而"拖不动/缩不了"只能靠这几个数字定位。
    _dumpHitTest() {
        const b = (() => { try { return this.model.getBounds(true); } catch (e) { return null; } })();
        const line = `[Live2D] 命中判定: 换算系数=${this._coordScale.toFixed(3)} `
            + `(画布${this.app.renderer.width}x${this.app.renderer.height} / 窗口${window.innerWidth}x${window.innerHeight}) `
            + `模型bounds=(${Math.round(b ? b.x : -1)},${Math.round(b ? b.y : -1)}) `
            + `${Math.round(b ? b.width : 0)}x${Math.round(b ? b.height : 0)} `
            + `判定框=(${Math.round(this.interactionX)},${Math.round(this.interactionY)}) `
            + `${Math.round(this.interactionWidth)}x${Math.round(this.interactionHeight)}`;
        console.log(line);
        try {
            const fs = require('fs');
            const p = require('path');
            const dir = p.join(__dirname, '..', 'logs');
            if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
            fs.appendFileSync(p.join(dir, 'hit_test.log'), `${new Date().toISOString()} ${line}\n`);
        } catch (e) { /* 诊断写不进去不该影响功能 */ }
    }


    // 作用：把人物摆到右下角，且「胯部」正好贴在屏幕下沿（下方留白给字幕）。
    //
    // 【本轮对齐 _ref/ 原版】
    // 原版用的是 window.innerWidth/innerHeight（窗口坐标），
    // 与 app.js 里 stage.position 用窗口坐标一致。
    // 【model.width/height 直接用，绝不乘 scale —— 它是 PIXI getter，
    //   返回的已经含scale 后的世界尺寸】（这一点我前几轮搞反过。）
    layoutToCorner() {
        if (!this.model) return;

        // model.width / model.height 已含 scale，不要再乘 scale.x
        const dispW = this.model.width || 1;
        const dispH = this.model.height || 1;
        this._dispW = dispW;
        this._dispH = dispH;

        // 窗口坐标（与 model.x/y 同系）
        const winW = window.innerWidth || 1920;
        const winH = window.innerHeight || 1080;

        // 边距：负值 = 允许人物超出右沿，看起来更"贴边"（不露白边）
        const margin = -70;
        // 露出部分（头顶→腰）要留在窗口内 → 头顶不被切掉，腰部正好贴屏幕下沿
        const visibleFromTop = dispH * VISIBLE_END_RATIO;

        let x = winW - dispW - margin;
        // ★【本轮新增】CORNER_Y_OFFSET：纯位置上移量（像素），不影响大小。
        //   减它 → y 变小 → 人物整体上移。
        //   下面的 `if (y < 0) y = 0` 会兜住"上移过头把头顶顶出屏幕"的情况，
        //   所以这个值放到 200 也不会出事。
        let y = winH - visibleFromTop - CORNER_Y_OFFSET;
        if (y < 0) y = 0;
        if (x < -dispW * 0.5) x = -dispW * 0.5;

        this._restY = y;      // 记住静止位置，上升动画的终点
        this.model.x = x;
        this.model.y = y;
    }

    // 作用：入场动画——先在屏幕「下方更深」的位置生成（整身都在屏幕外），再平滑升到静止位置，
    // 看起来像从桌子底下探出头来，而不是凭空出现。
    // 用 requestAnimationFrame + 缓动函数，不用 CSS 过渡（PIXI 对象不认 CSS transition）。
    // 不淡入：从屏幕下沿"滑上来"才有"从桌底探头"的感觉，淡入会像凭空冒出来。
    playEntranceAnimation(riseFrom = null) {
        if (!this.model) return;
        const restY = (this._restY !== undefined && this._restY !== null) ? this._restY : this.model.y;
        // 起点 = 屏幕底边再往下 RISE_FROM_RATIO 个身位：整身都在屏幕外，
        // 随动画上升时头部先从屏幕下边探入 —— 即"从电脑屏幕下方滑出来"。
        // 【坐标系】app.js 用了 autoDensity，renderer.height === window.innerHeight，
        // 两者同系，用哪个都行；这里用 window.innerHeight 语义更直白。
        const startY = (riseFrom !== null) ? riseFrom
            : (window.innerHeight + this.model.height * RISE_FROM_RATIO);
        const startX = this.model.x;

        // 起始就在屏幕外：alpha 直接为 1（靠窗口下边界自然裁切，不需要淡入）
        this.model.x = startX;
        this.model.y = startY;
        this.model.alpha = 1;

        const t0 = performance.now();
        const dur = RISE_DURATION;
        // 缓动：easeOutQuart —— 起步最快、越升越慢，最后轻轻停住。
        // 【为什么换掉 easeInOutCubic】那个是"两头慢中间快"，配合屏幕外的起点会出事：
        // 前 ~48% 的时间全在屏幕外空跑，等头从屏幕下沿探出来时，正好进入中段的最高速，
        // 可见的那三百多像素一窜就到位 —— 观感就是"闪现"。
        // easeOutQuart 反过来：屏幕外那段只花约两成时间一掠而过，
        // 露头之后一路减速，从容升到位再停下。起点再低也不会显得急。
        const ease = (t) => 1 - Math.pow(1 - t, 4);

        const step = (now) => {
            const t = Math.min(1, (now - t0) / dur);
            const e = ease(t);
            this.model.y = startY + (restY - startY) * e;
            this.model.alpha = 1;
            this.updateInteractionArea();
            if (t < 1) {
                this._riseRAF = requestAnimationFrame(step);
            } else {
                this.model.y = restY;
                this.model.alpha = 1;
                this._riseRAF = null;
                this.updateInteractionArea();
            }
        };
        if (this._riseRAF) cancelAnimationFrame(this._riseRAF);
        this._riseRAF = requestAnimationFrame(step);
    }
}

// 导出 RISE_DURATION：app.js 里"等人物落位再开口"的延时要用它，
// 别再写死一个数字 —— 之前写死 1700，改动画时长时两边对不上。
module.exports = { ModelInteractionController, RISE_DURATION };