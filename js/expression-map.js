// ============================================================================
// expression-map.js —— 表情目录（唯一事实来源）
//
// 【它解决什么】
// 用户原话：「这些标签是控制指令，不是 spoken dialogue。它们必须与发送给
// TTS 引擎的文本和显示的字幕分开处理。」以及「找找能否触发相关表情或者
// 相近的表情，把所有表情触发词总结下来」。
//
// 【为什么单独一个文件】
// 之前情绪 → 表情的映射散在三个地方：
//   · js/emotion-keys.js      —— 词 → 规范键
//   · js/model-interaction.js —— 规范键 → 参数 / 动作组（_EMO_MAP / _EMO_MOTION）
//   · backend/agent_bridge.py —— 后端同款词表（_VALID_EMO / _EMO_ALIAS）
// 三处各改各的，后端加了标签前端不认识、前端加了后端不下发，
// 结果就是"标签发出去了、表情没出来"。现在把【表情本身】收进这一份目录，
// 词表仍然各管一头，但【表情 → 参数】只有这里一份。
//
// ============================================================================
// ★★★ 两条必须记住的硬事实（都是实测出来的，改之前先读完）★★★
//
// 【事实一】这个模型【没有表情文件(Expressions)】
//   2D/*.model3.json 里只有 Motions，没有 Expressions。
//   → 所有表情只能靠【写模型参数】画出来，没有 .exp3.json 可以加载。
//
// 【事实二】模型的 10 个 motion【每一个都动画了全部表情参数】
//   实测（解析 2D/motions/*.motion3.json 的 Curves）：
//   m01~m10 全部包含 ParamCheek / ParamEyeLSmile / ParamBrowLY / ParamBrowLAngle
//   / ParamBrowLForm / ParamMouthForm / ParamAngleX,Y,Z / ParamEyeBallX,Y
//   / ParamEyeLOpen,ROpen / ParamShoulder ……
//   连待机动作 m01 都在动眉毛、脸红、嘴型。
//
//   → 推论【这就是"表情做不出来"的真正根因】：
//     在渲染管线【之外】调 setParameterValueById 写进去的值，
//     会在下一次渲染时被 motion 曲线【整个覆盖掉】。
//     pixi-live2d-display 的顺序是（dist/cubism4.es.js:5416 Cubism4InternalModel.update）：
//         motionManager.update()   ← motion 曲线写参数（绝对值覆盖）
//         model.saveParameters()
//         eyeBlink / focus / physics / pose
//         model.update()          ← 这一刻的参数才是画出去的
//         model.loadParameters()
//     所以表情参数必须在【motion 曲线之后、model.update() 之前】写进去，
//     也就是 internalModel 的 'afterMotionUpdate' 事件里，每帧写一次。
//     model-interaction.js 的 _installExpressionHook() 干的就是这件事。
//
// 【量纲】参数值不是 0~1，而是模型自己的单位（取自 model 自带 motion 的实际取值）：
//   ParamCheek      0 ~ 5.37      脸红
//   ParamEyeLOpen   0 ~ 7.07      睁眼
//   ParamEyeLSmile  0 ~ 8.57(左) / 4.40(右)   笑眼
//   ParamEyeBallX/Y -1 ~ 1（实用区）          视线
//   ParamBrowLY     -0.14 ~ 4.67  眉毛高低（正=上抬）
//   ParamBrowLAngle -1 ~ 8.57     眉毛角度（正=内端下压/严肃，负=柔和）
//   ParamBrowLForm  -1 ~ 8.57     眉形（负=尖锐/皱，正=平缓）
//   ParamMouthForm  -2 ~ 6.63     嘴型（正=上翘微笑，负=下撇）
//   ParamAngleX/Y/Z ±30           头（正=上/仰，负=下/低）
//   ParamShoulder   -1 ~ 5.37     耸肩
//   ParamBodyAngleX ±10           身体转
//   【注意】ParamMouthOpenY【不归表情管】—— 那是嘴型/口型动画的战场，
//   表情一旦去写它，就会跟说话时的口型互相覆盖（见 tts-processor 的口型写入）。
// ============================================================================

'use strict';

// ---------------------------------------------------------------------------
// 视线向下的符号约定
// ---------------------------------------------------------------------------
// ParamEyeBallY：正值=眼球上移，负值=眼球下移（Cubism 通行约定）。
// 抽成常量是为了万一这个模型反着做，改这一行就能整体翻转，不用翻目录。
// 【必须声明在 EXPRESSIONS 之前】上面的目录字面量里直接引用了它，
// 放到后面会撞 const 的暂时性死区 → 模块一 require 就抛
// "Cannot access 'EYE_BALL_Y_DOWN' before initialization"。
const EYE_BALL_Y_DOWN = -0.85;

// ---------------------------------------------------------------------------
// 表情目录
// ---------------------------------------------------------------------------
// face  —— 这张脸长什么样（用户表格里的"预期表情"）
// use   —— 什么时候用（用户表格里的"典型用法"）
// params—— 画这张脸要写的模型参数（单位=模型单位，范围见上面的量纲表）
// motion—— 配套的肢体动作组（model3.json 里注册的分组名）
// hold  —— 这个表情保持多久后自动回落到中性（毫秒）
//
// params 各字段含义：
//   bL    眉毛高低   bA    眉毛角度   bF    眉形
//   eye   笑眼       eOpen 睁眼       ballX 视线左右   ballY 视线上下
//   mouth 嘴型       cheek 脸红       angleY 头俯仰   angleZ 头歪斜
//   shoulder 耸肩    bodyX  身体转
// ---------------------------------------------------------------------------
const EXPRESSIONS = {
    // ===================== 用户点名的 9 个表情 =====================
    neutral: {
        face: '中性放松', use: '回到默认状态；没有情绪可说的时候',
        params: {}, motion: 'Gentle', hold: 2600,
    },
    happy: {
        face: '开心的笑容', use: '快乐和积极反应',
        params: { bL: 1.20, bA: -0.40, eye: 3.20, eOpen: 1.20, mouth: 2.00, cheek: 2.20 },
        motion: 'Cheer', hold: 3200,
    },
    blush: {
        face: '脸颊泛红', use: '受到夸奖、被戳穿、有点不好意思',
        // 【与 shy 的区别】shy = 脸红 + 低头（整张脸都收着）；
        // blush = 只把【脸颊】烧红，视线还在你身上 —— 纯被夸奖时的反应。
        params: { bL: 0.60, bA: -0.30, bF: 0.30, eye: 1.20, mouth: 0.60, cheek: 4.20 },
        motion: 'Gentle', hold: 3200,
    },
    look_down: {
        face: '视线向下', use: '害羞、尴尬、被说中不想让你看',
        // 【与 blush 的区别】只低头不脸红 —— 尴尬到"躲"。
        // 视线用 ballY=EYE_BALL_Y_DOWN（负=向下），同时头低 angleY<0、
        // 眉毛略垂，双保险：就算某个符号约定反了，"低头"的读感也还在。
        params: {
            bL: -0.40, bA: 0.30, bF: 0.20, eye: 0.40,
            ballY: EYE_BALL_Y_DOWN, angleY: -9, mouth: -0.60, cheek: 1.60, shoulder: 1.20,
        },
        motion: 'Gentle', hold: 3000,
    },
    starry_eyes: {
        face: '闪闪发光的星星眼', use: '兴奋、着迷、被你展示的东西击中',
        // 大睁眼 + 笑眼 + 眉高 + 歪头 = 兴奋；脸红是加分项。
        params: {
            bL: 2.20, bA: -0.80, bF: -0.30, eye: 2.60, eOpen: 3.20,
            mouth: 1.20, cheek: 3.00, angleZ: -6,
        },
        motion: 'Cheer', hold: 3200,
    },
    gentle_smile: {
        face: '温柔、令人安心的微笑', use: '安慰用户、缓和气氛、说软话',
        // 【与 happy 的区别】happy 是"开心的笑"（嘴咧开、牙露出来）；
        // gentle_smile 是"安慰的笑"（嘴角轻抬、眉毛放平、脸不红）。
        params: { bL: 0.20, bA: -0.20, bF: 0.60, eye: 1.00, mouth: 0.70, cheek: 0.80 },
        motion: 'Gentle', hold: 3600,
    },
    thoughtful: {
        face: '若有所思的表情', use: '哲学和学术讨论、在琢磨你的话',
        // 眉微皱、视线偏开、头歪一点、嘴放松 —— "我在想"。
        params: {
            bL: 0.40, bA: -0.20, bF: 0.20, eye: 0.40,
            ballX: 0.50, angleZ: 6, mouth: 0.10,
        },
        motion: 'Think', hold: 3400,
    },
    curious: {
        face: '感兴趣、好奇的表情', use: '提问、探索想法、想多知道一点',
        // 眉外端上抬（bA 负）+ 眉高 + 眼睛睁大 + 头歪 —— "嗯？"
        params: {
            bL: 1.80, bA: -0.90, bF: -0.20, eye: 0.80, eOpen: 2.00,
            ballX: -0.40, angleZ: -6, mouth: 0.40,
        },
        motion: 'Think', hold: 3000,
    },
    concerned: {
        face: '担忧的表情', use: '回应痛苦、听到坏消息、担心你',
        // 眉内端上抬（bA 正）+ 眼睑略垂 + 嘴角下压 —— 经典担心脸。
        params: { bL: 0.90, bA: -0.60, bF: 0.50, eOpen: 2.40, mouth: -0.80 },
        motion: 'Think', hold: 3400,
    },

    // ===================== 新增：细腻的"质地"（非更强情绪）=====================
    // 【为什么加这两个】人格设定里明确会出现这两种状态，但现有目录里
    // 找不到对应的脸 —— 于是模型要么退回 happy（把"故意逗你"演成"开心"），
    // 要么退回 neutral（把"提不起劲"演成"没表情"）。
    // 它们不是"更强的情绪"，是【另一种质地】：
    //   playful —— 调皮/恶作剧/小坏（≠ happy 的单纯开心）
    //   bored   —— 无聊/走神/懒得接（≠ neutral 的中性放松）
    playful: {
        face: '调皮、坏笑', use: '故意逗他、开玩笑、恶作剧',
        // 一边眉毛挑起（bA 负 + bF 负=尖锐眉形）+ 歪头 + 笑眼 + 一点脸红
        // = "我知道个有趣的主意，你要不要听"。
        params: {
            bL: 1.40, bA: -0.60, bF: -0.50, eye: 2.60, eOpen: 1.80,
            mouth: 1.40, cheek: 2.60, angleZ: -8,
        },
        motion: 'Cheer', hold: 2800,
    },
    bored: {
        face: '无聊、提不起劲', use: '话题没意思、走神、懒得接话',
        // 眼皮半垂（eOpen 小）+ 笑眼归零（eye 小）+ 嘴角平（mouth 微负）
        // + 视线飘开（ballX）+ 头歪 = "呃……然后呢"。
        params: {
            bL: -0.50, bA: -0.20, bF: 0.30, eye: 0.30, eOpen: 0.90,
            ballX: 0.60, angleY: 2, angleZ: 7, mouth: -0.20, cheek: 0.20,
        },
        motion: 'Gentle', hold: 3000,
    },

    // ===================== 原有情绪（保留，全部重标定到真实量纲）=====================
    joy: {
        face: '开心的笑容（更强烈）', use: '特别高兴、欢呼',
        params: { bL: 1.60, bA: -0.60, eye: 4.00, eOpen: 1.60, mouth: 2.60, cheek: 2.80 },
        motion: 'Cheer', hold: 3200,
    },
    excited: {
        face: '兴奋', use: '激动、迫不及待',
        params: {
            bL: 2.00, bA: -0.70, eye: 2.00, eOpen: 2.60,
            mouth: 1.60, cheek: 2.40, angleZ: -5,
        },
        motion: 'Cheer', hold: 3000,
    },
    smile: {
        face: '微笑', use: '普通的高兴/友好',
        params: { bL: 0.80, bA: -0.30, eye: 2.00, mouth: 1.40, cheek: 1.40 },
        motion: 'Cheer', hold: 3000,
    },
    love: {
        face: '喜欢、亲昵', use: '表达喜欢、心软',
        params: {
            bL: 0.60, bA: -0.50, bF: 0.20, eye: 3.60, eOpen: 0.80,
            mouth: 1.60, cheek: 4.00,
        },
        motion: 'Gentle', hold: 3600,
    },
    shy: {
        face: '害羞（脸红 + 低头）', use: '害羞、不好意思、被夸奖又躲不开',
        // shy 是 blush + look_down 的合成 —— 所以它是两个表情都能用的混合态。
        params: {
            bL: 0.20, bA: 0.20, bF: 0.30, eye: 0.80,
            ballY: EYE_BALL_Y_DOWN, angleY: -6, mouth: -0.20, cheek: 3.60, shoulder: 1.00,
        },
        motion: 'Gentle', hold: 3200,
    },
    sad: {
        face: '难过', use: '失落、想他、道歉',
        params: { bL: 0.50, bA: -0.50, bF: 0.40, eOpen: 1.80, mouth: -1.20 },
        motion: 'Sad', hold: 4200,
    },
    cry: {
        face: '哭', use: '委屈、忍不住',
        params: {
            bL: 0.90, bA: -0.60, bF: 0.50, eOpen: 0.60,
            mouth: -1.60, cheek: 1.00,
        },
        motion: 'Sad', hold: 4400,
    },
    confused: {
        face: '困惑', use: '没听懂、懵了',
        params: { bL: 0.50, bA: -0.30, bF: -0.50, eOpen: 3.20, mouth: -0.40 },
        motion: 'Think', hold: 3000,
    },
    thinking: {
        face: '若有所思', use: '思考、在权衡',
        params: { bL: 0.20, bA: -0.10, bF: 0.40, eye: 0.30, ballX: 0.40, angleZ: 5 },
        motion: 'Think', hold: 3400,
    },
    worried: {
        face: '担忧', use: '担心、紧张、不安',
        params: { bL: 0.80, bA: -0.50, bF: 0.40, eOpen: 2.60, mouth: -0.60 },
        motion: 'Think', hold: 3200,
    },
    shock: {
        face: '震惊', use: '惊到、说不出话',
        params: { bL: 2.40, bA: -0.30, bF: -0.40, eOpen: 6.00, mouth: -0.60 },
        motion: 'Think', hold: 2600,
    },
    surprised: {
        face: '惊讶', use: '意外、没想到',
        params: { bL: 2.00, bA: -0.20, eOpen: 5.50, mouth: 0.60 },
        motion: 'Cheer', hold: 2600,
    },
    angry: {
        face: '生气', use: '发火、不满',
        params: { bL: -1.00, bA: 1.20, bF: -1.00, eOpen: 3.20, mouth: -1.60 },
        motion: 'Angry', hold: 3000,
    },
    mad: {
        face: '暴怒', use: '真怒、气炸了',
        params: { bL: -1.00, bA: 1.60, bF: -1.00, eOpen: 2.80, mouth: -2.00 },
        motion: 'Angry', hold: 3000,
    },
    annoyed: {
        face: '不耐烦', use: '烦、嫌弃',
        params: { bL: -0.80, bA: 0.80, bF: -0.60, eOpen: 3.20, mouth: -1.00 },
        motion: 'Angry', hold: 2800,
    },
    jealous: {
        face: '吃醋', use: '酸了、有点在意别人',
        params: { bL: -0.60, bA: 0.90, bF: -0.50, eOpen: 3.40, mouth: -0.80 },
        motion: 'Angry', hold: 2800,
    },
    smug: {
        face: '得意', use: '傲娇、卖关子、"我早说了"',
        params: { bL: 0.40, bA: 0.50, bF: 0.20, eye: 1.60, mouth: 1.20, cheek: 0.60 },
        motion: 'Gentle', hold: 3000,
    },

    // ===================== 2026-11-21 扩充：更细腻的"状态脸" =====================
    // 【为什么要加这一批】用户反馈"表情还是不是很丰富"。旧目录 28 个键里
    // 大量是同一情绪的不同强度（happy/joy/smile/excited 都是笑），而
    // 困/晕/调皮/骄傲/松口气/感动/谋划/发抖/扶额/灵光/惬意/心虚这些
    // 【日常会出现的脸】根本没有对应参数 —— 分类器只能退回 happy 或 neutral，
    // 于是看起来"来回就那几张脸"。
    // 【设计原则】每张脸都要有【明显不同的参数组合】，不能只是某个旧表情的
    // 数值微调；同时所有值严格落在顶部量纲表 / PARAM_RANGES 的合法区间内。
    sleepy: {
        face: '困倦、半睁眼', use: '夜深了、犯困、眼皮打架、不想动',
        // 眼皮半合（eOpen 0.75）+ 视线垂下 + 头低 + 轻垂眉 + 肩松 = "困了"。
        // 与 look_down 的区别：look_down 是"躲你的视线"（没写 eOpen），
        // sleepy 是"眼睛真的快闭上了"（eOpen 很低）。
        params: {
            bL: -0.60, bA: 0.10, bF: 0.40, eye: 0.20, eOpen: 0.75,
            ballY: -0.55, angleY: -6, mouth: -0.30, shoulder: 0.80,
        },
        motion: 'Gentle', hold: 3200,
    },
    dizzy: {
        face: '眩晕、晃神', use: '被绕晕、脑子转不过来、受打击后发懵',
        // 瞳孔偏移（ballX 负 / ballY 正）+ 整颗头歪 14 度 + 眉形尖锐 + 眼睛睁着
        // = "晕了"。这是全目录里头倾角最大的表情，和任何"思考歪头"都不会撞。
        params: {
            bL: 0.80, bA: -0.20, bF: -0.40, eye: 0.30, eOpen: 3.00,
            ballX: -0.70, ballY: 0.45, angleZ: 14, angleY: -3, mouth: -0.70,
        },
        motion: 'Think', hold: 2800,
    },
    mischievous: {
        face: '调皮的坏笑', use: '小坏主意、故意逗你、使坏得逞',
        // 【与 playful 的区别】playful 是"逗你玩"的轻松坏笑（嘴 1.4）；
        // mischievous 是"计划得逞"的坏笑（嘴咧到 2.2 + 眉更尖 + 视线斜瞟）。
        // 与 smug 的区别：smug 脸不红、嘴 1.2；这里脸红 3.1，是"坏得开心"。
        params: {
            bL: 0.90, bA: -0.75, bF: -0.75, eye: 1.80, eOpen: 1.30,
            ballX: 0.45, mouth: 2.20, cheek: 3.10, angleZ: -9,
        },
        motion: 'Cheer', hold: 2800,
    },
    proud: {
        face: '骄傲、抬头挺胸', use: '被认可、有成就感、"我厉害吧"',
        // 高眉（bL 2.4）+ 下巴抬起（angleY 8）+ 眯眼笑（eOpen 0.5 / eye 3.4）
        // = "昂着头的得意"。与 smug（嘴角 1.2、下巴不动）明显不同。
        params: {
            bL: 2.40, bA: -0.35, bF: -0.10, eye: 3.40, eOpen: 0.50,
            angleY: 8, mouth: 1.80, cheek: 1.20, shoulder: 0.40,
        },
        motion: 'Gentle', hold: 3200,
    },
    relieved: {
        face: '松了一口气', use: '虚惊一场、终于放下心、危机解除',
        // 眉形放到最平（bF 1.2）+ 肩沉下去（shoulder -0.6，全目录唯一负值）
        // + 轻闭眼 = "呼——"。这是唯一用"肩膀下降"表达放松的表情。
        params: {
            bL: 0.30, bA: -0.15, bF: 1.20, eye: 1.40, eOpen: 1.00,
            mouth: 0.90, cheek: 1.00, shoulder: -0.60,
        },
        motion: 'Gentle', hold: 3600,
    },
    touched: {
        face: '感动、泪眼含笑', use: '被真心话打动、收到礼物、暖到心里',
        // 笑眼全开（eye 3.0）+ 眼睛微湿（eOpen 2.6、ballY -0.25）
        // + 脸红烧到 4.4（全目录最高，贴近模型上限 5.37）
        // = "眼睛亮亮的笑"。与 happy 的区别：脸红更重、眉更高、眼睛更湿。
        params: {
            bL: 1.10, bA: -0.65, bF: 0.35, eye: 3.00, eOpen: 2.60,
            ballY: -0.25, mouth: 1.60, cheek: 4.40, angleZ: -4,
        },
        motion: 'Gentle', hold: 4000,
    },
    scheming: {
        face: '谋划、眯眼打量', use: '心里有数、盘算着什么、冷静地算计',
        // 眯眼（eye 0.6 / eOpen 1.1）+ 尖锐眉形（bF -0.65）+ 视线偏开
        // + 嘴角只抬一点（1.3，不是大笑）= "我在想个plan"。
        // 与 mischievous 的区别：不脸红、嘴不咧、眉角为正（冷）。
        params: {
            bL: -0.20, bA: 0.55, bF: -0.65, eye: 0.60, eOpen: 1.10,
            ballX: -0.55, mouth: 1.30, cheek: 0.50, angleZ: 5,
        },
        motion: 'Think', hold: 3200,
    },
    trembling: {
        face: '发抖、强撑镇定', use: '吓到了、紧张到发颤、又怕又硬扛',
        // 睁大眼（eOpen 4.2）+ 眉紧（bF -0.55）+ 双肩高耸 2.4
        // + 身体微转 1.5 = "在发抖"。全目录唯一写 bodyX 的表情。
        params: {
            bL: 1.30, bA: -0.45, bF: -0.55, eOpen: 4.20,
            mouth: -1.40, cheek: 0.30, shoulder: 2.40, bodyX: 1.50,
        },
        motion: 'Sad', hold: 3400,
    },
    facepalm: {
        face: '扶额、没眼看', use: '被蠢哭、无奈、拿你没办法',
        // 眉压到最低（bL -0.9）+ 头低 12 度 + 视线垂下 + 肩耸
        // = "我扶一下额头"。与 angry 的区别在于：angry 是瞪眼皱眉冲你发火，
        // facepalm 是眉压到最低、头埋下去、肩却垮着 —— 无奈，不是攻击。
        params: {
            bL: -0.90, bA: 1.10, bF: -0.85, eOpen: 1.60,
            ballY: -0.65, angleY: -12, mouth: -1.30, shoulder: 1.60, angleZ: 4,
        },
        motion: 'Gentle', hold: 3000,
    },
    sparkle: {
        face: '灵光一闪、眼睛发亮', use: '突然想到好主意、眼前一亮、顿悟',
        // 大睁眼（eOpen 5.2，仅次于 shock 6.0）+ 视线向上（ballY 0.65）
        // + 高眉 = "啊！有了！"。与 starry_eyes 的区别：不脸红、笑眼少、
        // 眼睛睁得大得多，是"想到"而不是"着迷"。
        params: {
            bL: 2.60, bA: -0.85, bF: -0.30, eye: 1.20, eOpen: 5.20,
            ballY: 0.65, mouth: 0.80, angleZ: -7,
        },
        motion: 'Cheer', hold: 2600,
    },
    content_squint: {
        face: '惬意眯眼笑', use: '舒服、满足、晒太阳、慢悠悠的幸福',
        // 眼睛眯成一条缝（eOpen 0.65）+ 笑眼拉满（eye 3.1）
        // + 眉形平缓（bF 0.85）+ 头微仰 = "好舒服呀"。
        // 与 proud 的区别：眉不高（bL 0.1 vs 2.4）、头只仰 4 度（vs 8）、脸更红。
        params: {
            bL: 0.10, bA: -0.25, bF: 0.85, eye: 3.10, eOpen: 0.65,
            mouth: 1.50, cheek: 2.40, angleY: 4,
        },
        motion: 'Gentle', hold: 3800,
    },
    guilty: {
        face: '心虚、不敢对视', use: '愧疚、说谎被抓、觉得自己不对',
        // 视线大幅飘向一侧（ballX 0.75）+ 垂下（ballY -0.5）+ 抿嘴（-0.9）
        // + 脸红 = "我不敢看你"。与 look_down 的区别：是"斜着躲"不是"低头躲"。
        params: {
            bL: -0.35, bA: -0.35, bF: 0.25, eye: 0.25, eOpen: 2.20,
            ballX: 0.75, ballY: -0.50, mouth: -0.90, cheek: 2.00, angleZ: -5,
        },
        motion: 'Think', hold: 2800,
    },
};

// 目录里出现过的全部参数 id（左右分开的要成对处理）
const PARAM_IDS = {
    bL: ['ParamBrowLY', 'ParamBrowRY'],
    bA: ['ParamBrowLAngle', 'ParamBrowRAngle'],
    bF: ['ParamBrowLForm', 'ParamBrowRForm'],
    eye: ['ParamEyeLSmile', 'ParamEyeRSmile'],
    eOpen: ['ParamEyeLOpen', 'ParamEyeROpen'],
    ballX: ['ParamEyeBallX'],
    ballY: ['ParamEyeBallY'],
    mouth: ['ParamMouthForm'],
    cheek: ['ParamCheek'],
    angleY: ['ParamAngleY'],
    angleZ: ['ParamAngleZ'],
    shoulder: ['ParamShoulder'],
    bodyX: ['ParamBodyAngleX'],
};

// 所有需要被管理的参数（清零时用；不含 ParamMouthOpenY —— 那是口型的）
const ALL_PARAM_IDS = [
    'ParamBrowLY', 'ParamBrowRY',
    'ParamBrowLAngle', 'ParamBrowRAngle',
    'ParamBrowLForm', 'ParamBrowRForm',
    'ParamEyeLSmile', 'ParamEyeRSmile',
    'ParamEyeLOpen', 'ParamEyeROpen',
    'ParamEyeBallX', 'ParamEyeBallY',
    'ParamMouthForm', 'ParamCheek',
    'ParamAngleY', 'ParamAngleZ',
    'ParamShoulder', 'ParamBodyAngleX',
];

// 目录里的表情键（顺序 = 推荐给 LLM 的优先级顺序）
const EXPRESSION_KEYS = Object.keys(EXPRESSIONS);

// 取一个表情定义；不认识返回 null
function getExpression(key) {
    if (!key) return null;
    return EXPRESSIONS[key] || null;
}

// 把表情定义展开成「参数 id → 数值」的扁平表，供每帧写入使用。
// 未知字段一律忽略（防止目录里写错字段名后静默失效）。
function flattenParams(expr) {
    const out = {};
    if (!expr || !expr.params) return out;
    for (const field of Object.keys(PARAM_IDS)) {
        const v = expr.params[field];
        if (v === undefined || v === null) continue;
        const num = +v;
        if (!isFinite(num) || num === 0) continue;
        for (const id of PARAM_IDS[field]) out[id] = num;
    }
    return out;
}

// ---------------------------------------------------------------------------
// 【2026-11-21 新增】模型参数合法量程
// ---------------------------------------------------------------------------
// 来源同文件顶部的量纲表（实测 2D/motions/*.motion3.json 的取值范围）。
// blend 叠加时必须 clamp，否则"眨眼 + 本来就半睁的眼"会写出负值被模型 clamp，
// 表情就会"不到位"甚至穿模。注意 EyeLSmile/Open 下界是 0（负值=闭眼/不笑眼）。
const PARAM_RANGES = {
    ParamCheek: [0, 5.37],
    ParamEyeLOpen: [0, 7.07], ParamEyeROpen: [0, 7.07],
    ParamEyeLSmile: [0, 4.40], ParamEyeRSmile: [0, 4.40],
    ParamEyeBallX: [-1, 1], ParamEyeBallY: [-1, 1],
    ParamBrowLY: [-1, 4.67], ParamBrowRY: [-1, 4.67],
    ParamBrowLAngle: [-1, 8.57], ParamBrowRAngle: [-1, 8.57],
    ParamBrowLForm: [-1, 8.57], ParamBrowRForm: [-1, 8.57],
    ParamMouthForm: [-2, 6.63],
    ParamAngleY: [-30, 30], ParamAngleZ: [-30, 30],
    ParamShoulder: [-1, 5.37], ParamBodyAngleX: [-10, 10],
};

// ---------------------------------------------------------------------------
// 【2026-11-21 新增】微表情（叠加在基础表情上的"偏移量"，不是独立表情）
// ---------------------------------------------------------------------------
// 字段与 EXPRESSIONS.params 同义（bL/bA/bF/eye/eOpen/ballX/ballY/mouth/cheek/…），
// 数值是【增量】而非绝对值。例如 blink 的 eOpen:-2.4 表示"在基础表情的睁眼程度上
// 再闭上 2.4"。这样同一个眨眼能叠在 happy / surprised / curious 上，出现
// "笑着眨眼 / 惊讶时瞪大眼 / 好奇时眨一下"三种不同的微表情。
const MICRO_EXPRESSIONS = {
    blink:         { eOpen: -2.40 },
    slow_blink:    { eOpen: -1.20 },
    wide_eyes:     { eOpen: +2.20, bL: +0.50 },
    bright_pupil:  { ballY: +0.30, eOpen: +0.50 },
    blush_deep:    { cheek: +2.20 },
    brow_raise:    { bL: +0.90, bA: -0.20 },
    brow_furrow:   { bL: -0.50, bA: +0.50, bF: -0.50 },
    squint:        { eOpen: -1.00, eye: +1.20 },
    head_tilt:     { angleZ: -6 },
    glance_away:   { ballX: +0.55, ballY: EYE_BALL_Y_DOWN * 0.6 },
    chin_up:       { angleY: +5 },
    shoulder_lift: { shoulder: +1.40 },
};

// 情境 → 默认微表情组合（给 model-interaction 在 applyEmotion 收到 signal 时用）。
// 与 emotion-classifier.js 的 SIGNAL_POOLS 是同一套情境词，前者管"选哪张脸"，
// 这里管"这张脸上再补什么小动作"。
const MICRO_BY_SIGNAL = {
    praised:    ['blush_deep', 'squint'],
    corrected:  ['glance_away', 'brow_furrow'],
    reunion:    ['bright_pupil', 'head_tilt'],
    idle_long:  ['slow_blink'],
    tool:       ['glance_away'],
};

function _clampParam(id, v) {
    const r = PARAM_RANGES[id];
    if (!r) return v;
    return Math.min(r[1], Math.max(r[0], v));
}

// base 可以是：表情键字符串 / 表情定义对象 / 已经展开的 {ParamXxx: value} 扁平表。
// 返回扁平表，可再次作为 base 传入 → 支持多次叠加。
function _asFlatParams(base) {
    if (!base) return {};
    if (typeof base === 'string') return flattenParams(getExpression(base));
    if (base.params) return flattenParams(base);
    const out = {};
    for (const id of Object.keys(base)) {
        const v = +base[id];
        if (isFinite(v)) out[id] = v;
    }
    return out;
}

// 纯函数：在 base 表情上叠加若干微表情，返回合成后的【参数 id → 数值】扁平表。
//   modifiers: 字符串或数组。字符串优先按 MICRO_EXPRESSIONS 查（增量）；
//              查不到则按表情键处理（朝那张脸的方向插值）；
//              对象则视为字段增量（键以 'Param' 开头时视为扁平表增量）。
//   weight:    0~1，默认 0.5；越大叠加越明显。
// 不修改任何入参，输出全部 clamp 在 PARAM_RANGES 内。
function blendExpressions(base, modifiers, weight) {
    const out = _asFlatParams(base);
    const w = (typeof weight === 'number' && isFinite(weight))
        ? Math.min(1, Math.max(0, weight)) : 0.5;
    let list = modifiers;
    if (!Array.isArray(list)) list = (list == null) ? [] : [list];

    const addFieldDelta = (fields, scale) => {
        for (const field of Object.keys(fields)) {
            const ids = PARAM_IDS[field];
            const d = +fields[field];
            if (!ids || !isFinite(d)) continue;
            for (const id of ids) out[id] = _clampParam(id, (out[id] || 0) + d * scale);
        }
    };

    for (const mod of list) {
        if (!mod) continue;
        if (typeof mod === 'string') {
            const micro = MICRO_EXPRESSIONS[mod];
            if (micro) {
                addFieldDelta(micro, w);
            } else {
                // 表情键 → 朝目标表情插值（用于"笑 + 惊讶"这类跨表情混合）
                const target = flattenParams(getExpression(mod));
                for (const id of Object.keys(target)) {
                    const from = out[id] || 0;
                    out[id] = _clampParam(id, from + (target[id] - from) * w);
                }
            }
        } else if (typeof mod === 'object') {
            const looksFlat = Object.keys(mod).some((k) => k.indexOf('Param') === 0);
            if (looksFlat) {
                for (const id of Object.keys(mod)) {
                    const d = +mod[id];
                    if (isFinite(d)) out[id] = _clampParam(id, (out[id] || 0) + d * w);
                }
            } else {
                addFieldDelta(mod, w);
            }
        }
    }
    return out;
}

// 取某个情境的默认微表情（供 model-interaction 用）；不认识返回 null。
function microForSignal(signal) {
    if (!signal) return null;
    const s = String(signal).toLowerCase().trim();
    return MICRO_BY_SIGNAL[s] || null;
}

module.exports = {
    EXPRESSIONS,
    EXPRESSION_KEYS,
    PARAM_IDS,
    ALL_PARAM_IDS,
    EYE_BALL_Y_DOWN,
    PARAM_RANGES,
    MICRO_EXPRESSIONS,
    MICRO_BY_SIGNAL,
    getExpression,
    flattenParams,
    blendExpressions,
    microForSignal,
};
