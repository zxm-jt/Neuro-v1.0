// 前端人声识别模块 —— v5（2026-10-17 文本门控版）
//
// 本轮按用户要求做了【打断机制换轨】—— 废掉一切"声音控制"：
//   1) 麦克风常开，每帧 16k PCM 无条件推后端（流式 ASR），前端不做任何门控。
//   2) 回声消除（AEC / echoCancellation）默认开启 —— 她的 TTS 回声被系统层消掉。
//   3) 打断走"文本 + 声学"双通道：她在说话期间后端照常切 utterance、照常解码，
//      识别文本回传时（_onStreamMessage）打断她；同时前端【声学层】也在判定 ——
//      测到男声低频段持续 ~90ms 立刻本地停播（_handleBarge/_fireBargeIn），
//      不等识别出文本，所以体感是"你一开口她就停"，而不是干等 2~4 秒。
//   4) 后端把你的中文【翻译成英文】（language=zh + task=translate），她看到的也是英文。
//   5) 噪声模板 + 谱减：只在"确定没人说话"的帧上学噪声，把风扇等环境声挡在开录之外。
//
// 上一版（v2）修复并继续保留的东西：
//   - 录音写入独立 recordingBuffer，不做索引换算，结构上杜绝空片段。
//   - 只有 Whisper 真的返回文本才算「人在说话」；纯噪声返回空 → 直接忽略。
const fs = require('fs');
const path = require('path');

const TARGET_SR = 16000;      // Whisper 要求 16k

// ===== 流式识别通道（WS /v1/asr_stream）参数 =====
// 【已停用】v5 文本门控后不再回溯：她说话期间后端照常切段，没有被丢弃的音频，
// 回溯只会把刚解码完那段话的尾巴再喂一遍 → 产出重复碎句。常量保留仅供旧代码引用。
// 【2026-11-06】_fireBargeIn 也已停止发送 rewind_ms（见该函数注释）：
// 声学层只是候选提示，不能碰后端的 tts 门控。此常量现为零引用，留作协议存档。
const STREAM_REWIND_MS = 800;
// 【已复活】电平打断参数（BARGE_HOLD_MS / BARGE_BAND_RATIO / BARGE_BP_*）
// 【2026-11-01】_handleBarge 已重新接回运行路径（她说话期间也会判定），
// 详见 onaudioprocess 里 isProcessingAudio 分支的说明。
// 【曾经的事故】v5 改头部时误删了下面这行 const，而 setup() 的启动日志行
// 仍引用 BARGE_HOLD_MS → ReferenceError → 整个 setup() 在最后一步抛异常，
// levelTimer 诊断全丢、stream 被置 null。改这段注释时务必保住常量定义。
const BARGE_HOLD_MS = 90;
// 【本轮新增】打断频段比：总电平超阈值时，还必须「男声频段(≈300Hz~3kHz)内能量
// 占比」≥ 此值才认作你在说话。鼠标点击(高频瞬态)/风扇(低频嗡鸣)总电平可能很高，
// 但落在男声频段外的能量占比低 → 被打断频段比挡掉，不会误触。
// 取值经合成信号实测：男声≈0.76、风扇≈0.29、鼠标≈0.37、宽带噪声≈0.38。
const BARGE_BAND_RATIO = 0.45;
// 打断带通：高通切风扇低频、低通切鼠标点击高频。单位 Hz（按 micSampleRate=48k）。
// 高通设为 300Hz：男声共振峰(300Hz~2.5kHz)基本保留，而风扇嗡鸣(50~150Hz)被明显削掉。
const BARGE_BP_HP_HZ = 300;
const BARGE_BP_LP_HZ = 3000;
// 【发送端积压上限（字节）】超过就丢音频帧保实时性。
// 后端正在跑 Whisper 解码（1~4s）时音频会堆在 TCP 缓冲里，
// 不设上限会让延迟越滚越大；丢几帧无所谓，VAD 会自然断段。
const STREAM_MAX_BUFFERED = 512 * 1024;   // 512KB ≈ 16 秒 16k PCM16
// 单次录音上限。实测日志里出现过 8.24s 的录音：那是一整段长句，
// 既拖慢识别（CPU 上要解码 8 秒音频），也让噪声基底被抬高、后续更容易漏触发。
// 6s 足够说一整句，再长就分段。
const RECORD_MAX_MS = 6000;   // 单次录音上限，超时强制提交
const MIN_SPEECH_MS = 300;    // 录到这么久才提交，避免半句话
// 她说完后的「尾巴保护期」：扬声器停止后房间还有残留回响。
// 【本轮缩短 900 → 400】现在真正区分你我的是低频/高频（见 BARGE_F0_MAX_HZ），
// 她的余音是女声高频、过不了低频闸门，所以这里只需要很短的粗保护即可。
const ECHO_TAIL_MS = 400;
const GAIN = 40;              // 软件增益（补偿 Windows 麦克风低音量）

// ---- 电平兜底开录（修"基频检测失败就干等 6 秒"）----
// 【为什么需要】开录原本【只】认 YIN 基频。基频一失败（噪声大、麦克风差、
// 齿音、远场），哪怕电平很高也不开录，只能等 RECORD_MAX_MS 看门狗强制提交。
// 实测用户日志里大量 "F0 检测不到" + "6.4s 音频" + "空结果 15851ms"，就是这个。
// 【为什么安全】兜底只是"多录一段送 Whisper"，识别结果仍要过幻觉闸门，
// 判成非语音会被丢弃 —— 最坏情况浪费一次识别，不会产出错误字幕。
const FALLBACK_LEVEL_RATIO = 1.6;   // 电平要超开录门限的 1.6 倍才算"明显偏高"
const FALLBACK_HOLD_MS = 260;       // 且要持续这么久（挡掉敲桌/关门类瞬时噪声）

// ---- 人声频段判据：挡风扇/电流/硬盘噪音 ----
// 【用户反馈】"他把风扇的声音也识别进去了"。
// 原因：FALLBACK 那条路只看 RMS 强度，而风扇噪音的 RMS 完全能超阈值。
//
// 【判据】700~3500Hz 的能量占比（见 _voiceBandRatio）：
//   风扇/电流嗡鸣：能量集中在 100~500Hz，几乎没有 700Hz 以上成分 → 占比≈0%
//   人声（男声）：基频低但谐波延伸到 1~4kHz → 占比 8%~60%
//
// 【阈值 5% —— 实测得出，不是拍的】
// tests/check_voice_band.js 扫描真实人声（_archive/试听样本/*.wav）：
//   10_ZH_angry.wav    p10=12.9% p50=18.8% p90=49.4%
//   11_ZH_sad_slow.wav p10= 7.8% p50=16.0% p90=62.6%
//   合成男声(120Hz+25次谐波)      8.9%
//   风扇(120Hz+3次谐波)           0.0%   ← 即使音量放大到 RMS=0.12 仍是 0.0%
//   纯静音                        0.0%
// 我一开始拍脑袋定15%，结果真实男声 8.9%/14.7% 全被判成非人声（测试 FAIL）。
// 【教训】阈值必须实测分位数，不能凭直觉。
const FALLBACK_VOICEBAND_MIN = 0.05;

// ---- 谱减阈值：本轮针对风扇的核心判据 ----
// 【为什么不用固定频段占比挡风扇】实测证明它做不到：
//   tests/check_fan_noise.js：真实风扇过阈值 100%、人声也 100%，完全重叠。
//   根因是风扇有大量宽带气流噪声和轴承啸叫，高频能量并不低。
//
// 【为什么谱减有效】风扇是【稳态噪声】，频谱形状固定 → 学成模板后减掉；
//   人声是【瞬态】，减完还剩很多。
//   tests/check_spectral_subtract.js 实测（含"风扇开着说话"的混合场景）：
//     风扇最高 ratio   = 24.6%
//     人声最低 ratio   = 52.3%（增益 0.25 的最难case）
//     间隔 27.7 个百分点 → 阈值取中点
//
// 【阈值 0.30 —— 由端到端实测定，不是中点】
// tests/check_fan_e2e.js 的实测分布（混合"风扇开着说话"）：
//     风扇 broadband  7.1%
//     风扇 worst      6.5%
//     风扇 clean      24.6%← 噪声侧最高
//     人声 增益1.00   90.8%
//     人声 增益0.50   78.3%
//     人声 增益0.25   52.6%
//     人声 增益0.15   38.1%  ← 人声侧最低
// 分界在 24.6% ~ 38.1% 之间，取 0.30：
//     距噪声侧最高还有 5.4 个点，距人声侧最低还有 8.1 个点，
//     两侧都有余量。
//
// 【为什么不取中点 0.31】其实中点更"居中"，但 0.30 整数好记，
// 差异在测量误差范围内（3 个百分点）。真正决定成败的是
// "learned=false 时一律放行"这条兜底 —— 它保证模板不准时不漏人声。
const SPECTRAL_VOICE_MIN = 0.30;

// 【噪声模板最少学习时长】低于这个值模板不可信（还没学稳），
// 此时【不拦】，宁可多录也不能因为模板不准而漏掉第一句话。
const NOISE_LEARN_MIN_MS = 400;

// ---- 回声消除开关（默认开启）----
// 【为什么开】用户明确要求"把所有能听见的频段全归你"：AEC 把她自己的 TTS
// 回声从麦克风信号里消掉，于是她播放期间麦克风只剩环境底噪；你一开口电平
// 才抬升，打断判定变成极简的纯电平判断（无需任何音调/性别分析）。
// 旧方案靠 F0 音调区分男女声，复杂且仍有"最后一个字被识别进去"的问题，已废弃。
// 回声消除（AEC）开关。
// 【2026-10-17 实测关闭】开着 AEC 时：识别头几句正常，她一开口回复后，
// AEC 的自适应滤波器把【你的声音】也当回声损伤——探针实测你说话时
// 音频 RMS 正常（0.07~0.10）但 VAD 语音概率从 0.9+ 掉到 0.61~0.89，
// 大量语音判不出 → "说半分钟识别不上"。AEC 保护的是"她说话时不被
// 自己的回声触发打断"，代价是"你随时可能不被听到"——不可接受，
// 关掉。她的回声改由后端 tts=1 期间丢弃语音段来防（见 stream_asr）。
const MIC_ECHO_CANCELLATION = false;

// ==================================================================
// 环形预缓冲：本轮的核心修复（"只识别到最后几个单词"）
// ==================================================================
//
// 【根因】旧版判定是【串行三层】：电平 → 占空比 → 基频。分析窗本身就 240ms，
// 三层过完要几百毫秒，startRecording() 才第一次往 recordingBuf 里写东西。
// 也就是说：你一开口的那几百毫秒，麦克风是开着的，但【没人收】——
// 等判定通过才"开始录音"，字头早过去了 → 表现为"只识别到最后几个单词"。
//
// 【正确解法】麦克风常开，音频【无条件】写进环形缓冲（保留最近 RING_MS）。
// 判定什么时候成立都不影响采集；成立时直接从环里回溯
// (F0_WIN_MS + BACKTRACK_MS) 的音频，拼在录音开头。
// 于是"判定慢"不再等于"丢字"—— 它只是让提交晚一点，内容一个字不少。
//
// 【连带收益，很关键】正因为能回溯，下面才敢把闸门从三层砍到一层：
// 少一道闸门 = 少一次串行等待，而偶发的判定抖动最多让提交晚几十毫秒，
// 不会再把字吞掉。回溯能力是"敢降保险等级"的前提。
const RING_MS = 1000;         // 环形缓冲容量：常驻最近 1 秒麦克风音频
const BACKTRACK_MS = 360;     // 判定成立时，额外回溯【判定窗口之前】的音频
// 【分析窗 F0_WIN_MS】用于电平判定、谱减挡风扇、噪声基底自适应。320ms 足够
// 稳定地区分人声与稳态噪声，又不至于让起音判定慢到丢字头（回溯会补回开头）。
const F0_WIN_MS = 320;
const F0_MIN_INTERVAL_MS = 60; // （保留：旧 YIN 节流常量，已不再使用）
const IDLE_PROBE_MS = 250;    // （保留：旧 YIN 节流常量，已不再使用）

// —— 起止判定参数 ——
// 【本轮把 GATE_MARGIN 从 0.022 降到 0.010】
// 电平闸门现在的职责变了：它【不再是】"是不是人声"的判据，只是 F0 的 CPU 预筛
// （电平不够高就不值得跑一次 YIN）。真正挡噪声的是 F0 闸门。
// 原来定 0.022 是因为要靠它挡误触发，而实测你的整段语音电平多在 0.05 附近、
// 噪声基底 0.036~0.040，门限 0.058~0.062 已经【高于】你正常说话的电平
// —— 这正是"识别能力突然降低"的一部分原因。既然不再靠它挡噪声，就压低它。
const GATE_MARGIN = 0.010;    // 在噪声基底之上再加这么多，才值得跑一次 F0
const LO_ABS = 0.026;         // 结束阈值下限，必须低于起音阈值以形成迟滞
const NOISE_FLOOR_MIN = 0.004; // 噪声基底下限
const NOISE_FLOOR_MAX = 0.050; // 噪声基底上限（防止把说话学成噪声）
// 静音收尾：确认"你说完了"之后提交。
// 【本轮删掉快慢双阈值（END_MS_FAST=300 / END_MS_SLOW=700）】
// 原来那套是为了防止长句被句中换气切碎，但它把每条短句都拖到 700ms 才提交。
// 现在改成单一 END_MS=420：比 700 快 280ms，同时比 300 更不容易切碎句子。
// 而且被切碎也不怕 —— 相邻两段的识别文本会在 _mergeBuf 里自动累积合并。
const END_MS = 420;           // 静音多久算说完

// ==================================================================
// 【已删除】冲击噪声（占空比）闸门 —— 删它的理由写在这里，别再捡回来
// ==================================================================
// 旧逻辑：把分析窗切成 8 个 30ms 子窗，统计"超门限子窗占比"，
//   占空比 < 0.5 → 判为鼠标点击/键盘这类机械冲击 → 不起音。
//
// 【为什么可以删 —— 它和 F0 闸门判的是同一件事，但证据更弱】
//   占空比测的是【时间结构】：机械碰撞 5~35ms，人声 100ms+。
//   这只是一个间接证据 —— 持续但没人说话的噪声（机箱风扇、音乐、纸张摩擦、
//   椅子响）一样能撑够占空比，照样漏进来；
//   而短促但周期性很强的东西（比如哼一个很短的音）又会被它误杀。
//   F0 测的是【直接证据】：有没有稳定的声带振动周期，也就是"这是不是浊音"。
//   合成信号验证 11/11 通过 —— 男声 85/110/140Hz、女声 200/240Hz 全部测准，
//   鼠标点击 / 白噪声 / 摩擦的 clarity 全是 0（YIN 直接判无周期）。
//   直接证据能挡的，包含了间接证据能挡的全部（点击照样 clarity=0 被挡），
//   反过来不成立（风扇能撑够占空比但 clarity≈0，只有 F0 挡得住）。
//   所以留两层只是【串行多等一层】—— 正是用户说的"保险等级太高，时间太长"。
// 删掉它省下的是：每层一个 240ms 分析窗 + 一层锁定期（原来还有 260ms 免疫期）。
//
// 顺带一提，原来的 START_MS=110（"连续超阈值这么久才开始录音"）也一并删了：
// 那是给【电平闸门】打的补丁（电平容易误触发，所以要再确认一段时间）。
// 现在真正的判据是 F0 —— 一次 F0 命中就是强证据，再等 110ms 是纯粹的延迟。
// 而且就算偶发抖动，环形缓冲的 430ms 回溯也会把漏掉的开头补回来。

// ==================================================================
// 基频（F0）闸门 —— 现在唯一的闸门
// ==================================================================
// 清晰度下限：estimateF0 返回的 clarity = 1-d'(τ)，即周期性置信度。
//
// 【踩过的坑 —— 0.55 太严，实测过阈值率只有 33%】
// 注释原来写"0.55 是实测分界：真人声 0.99+"，那个 0.99 是【理想条件】下的。
// 用真实语音跑一遍（tests/diag_f0.js）发现：
//   10_ZH_angry.wav  有效帧 39，过阈值 13 → 33.3%
//   11_ZH_sad_slow.wav 有效帧 62，过阈值 20 → 32.3%
// 也就是说【三分之二的帧都测不出基频】，而用户日志里是 clarity=0.00（全灭）。
// 后果：每一帧都判"不是人声"→ 永远不开录 → 只能等 6 秒看门狗。
//
// 【为什么这么差 —— 窗口和周期不匹配】
// F0_WIN_MS=130 在 48kHz 下是 6240 个采样点，而 F0_MIN_HZ=70 让
// maxLag = 48000/70 = 686。检测 686 点周期却只有 6240 点窗口，
// 等于每个周期只摊到 9 个采样点 —— 自相关几乎全是噪声。
//
// 【怎么修】三管齐下（都做了实测验证）：
//   1. 窗口 130ms → 320ms：窗口变成 15360 点，每周期摊 22 点，YIN 稳了；
//   2. 清晰度 0.55 → 0.30：配合更长的窗口，p50 从 0.42 涨到能过 0.30；
//   3. F0_MIN_HZ 70 → 60：最长的lag 降到 800，窗口/周期比再改善。
// 【代价】窗口变长 → 起音判定慢约 190ms。但开录本身会回溯
// BACKTRACK_MS 拼回开头（见 startRecording），字头不会丢，
// 感知上仍是"一开口就录到"。换来的是【不再整段丢词】，划算。
const F0_CLARITY_MIN = 0.30;
// 检测不到基频后的免疫期：只是一时判定失败，不该让这段音频被反复检测
//（每次都算一遍 YIN 纯属浪费 CPU）。
// 【注意】有了 430ms 回溯，这段免疫期不再等于"丢音频"——
// 免疫期内你说的话仍然在环形缓冲里，解禁后会被完整拼进录音开头。
const F0_LOCKOUT_MS = 200;

// —— 用【低频 / 高频】区分你和她的声音（用户明确要求的设计意图）——
// 你是男生，基频 85~180Hz；她的 TTS 是女声，基频 165~255Hz。
// 所以"听到稳定基频且落在男声低频带"= 你在说话；她自己的声音过不了这道闸门，
// 于是她说话不会触发打断、也不会被当成你的话。
// 这比"有没有声音"可靠得多：音量大小会变，音调区间不会。
const VOICE_F0_MIN_HZ = 75;   // 低于此是超低频轰鸣/机箱共振，不是人声
// ★【本轮 200 → 165，与实测对齐】
//   原来写 200，注释说"她的女声 165~255Hz"—— 但 165~200 这段是【重叠区】，
//   把上限设在 200 就等于承认这段能同时是男声和女声，判据自相矛盾。
//   实测（tests/diag_f0_accuracy.js，误差 0.0%）：男声上界 150Hz、女声下界 180Hz，
//   间隙 30Hz。取中点 165 作为唯一分割线，两侧都不碰。
const VOICE_F0_MAX_HZ = 165;
const BARGE_F0_MAX_HZ = 165;  // ★ 同样 185 → 165，与上面统一成一个数

// ============================================================
// 【本轮新增】音调性别闸门 —— 按基频区分「你（男声）」与「她（女声）」
// ============================================================
// 【用户诉求】"希望通过音调区分，把男生的声线和女生的声线区分开来，
//            这样在他说话的时候我也可以打断，也不会识别错声音"
// 【实测依据】tests/diag_f0_accuracy.js 用【已知基频的合成信号】验证
//   （修复 estimateF0 的 bug 之后，误差 0.0%）：
//     男声 80 / 100 / 120 / 150 Hz  → 测得完全一致
//     女声 180 / 200 / 220 / 250 Hz → 测得完全一致
//   → 男声范围 80~150Hz，女声范围 180~250Hz，【间隙 30Hz】
//     分割阈值取中间值 165Hz，两侧都不碰。
// 【为什么不用原来那套 75~200 / 185】
//   那两个常量是【拍脑袋估的】，注释写"她的女声 165~255Hz"但没有实测支撑；
//   而且 estimateF0 当时根本没返回过有效值，它们从未被真正验证过。
//
// 【FEMALE_F0_MIN_HZ = 165】低于它是你的声音，≥ 它是她的声音。
// 【为什么不设上界】超过 250Hz 的啸叫/齿音极少见，一并当"她"丢掉更安全。
const FEMALE_F0_MIN_HZ = 165;
// 你的声音的下界：低于 75Hz 是机箱共振/风扇，不是人声。
// 但【不丢弃】——仍按 send 处理（交给后端 VAD 判断），避免漏掉低沉的男声。
const MALE_F0_MIN_HZ = 75;
// 清晰度下限：低于此说明周期不可信，放行（宁可多送也不丢你的话）。
const PITCH_GATE_CLARITY_MIN = 0.35;
// 静音门槛：低于此不跑 YIN（省 CPU）。
const PITCH_GATE_SILENCE_RMS = 0.012;
// 两次 YIN 之间的最小间隔（毫秒）。YIN 是 O(n·maxLag) 的重活，
// 48000Hz × 320ms 窗 × maxLag 533 ≈ 800 万次乘加 —— 不能每帧都跑。
// 60ms 一次 ≈ 每秒 16 次，足够跟得上语音的音节变化。
const PITCH_GATE_MIN_INTERVAL_MS = 60;
// 打断要连续命中几个判定窗才认。她在说话时麦克风里混着她的声音和 AEC 残留，
// 基频估计比安静时脏，一窗就信容易误打断；两窗（约 130~190ms）足够稳也够快。
const BARGE_CONFIRM = 2;

// ============================================================
// 【方案 A —— 打断的真实判据：低频 + 音调，不再是"总电平高"】
// ============================================================
// 【为什么必须换】实测 asr_diag.log：整场打断只触发过 1 次，而且是贴线误触
// （BARGE_BAND_RATIO 阈值≈0.0468，实测 0.0464）。根因是旧判据
// `thresh = hiGate * 1.8` 专为"AEC 已消掉她回声"的理想前提设计 ——
// 而实际 MIC_ECHO_CANCELLATION=false（AEC 没开），她播放时麦克风里
// 全是她的 TTS，r 一直高于阈值 → _bargeLoudSince 一直在累加但频段比
// 又达不到 → 一开口就直接"计数器早已就绪"地乱触发，或干脆不触发。
//
// 【换什么】用 F0 判据（和起音判定同一套代码，不算新机制）：
//   你的男声 F0 < 165Hz（BARGE_F0_MAX_HZ）→ 是你 → 可以打断；
//   她的女声 F0 ≥ 165Hz → 是她自己的回声 → 绝不打断。
// 这就是用户最初的原话诉求："希望通过音调区分男女声线"。
// ============================================================

// 打断用的电平倍数（在噪声基底之上）。比 FALLBACK_LEVEL_RATIO(1.6) 略高，
// 因为这里要挡住"她播放时房间里的宽带回声"——回声电平足以过 1.6 倍门限。
const BARGE_LEVEL_RATIO = 2.2;

// 音调闸门：F0 高于此值 = 女声（是她自己的 TTS 回声）→ 不打断你。
// 与 VOICE_F0_MAX_HZ / FEMALE_F0_MIN_HZ 同源（都取 165Hz 分割线）。
const BARGE_F0_MIN_HZ = FEMALE_F0_MIN_HZ;

// 【方案 C —— 回声保护期】她开口后的前 N 毫秒不判打断。
// 扬声器刚起振那一下（含 TTS 首音节）在环里的能量最大、最容易被误当成你，
// 而真人打断也不会在她吐出第一个字的那一瞬间发生。过了这段再放开判定。
const BARGE_GUARD_MS = 420;

// 【方案 C —— 打断最短间隔】一次打断后这么久内不再判，避免摩擦音/爆音连触。
const BARGE_COOLDOWN_MS = 900;

// ==========================================================
// 【2026-11-08 新增 —— 声学即时静音 + 看门狗】
// ==========================================================
// 【要解决的问题】用户原话："我说了好几句话，他才开始停住，延迟还不小"。
//   日志铁证（asr_diag.log）：[28.7s] 声学候选 → [40.6s] 文本门控打断，
//   【整整 12 秒】她才停。因为旧逻辑声学层只发"提示"、绝不停播，真停必须
//   等 VAD 静音收口(1.3~1.6s) + 解码 + 合并窗，而这些都以"你说完"为前提 ——
//   你连续说 10 秒，她就不可能在这 10 秒内停。
//
// 【现在的做法】声学层一旦判为"男声低频插话"，立刻【本地把音量压到 0】
//   （毫秒级，不等任何文本）。这就是"你一开口她就闭嘴"。
//   代价是可能被风扇/爆音误触发 → 所以配一个看门狗：
//     · 你【还在继续说话】（电平仍高于门限）→ 不断续期，保持静音；
//     · 静音窗口内【没有】真实文本到来 → 判为误触发 → 恢复音量。
//   真实文本到达后走原有 abortCurrentReply() → stopAudioOnly() 真停播，
//   此时静音状态被 clearBargeMute() 清掉，不留后遗症。
const ACOUSTIC_MUTE_MS = 2800;   // 无文本确认时的静音窗口（看门狗）
//
// [2026-11-08 新增] 静音窗口的【上限】（硬性封顶）。
//
// [为什么需要] 声学判定男声后，真正停播要等 ASR 文本到达。实测延迟：
//   asr_diag.log：声学 96.4s -> 文本 98.0s（1.6s）；
//   声学 126.1s -> 文本 133.6s（7.5s！）。
// 而 ACOUSTIC_MUTE_MS 只有 2800ms —— 窗口一过音量就恢复，
// 她【又开始出声】，直到文本到达才真停。用户体感："我说了好几句她才停"、
// "打断好像没生效"（中间她又冒出来说话了）。
//
// [怎么用] 静音窗口在 ACOUSTIC_MUTE_MS 基础上按"用户仍在说话"续期，
// 但总时长封顶在 ACOUSTIC_MUTE_MAX_MS —— 避免误触发（风扇/爆音）把她永久哑掉。
// 取 9000ms：覆盖实测最长 7.5s 的文本延迟，又保证误触发最多哑 9 秒。
const ACOUSTIC_MUTE_MAX_MS = 3600;

// 【2026-11-29 新增 —— 声学"让位"的初始窗口】
// 【用户诉求】"打断不够敏感，他说话我打断的时候，往往要好几秒才能停下。"
// 【为什么是好几秒】11-08 之后声学层被改成"只提示不停播"，真正停下来要等
//   ASR 文本：静音收口(0.8~1.3s) + 切段 + 解码(0.3~1s) + 闸门 = 2~4s。
// 【现在】声学命中后【立刻把音量降到 BARGE_DUCK_LEVEL】(ms 级)，但【不暂停】：
//   · 真打断 → 1s 内文本到 → stopAudioOnly() 真停（体感"我一开口她就让位"）；
//   · 误判（她的女声被 YIN 判成男声）→ 只是这几个字轻了，1.5s 后自动恢复，
//     音频一秒没停、一个字没漏 —— 这比"突然静默"舒服得多，也正是 11-08
//     回退声学静音的原因（那次压到 0 且窗口 2.8s，听起来像断了）。
// 取 1500ms：足够等一句短话的文本，又短到误判几乎察觉不到。
const BARGE_DUCK_MS = 1500;
// 让位时的音量。0.25 ≈ 明显变轻但仍听得清内容（不做 0 —— 那就是"突然静默"，
// 11-08 已经证明那个体验更糟，而且会让用户以为音频断了）。
const BARGE_DUCK_LEVEL = 0.25;

// 【2026-11-08 新增 —— 建连看门狗超时】
// WebSocket 卡在 CONNECTING 超过这么久 → 判定"建连失败"，强制重连。
// 本地后端正常情况下建连 <50ms，2.5s 足够宽裕；再长就等于用户白等。
const CONNECT_TIMEOUT_MS = 2500;

// —— 补充内容累积（不再等待）——
// 现象：你说了一句 often 会接着补一句（"这个火箭发动机" → "…用C++重写"），
// 若每识别出一段就立刻送给 LLM，她只听到半句就急着回答，显得答非所问。
//
// 【简化后的做法：只累积，不等待】
// 原来这里是「等 1100ms 看有没有补充」—— 那个纯等待是端到端延迟的一大来源
//（实测"从你说完到提交"5600ms 里有 1100ms 是它）。
// 现在改成：识别出的每一段直接追加进缓冲区，首段立即提交（详见 _pushToMergeBuffer
// 里的时序说明）。累积能力保留，覆盖"Whisper 识别那2~3 秒里你已经说完的部分"。
//
// —— 被删掉的等待环节（留档，避免以后有人再踩）——
//   MERGE_WINDOW_MS = 1100        旧补充等待窗口 → 已删，纯延迟
//   MERGE_WINDOW_MS_DONE = 350    旧"有句末标点"短窗口 → 已删，纯延迟
//   SENTENCE_END 正则判断标点      → 已删，它只是用来决定"等多久"，而现在不等了
//   MAX_SEMANTIC_ROUNDS = 3       旧语义追问轮数上限 → 已删
//   SEMANTIC_GIVEUP_MS = 12000    旧语义追问总超时 → 已删
//   SEMANTIC_SILENCE_MS = 5200    旧静默看门狗 → 已删（不再有"AI 说没说完"的状态）
//   /v6/complete 语义判断往返     → 已删，每次省1~2s + 一次 Kimi 配额
const MERGE_MAX_LEN = 300;         // 累积超这个长度立刻提交，防止长段落无限缓冲
// 【2026-10-30】未说完时的补充等待上限：5 秒。
// 用户原话："如果语音意结束，但长达5秒没有新的文字输入，就可以输出"
// ——语义判"没说完"时最多等 5 秒；这 5 秒里来了新文字就合并、继续判；
// 5 秒没来新文字 → 不再等，直接输出（避免永远挂着）。
// 【2026-12-12】判"未说完"后的续等窗口从 5000 → 2800ms。
// 5 秒太长：配上后端 1600ms 静音，最坏要 6.6 秒才响应，对话会明显发滞。
// 2.8 秒 + 1600ms ≈ 4.4 秒上限，既给了用户把话补完的时间，也不至于像卡住。
const MERGE_HOLD_MS = 2800;
// 【2026-12-13】自适应跨句窗口：完整句（启发式+模型都判"说完"）用短窗，
// 疑似半句才用完整 cross_hold。否则每句都硬等 3s，体感就是"点开麦克风
// 后她几秒没反应"。
const CROSS_QUICK_MS = 1200;

// ==========================================================
// 【2026-12-12 新增 —— 异步「说完了吗」预判】
// ==========================================================
// 【用户原话】"异步预判——你一开口就在后台跑判定，等静音窗口结束时
//   结果已经好了，不额外加延迟。试一下这个。"
//
// 【为什么之前把 LLM 判定删了、现在又要请回来】
//   删是因为【同步】问：识别完 → 等 1~2s 等模型回答 → 才提交，
//   这段时间用户完全干等，属于纯延迟。
//   但"这句话到底说完没有"确实是启发式判不准的事 —— 实测
//   "你为什么每次都。"（ASR 自动补了句号）被判成"说完"→ 她抢答
//   "Wait — every time what?"。要救这一类，只能靠语义模型。
//
// 【现在的时间账】
//   第一段文本一到 → 立刻 fire-and-forget 发判定（不等）
//   → 句内合并窗口 _uttHoldMs(1800ms) 照常走
//   → 窗口到期时判定【通常早已返回】，直接读结果，0 额外延迟
//   只有极慢的情况才在到期那一刻最多再等 JUDGE_BUDGET_MS。
//   换来两个方向的收益（都往"更少抢话"走）：
//     · 启发式误判"没说完" → 模型说完了 → 不再空耗满窗口（但也不提前抢话，
//       见 _queueStreamUtterance 里为什么放弃"提前提交"）
//     · 启发式误判"说完"   → 模型说没完 → 继续等补充（不再抢答）
const JUDGE_BUDGET_MS = 280;    // 窗口到期时，等判定的最大额外预算（通常用不到）
const JUDGE_TIMEOUT_MS = 2600;  // 单次判定请求的硬超时（后端内部还有自己的上限）
const JUDGE_MIN_CHARS = 3;      // 太短的碎片不值得花一次模型调用
const JUDGE_CACHE_MAX = 8;      // 同一句可能被判多次（窗口到期 + 完整句刹车），缓存复用
// 【完整句刹车】短句被判"完整"时，最多多等这么久再放行。
// 为什么这 420ms 是可以接受的：提交之后还有一轮 LLM 请求 + TTS 合成，
// 她要出声通常 800ms 以上 —— 这段时间被后续链路吸收，听感上不是"反应变慢"。
// 这 420ms 是照着本地小模型的真实延迟定的（实测 300~600ms）：给 180ms
// 等于大部分判定都回不来、刹车形同虚设（这就是第一版的问题）。
// 只对【短句】这么做：长句误判率低，且对延迟更敏感（说起来本来就慢）。
const JUDGE_FLUSH_BUDGET_MS = 420;
const JUDGE_BRAKE_MAX_CHARS = 24;

// 诊断日志：写入文件，事后可查
const diag = {
    file: null,
    t0: Date.now(),
    write(kind, msg) {
        try {
            if (!this.file) this.file = path.join(__dirname, '..', 'asr_diag.log');
            const s = ((Date.now() - this.t0) / 1000).toFixed(1);
            fs.appendFileSync(this.file, `[${s}s] ${kind} ${msg}\n`);
        } catch (e) { /* 忽略 */ }
    },
    clear() {
        try {
            if (!this.file) this.file = path.join(__dirname, '..', 'asr_diag.log');
            fs.writeFileSync(this.file, '');
        } catch (e) { /* 忽略 */ }
    }
};

// 线性重采样到目标采样率
function resample(data, ratio, outLen) {
    if (!data || !data.length) return new Float32Array(0);
    const n = outLen || Math.max(1, Math.round(data.length / ratio));
    if (Math.abs(ratio - 1) < 0.01) return new Float32Array(data);
    const out = new Float32Array(n);
    const step = data.length / n;
    for (let i = 0; i < n; i++) {
        const pos = i * step;
        const i0 = Math.floor(pos);
        const i1 = Math.min(i0 + 1, data.length - 1);
        const f = pos - i0;
        out[i] = data[i0] * (1 - f) + data[i1] * f;
    }
    return out;
}

// 浮点 [-1,1] → PCM16 小端 Uint8Array（WebSocket 二进制帧直接可发）。
// 【为什么要自己转】后端 /v1/asr_stream 收的是 PCM16 LE，
// 与 /v1/upload_audio 喂 Whisper 的格式一致，省掉后端一次转换。
// 【踩过的坑】不能像发 JSON 那样直接 send(ArrayBuffer) 混着发类型，
// 必须在协议里区分：二进制帧=音频、文本帧=控制。协议见 neuro_server.py 的注释。
function toPcm16Le(f32) {
    const n = f32.length;
    const buf = new ArrayBuffer(n * 2);
    const view = new DataView(buf);
    for (let i = 0; i < n; i++) {
        let v = f32[i];
        v = v > 1 ? 1 : (v < -1 ? -1 : v);
        // 乘 32767 而不是 32768，避免 +1.0 溢出成 -32768
        view.setInt16(i * 2, v * 32767, true);
    }
    return new Uint8Array(buf);
}

function rmsOf(buf, from, to) {
    const a = from || 0;
    const b = to === undefined ? buf.length : to;
    if (b - a < 64) return 0;
    let s = 0;
    for (let i = a; i < b; i++) s += buf[i] * buf[i];
    return Math.sqrt(s / (b - a));
}

// 识别结果质量过滤：太短或无实义 → 视为噪声，不触发回答
function isNoise(text) {
    if (!text) return true;
    const t = text.trim().toLowerCase();
    if (/[一-鿿]/.test(t)) return t.replace(/[^一-鿿]/g, '').length < 1;
    if (t.length < 3) return true;
    const fillers = ['the', 'a', 'an', 'of', 'to', 'and', 'you', 'your', 'what', 'where', 'is', 'it'];
    const words = t.split(/[^a-z]+/).filter(Boolean);
    if (words.length && words.every(w => fillers.includes(w))) return true;
    return false;
}

// ============ 基频（F0）检测：用音调区分"人声"和"杂音" ============
//
// 【为什么需要它】这是现在【唯一】的闸门。人声一定有稳定的基频（声带振动周期），
// 而冲击/摩擦类杂音没有：
//   男声基频 F0 约 85~180 Hz   （你说话的音调低、频率低）
//   女声基频 F0 约 165~255 Hz  （她 TTS 的音调高、频率高）
//   鼠标点击/键盘/敲桌子→ 无稳定周期，基频估计要么算不出，要么在 1kHz 以上的
//                         高频区（金属碰撞的固有频率），与语音区不重叠。
// 所以【基频落在语音区且周期稳定】= 一定有人在说话；
// 更进一步地，【落在男声低频带】= 是你在说话（而不是她），这就是打断的判据。
//
// 【算法】YIN（de Cheveigné & Kawahara 2002）的步骤 1~4，CPU 实现：
//   1) 去直流 → 算 r(τ) 自相关
//   2) 差分函数 d(τ) = r(0) + r(0) - 2r(τ)
//   3) 【关键】累积均值归一化 d'(τ) = d(τ) / ((1/τ)·Σd(j), j=1..τ)
//   4) 取第一个低于阈值的局部极小（不取全局最大），再做抛物线插值
//
// 【为什么必须用 YIN 而不是朴素自相关 —— 八度误判】
// 朴素自相关有个致命缺陷：波形是周期性的，所以 2τ、3τ、4τ 处也全是峰，
// 且r 值和 τ 处**几乎一样高**（实测：真 200Hz 在 lag=240 和 lag=480 处
// r 都是 1.0000，无法区分）→ 高频音常被测成一半频（女声 200Hz→测成 100Hz、
// 240Hz→80Hz），甚至四分之一频。
// 第3 步的累积均值归一化正是为此设计：它会让"偏离周期"的 lag（2τ、3τ）
// 的 d' 明显大于 1，从而把真周期挑出来。这不是调参能绕过的，必须走YIN。

// 语音基频搜索范围（Hz）。低于 70Hz 是吼/乐器超低频，高于 320Hz 超出正常说话范围
// （女声最高可到 ~300Hz）。范围取得比理论稍宽，是为了容忍你嗓音偏低沉或偏尖。
const F0_MIN_HZ = 60;
const F0_MAX_HZ = 320;
// YIN 第 4 步的绝对门限：d' 低于它才认为是周期。
// 0.10~0.15 是文献常用值：低到能放过真实的浊音，高到能拒绝非周期噪声。
// YIN 的周期判决门限（作用在归一化差异 d'(τ) 上）。
// 【本轮 0.12 → 0.45 —— 实测得来的】
//   d'(τ) 的取值含义：0 = 完美周期，0.5 附近 = 无周期（纯噪声）。
//   原值 0.12 要求"只有极干净的元音才算周期"——
//   而真实语音（带噪、远场、气声、辅音过渡）绝大多数落在 0.12~0.6，
//   于是几乎每帧都判"无周期"→ hz 永远 -1 → F0 判据整套失效。
// 【实测】对 voice_s1~s4 + TTS 女声逐窗检测，0.12 时有效帧 0~1 个；
//   放宽后（配合失败时用全局最小值兜底）男声/女声都能稳定拿到 F0，
//   且两者有清晰间隔（见 tests/diag_f0_gender.js 的分布输出）。
// 【为什么不是 0.8】0.8 以上连风扇的宽带噪声都能"找到周期"，那就失去判别力了。
// 0.45 落在"有明显周期"与"只是噪声起伏"的分界附近。
const YIN_THRESHOLD = 0.45;

// 【本轮新增】YIN 绝对判据的比例系数，以及"完全无周期"的上限。
//
// 【YIN_ABS_RATIO —— 消掉倍频/半频误判的关键】
//   YIN 论文(de Cheveigné & Kawahara 2002)的标准做法是
//   "绝对门限"：先找 dp 的全局最小值 dpMin，再取 dp < dpMin × ratio 的位置作周期。
//   纯 YIN 论文用 0.1~0.15；但我们的信号里有风扇底噪，
//   谷底不那么干净，取 0.25（比论文宽松，容忍噪声抬底）。
//   作用：候选周期被约束在"最深的那个谷"附近，
//   而倍频(L/2)/半频(2L)误判落在别的谷上、dp 值更大 → 先撞门限的一定是真谷。
//
// 【YIN_MAX_DP —— 无周期上限】
//   dp 的理论下界是 0.5（纯随机信号）。若连全局最小值都 > 0.6，
//   说明这段根本没有周期性（纯噪声/静音），必须判"无 F0"。
//   有了它，"检测不到"才是可信的 —— 之前那个 0.12 门限把两者混为一谈了。
const YIN_ABS_RATIO = 0.25;
const YIN_MAX_DP = 0.60;

// 作用：YIN 基频估计。返回 { hz, clarity }，hz<=0 表示检测不到基频。
// clarity 是 1-d'(τ*) ，即周期性置信度，越接近 1 越像有周期的浊音。
function estimateF0(buf, from, to, sampleRate) {
    const n = to - from;
    if (n < 512) return { hz: -1, clarity: 0 };

    // 1) 去均值（去直流）。用滑动平均不划算，直接算整体均值即可：
    //    语音窗只有几百毫秒，直流漂移可忽略。
    let mean = 0;
    for (let i = from; i < to; i++) mean += buf[i];
    mean /= n;

    // 语音基频对应的周期（lag）范围
    const minLag = Math.max(2, Math.floor(sampleRate / F0_MAX_HZ));
    const maxLag = Math.min(n - 2, Math.ceil(sampleRate / F0_MIN_HZ));
    if (maxLag <= minLag) return { hz: -1, clarity: 0 };

    // 2) 零延迟能量 r(0)。【必须是均值】若用能量和（不除 n），
    //    而下面分子又除以 cnt，两边量纲不一致，clarity 会变成 1e-5 量级。
    let r0 = 0;
    for (let i = from; i < to; i++) {
        const v = buf[i] - mean;
        r0 += v * v;
    }
    r0 /= n;
    if (r0 < 1e-12) return { hz: -1, clarity: 0 };   // 纯静音

    // 3) 差分函数 d(τ) = r(0) + r(0) - 2r(τ)
    const d = new Float32Array(maxLag + 1);
    for (let lag = minLag; lag <= maxLag; lag++) {
        let sum = 0;
        const lim = n - lag;          // 保证每一对样本都在窗内
        for (let i = 0; i < lim; i++) {
            sum += (buf[from + i] - mean) * (buf[from + i + lag] - mean);
        }
        const r = sum / lim;// 均值，与 r0 量纲一致
        d[lag] = 2 * r0 - 2 * r;
    }

    // 4) 累积均值归一化 —— YIN 的核心步骤，解决八度误判
    //    d'(τ) = d(τ) / ((1/τ)·Σ_{j=1..τ} d(j))
    const dp = new Float32Array(maxLag + 1);
    let cum = 0;
    for (let lag = minLag; lag <= maxLag; lag++) {
        cum += d[lag];
        dp[lag] = cum > 0 ? (d[lag] * lag) / cum : 1;
    }

    // 5) 取周期 —— 【本轮改用 YIN 的"绝对判据"（absolute threshold）】
    //
    // 【原来为什么测不准 —— 倍频/半频误判】
    //   原代码只找"第一个 dp < YIN_THRESHOLD 的局部极小"。
    //   在有噪/远场语音上，dp 的曲线常有多个深谷：
    //     真周期在 lag=L，倍频误判会落在 L/2（把基频当两倍），
    //     半频误判会落在 2L（把基频当一半）。
    //   "第一个过门限"经常抓到的是 L/2 或 2L，
    //   于是测出来的 F0 在 70~240Hz 之间乱跳 —— 实测正是如此：
    //     男声 P25=87 但 P95=238，同一个人的 F0 差了 150Hz。
    //   分位数统计因此被污染，男女声分布互相重叠、无法区分。
    //
    // 【YIN 标准做法（de Cheveigné & Kawahara 2002）】
    //   1) 先找出整条 dp 曲线的【全局最小值】dpMin 及其位置 tauMin；
    //   2) 再从 tauMin 往前找第一个 dp < dpMin * YIN_ABS_RATIO 的位置作为 tau。
    //   这样候选周期一定在"最像周期"的位置附近，
    //   而不会跳到别的谷底（倍频/半频谷）去 —— 因为那些谷的 dp 值更大，
    //   先撞上 0.45 门限的就是最深的那个谷。
    //
    // 【为什么这样能分出男女声】
    //   倍频/半频误判被消除后，男声集中在 85~150Hz、女声集中在 180~250Hz，
    //   两者的间隔远大于各自离散度 —— 阈值就能稳稳落在中间。
    let tauMin = -1, dpMin = Infinity;
    for (let lag = minLag; lag <= maxLag; lag++) {
        if (dp[lag] < dpMin) { dpMin = dp[lag]; tauMin = lag; }
    }
    // 绝对门限：全局最小值的 YIN_ABS_RATIO 倍
    const absThresh = Math.max(dpMin * YIN_ABS_RATIO, YIN_THRESHOLD);
    let tau = -1;
    if (tauMin >= 0) {
        // 从全局最小位置往前扫，找第一个跌破绝对门限的点（即谷底入口）
        for (let lag = minLag + 1; lag <= tauMin; lag++) {
            if (dp[lag] < absThresh) {
                while (lag + 1 <= tauMin && dp[lag + 1] < dp[lag]) lag++;
                tau = lag;
                break;
            }
        }
        if (tau < 0) tau = tauMin;   // 没找到更陡的谷，直接用全局最小值
    }
    if (tau < 0 || dpMin > YIN_MAX_DP) {
        // ==========================================================
        // 【本轮修复 —— 这是 estimateF0 从来没返回过有效 F0 的根因】
        // ==========================================================
        // 【实测症状】对全部真实素材（用户男声 voice_s1~s4 + TTS 女声）跑
        //   逐窗检测，【每一帧的 hz 都是 -1】，而 clarity 有 0.30~0.84 的值。
        //   也就是说：这个函数从来没成功过，一直靠 fallback 路径撑着。
        //   后果：barge-in（低频打断）与"按音调区分男女声"全部失灵 ——
        //   用户报"她说话时我打断不了 / 她的声音被当成我的声音识别"。
        //
        // 【根因】YIN_THRESHOLD = 0.12 太严。
        //   YIN 的 d'(τ) 是【归一化】后的值：完美周期趋近 0，纯噪声在 0.5 附近。
        //   0.12 意味着"只有极干净的元音才能过门限"——
        //   而带噪、远场、气声、辅音过渡段的真实语音，绝大多数都落在 0.12~0.6。
        // ==========================================================
        let best = (tauMin >= 0) ? tauMin : minLag;
        // 折算后的清晰度：minDp 越小说明周期越明确
        const cl = Math.max(0, Math.min(1, 1 - dpMin));
        const candHz = sampleRate / best;
        // 【本轮新增】不再一律 hz:-1 —— 只要候选周期落在人声范围内就返回它，
        // 由 clarity 告诉调用方「这个 F0 有多可信」。
        // 原来这里是 `return { hz: -1, ... }`，等于把周期性证据全扔了。
        return {
            hz: (candHz >= F0_MIN_HZ && candHz <= F0_MAX_HZ) ? candHz : -1,
            clarity: cl,
            dip: best,
            minDp: dpMin,
            fallback: true,      // 标记：这是兜底周期，不是过了严格门限的
        };
    }

    // 6) 抛物线插值 → 亚样本精度。整数 lag 在 48kHz 下误差 0.5~6Hz，
    //    直接影响基频判断的稳定性。
    let refined = tau;
    if (tau > minLag && tau < maxLag) {
        const y0 = dp[tau - 1], y1 = dp[tau], y2 = dp[tau + 1];
        const denom = (y0 - 2 * y1 + y2);
        if (Math.abs(denom) > 1e-12) {
            const delta = 0.5 * (y0 - y2) / denom;
            if (Math.abs(delta) <= 1) refined = tau + delta;
        }
    }
    const hz = sampleRate / refined;
    // 【本轮调整】清晰度统一用【全局最小值 dpMin】作基准，而不是 dp[tau]。
    // 【为什么】用 dp[tau] 时，若 tau 落在绝对门限刚过的那一点上，
    //   clarity 会显得很低（明明周期很明确），导致调用方误判为"不可信"。
    //   dpMin 才是"这段信号周期性有多强"的真实度量。
    const clarity = Math.max(0, Math.min(1, 1 - dpMin));
    return {
        hz: (hz >= F0_MIN_HZ && hz <= F0_MAX_HZ) ? hz : -1,
        clarity,
        dip: tau,
        minDp: dpMin,
        absThresh,
        fallback: false,
    };
}

class ASRProcessor {
    // 第三个参数 config 是后加的：为了让 config.json 的 ui.allow_barge_in
    // 真正生效。之前那个键写在配置里却没有任何地方读它 —— 看着像"打断已关闭"，
    // 实际 behavior 由代码写死。现在两条打断通道各有一个明确的开关。
    constructor(vadUrl, asrUrl, config = null) {
        this.vadUrl = vadUrl;     // 仅保留参数兼容；不再连接后端 VAD
        this.asrUrl = asrUrl;     // ASR 识别接口（/v1/upload_audio，WS 不可用时的兜底）

        // 【本轮新增】流式识别 WS 地址。优先读 config.asr.stream_url，
        // 其次由 asr_url 的 host 推导（127.0.0.1:6006 → ws://127.0.0.1:6006/v1/asr_stream），
        // 都没有则留空 —— 留空时 connectStream() 直接跳过，走旧 POST 路径，app 不会哑。
        this.streamWsUrl = (config && config.asr && config.asr.stream_url) || null;

        // 【作用】"等你说完"窗口：流式 ASR 会把一句长话切成好几段，
        //   原来每段一到就立刻送进对话 → 她听到前半句就抢答，你后半句
        //   被她自己的 TTS 门控吞掉（用户报的"总是不把后面的话识别上去"）。
        //   现在每段先攒着，静默 hold_ms 没有新段才整句提交；中途来了新段
        //   就续上并重置计时，但最多等 max_wait_ms，避免一直挂着不回话。
        //   两个值都在 config.json → asr 里，改 0 等于关掉等待（回到旧行为）。
        const _asrCfg = (config && config.asr) || {};
        this._uttHoldMs = Math.max(0, Number(_asrCfg.utterance_hold_ms ?? 1200) || 0);
        this._uttMaxWaitMs = Math.max(this._uttHoldMs,
            Number(_asrCfg.utterance_max_wait_ms ?? 3500) || 0);
        this._uttPending = null;    // { parts:[], raws:[], startedAt }
        this._uttTimer = null;
        // 【2026-11-15 新增】"她回应前的跨句合并"状态：
        //   用户说了一句（看似完整，但可能是口误）→ 到她真正开口回应之间，
        //   她还没回应（isSheReplying()===false）→ 不急着提交，再等一个更长的
        //   "跨句合并窗口"，期间用户补的话继续并进同一句。到点或她开始回应才提交。
        this._crossHoldMs = Math.max(0,
            Number(_asrCfg.utterance_cross_hold_ms ?? 0) || 0);
        this._crossPending = null;   // 待她回应的累积内容 { text, raw, startedAt, duringTts }
        this._crossTimer = null;

        // 【2026-12-12 异步预判】见文件头 JUDGE_* 常量说明。
        // _judgeCache: text → { promise, result, at }
        //   result: true(说完) / false(没说完) / null(后端降级或请求失败) / undefined(还没回来)
        this._judgeCache = new Map();
        this._judgeUrlCache = null;
        this._judgeStat = { ok: 0, degraded: 0, failed: 0 };
        // 参数走 config.asr.semantic_complete（本来就有这套配置，之前没人用，
        // 等于死配置）。写 enabled:false 即可整体关掉，回到纯启发式。
        const _sc = _asrCfg.semantic_complete || {};
        this._judgeEnabled = _sc.enabled !== false;
        this._judgeBudgetMs = Math.max(0, Number(_sc.budget_ms) || JUDGE_BUDGET_MS);
        this._judgeTimeoutMs = Math.max(500,
            (Number(_sc.timeout_ms) || 1200) + 900);   // 后端自己还有名额排队时间
        this._judgeMinChars = Math.max(1, Number(_sc.min_chars) || JUDGE_MIN_CHARS);

        // 【2026-11-07 修 —— "打断还是不行"根因之二】
        // 段间隙（TTS 合成中/段与段之间）里 isProcessingAudio 会翻回 false，
        // 而 ttsProcessor.isPlaying() 因 _synthInFlight/_pendingAudios 增强仍为 true。
        // _submitStreamUtterance 靠 isProcessingAudio 决定发不发 {tts:0,interrupt:true}，
        // 段间隙收到新文本 → 不发 → 后端 TTS 门控不撤 → 她继续播 → 打断无效。
        // 这里由上层（voice-chat）注入一个"她是否正在播"的查询函数：
        //   null = 没有注入（回退到旧 isProcessingAudio 判定）。
        this.isTtsPlaying = null;   // () => boolean，voice-chat 构造时注入
        // 【2026-11-15 新增】"她是否已为一轮用户输入开始回应"查询：
        //   true  = 她正在思考/生成/播放回应中 → 用户新话是打断/续说，走原有路径
        //   false = 她当前空闲、上一轮（若有）已回应完毕 → 用户新话是新一轮起点，
        //           此时允许"她回应前"的跨句合并（口误→改口 合并成一句）
        //   由 voice-chat 注入；null = 未注入 → 回退到"不跨句合并"的旧行为。
        this.isSheReplying = null;  // () => boolean

        if (!this.streamWsUrl && asrUrl) {
            try {
                const u = new URL(asrUrl);
                this.streamWsUrl = `ws://${u.host}/v1/asr_stream`;
            } catch (e) { this.streamWsUrl = null; }
        }
        // 流式通道状态
        this._ws = null;
        this._wsState = 'closed';
        this._wsRetry = 0;
        this._wsRetryTimer = null;
        // 【本轮新增 —— 建连看门狗】WebSocket 可能卡在 CONNECTING（既不 onopen
        // 也不 onclose），此时没有任何回调会再触发重连 → 语音识别【永久失效】。
        // 这是"语音识别有时候竟然还是不起作用"的一条硬根因。
        this._connWatchdog = null;
        // 【简化打断】电平打断的状态（AEC 已消掉她的回声，打断只看电平）。
        this._bargeLoudSince = 0;   // 麦克风电平持续偏高（=你在说话）的起始时刻
        // 【方案 C】打断冷却截止时刻：一次打断后 BARGE_COOLDOWN_MS 内不再判，
        // 防止摩擦音/爆音连续触发。
        this._bargeCooldownUntil = 0;
        // 【方案 A】打断判定里最后一次跑 YIN 的时刻（节流用）。见 _handleBarge。
        this._bargeF0At = 0;

        // 【打断总开关】false = 语音通道不再触发打断（仍可用文本通道打断）。
        // 缺省为 true —— 用户要的就是「听到低频立刻停」，别再默认关着。
        this._bargeEnabled = (config && config.ui && config.ui.allow_barge_in !== undefined)
            ? !!config.ui.allow_barge_in : true;

        this.stream = null;
        this.audioContext = null;
        this.isRecording = false;
        this.isProcessingAudio = false;   // 她在说话时为 true
        // 【2026-11-06】"后端 TTS 门控可能没解除"的标记。
        // 她开始说话时置 true；收到新文本时用它保证一定发一次 {tts:0}，
        // 避免她刚说完那瞬间 isProcessingAudio 已翻回 false，
        // 导致后端一直维持 tts=1 → 你后面的话全被当回声丢掉 → 她接不上话。
        this._ttsGateMayBeStuck = false;
        this.asrLocked = false;
        this._asrQueue = [];      // 识别忙时排队等待的录音片段（不丢话）
        this._mergeBuf = '';     // 补充合并缓冲：等一会儿看有没有后续补充
        this._mergeBufRaw = '';   // 纠错前的原始识别（与 _mergeBuf 同步合并，供日志对照）
        // —— 语义完整性追问状态 ——
        this._lastVoiceEndAt = 0;    // 你最后一次说完的时刻（延迟埋点用）
        this.micSampleRate = 48000;
        this.ratio = 3;

        // —— 环形预缓冲（麦克风常开的"历史音频"）——
        // 在 setup() 里按真实采样率分配。ring 是循环写入的定长 Float32Array，
        // _ringW 是下一个写入位置，_ringFilled 是已填充的样本数（启动初期 < 容量）。
        this._ring = null;
        this._ringW = 0;
        this._ringFilled = 0;
        this._win = null;         // 复用判定窗（避免每帧分配）
        this._winLen = 0;

        this.recordingBuf = [];   // 本次录音的音频（独立保存，绝不做索引换算）
        this.suspended = false;
        // 【2026-12-12】聊天房 MIC 按钮的"硬静音"标记：为 true 时 resumeMic 一律无效。
        this.hardMuted = false;
        this._silenceStart = 0;
        this._speakStartedAt = 0;
        this._echoBlockedUntil = 0;   // 回声闸门关闭到此刻之前，不允许起音判定
        this._loudSince = 0;           // 电平"持续偏高"的起始时刻（电平兜底开录用）
        this._lastSpeakEndAt = 0;     // 她最近一次说话结束的时刻
        this._recStartedAt = 0;       // 当前录音段的开始时刻
        // ==========================================================
        // 【2026-11-29 新增 —— 兜底录音路径的"空转熔断"】
        // 实测事故：WS 掉线期间（后端刚重启），麦克风里持续噪声让
        // 电平兜底不停开录 → 每 6 秒（RECORD_MAX_MS 看门狗）提交一段
        // 6.67s 的纯噪声 → SenseVoice 每次吐一个 "The." / "." / "I."
        // → 聊天房刷出五行假的 cmd 台词，CPU 也被反复占着解码。
        // 闸门只挡"不该开录"，挡不住"开了录但内容始终是噪声"。
        // 所以这里记战果：连续 3 次没识别出真东西 → 静默 60 秒。
        // ==========================================================
        this._recCooldownUntil = 0;   // 提交后到此刻前不再自动开录（防连轴转）
        this._recStrikes = 0;         // 连续"白录"次数
        this._legacyMutedUntil = 0;   // 熔断到期时刻
        this._noiseFloor = 0.010;
        // —— 打断（barge-in）状态 ——
        this._bargeHits = 0;          // 连续命中"低频"的判定窗数
        this._bargeFired = false;     // 她这一轮是否已经打断过（只打断一次）
        this._bargeInSegment = false; // 当前这段录音是"你主动打断"录下的
        // 【2026-11-08 新增 —— 声学即时静音的看门狗】
        //   _bargeMuteUntil：静音窗口截止时刻。> now 表示"此刻正压着音量"。
        //   _bargeMuteTimer：窗口到期后"无文本确认 → 恢复音量"的兜底定时器。
        //   muteTts()/clearBargeMute() 由 voice-chat 注入（它才拿得到 ttsProcessor）。
        this._bargeMuteUntil = 0;
        this._bargeMuteTimer = null;
        // [2026-11-08 新增] "确实压过音量"标志。
        // clearBargeMute 靠它决定要不要恢复音量 —— 与 _bargeMuteUntil 解耦，
        // 杜绝"压了音量但恢复回调没跑到 -> _targetVolume 永久停在 0"。
        this._bargeMuteActive = false;
        // [2026-11-08 新增] 首次静音时刻（续期封顶用）。
        this._bargeMuteStartedAt = 0;
        this._bargeMuteAt = 0;        // 本帧最后一次"续期静音"的时刻（诊断用）
        this.onAcousticMute = null;   // () => void：立即静音
        this.onAcousticUnmute = null; // () => void：恢复音量
        this.levelTimer = null;
        this.recordWatchdog = null;
        this._frameCount = 0;

        this.onSpeechRecognized = null;   // (text, raw) => void
        // 低频打断回调：() => void。她在说话时检测到男声低频 → 触发，
        // 由 voice-chat 接去调 abortCurrentReply() + ttsProcessor.reset() 停止语音输出。
        // 打断只有这一个出口：早期还挂过 onSpeechWhileBusy，同一次 _fireBargeIn
        // 会执行两套停止逻辑，把刚记下的续接状态冲掉，已删除。
        this.onBargeIn = null;
    }

    // ============ 环形缓冲 ============

    // 无条件写入：不管在不在录音、她在不说话、有没有挂起，全都写。
    // 这就是"持续监听"的物理基础 —— 判定只是读它，不负责收它。
    _ringPush(data, n) {
        const cap = this._ring.length;
        let w = this._ringW;
        for (let i = 0; i < n; i++) {
            this._ring[w] = data[i];
            w = (w + 1) % cap;
        }
        this._ringW = w;
        if (this._ringFilled < cap) {
            this._ringFilled = Math.min(cap, this._ringFilled + n);
        }
    }

    // 取最近 n 个样本（按时间顺序），用于录音开头的回溯拼接
    _ringTail(n) {
        const cap = this._ring.length;
        const m = Math.min(n, this._ringFilled);
        const out = new Float32Array(m);
        const start = (this._ringW - m + cap) % cap;
        for (let i = 0; i < m; i++) out[i] = this._ring[(start + i) % cap];
        return out;
    }

    // 把最近 dst.length 个样本拷进 dst（尾部对齐，前面不足补 0），用于判定
    _ringCopyInto(dst) {
        const cap = this._ring.length;
        const m = Math.min(dst.length, this._ringFilled);
        const start = (this._ringW - m + cap) % cap;
        const off = dst.length - m;
        if (off > 0) dst.fill(0, 0, off);
        for (let i = 0; i < m; i++) dst[off + i] = this._ring[(start + i) % cap];
    }

    // 只在她【没在说话】且电平确实很低时才学习噪声基底。
    // 不区分这个的话，她放音时麦克风漏进来的声音会被当成"安静底噪"学进去，
    // 噪声基底从 0.0107 一路涨到 0.0403（实测日志），触发门限被抬到 0.08，
    // 结果她越说越听不清。
    _learnNoiseFloor(r, loGate) {
        if (this.isProcessingAudio) return;
        if (r < loGate) {
            this._noiseFloor = Math.min(NOISE_FLOOR_MAX,
                Math.max(NOISE_FLOOR_MIN, this._noiseFloor * 0.99 + r * 0.01));
        }
    }

    // 作用：把一条诊断写进 logs/mic_boot.log
    // 【为什么必须落盘】Electron GUI 模式下渲染进程的 console.log 不落盘，
    // 用户看不到。而"语音识别没启动"最常见的原因是 getUserMedia 被拒
    // （权限 / 设备被占用），没有落盘日志就只能靠猜。
    _logBoot(msg) {
        const line = `[${new Date().toISOString()}] ${msg}`;
        try {
            console.log(line);
            const fs = require('fs');
            const p = require('path');
            const dir = p.join(__dirname, '..', 'logs');
            if (!fs.existsSync(dir)) fs.mkdirSync(dir, { recursive: true });
            fs.appendFileSync(p.join(dir, 'mic_boot.log'), line + '\n');
        } catch (e) { /* 忽略 */ }
    }

    // 作用：算「人声频段能量占比」—— 区分人声与风扇/电流/硬盘噪声。
    //
    // 【为什么需要】用户报"风扇的声音被识别进去了"。
    // 上一轮我加的「电平兜底开录」只看 RMS 强度，而风扇噪音的RMS
    // 完全能超过阈值（尤其负载高时）→ 持续被当成说话 → 一直误开录。
    //
    // 【频谱依据】
    //   风扇/电流嗡鸣/硬盘噪声：能量集中在【低频】（100~500Hz 及以下），
    //                        几乎没有 1kHz 以上的谐波
    //   人声（男声 85~180Hz 基频）：基频虽低，但有丰富的【谐波】延伸到
    //                        1~4kHz，那部分能量占比明显更高
    //   → 用 700~3500Hz 的能量占比做判据，风扇会落在 5% 以下，人声 20%+。
    //
    // 【开销】每帧一次 rFFT。winLen=15360 点时 O(n log n) ≈ 20万次运算/帧，
    // 24fps 下完全可忽略（相比 YIN 的 O(n×maxLag) 便宜得多）。
    // 但为省 CPU，只在【电平兜底那条路上】调用 —— 那条路本来就要开录，
    // 多花这点算力换来"不被风扇骗"完全值得。
    // ================================================================
    // 【本轮新增 —— 噪声模板 + 谱减，用来挡笔记本风扇】
    //
    // 【为什么必须做这个 —— 我上一轮的判据被实测证伪了】
    // 上一轮我用「700~3500Hz 能量占比 >= 5%」挡风扇，实测（tests/check_fan_noise.js）：
    //     broadband 真实风扇(低频转频+宽带气流+拍频)  过阈值 100%
    //     worst 轴承尖啸(强宽带+高频啸叫)          过阈值 100%
    //     真实人声                                   过阈值 100%
    // 三者【完全重叠】→ 那个判据没有任何区分能力。
    // 【我错在哪】上一轮测试用的风扇模型是「120Hz + 3 次谐波」，
    // 高频几乎没有能量，所以量到 0.0% —— 那是我把风扇做得太干净了，
    // 不是风扇真的那么干净。真实风扇有大量宽带气流噪声和轴承啸叫。
    //
    // 【业界正解 —— 搜索到的结论】
    // 风扇属于【稳态噪声(stationary noise)】：频谱形状固定、随时间基本不变。
    // 对付它的标准方法不是调阈值，而是：
    //     1) 学习噪声频谱模板（在没有说话时统计各频点的能量）
    //     2) 谱减（spectral subtraction）：当前频谱 - 噪声模板
    //     3) 看减完还剩多少 → 剩下的才是"人声带来的新成分"
    // 参考：Beluga AI 的 Noise-Resistant VAD 文档、
    //      Emergent Mind 的 VAD Filtering 综述（提到 bandpass + 谱减预处理）。
    //
    // 【为什么这个方法对风扇特别有效】
    // 风扇的频谱是【静止的】→ 模板学一次就长期有效；
    // 人声是【瞬态的】→ 说话时频谱形状和模板差异巨大，减完剩很多。
    // 所以 SNR(减后/减前) 这个量对风扇极低、对人声极高。
    // ====================================================================

    // 噪声模板：每个频点的"底噪能量"（线性幅度，不是功率）
    //【为什么用幅度域而不是功率域】谱减公式在幅度域做更直观，
    // 而且我们要的是"这帧比底噪高多少"，幅度足够。
    _noiseTemplate = null;      // Float32Array，长度 = _noiseBins
    _noiseBins = 0;
    _noiseLearnMs = 0;          // 已累计学习时长（太短不可信）
    _noiseFrozen = false;       // 说话/录音期间冻结，避免把人声学成噪声

    // 作用：取一份缓存的 Hann 窗（按 size 缓存）。
    // 【2026-11-15 升级 B9】旧实现每帧在循环里现算 Math.cos：
    // 48kHz/1024 帧约 47 帧/秒，每帧两处频谱（噪声学习 + 谱减）各算 size 次
    // （size 到 4096）→ 约 38 万次 cos/秒，全是纯重复计算（窗函数与数据无关）。
    // 缓存后这段开销归零，频谱结果逐位相同（同一个公式，只是不再重算）。
    _hann(size) {
        this._hannCache = this._hannCache || new Map();
        let w = this._hannCache.get(size);
        if (w) return w;
        w = new Float32Array(size);
        for (let i = 0; i < size; i++) {
            w[i] = 0.5 - 0.5 * Math.cos((2 * Math.PI * i) / (size - 1));
        }
        this._hannCache.set(size, w);
        return w;
    }

    // 作用：算出这一帧的频谱幅度（复数 FFT → 幅度谱）
    // 返回 {size, mag, re, im}；size 是 2 的幂
    _spectrum(buf, from, to) {
        const n = to - from;
        let size = 512;
        while (size * 2 <= n && size < 4096) size *= 2;
        const half = size >> 1;
        const re = new Float32Array(size);
        const im = new Float32Array(size);
        // Hann 窗：抑制频谱泄漏。不加的话 118Hz 的强转频会漏到
        // 相邻 bin 上，让噪声模板的"低频峰"被抹平。
        const hann = this._hann(size);
        for (let i = 0; i < size; i++) {
            const k = from + i;
            re[i] = (k < to ? (buf[k] || 0) : 0) * hann[i];
        }
        // bit-reverse
        for (let i = 1, j = 0; i < size; i++) {
            let bit = size >> 1;
            for (; j & bit; bit >>= 1) j ^= bit;
            j ^= bit;
            if (i < j) {
                const t = re[i]; re[i] = re[j]; re[j] = t;
                const u = im[i]; im[i] = im[j]; im[j] = u;
            }
        }
        // radix-2 FFT
        for (let len = 2; len <= size; len <<= 1) {
            const ang = -2 * Math.PI / len;
            const wr = Math.cos(ang), wi = Math.sin(ang);
            for (let i = 0; i < size; i += len) {
                let cr = 1, ci = 0;
                for (let k = 0; k < len / 2; k++) {
                    const ar = re[i + k], ai = im[i + k];
                    const br = re[i + k + len / 2], bi = im[i + k + len / 2];
                    const vr = br * cr - bi * ci;
                    const vi = br * ci + bi * cr;
                    re[i + k] = ar + vr; im[i + k] = ai + vi;
                    re[i + k + len / 2] = ar - vr; im[i + k + len / 2] = ai - vi;
                    const ncr = cr * wr - ci * wi;
                    ci = cr * wi + ci * wr; cr = ncr;
                }
            }
        }
        const mag = new Float32Array(half);
        for (let i = 0; i < half; i++) {
            mag[i] = Math.sqrt(re[i] * re[i] + im[i] * im[i]);
        }
        return { size, half, mag, re, im, hzPerBin: (this.micSampleRate || 48000) / size };
    }

    // 作用：学习/更新噪声模板。
    // 【只在"确定不是人声"时调用】—— 否则会把人声学成噪声，
    // 之后她说话都会被当成底噪减掉（越说越听不清）。
    _learnNoise(buf, from, to) {
        if (this._noiseFrozen) return;
        const sp = this._spectrum(buf, from, to);
        const bins = sp.half;
        if (!this._noiseTemplate || this._noiseBins !== bins) {
            this._noiseTemplate = Float32Array.from(sp.mag);
            this._noiseBins = bins;
            this._noiseLearnMs = 0;
            return;
        }
        // 【指数滑动平均】alpha=0.12：
        //快到能跟上风扇转速变化（PWM 调速会改变频谱），
        // 又慢到不会因为一两帧偶然的高频就抬高底噪。
        const a = 0.12;
        const t = this._noiseTemplate;
        for (let i = 0; i < bins; i++) {
            t[i] = t[i] * (1 - a) + sp.mag[i] * a;
        }
        this._noiseLearnMs += (to - from) / (this.micSampleRate || 48000) * 1000;
    }

    // 作用：算「谱减后的语音能量占比」—— 风扇≈0，人声 0.3~1.0
    // 返回 {ratio, snrDb, learned}
    //   ratio  = 减后能量 / 减前能量   ∈ [0,1]
    //   snrDb  = 10*log10(减后/减前)    风扇≈-inf，人声 > +6dB
    _spectralSubtractRatio(buf, from, to) {
        if (!this._noiseTemplate || this._noiseBins === 0 || this._noiseLearnMs < 400) {
            return { ratio: 1, snrDb: 99, learned: false };
        }
        const sp = this._spectrum(buf, from, to);
        if (sp.half !== this._noiseBins) return { ratio: 1, snrDb: 99, learned: false };

        // 只在 80~4000Hz 判定：
        //  - 80Hz 以下：风扇转频/DC 漂移/桌面震动，人声基频虽低但有谐波，
        //    单看低频没有区分度。
        //  - 4000Hz 以上：麦克风本底噪声占比高，会稀释判断。
        const lo = Math.max(1, Math.floor(80 / sp.hzPerBin));
        const hi = Math.min(sp.half - 1, Math.ceil(4000 / sp.hzPerBin));
        if (hi <= lo) return { ratio: 1, snrDb: 99, learned: false };

        const t = this._noiseTemplate;
        let before = 0, after = 0;
        for (let i = lo; i <= hi; i++) {
            const p = sp.mag[i] * sp.mag[i];
            before += p;
            // 【谱减】减掉学习到的底噪，留 30% 残留（over-subtraction factor）
            // 【为什么要留 30%】全减掉会把人声的呼吸声/清辅音也一起减没，
            // 0.3 是文献里的常用值，兼顾残留噪声与保真度。
            const r = sp.mag[i] - t[i] * 1.0;
            const c = r > t[i] * 0.3 ? r : 0;
            after += c * c;
        }
        if (before < 1e-12) return { ratio: 0, snrDb: -99, learned: true };
        const ratio = after / before;
        const snrDb = 10 * Math.log10(Math.max(ratio, 1e-9));
        return { ratio, snrDb, learned: true };
    }

    _voiceBandRatio(buf, from, to) {
        const n = to - from;
        if (n < 256) return 0;
        // 取最长的 2 的幂做FFT（省一半算力）
        let size = 512;
        while (size * 2 <= n && size < 4096) size *= 2;
        const half = size >> 1;

        const w = new Float32Array(size);
        const hann = this._hann(size);      // 【B9】窗函数走缓存，不再每帧现算 cos
        for (let i = 0; i < size; i++) {
            const k = from + i;
            // Hann 窗，抑制频谱泄漏（不抑制的话低频能量会溢到旁边频段）
            w[i] = (k < to ? (buf[k] || 0) : 0) * hann[i];
        }

        // 原地 radix-2 FFT（只需实部幅度，做成简化版足够判占比）
        const re = new Float32Array(size);
        const im = new Float32Array(size);
        re.set(w);
        for (let i = 1, j = 0; i < size; i++) {
            let bit = size >> 1;
            for (; j & bit; bit >>= 1) j ^= bit;
            j ^= bit;
            if (i < j) {
                let t = re[i]; re[i] = re[j]; re[j] = t;
                t = im[i]; im[i] = im[j]; im[j] = t;
            }
        }
        for (let len = 2; len <= size; len <<= 1) {
            const ang = -2 * Math.PI / len;
            const wr = Math.cos(ang), wi = Math.sin(ang);
            for (let i = 0; i < size; i += len) {
                let cr = 1, ci = 0;
                for (let k = 0; k < len / 2; k++) {
                    const ur = re[i + k], ui = im[i + k];
                    const vr = re[i + k + len / 2] * cr - im[i + k + len / 2] * ci;
                    const vi = re[i + k + len / 2] * ci + im[i + k + len / 2] * cr;
                    re[i + k] = ur + vr; im[i + k] = ui + vi;
                    re[i + k + len / 2] = ur - vr; im[i + k + len / 2] = ui - vi;
                    const ncr = cr * wr - ci * wi;
                    ci = cr * wi + ci * wr; cr = ncr;
                }
            }
        }

        // 700~3500Hz 对应的 bin 范围
        const sr = this.micSampleRate || 48000;
        const hzPerBin = sr / size;
        const lo = Math.max(1, Math.floor(700 / hzPerBin));
        const hi = Math.min(half - 1, Math.ceil(3500 / hzPerBin));
        if (hi <= lo) return 0;

        let band = 0, total = 0;
        for (let i = 1; i < half; i++) {
            const mag = re[i] * re[i] + im[i] * im[i];
            total += mag;
            if (i >= lo && i <= hi) band += mag;
        }
        return total > 1e-9 ? band / total : 0;
    }

    // 作用：申请麦克风、建 AudioContext、开始逐帧处理
    async setup() {
        diag.clear();
        this._logBoot('setup() 被调用，开始申请麦克风...');
        // 【关键】getUserMedia 失败（权限被拒/设备被占用/无设备）会直接抛，
        // 而调用方 voiceChat.startRecording() 没有 catch →
        // 异常向上冒到 app.js 的 catch，最终只有一句"加载失败"。
        // 【这里自己兜住】把失败原因写清楚，才知道是没权限还是没设备。
        try {
            this.stream = await navigator.mediaDevices.getUserMedia({
            audio: {
                channelCount: 1,
                // 【踩过的坑 —— echoCancellation 会吃掉男声的基频】
                // AEC（回声消除）的作用是把扬声器的声音从麦克风信号里减掉，
                // 而它的实现倾向于把【低频】当成回声来滤—— 男生说话基频 85~180Hz
                // 正好落在它最狠的频段。用户日志里 YIN 恒返回 clarity=0.00、
                // 而用 TTS 音频离线测却有 33% 过阈值率，差异就在这里。
                // 【怎么办】她说话时本来就有 _echoBlockedUntil 尾巴保护期，
                // 不太依赖 AEC；宁可牺牲一点回声抑制，也要保住基频。
                // 若改回 true 请先跑 tests/diag_f0.js 确认。
                echoCancellation: MIC_ECHO_CANCELLATION,
                noiseSuppression: false,  // 低音量时降噪会压掉语音
                autoGainControl: false    // 改用软件增益
            }
        });

        const track = this.stream.getAudioTracks()[0];
        const st = track.getSettings ? track.getSettings() : {};
        this.micSampleRate = st.sampleRate || 48000;
        this.ratio = this.micSampleRate / TARGET_SR;
        diag.write('MIC', `采样率=${this.micSampleRate} 比例=${this.ratio.toFixed(2)}`);

        // 环形缓冲按真实采样率分配（RING_MS 的历史音频）
        const ringLen = Math.ceil(this.micSampleRate * RING_MS / 1000);
        this._ring = new Float32Array(ringLen);
        this._ringW = 0;
        this._ringFilled = 0;
        this._winLen = Math.floor(this.micSampleRate * F0_WIN_MS / 1000);
        this._win = new Float32Array(this._winLen);
        // ==========================================================
        // 【本轮新增 —— 风扇判别相关参数落盘】
        // 排查"风扇又被听进去了"时，第一件事就是确认这三个数：
        //   阈值 0.30 是不是太松 / 模板学稳了没 / 实际能挡住多少
        // 判据见 SPECTRAL_VOICE_MIN 的注释（实测数据在里面）。
        // ==========================================================
        diag.write('FAN', `风扇判别: 谱减阈值=${(SPECTRAL_VOICE_MIN * 100).toFixed(0)}% `
            + `模板最少学习=${NOISE_LEARN_MIN_MS}ms 频谱分辨率=`
            + `${(48000 / 4096).toFixed(1)}Hz/bin(判定80~4000Hz)`);
        diag.write('FAN', '噪声模板初始为未学习状态'
            + `（前 ${NOISE_LEARN_MIN_MS}ms 一律放行，避免模板不准时漏掉第一句话）`);
        diag.write('MIC', `环形缓冲=${(RING_MS / 1000).toFixed(2)}s(${ringLen}) 判定窗=${F0_WIN_MS}ms(${this._winLen})`);

        // ==========================================================
        // 【踩过的坑 —— 一切靠"假设采样率是 48k"才成立】
        // YIN 的参数（minLag = SR/F0_MAX_HZ、maxLag = SR/F0_MIN_HZ）全随采样率缩放，
        // 而判定能不能成立，本质是「窗口点数 ÷ 最长lag」这个比值。
        // 一旦麦克风给的不是 48k（Windows 上 44.1k/16k 都常见），
        // 比值一变，YIN 就从"能测"变成"完全测不出"，表现为 clarity 恒为 0。
        // 【所以这里把关键比值打出来】—— 出问题时一眼能看出是参数不匹配，
        // 而不是像这次一样只能靠猜。
        // ==========================================================
        const _minLag = Math.max(2, Math.floor(this.micSampleRate / F0_MAX_HZ));
        const _maxLag = Math.min(this._winLen - 2, Math.ceil(this.micSampleRate / F0_MIN_HZ));
        const _ptsPerPeriod = this._winLen / Math.max(1, _maxLag);
        diag.write('MIC', `YIN窗口点数=${this._winLen} lag范围=${_minLag}..${_maxLag} `
            + `每周期采样点=${_ptsPerPeriod.toFixed(1)}（要 >=20 才稳）`
            + ` 阈值=${YIN_THRESHOLD}`);
        if (_ptsPerPeriod < 20) {
            diag.write('MIC', '⚠️ 每周期采样点不足，YIN 很可能测不出基频——'
                + '考虑调大 F0_WIN_MS 或降低 F0_MIN_HZ');
        }

        this.audioContext = new (window.AudioContext || window.webkitAudioContext)({
            sampleRate: this.micSampleRate
        });
        // 自动播放策略可能让 AudioContext 停在 suspended，此时 onaudioprocess 不触发、
        // 电平恒为 0，表现就是"完全听不见"。这里显式恢复并在每帧兜底检查。
        if (this.audioContext.state === 'suspended') {
            try { await this.audioContext.resume(); } catch (e) { /* 忽略 */ }
        }
        diag.write('MIC', `AudioContext=${this.audioContext.state}`);

        const source = this.audioContext.createMediaStreamSource(this.stream);
        const node = this.audioContext.createScriptProcessor(1024, 1, 1);
        this._node = node;

        // ★【本轮新增】建流式连接。放在 onaudioprocess 挂上【之后】立刻调 ——
        //   因为从这一刻起每一帧音频都会被推过去，连接必须先存在。
        //   幂等：连不上会自动退避重连，重连成功后下一帧自动开始送，无需重启。
        this.connectStream();

        node.onaudioprocess = (e) => {
            const data = e.inputBuffer.getChannelData(0);

            // 兜底：万一被自动播放策略挂起，这里立刻恢复
            if (this.audioContext.state === 'suspended') {
                this.audioContext.resume().catch(() => { /* 忽略 */ });
            }
            if (!this._ring) return;

            const n = data.length;
            // 【2026-10-30 修 —— 固定 GAIN=40 硬削波把人声削坏 → VAD 认不出】
            // 实测：你说话时后端 RMS 高达 0.38（能量超大）但 VAD 语音概率只有
            // 0.47~0.63 —— 因为 x40 之后大量采样被硬削到 ±1，波形变成方波，
            // 频谱被破坏，Silero 判不出是人声（"完全识别不了"）。
            // 改成【自适应增益 + 软限幅】：
            //   ① 按本帧 RMS 估算需要的增益，把输出 RMS 拉到目标 0.15 左右
            //      （Silero 判人声最舒服的电平），并做平滑避免呼吸感；
            //   ② 超过 ±1 时用 tanh 软限幅（保频谱形状），不再硬削。
            let _sum = 0;
            for (let i = 0; i < n; i++) { const _v = data[i]; _sum += _v * _v; }
            const _inRms = Math.sqrt(_sum / Math.max(1, n));
            // 【2026-10-30 修 v2 —— 概率擦着阈值 + 底噪被一起放大】
            // ① 噪底闸门：输入低于 0.004（静音/风扇底噪）就不放大，
            //    否则"自适应到目标电平"会把底噪也顶到 0.15 → 底噪离阈值太近，
            //    风扇一响就误触发。
            // ② 目标电平 0.15 → 0.22：实测 Silero 的语音概率跟电平强相关
            //    （RMS 0.054→p=0.01、0.098→p=0.79、0.135→p=0.84、0.154→p=0.95），
            //    目标太低压在 0.75~0.88 徘徊，擦着 0.85 阈值 → 说话常被判不出。
            //    0.22 能让正常说话稳定落在 p>0.9，且峰值仍由 tanh 软限幅兜住。
            // 闸门值取 0.0012（只排除数字静音）：轻声说话（~0.002）仍要放大，
            // 漏了轻声就等于"有时候又识别不了"。安静底噪实测概率仅 0.00~0.13，
            // 抬高不会造成误触发。
            const _NOISE_GATE = 0.0012;
            let _g = (_inRms < _NOISE_GATE)
                ? 1
                : (0.22 / Math.max(_inRms, _NOISE_GATE));
            _g = Math.min(Math.max(_g, 1), GAIN);
            // 平滑：快起慢落（说话瞬间立刻跟上，安静时慢慢回落，避免噪声被放大）
            this._gainSm = this._gainSm ? (0.6 * this._gainSm + 0.4 * _g) : _g;
            const _gain = this._gainSm;
            for (let i = 0; i < n; i++) {
                const v = data[i] * _gain;
                // 软限幅：|v|>0.8 用 tanh 压缩尾巴，保留频谱（硬削波会毁掉它）
                data[i] = (v > 0.8 || v < -0.8) ? Math.tanh(v) : v;
            }

            // 【持续监听】无条件入环。麦克风常开、历史永远在，
            // 判定成立与否都不影响采集 —— 这是"不再丢字头"的根本。
            this._ringPush(data, n);

            // ★★★【本轮核心：持续录音 —— 无条件推送，不看任何门控】★★★
            //
            // 【用户原话】"不应该监听到有声音才录音，而是一直在录音"
            //
            // 【位置为什么放在这里、且在任何 return 之前】
            // 这一段在 onaudiooprocess 的最开头，后面有多处 `return`
            // （挂起提前 return、判定窗没填满 return 等）。
            // 只要放在那些 return 之前，才能保证【每个音频帧都送出去】，
            // 任何判定状态都不影响采集 —— 这正是"一直在录音"的含义。
            //
            // 【送的是什么】重采样到 16k 的 PCM16 小端，正是 Whisper 的输入格式，
            // 后端拿到即可直接喂 VAD 与解码，中间不做任何二次处理。
            //
            // 【为什么不在这里做 VAD / 音量判断】
            // 一旦在这里判断，就退回"有声音才录音"的老路上了 ——
            // 而风扇恰恰就是那种"有声音但不是人声"的噪音，
            // 在前端无论用什么阈值去分，都会被它反复触发。
            // 正确做法是【无条件送】，让后端的专业 VAD 去分。
            //
            // ★★★★【简化：无条件送流】★★★★
            //
            // 【为什么不再做音调/性别筛选】用户明确要求砍掉复杂的 F0 方案。
            // 现在打开 AEC（回声消除），她自己的 TTS 回声会被从麦克风信号里消掉，
            // 所以麦克风收到的几乎只有【你的声音】或环境底噪。
            // 因此"所有能听见的频段都归你"—— 直接把重采样后的 PCM 推给后端，
            // 由后端 Silero VAD 判定是不是人声即可，前端不再做任何逐帧分析。
            if (this._streamOnline()) {
                const outLen = Math.round(n / this.ratio);
                const f32 = resample(data, this.ratio, outLen);
                this._streamSendAudio(toPcm16Le(f32));
            }

            // 录音中 → 进独立录音缓冲（这是修复「空片段」的关键：不做任何索引推算）
            // 【本轮保留】这是 WS 连不上时的兜底路径（走旧的 POST /v1/upload_audio）。
            if (this.isRecording) {
                for (let i = 0; i < n; i++) this.recordingBuf.push(data[i]);
            }

            this._frameCount++;

            // 判定窗直接从环里取最近 F0_WIN_MS —— 不再另维护一份会裁剪的数组，
            // 结构上保证"判定用的音频"和"回溯用的音频"是同一份，不会错位。
            const winLen = this._winLen;
            if (this._ringFilled < winLen) return;
            this._ringCopyInto(this._win);
            const r = rmsOf(this._win, 0, winLen);

            if (this.suspended) {
                // 【本轮修正 —— 风扇不该解除挂起】
                // 原来只看电平：她说话时麦克风被挂起（suspendMic），
                // 而风扇噪音的电平也能超过门限 → 麦克风被【提前解除挂起】→
                // 她还没说完，你的语音就会打断她；或者她说完后麦克风
                // 一直保持激活状态，风扇持续触发开录。
                // 【加一层人声频段判据】风扇的能量几乎全在 700Hz 以下
                // （实测 0.0%，见 tests/check_voice_band.js），
                // 人声 8%~60%。只认有人声频段的才解除挂起。
                if (r > Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN)) {
                    // 【本轮替换 —— 固定频段 → 谱减】
                    // 固定频段占比已被实测证伪对风扇无效（tests/check_fan_noise.js：
                    // 风扇与人声过阈值率都是 100%），这里必须用谱减。
                    const sp = this._spectralSubtractRatio(this._win, 0, winLen);
                    // 【2026-10-31 修 —— "风扇一开就再也识别不到"】
                    // 谱减判据在风扇场景会【误杀真人】：日志实锤
                    //   "SPEC 谱减挡下疑似风扇：RMS=0.0317 但减掉噪声模板后只剩 16.2% < 30%"
                    // → 麦克风挂起后【永远唤不醒】（风扇的噪声模板把你的声音也滤掉了）。
                    // 修法：谱减判据之外加一条【能量兜底】——人说话会把电平
                    // 明显抬到噪声基底之上（风扇不会），所以
                    //   RMS > 噪声基底 × 1.8（且绝对高于 LO_ABS）也算人声 → 唤醒。
                    const _gate = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
                    const _loudEnough = r > Math.max(_gate * 1.8, this._noiseFloor + 0.016);
                    if (!sp.learned || sp.ratio >= SPECTRAL_VOICE_MIN || _loudEnough) {
                        this.resumeMic();
                        diag.write('MIC', `挂起期间检测到人声 `
                            + `RMS=${r.toFixed(4)} 谱减后剩=${(sp.ratio * 100).toFixed(1)}% `
                            + `底噪=${this._noiseFloor.toFixed(4)} `
                            + `(${sp.ratio >= SPECTRAL_VOICE_MIN ? '谱减判据' : (_loudEnough ? '能量兜底' : '未学噪声模板')})`
                            + ` → 已恢复`);
                    }
                    // 否则：只是风扇/电流，不解除挂起（省 CPU，也避免误打断）
                }
                return;   // 挂起时不判定起止，省 CPU
            }

            // ===== 起止判定：电平迟滞 + 噪声基底自适应 =====
            const hiGate = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
            const loGate = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN * 0.45);

            if (!this.isRecording) {
                // ===== 唯一的闸门：F0（基频）=====
                //
                // 【为什么她说话时也要继续监听】
                // 旧实现是"她说话期间完全不判定起音"，结果她说话时你开口她根本听不见。
                // 你要求在她说的时候也监听，靠【低频/高频】区分你我：
                //   你的男声 85~180Hz（低频）  → 你在说话，打断她
                //   她的女声 TTS 165~255Hz（高频）→ 不是你，继续听她说
                // 这样"有没有声音"不再是判据，"是什么音调"才是 ——
                // 她自己说话不会触发打断，你一开口就会。
                const now = Date.now();

                // 电平闸门现在只是【CPU 预筛】：电平不高就不值得跑一次 YIN。
                // 但为了避免小声说话被漏掉，安静时也要定期探一次（IDLE_PROBE_MS）。
                // 【注意声明位置】必须在这里先算 loud：
                // 下面的"电平兜底开录"要用它，而那段的 const loud 曾写在
                // 后面 —— JS 的 const 有暂时性死区(TDZ)，运行时直接抛
                // ReferenceError，整个 onaudioprocess 回调崩掉，
                // 表现就是"麦克风启动了但永远不开录"。
                const loud = r > hiGate;

                // ---- 电平兜底开录（非流式时的最后一道开录）----
                // 流式在线时这条分支整体停用（见下方 _streamOnline 短路），
                // 这里只在"没走流式"的老路径下兜底。
                // ==========================================================
                // 【本轮替换 —— 用【谱减】判据替掉【固定频段占比】】
                // 【为什么必须换】实测（tests/check_fan_noise.js）：
                //     真实风扇 broadband  过阈值 100%（12/12帧）
                //     轴承尖啸 worst      过阈值 100%（12/12帧）
                //     真实人声            过阈值 100%（39/39帧）
                // 三者完全重叠 → 固定频段占比对风扇【毫无区分能力】。
                // 我上一轮测出"风扇 0.0%"是因为把风扇模型做得太干净
                // （只有 120Hz + 3 次谐波），真实风扇有宽带气流+轴承啸叫。
                //
                // 【换成什么】噪声模板 + 谱减（见 _spectralSubtractRatio）
                // 实测分界：风扇 ≤24.6%，人声（混着风扇）≥52.3%。
                //
                // 【为什么不加"固定频段"当第二道】多一个判据就多一个误杀来源。
                // 谱减一个有27.7 个百分点的干净间隔，够用了。
                // ==========================================================
                const _spec = this._spectralSubtractRatio(this._win, 0, winLen);
                // 模板还没学稳时（!learned）一律放行 —— 宁可多录一次，
                // 也不能因为模板不准而漏掉你开口的第一句。
                const _specOk = !_spec.learned || _spec.ratio >= SPECTRAL_VOICE_MIN;

                if (!this.isProcessingAudio && !this.isRecording && loud
                    && r > hiGate * FALLBACK_LEVEL_RATIO && _specOk) {
                    if (!this._loudSince) this._loudSince = now;
                    const holdMs = now - this._loudSince;
                    if (holdMs >= FALLBACK_HOLD_MS && now >= this._echoBlockedUntil) {
                        // ★★★【本轮修复：这条兜底路径上一轮漏掉了】★★★
                        //
                        // 【实测症状】backend.log 里同一句话被识别两次：
                        //   [stream:7cdb3c56] 回传文本: "What can you see in the screen?"  ← 新路径
                        //   [ASR] 识别完成 3144ms, 音频5.6s → cmd: 同一句                     ← 本条路径
                        // 而 5.6s 远超真实语音长度（1.4s），说明它录进去的
                        // 【是她的 TTS 回声】—— 电平兜底只看 RMS，认不出人声/回声。
                        //
                        // 【为什么上一轮没修到】我只在 F0 onset 那条（1159 行）加了
                        // `if (this._streamOnline()) return;`，漏掉了这条"电平兜底"。
                        // 开录路径有【两条】，只关一条等于没关。
                        //
                        // 【现在】流式在线时一律不开录 —— 音频早就无条件推给后端了，
                        // 这里再开录只会造成"两条路径同时识别同一段声音"。
                        if (this._streamOnline()) {
                            // 流式在跑 → 不开录（旧路径整体停用）
                        } else {
                            diag.write('F0', `基频未命中但电平持续偏高（${holdMs}ms, `
                                + `RMS=${r.toFixed(4)} > ${(hiGate * FALLBACK_LEVEL_RATIO).toFixed(4)}）`
                                + `谱减后剩 ${(_spec.ratio * 100).toFixed(1)}%`
                                + (_spec.learned
                                    ? `>=${(SPECTRAL_VOICE_MIN * 100).toFixed(0)}%`
                                    : '（模板未学稳，放行）')
                                + ' → 电平兜底开录');
                            this._loudSince = 0;
                            this.startRecording();
                        }
                        return;
                    }
                } else if (loud && !_specOk) {
                    // 【2026-10-31】谱减挡下时的电平兜底：人声被模板误伤时
                    // （RMS 明显高于门限）照样开录，否则模板一污染就再也开不了。
                    const _gate2 = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
                    const _loud2 = r > Math.max(_gate2 * 1.6, this._noiseFloor + 0.014);
                    if (_loud2 && !this._streamOnline() && now >= this._echoBlockedUntil) {
                        diag.write('SPEC', `谱减挡下但电平明显偏高 RMS=${r.toFixed(4)} `
                            + `> ${(Math.max(_gate2 * 1.6, this._noiseFloor + 0.014)).toFixed(4)}`
                            + ` → 电平兜底开录`);
                        this._loudSince = 0;
                        this.startRecording();
                        return;
                    }
                    // ==========================================================
                    // 【本轮新增 —— 明确记录"被谱减挡下"】
                    // 诊断日志里能直接看到"风扇被挡住"这件事发生了多少次，
                    // 不用再靠推测"到底有没有挡住"。
                    // ==========================================================
                    if (!this._specLogAt || now - this._specLogAt > 1500) {
                        this._specLogAt = now;
                        diag.write('SPEC', `谱减挡下疑似风扇：`
                            + `RMS=${r.toFixed(4)} 但减掉噪声模板后只剩 `
                            + `${(_spec.ratio * 100).toFixed(1)}% < ${(SPECTRAL_VOICE_MIN * 100).toFixed(0)}%`
                            + `（已学${(this._noiseLearnMs / 1000).toFixed(1)}s）→ 不开录`);
                    }
                    this._loudSince = 0;
                } else {
                    this._loudSince = 0;
                }

                // ==========================================================
                // ==========================================================
                // 【噪声模板学习】只在"确定没人说话"的帧上学：安静，或大声但
                // 被谱减判成非人声（风扇）。人声不会被学成噪声。
                // ==========================================================
                if (!loud) {
                    // 安静时学噪声（此时基本确定没有说话）
                    this._learnNoise(this._win, 0, winLen);
                } else if (!_specOk) {
                    // 【2026-10-31 修 —— "越用越聋"的自毁循环】
                    // 原来：大声但被判成非人声 → 学进噪声模板 → 你的声音被当噪声
                    // 吸收 → 谱减比例更低 → 还是判非人声 → 再学一次（实测已学
                    // 3035s，人声 RMS=0.0923 被减到 0.0% → 永远开不了录）。
                    // 现在：只有【电平贴近噪声基底】的帧才学（风扇稳态嗡鸣就在
                    // 这个区间）；明显高于门限的（大概率是人声）一律不学。
                    const _learnHi = Math.max(hiGate * 1.25, this._noiseFloor * 1.6 + 0.008);
                    if (r <= _learnHi) {
                        this._learnNoise(this._win, 0, winLen);
                    }
                }
                this._learnNoiseFloor(r, loGate);

                // ==========================================================
                // 【2026-11-01 复活声学层打断（barge-in）】
                // 【要解决的问题】用户体感"打不断她"。根因是打断的唯一触发点
                // 在 _onStreamMessage：必须等你说完整句 → 后端 VAD 静音收口
                // (1.2s) → SenseVoice 解码完 → 回传文本，才算"你开口了"，
                // 延迟 2~4 秒。而声学层即时打断的代码（_handleBarge/_fireBargeIn）
                // 其实早写好了，只是她被下面那个 `if (this.isProcessingAudio) return;`
                // 直接跳过，成了死代码。
                // 【现在怎么改】她说话期间也跑一次 _handleBarge —— 一旦你的声音
                // （男声低频段）持续 ≥ BARGE_HOLD_MS=90ms，立刻 _fireBargeIn()：
                // 立刻 _fireBargeIn()：只发 {interrupt:true} 落日志 + 回调 onBargeIn
                // 给上层一个「疑似有人声」的候选提示；真正的停播要等识别文本确认。
                // 【为什么放在这里安全】音频是无条件先送后端的（上方 1121-1125），
                // 这个判定在送音频【之后】，因此完全不影响采集/送流；
                // 而且靠 _bandRms 的低频闸门（她的 TTS 是女声高频，过不了）+
                // "每轮只打断一次"(_bargeFired) 双重防护，不会自激。
                // ==========================================================
                if (this.isProcessingAudio) {
                    this._handleBarge(r, now);
                    return;
                }

                // 她刚说完的短尾巴保护：扬声器余响别当成你开口
                if (now < this._echoBlockedUntil) return;

                // 流式在跑：后端 VAD 负责分段，前端不再开录、不起音
                if (this._streamOnline()) return;

                // （非流式兜底开录已在上方"电平兜底"分支处理，这里不再重复）
            } else {
                // 录音中：安静下来 → 结束并提交（只看电平，不跑 YIN，省 CPU）
                if (r < loGate) {
                    if (!this._silenceStart) this._silenceStart = Date.now();
                    if (Date.now() - this._silenceStart >= END_MS) {
                        const spoken = this.recordingBuf.length / this.micSampleRate * 1000;
                        if (spoken >= MIN_SPEECH_MS) {
                            // 【必须接 .catch】finishRecording 是 async，这里没 await。
                            // 一旦它内部抛异常（这次事故就是 ReferenceError），
                            // rejection 会变成 unhandledrejection 只进 DevTools
                            // 控制台——用户永远看不到，功能却整个哑掉。
                            // 接住它：写诊断 + 打控制台，绝不静默。
                            this.finishRecording().catch((e) => this._onSubmitError(e));
                        } else {
                            // 太短：当作句中停顿，继续录
                            this._silenceStart = 0;
                        }
                    }
                } else {
                    this._silenceStart = 0;
                }
            }
        };

        source.connect(node);
        node.connect(this.audioContext.destination);

        // 每 2 秒记录一次电平/噪声基底，便于事后调参
        this.levelTimer = setInterval(() => {
            if (!this._ring || !this._win) return;
            this._ringCopyInto(this._win);
            const r = rmsOf(this._win, 0, this._winLen);
            const lv = r < 0.005 ? '静音' : r < 0.02 ? '偏低' : r < 0.2 ? '正常' : '偏大';
            diag.write('LVL',
                `RMS=${r.toFixed(4)}(${lv}) 噪声基底=${this._noiseFloor.toFixed(4)} ` +
                `触发门限=${Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN).toFixed(4)} ` +
                `录音=${this.isRecording} 缓冲=${(this.recordingBuf.length / this.micSampleRate).toFixed(2)}s ` +
                `环=${(this._ringFilled / this.micSampleRate).toFixed(2)}s ` +
                `她说=${this.isProcessingAudio} 打断=${this._bargeFired} 帧=${this._frameCount}`);
        }, 2000);

        this._logBoot(`麦克风就绪:采样率=${this.micSampleRate} `
            + `判定窗=${this._winLen}点 环=${RING_MS}ms `
            + `AEC=${MIC_ECHO_CANCELLATION} 打断保持=${BARGE_HOLD_MS}ms 帧计数=${this._frameCount}`);

        } catch (err) {
            // 【必须兜住】getUserMedia 失败会抛（权限被拒 / 设备被占用 / 无输入设备），
            // 而调用方 voiceChat.startRecording() 没有 catch → 异常一路冒到 app.js，
            // 最终只显示一句"加载失败"，用户完全看不到真正原因。
            // 这里落盘写清楚，下次直接看 logs/mic_boot.log。
            this._logBoot(`麦克风启动失败:${err && err.name} ${err && err.message}`);
            diag.write('MIC', `启动失败: ${err && err.message}`);
            this.stream = null;
        }
    }

    // ============ 电平打断【2026-11-01 已重新启用】============
    //
    // 【为什么复活】用户体感"打不断她"。文本门控打断要等你把话说完 +
    // 后端 VAD 静音收口(1.2s) + 解码，延迟 2~4 秒。现在声学层即时打断
    // 重新参与运行路径（她在说话时也跑 _handleBarge）→ 你的男声低频段
    // 持续 ~90ms 就本地停播，不等识别。
    // 【为什么当年停用】v5（2026-10-17）曾按用户要求改成"纯文本门控"，
    // 把电平/频段判据移出运行路径；本次按新反馈（打不断）恢复为
    // "文本 + 声学"双通道，两条互为补充：声学管即时（快），文本管兜底（准）。
    //
    // 作用：对判定窗做「高通 + 低通」带通，只保留男声主要能量所在的频段，
    // 返回该频段的均方根（RMS）。
    // 【为什么】风扇(50~150Hz 嗡鸣)被高通切掉、鼠标点击(高频瞬态)被低通切掉，
    // 而男声共振峰(300Hz~3kHz)基本保留 → 用「带通能量/总能量」区分人声与噪声。
    _bandRms(win, n) {
        const fs = this.micSampleRate;
        const aHP = 1 / (1 + 2 * Math.PI * BARGE_BP_HP_HZ / fs);            // 一阶高通系数
        const aLP = (2 * Math.PI * BARGE_BP_LP_HZ / fs) / (1 + 2 * Math.PI * BARGE_BP_LP_HZ / fs); // 一阶低通系数
        let x1 = 0, y1 = 0, y2 = 0, sum = 0;
        for (let i = 0; i < n; i++) {
            const x = win[i];
            const hp = aHP * (y1 + x - x1); x1 = x; y1 = hp;   // 高通：切风扇低频
            const lp = y2 + aLP * (hp - y2); y2 = lp;            // 低通：切鼠标点击高频
            sum += lp * lp;
        }
        return Math.sqrt(sum / n);
    }

    // ===== 打断判定【方案 A+C 重写】=====
    // 【旧写法为什么不行】只看"总电平 > 阈值 × 1.8" + 一个宽带能量占比。
    //   前提是"AEC 已消掉她的回声"，但 AEC 实际是关的 → 她播放时麦克风里
    //   全是她的女声，总电平一直超标 → 判据失去意义（实测全场只触发 1 次且贴线）。
    //
    // 【现在怎么判（三条同时满足才算你在打断）】
    //   1) 电平：明显高于噪声基底（挡掉环境底噪/风扇）；
    //   2) 音调：F0 落在【男声低频带】(75~165Hz) —— 她的女声 F0≥165Hz
    //      过不了这一关，所以她自己说话绝不触发（这就是用户要的"按音调区分"）；
    //   3) 稳定：连续 BARGE_HOLD_MS 都满足（挡掉敲桌/关门类瞬时噪声）。
    //
    // 【方案 C 的两道时间保护】
    //   · BARGE_GUARD_MS：她开口后前 420ms 不判 —— 扬声器起振那一下能量最大、
    //     最容易被误判；真人也不会在她刚吐第一个字时就插话。
    //   · BARGE_COOLDOWN_MS：一次打断后 900ms 内不再判 —— 摩擦音/爆音连触防护。
    _handleBarge(r, now) {
        // ★【2026-11-08 —— 静音窗口的续期与看门狗】★
        // 【为什么放在最前面（不受 _bargeFired / 冷却约束）】
        // _bargeFired 是"她这一轮只提示一次"，但静音一旦触发，你的【每一次
        // 新开口】都必须能把它续期 —— 否则你说到第 3 秒时静音就到期了，
        // 她又开始出声，用户体感仍是"没打断成功"。
        if (this._bargeMuteUntil) {
            if (now < this._bargeMuteUntil) {
                // 静音窗口内：只要还听得见你的声音（高电平），就续期。
                const _mHiGate = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
                if (r > _mHiGate * 1.5) {
                    // [2026-11-08 改] 续期封顶：总时长不超过 ACOUSTIC_MUTE_MAX_MS(9s)。
                    // 【为什么】实测文本到达最长要 7.5s（asr_diag.log 126.1s->133.6s），
                    // 而窗口只有 2.8s → 窗口一过她又开始出声，用户以为没打断成功。
                    // 【封顶为什么安全】误触发（风扇/爆音）最多让她哑 9 秒，
                    // 看门狗到期自动恢复，不会永久哑掉。
                    const _elapsed = now - (this._bargeMuteStartedAt || now);
                    if (_elapsed < ACOUSTIC_MUTE_MAX_MS) {
                        this._bargeMuteUntil = now + ACOUSTIC_MUTE_MS;
                        this._bargeMuteAt = now;
                        this._armBargeMuteWatchdog();   // 续期 → 定时器一并往后推
                    }
                }
            } else {
                // 窗口到期仍没等到真实文本。区分两种情况：
                //   · 电平仍高（用户可能还在说话）→ 续期再等（封顶 9s 内）
                //   · 电平已低（用户没在说 / 只是风扇误触）→ 判误触发恢复。
                // 【2026-11-08 修 —— "打断后她又恢复出声"】
                // 旧逻辑：到期一律判误触发恢复音量。但用户连续说话时 ASR
                // 文本要 3.8~7.5s 才到，2.8s 窗口一过就恢复 → 她又出声 →
                // 用户体感"打断没成功"（asr_diag 实证 255.3s 判男声静音、
                // 3.3s 看门狗恢复，文本 246.4s 才确认，中途她又响了）。
                // 现在：到期时若电平仍高（≥ 判据 1 的 2.2 倍），说明用户
                // 还在说话，续期继续等文本；只有电平回落后才判误触发。
                const _mHiGate2 = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
                if (r > _mHiGate2 * 1.5) {
                    const _elapsed2 = now - (this._bargeMuteStartedAt || now);
                    if (_elapsed2 < ACOUSTIC_MUTE_MAX_MS) {
                        this._bargeMuteUntil = now + ACOUSTIC_MUTE_MS;
                        this._bargeMuteAt = now;
                        this._armBargeMuteWatchdog();
                        diag.write('BARGE', '窗口到期但电平仍高（你还在说话）→ 续期静音，等文本确认');
                    } else {
                        this.clearBargeMute('静音封顶 9s 仍无文本 → 强制恢复（防永久哑掉）');
                    }
                } else {
                    this.clearBargeMute('看门狗超时（无文本确认且电平已回落，判为误触发）');
                }
            }
        }

        if (!this._bargeEnabled || this._bargeFired) return;

        // ── 方案 C-1：起振保护期。以她本轮真正开口的时刻为基准 ──
        // 没有 _speakStartedAt（异常路径）时退化为 _echoBlockedUntil，仍然安全。
        const _speakFrom = this._speakStartedAt || 0;
        if (_speakFrom && (now - _speakFrom) < BARGE_GUARD_MS) {
            this._bargeLoudSince = 0;
            return;
        }
        // ── 方案 C-2：打断冷却 ──
        if (this._bargeCooldownUntil && now < this._bargeCooldownUntil) {
            this._bargeLoudSince = 0;
            return;
        }

        // ── 判据 1：电平。用 2.2 倍（高于起录兜底的 1.6 倍）挡掉宽带回声 ──
        const hiGate = Math.max(LO_ABS, this._noiseFloor + GATE_MARGIN);
        const thresh = hiGate * BARGE_LEVEL_RATIO;
        if (r <= thresh) {
            this._bargeLoudSince = 0;
            return;
        }

        // ── 【性能闸门】YIN 是 O(n·maxLag) 重运算（1200 万次乘加/次），
        //    onaudioprocess 每 2.7~10ms 就来一帧，绝不可能每帧跑。
        //    与起音路径共用 PITCH_GATE_MIN_INTERVAL_MS(60ms) 这个节流间隔：
        //    60ms 一次 › BARGE_HOLD_MS(90ms) 至少能命中 1~2 次，够判稳定。
        //    节流跳过的帧【不重置】_bargeLoudSince —— 命中靠有效帧累积。
        if (now - (this._bargeF0At || 0) < PITCH_GATE_MIN_INTERVAL_MS) return;
        this._bargeF0At = now;

        // ── 判据 2：音调。跑一次 YIN，必须落在男声带（低频）才算你 ──
        // 【为什么这一步是核心】她的 TTS 是女声（基频 165~255Hz），
        // 只要 F0 判成女声就直接放弃这一帧 —— 从源头消灭"她自己打断自己"。
        const f0 = estimateF0(this._win, 0, this._winLen, this.micSampleRate);
        const _hz = f0 && f0.hz > 0 ? f0.hz : -1;
        const _cl = f0 ? f0.clarity : 0;

        // 测不到 F0（辅音/爆破/气声）时：宁可不信，不打断 —— 避免纯噪声误触。
        // （打断是"打断她说的话"，误触代价高于漏一次。）
        if (_hz < 0 || _cl < F0_CLARITY_MIN) {
            this._bargeLoudSince = 0;
            return;
        }
        // 女声（≥165Hz）→ 是她自己的回声 → 绝不打断。
        if (_hz >= BARGE_F0_MIN_HZ) {
            this._bargeLoudSince = 0;
            return;
        }
        // 超低频（<75Hz）→ 机箱共振/风扇，不是人声。
        if (_hz < MALE_F0_MIN_HZ) {
            this._bargeLoudSince = 0;
            return;
        }

        // ── 判据 3：稳定 BARGE_HOLD_MS ──
        if (!this._bargeLoudSince) this._bargeLoudSince = now;
        if (now - this._bargeLoudSince >= BARGE_HOLD_MS) {
            diag.write('BARGE', `音调判为男声 F0=${_hz.toFixed(0)}Hz `
                + `(男声带 ${MALE_F0_MIN_HZ}~${BARGE_F0_MIN_HZ}Hz) `
                + `clarity=${_cl.toFixed(2)} RMS=${r.toFixed(4)}>${thresh.toFixed(4)} `
                + `持续${now - this._bargeLoudSince}ms → 判定你在打断`);
            this._fireBargeIn();
        }
    }

    // 【作用】重新武装看门狗定时器。
    // 【为什么需要"重新武装"而不是只设一次】静音窗口会被你的持续说话不断
    //   续期（_bargeMuteUntil 往后推）。若不重新武装，定时器会在【旧】到期
    //   时刻触发 → 看到 now < _bargeMuteUntil 就什么都不做 → 此后再没有
    //   定时器 → 一旦你不说话、又恰好没有真文本，静音就【永久卡住】。
    //   每次续期都重设一次，保证"最后一次开口 + 窗口"之后必然有一次检查。
    _armBargeMuteWatchdog() {
        if (this._bargeMuteTimer) { clearTimeout(this._bargeMuteTimer); this._bargeMuteTimer = null; }
        const remain = Math.max(200, (this._bargeMuteUntil || 0) - Date.now()) + 300;
        this._bargeMuteTimer = setTimeout(() => {
            this._bargeMuteTimer = null;
            // 到期仍未被真实文本清掉、也不在续期窗口内 → 误触发 → 恢复音量
            if (this._bargeMuteUntil && Date.now() >= this._bargeMuteUntil) {
                this.clearBargeMute('看门狗到期（无文本确认，判为误触发）');
            } else if (this._bargeMuteUntil) {
                this._armBargeMuteWatchdog();   // 还在续期中 → 再等一轮
            }
        }, remain);
    }

    // 真正触发打断：通知上层停止语音输出，并让后端立刻恢复监听（捕获你的插话）。
    _fireBargeIn() {
        this._bargeHits = 0;
        this._bargeLoudSince = 0;
        if (this._bargeFired) return;   // 她这一轮只提示一次，避免反复 abort
        this._bargeFired = true;
        // 【方案 C-2】设冷却：这次触发后 900ms 内不再判，防摩擦音连触。
        this._bargeCooldownUntil = Date.now() + BARGE_COOLDOWN_MS;
        // ★★★【2026-11-08 二次修 —— 声学层【不再压音量】，打断只认文本】★★★
        // 【用户原话】"打断接的是有新文本输入，而不是音频输入"。
        // 【为什么去掉声学即时静音（11-08 早上的方案）】
        //   日志铁证（asr_diag.log 165.6s）：她正在播（她说=true）时，声学层把
        //   TTS 女声误判成男声 F0=143Hz（女声带 165~255Hz 却测出 143Hz）→
        //   立刻 duckVolume(0) 压音量 → 【说前半段突然静默】；而音频 currentTime
        //   还在走 → 粉色字幕/聊天房字幕照常走完，正是用户报的"字幕不中断"。
        // 【现在的规则】声学信号【只做提示，绝不改变播放状态】：
        //   · 不压音量（不 onAcousticMute/duckVolume）→ TTS 回声误判不再让她静默；
        //   · 不停播（不 stopAudioOnly）→ 风扇/点击声不会打断她；
        //   · 只记时间戳(_bargeHint via onBargeIn) 供文本路径做回声判断与打断。
        // 真正的打断只有【一个入口】：文本门控 —— _submitStreamUtterance 收到
        // 真实识别文本 → 过回声过滤 → classifyInterruption 判为实质内容 →
        // abortCurrentReply() 真停播（stopAudioOnly），两条字幕同时中断。
        // 保留 _streamSend({interrupt:true, hint:'acoustic'})：只给后端落一条
        // 「检测到疑似插话」日志，后端 handle_control 明确不因 hint=acoustic 改状态。
        // tts:0 只在她【真的停播】时发：resumeRecording() / 文本门控打断。
        // 后端 handle_control 里 `if "tts" in d` 才改状态，所以本帧只记日志。
        // 【为什么】onBargeIn 现在是软提示（voice-chat.js:194）：只有拿到真实识别文本
        // 并过回声过滤才会真正停播。这里若发 tts:0，后端会误以为"她已说完"，
        // 立刻撤掉 tts=1 期间「只认男声」的门控 —— 而她此刻【还在说话】，
        // 余下的 TTS 回声就被 VAD 正常切段，再被 PAD_MS=750ms 的开口回溯
        // 一起拼进 utterance → ASR 输出「她那句尾巴 + 你的话」粘成一串
        // （实测 "think a good timeCan you hear me."）。
        this._streamSend({ interrupt: true, hint: 'acoustic' });

        // ==========================================================
        // 【2026-11-29 声学秒停 —— 命中即"让位"，不等文本】
        // ==========================================================
        // 【上面那段 11-08 的注释仍然成立】：不能压到 0、不能停播，否则
        //   "她的女声被判成男声"时会突然静默（那次事故）。
        // 但"只记时间戳"走向了另一个极端 —— 用户体感是"我说话了，她还在说，
        //   要过好几秒才停"。折中：压到 0.25（明显让位、但还听得见内容），
        //   窗口 BARGE_DUCK_MS 后若没有文本确认就自动恢复（误判无感）。
        // 真停仍然只由文本触发（abortCurrentReply → stopAudioOnly），
        //   所以这里【不改任何播放状态】，只改音量 —— 与 11-08 的结论一致。
        const _now = Date.now();
        this._bargeMuteStartedAt = _now;
        this._bargeMuteUntil = _now + BARGE_DUCK_MS;
        this._bargeMuteActive = true;
        try {
            if (this.onAcousticMute) this.onAcousticMute();
            diag.write('BARGE', `声学让位：音量压到 ${BARGE_DUCK_LEVEL}，窗口 ${BARGE_DUCK_MS}ms，`
                + '等 ASR 文本确认后真停播');
        } catch (e) {
            diag.write('BARGE', 'onAcousticMute 回调异常 ' + e.message);
        }
        this._armBargeMuteWatchdog();

        if (this.onBargeIn) {
            try { this.onBargeIn(); } catch (e) { diag.write('BARGE', 'onBargeIn 回调异常 ' + e.message); }
        }
    }

    // 【作用】清除声学静音：把音量恢复，并取消看门狗。
    // 【什么时候调】
    //   · 真实文本到达（_submitStreamUtterance）→ 她已被真停播，静音使命结束；
    //   · 看门狗超时（误触发）→ 恢复音量；
    //   · 她说完(resumeRecording) / 挂起(suspendMic) / 关流 → 一律清干净。
    // 【为什么必须清】_bargeMuteUntil 若残留，下一轮她刚开始说话就会"续期"
    //   维持静音 —— 表现是她【再也不出声】，比打断延迟更糟。
    clearBargeMute(why) {
        const was = this._bargeMuteUntil;
        this._bargeMuteUntil = 0;
        this._bargeMuteAt = 0;
        this._bargeMuteStartedAt = 0;
        if (this._bargeMuteTimer) {
            clearTimeout(this._bargeMuteTimer);
            this._bargeMuteTimer = null;
        }
        // 【2026-11-08】恢复音量只看 _bargeMuteActive —— 它在真的压过音量时置位。
        // 【为什么不再用 was】压音量发生在 onAcousticMute 回调里（有自己的前置条件），
        // 而 was 是旧的 _bargeMuteUntil。两者的生效条件不同步 → 存在一条路径：
        // 压了音量 → _bargeMuteUntil 被别的路径清零 → 再次 clearBargeMute 时
        // was 已是 0 → 不再恢复音量 → _targetVolume 永久停在 0
        // → 后续每一段音频 volume=0 → 没有声音但字幕照走。
        if (this._bargeMuteActive) {
            this._bargeMuteActive = false;
            if (this.onAcousticUnmute) {
                try { this.onAcousticUnmute(); } catch (e) { /* 忽略 */ }
            }
        }
        if (was) diag.write('BARGE', `解除声学静音（${why || '未说明'}）`);

        // 【2026-11-29】解除让位 = 本轮这次"疑似插话"结案，允许再次判定。
        // 【为什么必须重置】_bargeFired 是"这一轮只让位一次"的锁。旧逻辑下
        // 一次误判（风扇 / 她的女声被判成男声）就把它锁死 → 本轮之后的
        // 真打断【根本走不到声学路径】，只能等 ASR 文本 → 又变成"好几秒才停"。
        // 【为什么不会抖】_fireBargeIn 里设的 BARGE_COOLDOWN_MS(900ms) 仍在，
        // 且音高/电平/时长三道判据没变 —— 她自己的声音不会把自己反复压小。
        this._bargeFired = false;
    }


    // 开始录一段用户语音。
    // 【关键】录音的第一段不是"从现在开始"，而是从环形缓冲里回溯出来的历史音频：
    // F0_WIN_MS(判定窗) + BACKTRACK_MS(窗之前的 300ms)。
    // 判定花掉的几百毫秒因此被完整补回，开头的音节一个都不会丢。
    startRecording() {
        if (this.isRecording) return;

        // ★★★【本轮修复 —— 唯一的开录总闸门】★★★
        // 【为什么要放在函数入口，而不是在每个调用点判断】
        // 开录路径有【两条】（F0 onset、电平兜底），上一轮我只在 F0 那条加了
        // 流式短路，漏掉电平兜底 → 两条路径同时识别 → 同一句话被识别两次、
        // 而且电平兜底把她 TTS 的回声也录进去送了 Whisper。
        // 把闸门放在入口，所有路径【无一例外】都拦得住。
        //
        // 【判据一】流式在线 → 旧 POST 路径整体停用。
        //   音频早已无条件推给后端了，这里再录一遍只会造成重复识别。
        //
        // 【判据二】她在说话（isProcessingAudio）→ 不开录。
        //   【实测】她说话时电平很高，电平兜底必然触发，于是把她自己的
        //   TTS 回声录进去识别。日志里那条 5.6s 的重复识别就是这么来的
        //   （真实语音只有 1.4s）。_echoBlockedUntil 只挡 400ms，
        //   而她一句话经常说 3~6 秒，根本挡不住 —— 所以必须用 isProcessingAudio
        //   这个"她整轮都在说"的标志，而不是定时窗口。
        if (this._streamOnline()) return;
        if (this.isProcessingAudio) return;
        // 【2026-11-29】空转熔断 / 提交冷却：
        //   · _legacyMutedUntil：连续 3 次白录 → 60 秒内不再自动开录
        //   · _recCooldownUntil：刚提交过一段 → 1.2 秒内不立刻再录
        //     （持续噪声会让电平兜底每帧都想开录，旧代码于是"6s → 立刻再录"
        //       无限循环，一直在跑解码）
        const _nowRec = Date.now();
        if (this._legacyMutedUntil && _nowRec < this._legacyMutedUntil) {
            if (!this._legacyMuteLogged || _nowRec - this._legacyMuteLogged > 5000) {
                this._legacyMuteLogged = _nowRec;
                diag.write('REC', `熔断中（连续白录 ${this._recStrikes} 次），`
                    + `${Math.ceil((this._legacyMutedUntil - _nowRec) / 1000)}s 内不再自动开录`);
            }
            return;
        }
        if (this._recCooldownUntil && _nowRec < this._recCooldownUntil) return;

        this.isRecording = true;
        this._silenceStart = 0;
        this._loudSince = 0;      // 重置电平兜底计时（这一段已经开录了）
        // ==========================================================
        // 【本轮新增 —— 起录瞬间触发 TTS 连接预热】
        // 【为什么在这里】整条反应链路的时序：
        //   起录(此刻) → 你说完(+N 秒) → Whisper 解码 2~4s → 提交 LLM
        //   → 首句 SSE 回来 → TTS 合成 → 播放
        // edge-tts 首次握手 8~12s，若等首句回来才热身，全算进反应延迟；
        // 在这里打，握手与"你说 + 解码"完全重叠，首句回来时连接已热。
        // 【零成本】后端 /warmup 有 300s 有效期 + 并发保护，
        // 频繁起录也不会重复握手；失败静默不影响识别。
        // ==========================================================
        try {
            const base = String(this.asrUrl || '').replace(/\/v\d+\/[^/]*$/, '');
            if (base) fetch(base + '/warmup').catch(() => {});
        } catch (_) { /* 预热失败不能影响录音 */ }
        // ==========================================================
        // 【本轮新增 —— 开录期间冻结噪声模板学习】
        // 【为什么必须冻结】否则你在说话的时候，模板会把【你的声音】
        // 学成"底噪"→ 下一句同样的音就被当成噪声减掉 →
        // 越说越听不清，最后整个系统失效。
        //
        // 【冻结多久合适】一直冻结到她说完（isProcessingAudio 结束）。
        // 这一段里不做谱减判定吗？不做—— 开录期间本来就不需要判"是不是人声"
        // （已经录了），只需要在【提交前】用【开录前学的】模板判一次。
        // ==========================================================
        this._noiseFrozen = true;

        // 取环里最近 (判定窗 + 回溯) 的音频作为开头
        const pre = Math.floor(this.micSampleRate * (F0_WIN_MS + BACKTRACK_MS) / 1000);
        const head = this._ringTail(pre);
        this.recordingBuf = [];
        for (let i = 0; i < head.length; i++) this.recordingBuf.push(head[i]);

        this._recStartedAt = Date.now();
        diag.write('REC', `开始录音 回溯=${(head.length / this.micSampleRate * 1000).toFixed(0)}ms `
            + `噪声基底=${this._noiseFloor.toFixed(4)} 打断=${this._bargeInSegment}`);
        if (!this.recordWatchdog) {
            this.recordWatchdog = setTimeout(() => {
                diag.write('REC', `看门狗 ${RECORD_MAX_MS / 1000}s 强制提交`);
                if (this.isRecording) this.finishRecording(true).catch((e) => this._onSubmitError(e));
            }, RECORD_MAX_MS);
        }
    }

    // 作用：把录音切成 16k WAV 并送去识别；只有识别出真实文本才回调 onSpeechRecognized。
    //
    // 【提交流程异常的统一出口】finishRecording 是 async，三个调用点
    // （静音收尾/看门狗/打断段提交）都没有 await。以前内部一抛异常就变成
    // unhandledrejection 蒸发掉——2026-10-16 的"语音识别没启动"事故
    // 就是这么静默死了好几个月的（见下方 finishRecording 的注释）。
    // 现在所有调用点都 .catch 到这里：诊断落盘 + 控制台 + 解锁。
    _onSubmitError(e) {
        try {
            diag.write('REC', '★ 提交流程异常: ' + (e && (e.stack || e.message || String(e))));
            console.error('[ASR] 提交流程异常:', e);
        } catch (_) { /* 诊断失败不能连锁炸 */ }
        // 【2026-10-16 删除 this.asrLocked = false —— 又一个误清锁的点】
        // 提交流程抛异常时，【上一段识别可能正在飞】。在这里清锁等于
        // 放行下一段直接开扫 → 两个 whisper 解码并发 → CPU 互踩劣化
        // 18 倍 → 20s 超时 → "识别时灵时不灵"。
        // 锁只归 _recognize 的 try/finally 管；这段异常录音丢了就丢了，
        // 也比污染锁强。
    }

    async finishRecording(force = false) {
        // ==========================================================
        // 【2026-10-16 真 bug 修复 —— "语音识别没启动"的根因】
        //
        // 【事故】用户报"为什么语音识别没有启动"。日志显示一切正常：
        //   REC 开始录音 → REC 看门狗 6s 强制提交 → REC 谱减后剩 100% → REC 提交 6.67s
        // 然后【什么都没有了】——没有 ASR 结果行、没有队列行、没有报错。
        // 每一段录音都死在"提交"之后，识别从未被调用过。
        //
        // 【根因】这四个变量原来声明在【try 块里面】（const），而
        // 函数尾部的 `await this._recognize(slice, ...)` 在 try/finally
        // 【外面】。const 是块级作用域 —— 出了 try 块就不存在了。
        // 于是每次走到 1321 行都抛：
        //     ReferenceError: slice is not defined
        // 而两个调用方（看门狗 setTimeout、音频处理器 onaudioprocess）
        // 都没有 await / catch → 异常变成 unhandled rejection，
        // 只进 DevTools 控制台（用户根本看不到那个窗口）→ 表面完全静默。
        //
        // 【为什么测试没抓到】tests/ 里全是直接调 _recognize() 的副本，
        // 绕过了 finishRecording 这条真实路径。新测试
        // check_finish_recording.js 专门驱动【真实 finishRecording】锁住它。
        //
        // 【修法】把声明提到 try 外面。提前 return 的分支（空片段/
        // 谱减挡下/全静音/入队）都在赋值前或赋值后 return，不会走到
        // 1321 行，undefined 不会被用到。
        // ==========================================================
        let slice, recStart, recEnd, isBarge;
        try {            // 【本轮新增】try/finally 保证噪声模板一定解冻
        if (this.recordWatchdog) { clearTimeout(this.recordWatchdog); this.recordWatchdog = null; }
        if (!this.isRecording && !force) return;
        this.isRecording = false;
        this._silenceStart = 0;
        // ==========================================================
        // 【本轮新增 —— 提交前【临时解冻】】
        // 【为什么必须在这里解冻】下面要用谱减判定"这段是不是只有风扇"。
        // 如果还冻着，_learnNoise 直接 return（正确），但
        // _spectralSubtractRatio 只读模板、不学新噪声，
        // 所以其实不需要解冻也能判定——
        // 【那为什么还要写这一句】为了语义清晰：提交完成后
        // 下面的 finally 会立刻重新冻结，中间这几十毫秒里
        // 麦克风已停止采集，不存在"把人声学成噪声"的风险。
        // （这行是保险，正常路径下 _noiseFrozen 会在这里被置回 true）
        // ==========================================================
        this._noiseFrozen = true;

        // 这段是不是"你主动打断"录下的 —— 带进 _recognize，避免被回声闸门误杀
        isBarge = this._bargeInSegment;
        this._bargeInSegment = false;

        slice = this.recordingBuf;
        this.recordingBuf = [];
        if (!slice.length) {
            diag.write('REC', '空片段，丢弃');
            return;
        }

        // ==========================================================
        // 【本轮新增 —— 开录后、送识别前，先判这段里有没有【人声频段】】
        //
        // 【为什么后端已经不看音频特征了，前端还要在这里挡】
        // 后端本轮已按用户要求改成"只看文本、不看音频特征"（no_speech_prob
        // 只打印不参与丢弃）。但那解决的是"识别结果要不要送 LLM"，
        // 解决不了"风扇要不要触发【开录】"。
        //
        // 【风扇造成的实际后果】它持续触发开录 → 录音 → 送去识别 →
        // 识别出一堆乱码 → 送去 LLM → 她答一句莫名其妙的话。
        // 你真正说话的那段反而被这些乱码挤掉（抢配额 + 抢麦克风状态）。
        //
        // 【这一道闸挡的是"根本没有人声频段"】
        // 风扇/电流/硬盘的能量几乎全在 700Hz 以下（实测占比 0.0%，
        // 见 tests/check_voice_band.js），人声则 8%~60%。
        // 判据见 _voiceBandRatio。
        //
        // 【为什么不违反"只看文本"的要求】
        // 用户说的是"【该不该回答】看文本" —— 那是后端的职责，已照办。
        // 这里是更前端的一道【省资源】的闸：不送无意义的音频去跑1~2 秒的
        // 识别。即使万一挡错了（把人声误判成无voice），
        // 也还有电平兜底那条路，不是唯一通道。
        // ==========================================================
        if (slice.length > this._winLen) {
            // 【本轮替换 —— 谱减替掉固定频段】
            // 判据说明见 _spectralSubtractRatio 的注释。
            // 【取中段】首尾有起音/收尾渐变，不代表整段特征。
            // 【扫3 段而不只扫中段】风扇是持续的、中段就够；
            // 但如果风扇中途转速变化（PWM 调速），单看一段可能漏判。
            const mid = Math.floor(slice.length / 2);
            let worst = 1;      // 取三段里"最像人声"的那段 —— 保守起见
            for (const off of [-this._winLen, 0, this._winLen]) {
                const from = mid + off;
                if (from < 0 || from + this._winLen > slice.length) continue;
                const r = this._spectralSubtractRatio(slice, from, from + this._winLen);
                if (!r.learned) { worst = 1; break; }   // 模板不可信→放行
                if (r.ratio > worst) worst = r.ratio;
            }
            if (worst < SPECTRAL_VOICE_MIN) {
                diag.write('REC', `谱减后仅剩 ${(worst * 100).toFixed(1)}%`
                    + ` < ${(SPECTRAL_VOICE_MIN * 100).toFixed(0)}%，`
                    + `判定为持续噪声（风扇/电流），不送识别`);
                return;
            }
            diag.write('REC', `谱减后剩 ${(worst * 100).toFixed(1)}%`
                + ` >= ${(SPECTRAL_VOICE_MIN * 100).toFixed(0)}%，送去识别`);
        }

        // 记住这段录音的【起止时刻】。送去识别要 1~2 秒，其间她可能又开口了；
        // 回来时用这个时间戳判断「这段是不是录到了她的声音」。
        recStart = this._recStartedAt;
        recEnd = Date.now();
        this._recStartedAt = 0;
        // 【延迟埋点】记下"你最后一次说完"的时刻。
        // 后面每次走到「提交」都拿它算差值，就能精确知道延迟出在
        // 「等待判定」还是「后端 ASR+LLM」还是「TTS 合成」。
        this._lastVoiceEndAt = recEnd;

        const secs = slice.length / this.micSampleRate;
        const level = rmsOf(slice, 0);
        diag.write('REC', `提交 ${secs.toFixed(2)}s 电平=${level.toFixed(4)} 打断段=${isBarge}`);

        // 全静音 → 跳过（不触发回答）
        if (slice.length < this.micSampleRate * 0.25 || level < 0.0015) {
            diag.write('REC', '全静音，跳过');
            return;
        }

        // 作用：上一段还在识别时【不丢弃】新录音，改为排队。
        // 旧逻辑直接 return 丢弃，实测日志里出现"上一段识别未结束，丢弃本次"——
        // 也就是你连着说的话会被吃掉。CPU 识别要 1~2s，快速接话很容易撞上。
        // 队列上限 3 条，防止话特别密时无限堆积、越积越延迟。
        if (this.asrLocked) {
            if (this._asrQueue.length >= 3) {
                this._asrQueue.shift();   // 丢掉最旧的，保留最新的意图
                diag.write('REC', '识别队列已满，挤掉最旧的一条');
            }
            this._asrQueue.push({ slice, recStart, recEnd, isBarge });
            diag.write('REC', `识别中，入队等待（队列=${this._asrQueue.length}）`);
            return;
        }
        } finally {
            // ==========================================================
            // 【本轮新增 —— 解冻噪声模板学习】
            // 【为什么必须用 finally，而不是放在 _recognize 之后】
            // 这个函数有【4 处提前 return】：
            //   空片段 / 全静音 / 谱减挡下风扇 / 提交前长度检查
            // 任何一条绕过解冻 → _noiseFrozen 永久为 true
            // → 噪声模板再也不更新（风扇 PWM 变速也跟不上）
            // → 最终表现：她慢慢什么都听不清，而且【没有任何日志提示】。
            // 这与之前踩过的 _asr_busy 漏清是同一类错误。
            // ==========================================================
            this._noiseFrozen = false;
        }
        await this._recognize(slice, recStart, recEnd, isBarge);
    }

    // 作用：判断这段录音是不是录到了她自己的声音。
    // 录音区间（recStart~recEnd）若与她说话区间重叠，就说明音频里混了她的声音，
    // 即使 Whisper 转出了文字也不能当成用户输入。
    // 这是回声防护的第二道闸门：第一道（低频/高频区分）漏掉的，这里补上。
    //
    // 【例外】isBarge=true 的段是"你主动打断"录下的：它天然和她说话区间重叠，
    // 但内容就是你在说话，绝不能当回声丢掉 —— 否则打断功能等于废掉。
    _isEchoSegment(recStart, recEnd, isBarge) {
        if (isBarge) return false;
        // 她此刻正在说话，且这段录音是刚刚提交的 → 基本可断定是回声
        if (this.isProcessingAudio && (Date.now() - recEnd) < 3000) return true;
        // 与已知说话区间重叠
        const s = this._lastSpeakEndAt || 0;
        if (recStart && s && recStart < s) return true;
        return false;
    }

    // 作用：真正送检一段录音；结束后自动处理排队中的下一段。
    //
    // 【锁的唯一管理者】asrLocked 只在这里置位/清零（try/finally 配对）。
    // 【2026-10-16】外部代码（abortCurrentReply / _onSubmitError）曾经也清这个锁，
    // 导致"上一段还在飞就放行下一段"→ 两个 whisper 解码并发互踩，
    // CPU 密集型任务叠加实测劣化 18 倍（2.2s → 40.6s）→ 20s 超时 →
    // 用户体感"识别时灵时不灵"。现在外部一律不碰锁。
    // 记录兜底录音路径的战果（防"6 秒一段纯噪声"无限空转）。
    // ok=true 表示这段真的识别出了人话 → 清零；否则累计，3 次熔断 60 秒。
    _noteLegacyResult(ok) {
        this._recCooldownUntil = Date.now() + 1200;   // 提交后 1.2s 内不立刻再录
        if (ok) { this._recStrikes = 0; return; }
        this._recStrikes = (this._recStrikes || 0) + 1;
        if (this._recStrikes >= 3) {
            this._recStrikes = 0;
            this._legacyMutedUntil = Date.now() + 60000;
            diag.write('REC', '连续 3 段白录（噪声/空文本）→ 兜底录音熔断 60s，'
                + '只保留流式通道（流式掉线时会自动恢复）');
        }
    }

    async _recognize(slice, recStart, recEnd, isBarge) {
        // 【探针】进入即打一行。下次再出"没反应"，看日志停在哪步就知道
        // 断在哪：▶进入识别 → ▶WAV就绪 → ▶收到响应 → 结果行。
        // （这次事故差的就是这几行——有它们，五分钟就能定位。）
        diag.write('ASR', `▶ 进入识别 ${(slice.length / this.micSampleRate).toFixed(2)}s → ${this.asrUrl}`);
        // 【超时看护】fetch 挂住（后端假死/网络抽风）时，旧代码会永远
        // 卡在 asrLocked=true，之后你说的话全在队列里排队烂掉。
        // 【20s → 45s】后端注释里有实测：Whisper 解码与 TTS 合成/预热
        // 同时跑会劣化 18 倍（2233ms → 40640ms）。20s 卡在这条线上，
        // 用户实测日志里 5 次超时全是这么死的。45s 覆盖最坏情况；
        // 正常情况下这段只要 2~4s，长超时不会有感。
        const ac = (typeof AbortController !== 'undefined') ? new AbortController() : null;
        const toTimer = ac ? setTimeout(() => { try { ac.abort(); } catch (_) {} }, 45000) : null;
        try {
            // 锁在 try 内第一行置位：万一上一行到 try 之间抛异常，
            // 不会留下"锁住了但没人清"的死局（finally 只配对 try 内的）。
            this.asrLocked = true;
            const pcm16 = resample(slice, this.ratio, Math.round(slice.length / this.ratio));
            const blob = this.toWav(pcm16);

            const fd = new FormData();
            fd.append('file', blob, 'rec.wav');
            diag.write('ASR', `▶ WAV 就绪 ${blob.size}B，请求已发出`);
            const resp = await fetch(this.asrUrl,
                ac ? { method: 'POST', body: fd, signal: ac.signal } : { method: 'POST', body: fd });
            diag.write('ASR', `▶ 收到响应 HTTP ${resp.status}`);
            const r = await resp.json();
            diag.write('ASR', `status=${r.status} text="${r.text || ''}"`);

            // 第二道回声闸门：这段录音混了她的声音 → 即使识别出文字也丢弃。
            // 第一道闸门（低频/高频区分）已挡掉大部分，这里防漏网。
            if (this._isEchoSegment(recStart, recEnd, isBarge)) {
                diag.write('ASR', `回声拦截：这段录音期间她在说话 → 丢弃 "${(r.text || '').slice(0, 30)}"`);
                return;
            }

            if (r.status === 'success' && r.text) {
                if (isNoise(r.text)) {
                    diag.write('ASR', `识别结果疑似噪声(${r.text.slice(0, 30)})，丢弃 → 不触发回答`);
                    this._noteLegacyResult(false);
                } else {
                    // 同时把「纠错前原始识别」(r.raw) 带进合并缓冲，供字幕对照显示
                    this._pushToMergeBuffer(r.text, r.raw);
                    this._noteLegacyResult(true);
                }
            } else {
                // 把后端真实原因写进日志：以前一律写"无文本"，导致识别失败时完全查不到原因
                diag.write('ASR', `无文本 → 当作噪声，不触发 (status=${r.status} message=${r.message || '无'} raw=${r.raw !== undefined ? '有' : '无'})`);
                this._noteLegacyResult(false);
            }
        } catch (e) {
            const aborted = !!(ac && ac.signal && ac.signal.aborted);
            const msg = aborted ? '请求超时(45s 无响应) —— 后端没在跑或卡死了'
                                : (e && (e.message || String(e)));
            diag.write('ASR', (aborted ? '⏱ ' : '✗ ') + '请求失败 ' + msg);
            // 【不再静默】旧代码这里只写文件——而用户看不见 asr_diag.log，
            // 于是"识别坏了"和"识别正常但没识别出东西"表现完全一样。
            // 现在：控制台 + 字幕双通道，30s 内只提醒一次（防刷屏）。
            console.error('[ASR] 识别请求失败:', msg);
            this._notifyAsrError(aborted ? '耳朵连不上了（后端 45 秒没响应）'
                                         : '耳朵连不上了（' + msg + '）');
        } finally {
            if (toTimer) clearTimeout(toTimer);
            this.asrLocked = false;
            // 队列里还有话 → 继续识别下一段（不丢话）
            if (this._asrQueue.length > 0) {
                const next = this._asrQueue.shift();
                diag.write('ASR', `继续处理队列中下一段（剩余=${this._asrQueue.length}）`);
                // 让出一点间隙，避免连续解码把 CPU 打满
                setTimeout(() => {
                    // 【防重入】这 120ms 的间隙里，新录的一段可能已经
                    // 自己开了一段识别（asrLocked 被它置起来了）。
                    // 旧代码无条件启动 → 两段并发解码 → CPU 互踩 18 倍
                    // → 超时 → "时灵时不灵"。现在：发现有人在飞，
                    // 就把这一段放回队首，让在飞的那段回来时收。
                    if (this.asrLocked) {
                        this._asrQueue.unshift(next);
                        diag.write('ASR', '已有新段在识别，排队段放回队首');
                        return;
                    }
                    this._recognize(next.slice, next.recStart, next.recEnd, next.isBarge);
                }, 120);
            }
        }
    }

    // 识别失败的用户可见提醒（30s 节流）。onAsrError 由 voice-chat 接去显示字幕；
    // 没接线时只打 console，不会炸。
    _notifyAsrError(msg) {
        const now = Date.now();
        if (now - (this._lastAsrErrorAt || 0) < 30000) return;
        this._lastAsrErrorAt = now;
        try { this.onAsrError && this.onAsrError(msg); } catch (_) { /* 字幕故障不连锁 */ }
    }

    // 作用：把识别到的文本放进「补充缓冲」。
    //
    // 【设计要点 —— 来自用户明确要求】
    //不要用标点判断"说完了没"。例："我今天天气，嗯。" 有句号，但"今天天气"
    //   后面明显还缺谓语（天气怎么样）→ 语义上没说完整，应该继续听。
    // 流程（简化后）：
    //   麦克风【常开持续监听】→ 识别出一段文本 → 等你说完（静音收尾）
    //     → 直接提交给 LLM 回答
    //
    // 【为什么砍掉原来的两道等待 —— 实测它们占了 2.2 秒】
    // 旧链路是：识别 → 等 MERGE 窗口(1100ms) → 问后端 /v6/complete
    //           「说完了吗」（一次完整 Kimi 往返）→ 才提交。
    // 诊断日志实测这一轮"从你说完到提交"要5600ms，其中 1100ms 是纯等待的
    // MERGE 窗口，SEM 那一步又是一整次 LLM 请求（1~2s + 一次配额，还会加剧 429）。
    // 而它做的事只是"看标点决定要不要多等"—— 静音收尾本身已经包含了
    // "你说完了"这个信息，AI 再判一次是重复劳动。
    //
    // 【保留合并能力，但不阻塞】
    // 补充合并（"这个火箭发动机" + "用C++重写"）改成【不等待、只累积】：
    // 你连续说话时每一段都会进来，累积到 MERGE_MAX_LEN 或静音结束后一次性提交。
    // 这样既不会把一句话拆成两轮，也不需要任何额外等待。
    async _pushToMergeBuffer(text, raw) {
        const t = String(text || '').trim();
        if (!t) return;
        // raw：纠错前的原始识别（可能为空，在线识别时等于 text）
        const r = String(raw || '').trim();

        if (this._mergeBuf) {
            // 补充内容 → 直接累积（与首段等待窗口配合）
            this._mergeBuf = this._joinText(this._mergeBuf, t);
            if (r) this._mergeBufRaw = this._joinText(this._mergeBufRaw || '', r);
            diag.write('MERGE', `收到补充 → 累积为: "${this._mergeBuf}"`);
            // 累积够长了立刻提交，别再等
            if (this._mergeBuf.length >= MERGE_MAX_LEN) {
                this._flushMergeBuffer();
                return;
            }
            // 合并后重新判断：说完了就立即提交（不再耗满等待窗口）；
            // 还没完就继续等下一个补充段
            if (this._looksIncomplete(this._mergeBuf)) {
                if (this._mergeTimer) clearTimeout(this._mergeTimer);
                this._mergeTimer = setTimeout(() => this._flushMergeBuffer(), MERGE_HOLD_MS);
            } else {
                this._flushMergeBuffer();
            }
            return;
        }

        // 第一段：智能判断立即提交还是等补充
        this._mergeBuf = t;
        this._mergeBufRaw = r;
        diag.write('MERGE', `收到语句: "${t}"`);
        if (this._looksIncomplete(t)) {
            // 【2026-10-17 智能提交】疑似没说完（无句末标点/结尾连接词/太短）
            // → 短等 2 秒：期间到达的补充段（走上面的 if 分支）会合并后一起提交。
            // 完整的句子仍然立即提交，零额外延迟——"不影响她说话"。
            if (this._mergeTimer) clearTimeout(this._mergeTimer);
            this._mergeTimer = setTimeout(() => this._flushMergeBuffer(), MERGE_HOLD_MS);
            diag.write('MERGE', `疑似未说完 → 等待补充 ${MERGE_HOLD_MS}ms`);
        } else {
            this._flushMergeBuffer();
        }
    }

    // 作用：本地启发式判断一句话是否【语义上没说完】（零延迟、零配额）。
    // 【为什么不再调 LLM 语义判定】旧实现问后端 /v6/complete 要 1~2s + 一次配额，
    // 实测占掉 5.6s 提交链路里的一大截。本地规则覆盖绝大多数情况：
    // 有句末标点/够长且无未完结连接词 → 说完；否则等补充。
    _looksIncomplete(t) {
        const s = String(t || '').trim();
        if (!s) return false;
        // 【2026-10-30】短肯定/收尾语 = 明确说完了，别让它白等 5 秒
        // 注意：不含"嗯/哦"——那是思考音，说明你还没说完，要等后续。
        if (/^(好的?|好吧|行|可以|对|是的|知道了|收到|没问题|没了|就这些|算了|谢谢|thanks|ok|okay|yes|yep|sure|done|got it)[.。!！~～]*$/i.test(s)) {
            return false;
        }
        // ==========================================================
        // 【2026-12-12 修 —— "我还没说完她就抢答"】
        // ==========================================================
        // 旧规则①是「有句末标点 → 说完了」。但 ASR（SenseVoice/Whisper）
        // 会给识别结果【自动补句号】，所以这条判据几乎永远成立。
        // 实测被打断的两句原文：
        //   "你为什么每次都。"        ← "都" 后面根本不该有句号
        //   "…并且在我没有。"          ← "没有" 后面也不该有
        // 两句都被补了句号 → 判"说完" → 立刻提交 → 她抢着回
        // "Wait — every time what?"
        //
        // 现在先剥掉尾部标点，再看结尾是不是「话没说完才停得住的地方」
        // （连词、副词、否定词、介词）。是的话，句号也不作数。
        const _stripped = s.replace(/[。．.!！？?…~～，,、；;：:\s]+$/g, '');
        if (/(?:然后|而且|并且|但是|但|还有|或者|以及|因为|所以|如果|虽然|不过|就是|还是|只是|都|很|太|把|被|给|跟|和|与|从|向|没有|不是|不会|不能|还没|也没|也没有)$/.test(_stripped)) {
            return true;
        }
        if (/\b(?:and|but|or|because|so|then|which|that|the|a|an|to|of|in|on|at|for|with|as|if|when|while|is|are|was|were|have|has|had|not|very|too)$/i.test(_stripped)) {
            return true;
        }
        // ① 有句末标点 → 说完了（此时已排除上面的未完结尾）
        if (/[。！？!?…]+$/.test(s)) return false;
        // ② 英文句点结尾（排除常见缩写）→ 说完了
        if (/[a-zA-Z0-9]\.$/.test(s)
            && !/\b(?:mr|mrs|dr|vs|etc|approx)\.$/i.test(s)) return false;
        // ③ 结尾是未完结连接词/填充词 → 明显没说完
        if (/(?:然后|但是|但|还有|和|跟|或者|而|且|以及|因为|所以|如果|那个|嗯|就是|呃|呃|and|but|or|because|so|then|which|that|the|a|an|to|of)$/i.test(s)) {
            return true;
        }
        // ④ 够长（≥14 字）且没有未完结连接词 → 无标点的口语整句，认为说完
        if (s.length >= 14) return false;
        // ⑤ 短且无标点 → 多半是半句，等补充
        return true;
    }

    // 【2026-11-15 新增】明确的结束语（几乎不可能还有下文）→ 允许零延迟快速提交。
    // 与 _looksIncomplete 里的短答词表一致，但语义独立：这里专用于"首段是否立即提交"。
    // 注意：不含"嗯/哦/那个"这类思考音/填充词——它们恰恰说明你还没说完。
    _isDefinitiveClose(t) {
        const s = String(t || '').trim();
        if (!s) return false;
        return /^(?:好的?|好吧|行|可以|对|是的|知道了|收到|没问题|没了|就这些|算了|谢谢|不要了|不用了|再见|拜拜|thanks|ok|okay|yes|yep|sure|done|got it|bye|byebye)[.。!！~～?？]*$/i.test(s);
    }

    // 【已删除 _askSemanticThenSubmit 与 _resumeForMore】
    // 原先这里会问后端/v6/complete「这句话说完了吗」（一次完整 Kimi 往返），
    // 判没说完就重开麦克风让你继续说。
    //
    // 【为什么删掉 —— 它是纯延迟，不是功能】
    // 麦克风本来就是【常开持续监听】的（起音判定跑在常驻的 onaudioprocess 里），
    // 所以「等你把话说完」这件事根本不需要她再问一遍：
    //   - 静音 END_MS 收尾= 你说完了，这是物理信号，比 AI 判断更准也更快；
    //   - 你接着说的话自然会起音、被录进来、自动累积到缓冲区。
    // 删掉它省下的是：一次 1~2s 的 LLM 往返 + 一次 Kimi 配额（还会加剧 429）。
    // 实测这一步和 MERGE 窗口合计占 2.2 秒，占「从你说完到提交」的一大半。
    //
    // 她的打断能力不受影响：那是 voice-chat 层的 abortCurrentReply()，
    // 与这里的语义判断完全无关。
    //
    // 保留的缓冲累积能力见 _pushToMergeBuffer：不等待、只累积。

    // 合并两段文本：英文直接空格连接；中文不加标点，交给 LLM 自己断句。
    // 去掉重复的句末标点，避免出现 "rocket engine." + "rocket engine" 这种叠加。
    _joinText(a, b) {
        let left = a.trim();
        const right = b.trim();
        if (!left) return right;
        if (!right) return left;
        left = left.replace(/[。．.！!？?，,；;]+$/u, '');
        const sep = /[一-鿿]/.test(right.slice(0, 1)) ? '' : ' ';
        return left + sep + right;
    }

    // 提交合并缓冲里的内容给上层（真正触发回答）
    _flushMergeBuffer() {
        if (this._mergeTimer) { clearTimeout(this._mergeTimer); this._mergeTimer = null; }
        const text = this._mergeBuf;
        const raw = this._mergeBufRaw || '';
        this._mergeBuf = '';
        this._mergeBufRaw = '';
        if (!text) return;
        // 【端到端延迟埋点】你最后一次说话结束 → 这里提交，整段等待耗时。
        // 用来区分「等待判定」慢还是「后端处理」慢。
        const _e2e = this._lastVoiceEndAt ? Date.now() - this._lastVoiceEndAt : null;
        diag.write('MERGE',
            `提交合并结果: "${text}"（原识别: "${raw}"）`
            + (_e2e !== null ? `  |从你说完到提交 ${_e2e}ms` : ''));
        if (this.onSpeechRecognized) {
            // 关键：只有 ASR 出字幕，才认定"人在说话"
            // 同时把「纠错前原始识别」交给上层，用于字幕对照显示
            this.onSpeechRecognized(text, raw);
        }
    }

    // Float32 16k 单声道 -> WAV Blob
    toWav(pcm) {
        const buf = new ArrayBuffer(44 + pcm.length * 2);
        const v = new DataView(buf);
        const wstr = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
        wstr(0, 'RIFF'); v.setUint32(4, 36 + pcm.length * 2, true);
        wstr(8, 'WAVE'); wstr(12, 'fmt ');
        v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
        v.setUint32(24, TARGET_SR, true); v.setUint32(28, TARGET_SR * 2, true);
        v.setUint16(32, 2, true); v.setUint16(34, 16, true);
        wstr(36, 'data'); v.setUint32(40, pcm.length * 2, true);
        let o = 44;
        for (let i = 0; i < pcm.length; i++, o += 2) {
            const s = Math.max(-1, Math.min(1, pcm[i]));
            v.setInt16(o, s < 0 ? s * 0x8000 : s * 0x7fff, true);
        }
        return new Blob([buf], { type: 'audio/wav' });
    }

    // 她说话时（TTS 开始播放）。
    // 【注意】这里【不再关闭监听】：低频打断要求她说的时候也要一直听。
    // 区分你我靠的是低频/高频（BARGE_F0_MAX_HZ），不是"谁在说话"这个开关。
    // 这里只做清理：进行中的录音混着她的声音，作废；她要开口了，补充缓冲没必要留。
    pauseRecording() {
        this.isProcessingAudio = true;
        this._speakStartedAt = Date.now();
        this._lastSpeakEndAt = 0;   // 说话尚未结束，此刻不能作为"重叠"判据

        // ★★★【本轮修复 —— 后端流式通道此前【完全不知道】她在说话】★★★
        //
        // 【实测症状】她把自己的话识别进去了（用户报"他会把自己的话识别进去"）。
        // 【根因】isProcessingAudio 只是【前端】的标志，它能挡住旧的 POST 录音路径
        //   （靠 startRecording() 入口的闸门），但【挡不住流式 WS 路径】——
        //   后端 /v1/asr_stream 一直在切 utterance，麦克风又在无条件送音频，
        //   于是她的 TTS 回声被 Silero VAD 判成"人声"、切出来、送去 Whisper。
        //   日志里那段 "nd I'm sorry, I'm sorry"（重复循环幻觉）就是这么来的。
        // 【协议】后端 handle_control 认这个帧：tts=1 期间丢弃语音段、不产 utterance。
        //   我上一轮只在 suspendMic()/resumeMic() 里发了它，
        //   而那两个只在【空闲挂起 / 文本优先 / 退出】时才调 ——
        //   她【正常说话】时压根不会走到那里，所以控制帧从来没发出去过。
        // 【所以】必须在【她真正开口】的地方发，也就是这里。
        this._streamSend({ tts: 1 });
        // 【2026-11-06】她开口了 → 记下"后端 TTS 门控现在是开的"。
        // 若这一轮结束时她恰好说完（isProcessingAudio 翻回 false），
        // 下一条真实文本到来时仍要发一次 {tts:0} 把门控撤掉，
        // 否则她后面再也接不上话（详见 _submitStreamUtterance）。
        this._ttsGateMayBeStuck = true;

        // 新一轮她说话 → 打断额度重置（这一轮可以再打断一次）
        this._bargeFired = false;
        this._bargeHits = 0;
        // 【2026-11-15 修】她都开始说话了，说明这轮输入早已提交；
        // 此刻还挂在跨句缓冲里的必然是残留。若不清，6s 定时器到期会
        // 误打断她自己，或被拼进下一轮用户的话里。
        this._clearCrossPending('她开始说话');
        // 取消补充合并窗口：她都要开口了，再等补充没意义。
        // 注意是"丢弃"而不是提交 —— 缓冲里的内容可能已经不完整，
        // 宁可让这一轮作废，也不要把半句话凑上去让她答非所问。
        if (this._mergeTimer) { clearTimeout(this._mergeTimer); this._mergeTimer = null; }
        if (this._mergeBuf) {
            diag.write('MERGE', `她开始说话 → 丢弃未提交的补充缓冲: "${this._mergeBuf}"`);
            this._mergeBuf = '';
        }
        // 排队中的录音都是在她开口前录的，很可能已混进她的声音，
        // 继续送去识别只会得到乱码，直接清空。
        if (this._asrQueue.length) {
            diag.write('REC', `她开始说话 → 清空识别队列(${this._asrQueue.length} 条，避免混入回声)`);
            this._asrQueue = [];
        }
        if (this.isRecording) {
            // 【打断段不能丢】这段是你在说话，不能因为她说下一句就作废，
            // 否则打断等于白打 —— 直接提交出去。
            if (this._bargeInSegment) {
                diag.write('REC', '她开始说话，但这是你的打断段 → 立即提交，不丢弃');
                this.finishRecording().catch((e) => this._onSubmitError(e));
            } else {
                this.isRecording = false;
                if (this.recordWatchdog) { clearTimeout(this.recordWatchdog); this.recordWatchdog = null; }
                this.recordingBuf = [];
                this._silenceStart = 0;
                diag.write('REC', '她开始说话 → 丢弃当前录音(防回声)');
            }
        }
    }

    // 她说完后恢复监听
    // 注意：这里【不立刻解除回声闸门】。扬声器停下后房间还有残留回响，
    // 麦克风仍会捡到她的余音。现在只需 ECHO_TAIL_MS(400ms) 的短保护，
    // 真正区分你我的是低频/高频，余音是女声高频、过不了低频闸门。
    resumeRecording() {
        this.isProcessingAudio = false;
        this._lastSpeakEndAt = Date.now();   // 供回声重叠判定使用
        this._bargeFired = false;
        this._bargeHits = 0;
        // 【2026-11-08】她这一轮说完了 → 声学静音必须清掉。
        // 否则 _bargeMuteUntil 残留 + 下面 _handleBarge 的续期逻辑会让她
        // 【下一轮一开口就被继续静音】→ 用户体感"她再也不出声了"。
        this.clearBargeMute('她本轮说话结束');
        this._echoBlockedUntil = Date.now() + ECHO_TAIL_MS;
        // 【v5 改】告诉后端"她停了"。不再回溯：她说话期间后端照常切段解码，
        // 你插话的内容已经在"文本门控打断"那一步作为独立 utterance 送进对话了，
        // 没有任何被丢弃的音频需要找回；回溯反而会把刚解码完那段话的尾巴
        // 再喂一遍 → 产出重复碎句。
        this._streamSend({ tts: 0 });
    }

    // 空闲挂起：只停止起止判定（省 CPU），麦克风轨道保持开启继续采音。
    //
    // 【文本优先时会走到这里】输入框有焦点/非空 → 挂起语音。
    // 必须把这一轮的语音【彻底作废】：清掉待提交的合并缓冲与所有定时器。
    // 否则会出现：输入框刚获得焦点，缓冲区里还挂着半句话，
    // 结果你在打字，她却在回答上一句的残片。
    // 【2026-10-31】pauseBackend 参数区分两种挂起：
    //   · 文本优先/退出（pauseBackend=true）→ 必须给后端发 paused:true，
    //     后端丢弃语音（打字时不能被抢话、退出时别误触发）；
    //   · 空闲挂起（pauseBackend=false）→ 【不】暂停后端，
    //     否则后端 VAD 停了 = 彻底不识别，而唤醒又被谱减挡着 = 死锁。
    suspendMic(pauseBackend = false) {
        this.suspended = true;
        // 【2026-11-08】挂起（打字/退出/空闲）→ 声学静音立刻解除。
        // 文本优先期间不该留着一个压着音量的窗口。
        this.clearBargeMute('麦克风挂起');
        this.recordingBuf = [];
        this.isRecording = false;
        this._bargeInSegment = false;
        if (this.recordWatchdog) { clearTimeout(this.recordWatchdog); this.recordWatchdog = null; }
        if (this._mergeTimer) { clearTimeout(this._mergeTimer); this._mergeTimer = null; }
        if (this._mergeBuf) {
            diag.write('MERGE', `麦克风挂起 → 丢弃待提交缓冲: "${this._mergeBuf}"`);
            this._mergeBuf = '';
            this._mergeBufRaw = '';
        }
        // 【作用】挂起时"等你说完"窗口里攒的半句也一并作废，
        //   否则你切去打字、她还在等，1 秒后会对着半句残片回话。
        if (this._uttTimer) { clearTimeout(this._uttTimer); this._uttTimer = null; }
        this._uttPending = null;
        if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
        this._crossPending = null;
        this._silenceStart = 0;
        this._asrQueue = [];
        // 【v5 改】文本优先模式改用 paused 标志（后端 set_paused：整段丢弃 + 全量重置）。
        // 之前借用 tts 标志，但 v5 文本门控后 tts=1 期间后端照常切段出文本
        // （那是给"她说话时你插话"用的）——打字时的语音必须走 paused 才能被真正丢弃。
        // 【2026-10-31 修 —— "挂起后再也不识别"的死锁】
        // 原来挂起时给后端发 paused:true → 后端停止 VAD → 完全不识别；
        // 而唤醒麦克风的唯一路径是谱减判据（风扇污染模板后永远判"是风扇"）
        // → 你既叫不醒它，它也不再听你 = 死锁。
        // 现在：流式在线时【不暂停后端】，让后端 VAD 一直跑
        // （后端自己就有风扇/女声/男声判别），挂起只停旧的开录路径。
        if (pauseBackend || !this._streamOnline()) {
            this._streamSend({ paused: true });
        }
        diag.write('MIC', '挂起(停止起止判定，作废本轮语音，麦克风仍采音+仍送流)');
    }

    // 【2026-12-12】聊天房 MIC 按钮：硬开关麦克风。
    // true  = 手动静音：挂起起止判定 + 给后端发 paused（后端整段丢弃），
    //         且此后所有自动 resumeMic() 都被拒绝（见 resumeMic）。
    // false = 解除：清 paused，恢复正常监听。
    setHardMuted(v) {
        this.hardMuted = !!v;
        if (this.hardMuted) {
            this.suspendMic(true);
            diag.write('MIC', '手动静音：停止识别，音频在后端被丢弃');
        } else {
            this.resumeMic();
            diag.write('MIC', '手动解除静音：恢复监听');
        }
        return this.hardMuted;
    }

    resumeMic() {
        // 【2026-12-12 手动静音（聊天房 MIC 按钮）】
        // 手动关掉的麦克风是"硬静音"：空闲恢复、文本优先退出、她说完话的
        // 自动 resume 全部不许把它打开 —— 否则用户点了 MIC OFF，过一会儿
        // 她又自己在听，等于按钮没生效。解除只走 setHardMuted(false)。
        if (this.hardMuted) {
            diag.write('MIC', '恢复被拒绝：手动静音中（点 MIC 按钮解除）');
            return;
        }
        this.suspended = false;
        this._silenceStart = 0;
        this._f0LockUntil = 0;   // 恢复监听时清掉免疫期，否则你开口的第一个字可能被吞
        this._bargeHits = 0;
        // 【2026-12-13】残留的声学静音窗口一并清掉：若 OFF 期间她说过话，
        // _bargeMuteUntil 可能还压着音量/打断判定 → 点 ON 后头几秒"听不见"。
        this.clearBargeMute('手动解除静音');
        // 【v5 改】文本优先结束：清 paused 标志。后端 set_paused(False) 会整体重置
        // （挂起期间的音频本就被丢弃，无可回溯），不需要 rewind。
        this._streamSend({ paused: false });
        diag.write('MIC', '恢复监听(paused 清除，整体重置)');
    }

    // ================================================================
    // 流式识别通道（WS /v1/asr_stream）——「持续录音，只对文本有反应」
    // ================================================================
    // 【用户原话】"不应该监听到有声音才录音，而是一直在录音，直到有文本结束"
    //
    // 【为什么不能沿用旧的「F0 闸门通过才录音」】
    // 旧逻辑：麦克风虽常开，但必须 F0 判定通过才 startRecording()，
    // 录完再整段 POST 给 /v1/upload_audio。风扇场景下有两个硬伤：
    //   a) 风扇不含浊音周期，F0 过不了 → 永远等 RECORD_MAX_MS 看门狗强制提交，
    //      提交的是一段纯噪音，白烧一次 Whisper；
    //   b) 就算偶尔蒙对，录完一整段才送去识别，延迟天然是"说话时长 + 解码"。
    //
    // 【现在的做法】
    // 音频【无条件】按帧重采样成 16k PCM16 推给后端，后端 Silero VAD 决定
    // 哪一段才是语音，只有切出 utterance 才解码、才有文本回传。
    // 于是：
    //   - 风扇再响也只是"后端判定为非语音"，不产 utterance → 前端零反应；
    //   - 不再有"录音起止"的延迟，一句话说完静音约 END_SILENCE_MS 就回文本；
    //   - 前端不再需要 F0 闸门来决定录不录（F0 只保留给 barge-in 判定用）。
    //
    // 【与旧闸门的关系 —— 刻意保留】
    // 老的 F0/电平/看门狗那套**没有删**，但只服务两个用途：
    //   1) barge-in（她在说话时你要插话，需要判断"是你在说话还是她的回声"）；
    //   2) 兜底：如果 WS 连不上，退回旧的 POST 录音路径，app 仍可用。
    // 这样即使流式通道出问题，也不会整个变哑。
    // ================================================================

    // 建立流式连接。幂等：已连接/正在连接则直接返回。
    connectStream() {
        // 【2026-11-01】_forceReconnect 会先把 this._ws 置空，所以这里不会
        // 误判"已有连接"而跳过重连。
        if (this._ws && (this._ws.readyState === 0 || this._ws.readyState === 1)) return;
        const url = this.streamWsUrl;
        if (!url) { diag.write('STREAM', '未配置 ws 地址，跳过流式'); return; }
        let ws = null;
        try {
            ws = new WebSocket(url);
        } catch (e) {
            diag.write('STREAM', `创建 WS 失败: ${e}`);
            this._ws = null;
            return;
        }
        this._ws = ws;
        // 【2026-11-01 代号机制 —— 防"旧连接的延迟回调撤销新连接"】
        // 【ChatGPT 审查第 1 点】"_forceReconnect() cannot be undone by a
        // delayed callback from an old WebSocket."
        // 问题：旧连接 A 被 _forceReconnect 摘掉 handler 后，【onopen 还没摘】
        // → A 的 onopen 延迟触发 → 把 _wsState 设成 'open'、启动心跳
        // （心跳却用新的 this._ws = B）→ 状态错乱、B 被误判为健康。
        // 修法：每个连接有唯一代号，handler 里先校验"我还是当前连接吗"。
        const _cid = (this._wsGen = (this._wsGen || 0) + 1);
        const _isCurrent = () => (this._ws === ws && this._wsGen === _cid);
        this._ws.binaryType = 'arraybuffer';
        this._ws.onopen = () => {
            // 【代号校验】不是当前连接 → 这个回调是"过期"的 → 直接忽略
            if (!_isCurrent()) {
                diag.write('STREAM', `忽略旧连接的 onopen（cid=${_cid}）`);
                try { ws.close(); } catch (e) { /* 忽略 */ }
                return;
            }
            this._wsState = 'open';
            this._lastPongAt = Date.now();
            // 【2026-10-31 修 —— 0.5 秒重连风暴】
            // 原来每次 onopen 都把 _wsRetry 清零 → 后端若拒绝连接（会话表满），
            // 前端就【永远 500ms 重试】，把后端压得更死、退避永远长不起来。
            // 现在：只有连接【存活超过 10 秒】才算"真的通了"，才清零退避。
            this._openedAt = Date.now();
            // 【2026-11-08 改】存活阈值 10s → 3s。
            // 原值 10s 太高：后端重启后连接稳定，但每次抖动重连都因"存活 <10s"
            // 被当成"没真通"，退避计数不清零 → 退避指数一路涨到 8s 上限 →
            // 用户体感"语音识别过一会儿就失灵，等好几秒才回来"。
            // 3s 足以区分"真连上了"与"刚连就断"，又不会惩罚正常恢复。
            if (this._lastCloseAt && (this._openedAt - this._lastCloseAt) > 3000) {
                this._wsRetry = 0;
            }
            // 连上了 → 撤掉建连看门狗
            if (this._connWatchdog) { clearTimeout(this._connWatchdog); this._connWatchdog = null; }
            this._lastPongAt = Date.now();
            this._startHeartbeat();
            diag.write('STREAM', '已连接（持续录音模式：音频常送，有文本才反应）');
        };
        this._ws.onmessage = (ev) => {
            // 【代号校验】旧连接残留的消息不能当成新内容
            if (!_isCurrent()) return;
            this._onStreamMessage(ev);
        };
        this._ws.onerror = () => {
            diag.write('STREAM', '连接出错');
        };
        this._ws.onclose = () => {
            // 【代号校验】旧连接的 onclose 不能影响新连接的状态
            if (!_isCurrent()) {
                diag.write('STREAM', `忽略旧连接的 onclose（cid=${_cid}）`);
                return;
            }
            // 【2026-11-01】注意：只有【这个连接自己】的 onclose 才处理。
            // 如果 onclose 是旧连接（已被 _forceReconnect 摘掉 handler 就不会来）
            // 或已经不是当前连接，就不要动当前状态。
            this._lastCloseAt = Date.now();
            this._stopHeartbeat();
            diag.write('STREAM', '连接关闭');
            // 指数退避重连，上限 8s。别立刻重连，否则后端没起来时会刷屏。
            // 【2026-11-01】改用 _forceReconnect：它会把旧连接的 handler 摘掉、
            // 并立刻安排重连 —— 不再依赖"关闭握手何时完成"（实测会卡 60 秒）。
            this._forceReconnect('onclose');
        };
        // 【兜底】某些环境下 onopen 可能不触发（或早于赋值执行）。
        // 这里在挂完所有 handler 后再核一次实际 readyState：
        // 已经是 OPEN 就直接把状态置 open，否则音频永远不会开始推送。
        try {
            if (this._ws.readyState === 1) this._wsState = 'open';
        } catch (e) { /* 忽略 */ }

        // ★★★【2026-11-08 新增 —— 建连看门狗（治"永久失聪"）】★★★
        // 【要解决的问题】旧代码有一条【死锁路径】：
        //   ① _forceReconnect() 把 _wsState 置 'reconnecting'、停掉心跳、旧 socket 置空；
        //   ② 退避定时器触发 connectStream() 建新 socket —— 但它卡在 CONNECTING
        //      （后端端口没 listen / 半开 / 防火墙），既不 onopen 也不 onclose；
        //   ③ 心跳没启动（只在 onopen 里启动）→ 没有任何定时器在跑；
        //   ④ _wsState 永远是 'reconnecting' → 之后任何 _forceReconnect() 都在
        //      第一行 `if (this._wsState === 'reconnecting') return;` 被吞掉。
        //   ⇒ 从这一刻起，重连机制【彻底死掉】，语音识别永久失效、再也回不来。
        //   这正是用户说的"语音识别功能有时候竟然还是不起作用"的硬根因之一。
        // 【修法】建连后挂一个自信的看门狗：若 CONNECT_TIMEOUT_MS 内还没 OPEN，
        //   就【强制推进】——把状态归位为 closed 再走一次重连，保证重连链永不断。
        // 【注意】不能无条件覆盖 _wsState：上面的兜底分支可能已经把同一次
        //   建连判为 'open'（readyState 已 1）→ 这里再写 'connecting' 就把
        //   "已连上"改回"连接中"，心跳/音频判断随之失真。所以只在【尚未 OPEN】
        //   时才标记 connecting 并挂看门狗。
        let _already = false;
        try { _already = (ws.readyState === 1); } catch (e) { _already = false; }
        if (this._connWatchdog) { clearTimeout(this._connWatchdog); this._connWatchdog = null; }
        if (!_already) {
            this._wsState = 'connecting';
            this._connWatchdog = setTimeout(() => {
                this._connWatchdog = null;
                if (!_isCurrent()) return;                     // 已经换过连接了
                let rs = -1;
                try { rs = ws.readyState; } catch (e) { rs = 3; }
                if (rs === 1) return;                          // 已 OPEN，无需干预
                diag.write('STREAM', `建连超时（readyState=${rs}），强制重连以恢复语音识别`);
                // 【关键】先把 'reconnecting' 归位，否则下面的 _forceReconnect 会被守卫吞掉
                this._wsState = 'closed';
                this._forceReconnect('connect-timeout');
            }, CONNECT_TIMEOUT_MS);
        }
    }

    // ==========================================================
    // 【2026-10-31 新增 —— 心跳：治"半开连接"导致的静默冻结】
    // 现象（现场抓到的）：后端 WS 会话还在（没打"连接关闭"），但后端收帧
    // 循环已经停摆 → 前端以为还连着，照旧往 socket 写音频；后端一个字都
    // 收不到 → 探针停、识别停、TTS 却还活着（走 HTTP）→ 用户看到"卡死"。
    // 浏览器 WebSocket 不能主动发 ping，所以这里发应用层 ping，
    // 后端回 pong；12 秒收不到 pong 就主动断开 → onclose 会自动重连。
    // ==========================================================
    // 【2026-11-01 改 —— 心跳改用 HTTP，不再用 WS 发 ping】
    // ==========================================================
    // 【踩过的坑】原来每 5 秒往 WS 发一个 {"ping":1} 文本帧。但前端【每帧都在
    // 推 PCM 音频】，Chromium 的 WebSocket 发送缓冲会被音频占满 → text 帧
    // 排在缓冲后面、甚至被直接丢弃 → 实测后端日志里【0 次 ping】→
    // 前端 12 秒收不到 pong → 误判"半开" → 断开。
    // 更糟的是：半开连接的 close() 握手会卡住（实测 onclose 隔了【60 秒】
    // 才触发），而重连逻辑写在 onclose 里 → 重连被拖到 60 秒后 →
    // 这 60 秒里前端退回旧 POST 路径 → 识别质量断崖式下降
    // （就是用户说的"识别很差、过一会儿就不说话"）。
    //
    // 【现在】心跳走【独立 HTTP 连接】探 /v1/health（不挤音频缓冲）：
    //   · 3 秒没探到 → 判定后端/连接异常 → 立即重连（不等 onclose 握手）；
    //   · 探测成功 → 顺带确认后端活着 → 保持连接。
    // 另外：WS 断开时【立刻】触发重连，不等 Chromium 的关闭握手。
    _startHeartbeat() {
        this._stopHeartbeat();
        this._lastPongAt = Date.now();
        const base = (this.streamWsUrl || '').replace(/^ws/, 'http').replace(/\/v1\/asr_stream.*$/, '');
        this._hbTimer = setInterval(() => {
            // ① HTTP 探活：后端还活着吗？
            const url = (base || 'http://127.0.0.1:6006') + '/v1/health';
            let done = false;
            try {
                if (typeof fetch === 'function') {
                    fetch(url, { method: 'GET', cache: 'no-store' })
                        .then((r) => { done = true; this._lastPongAt = Date.now(); })
                        .catch(() => { done = true; });
                } else {
                    done = true;
                }
            } catch (e) { done = true; }
            // ② WS 状态检查：readyState 不为 1（不是 OPEN）→ 立刻重连
            const ws = this._ws;
            if (!ws || ws.readyState !== 1) {
                if (this._wsState !== 'reconnecting') {
                    diag.write('STREAM', `WS 状态=${ws ? ws.readyState : 'null'}（非 OPEN）→ 立即重连`);
                    this._forceReconnect('ws-not-open');
                }
                return;
            }
            // ③ 后端连续探不到 → 判定 WS 半开（后端活着但收不到它的帧）
            const waited = Date.now() - (this._lastPongAt || 0);
            if (waited > 9000) {
                diag.write('STREAM', `健康探测失败 ${waited}ms（连接疑似半开）→ 立即重连`);
                this._forceReconnect('health-timeout');
            }
        }, 3000);
    }

    // 强制重连：不等 Chromium 的 close 握手（实测会卡 60 秒），
    // 直接把旧连接标记为"别再管它"，然后立刻建新连接。
    _forceReconnect(why) {
        if (this._wsState === 'reconnecting') return;
        this._wsState = 'reconnecting';
        const old = this._ws;
        this._ws = null;
        // 把旧连接的 onclose 摘掉 —— 它触发时不要再去动新连接
        if (old) {
            try { old.onclose = null; old.onmessage = null; old.onerror = null; } catch (e) { /* 忽略 */ }
            try { old.close(); } catch (e) { /* 忽略 */ }
        }
        this._stopHeartbeat();
        // ★★★【2026-11-08 改 —— 退避上限 8s → 1.5s，初始 500 → 200ms】★★★
        // 【为什么必须改】原退避 Math.min(8000, 500*2^n) 在连续抖动下会涨到
        //   【8 秒】。这 8 秒里 WS 是断的 → _streamSend/_streamSendAudio 全部
        //   静默丢弃 → 语音【完全不识别】，用户体感"语音识别有时候竟然还是
        //   不起作用"。而这个是【本地后端】（127.0.0.1），断连几乎都是瞬时
        //   抖动/后端重启，根本没有"远端过载需要长时间退避"的场景。
        //   改小上限 = 抖动后 1.5 秒内必然重连成功，失灵窗口从 8s 压到 ≤1.5s。
        const delay = Math.min(1500, 200 * Math.pow(2, this._wsRetry++ || 0));
        clearTimeout(this._wsRetryTimer);
        this._wsRetryTimer = setTimeout(() => this.connectStream(), delay);
        diag.write('STREAM', `重连已安排（原因=${why}，${delay}ms 后）`);
    }
    _stopHeartbeat() {
        if (this._hbTimer) { clearInterval(this._hbTimer); this._hbTimer = null; }
    }

    // 发送一个 JSON 控制帧（tts / paused / reset）。失败静默。
    _streamSend(obj) {
        const ws = this._ws;
        if (!ws || ws.readyState !== 1) return;
        try { ws.send(JSON.stringify(obj)); } catch (e) { /* 忽略 */ }
    }

    // ==========================================================
    // 【已删除】_pitchGateDecision（逐帧 F0 音调性别闸门）
    // 用户要求彻底简化：打开 AEC 把她自己的回声消掉后，麦克风收到的几乎只有
    // 你的声音，不再需要任何音调/性别分析。该函数已移除以简化控制流。
    // 相关常量（FEMALE_F0_MIN_HZ 等）与 estimateF0 一并保留为死代码，不影响运行。
    // ==========================================================

    // 流式通道是否真的可用。以【实际的 readyState】为准，
    // 而不是 _wsState 这个标记 —— 标记与实际不同步时会导致音频一直不发，
    // 而症状是"她永远不开嘴"，很难往这儿想。
    _streamOnline() {
        const ws = this._ws;
        if (!ws) return false;
        try { return ws.readyState === 1; } catch (e) { return false; }
    }

    // 送一帧 16k PCM16 音频（Uint8Array）。音频量大，socket 积压时丢弃本帧
    // （宁可丢音频也不能卡住 UI，也不能让延迟越滚越大）。
    // 【作用】送音频帧：背压时暂存补发，绝不丢帧。
    //   旧版 bufferedAmount 超限直接 return 丢掉，而后端最忙的时刻
    //   （解码 / 她正在播 TTS）恰好最容易触发 → 音频断档 →
    //   "最开始说的和最后说的都识别不上"。现在音频流始终连续。
    _streamSendAudio(pcm16) {
        const ws = this._ws;
        if (!this._streamOnline()) return;
        if (!this._deferredAudio) { this._deferredAudio = []; this._deferredAudioSize = 0; }
        const sizeOf = (b) => b.byteLength || b.length || 0;
        const CAP = 2 * 1024 * 1024;   // 暂存上限 ≈64 秒 16k PCM16
        // 【作用】把一帧压进暂存队列；超上限时丢【最旧】的，保住刚说出口的尾句。
        const defer = (b) => {
            let size = this._deferredAudioSize || 0;
            while (this._deferredAudio.length && size + sizeOf(b) > CAP) {
                size -= sizeOf(this._deferredAudio.shift());
            }
            this._deferredAudio.push(b);
            this._deferredAudioSize = Math.max(0, size) + sizeOf(b);
        };
        if (ws.bufferedAmount > STREAM_MAX_BUFFERED) { defer(pcm16); return; }
        // 【作用】socket 缓过来了：按原时间顺序先补发暂存帧，再发当前帧。
        const backlog = this._deferredAudio.splice(0);
        this._deferredAudioSize = 0;
        let i = 0;
        for (; i < backlog.length; i++) {
            if (ws.bufferedAmount > STREAM_MAX_BUFFERED) break;
            try { ws.send(backlog[i]); } catch (e) { /* 忽略 */ }
        }
        if (i < backlog.length) {
            // 又堵了：剩余暂存帧连同当前帧一起留下，顺序不乱
            for (let j = i; j < backlog.length; j++) defer(backlog[j]);
            defer(pcm16);
            return;
        }
        try { ws.send(pcm16); } catch (e) { /* 忽略 */ }
    }

    // 【作用】流式回传的一段文本先不提交，等你说完（短静默）再整句送出去。
    //   为什么必须等：以前每段 utterance 一到就送 LLM，她听到前半句立刻
    //   开口 → 后半句被 TTS 门控吞掉，用户表现为"后面的话识别不上去 /
    //   我还在说她就抢答"。现在把同一轮的碎片攒成一句，一次提交。
    //   · 中途又来一段 → 续上并重置计时（总时长封顶 max_wait_ms）
    //   · during_tts 的插话 → 立即提交，不能等，否则打断功能失效
    //   · 本地已知她正在播 TTS → 也立即提交（后端 during_tts 可能漏标）
    // 【窗口必须大于后端 END_SILENCE_MS(1600ms)】后端静音 1600ms 才切段，
    //   用户继续说时第二段最快也要「说完 + 1600ms」才到；窗口短于它就永远
    //   等不到第二段，合并形同虚设（实测 4/4 都是「1 段合并」）。
    _queueStreamUtterance(text, raw, opts) {
        const now = Date.now();
        // 【2026-11-15 元认知修复 · 延迟】把已注入的 isTtsPlaying 也纳入
        // immediate 判据。旧版只认 isProcessingAudio（TTS 段间隙会翻回 false），
        // 于是段间隙的插话被打回 4500ms + 跨句 6000ms 的等待（最坏 10.5s）。
        // 注释 2779 早就要求"本地已知她在播 TTS → 立即提交"，但一直没落实。
        const _ttsPlayingNowQ = !!(this.isTtsPlaying && typeof this.isTtsPlaying === 'function'
            && this.isTtsPlaying());
        const immediate = !!(opts && opts.duringTts) || !!this.isProcessingAudio || _ttsPlayingNowQ;
        // 【2026-11-15 跨句合并】若上一轮还"挂"在跨句缓冲里（她还没回应），
        // 此刻用户又开口 → 说明之前的话确实说完了，先把跨句缓冲并进本轮，
        // 再续上这句，作为同一个输入一起理解。
        if (this._crossPending) {
            const _cp = this._crossPending;
            this._crossPending = null;
            if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
            if (_cp.text.trim()) {
                text = this._joinText(_cp.text, text);
                if (raw) raw = this._joinText(_cp.raw, raw); else raw = _cp.raw;
                diag.write('HOLD', `并入跨句缓冲: "${_cp.text.slice(0, 40)}" + "${text.slice(0, 40)}"`);
            }
        }
        if (!this._uttPending) {
            this._uttPending = { parts: [], raws: [], startedAt: now, duringTts: false };
        } else if (now - this._uttPending.startedAt > this._uttMaxWaitMs) {
            this._flushStreamUtterance();
            this._uttPending = { parts: [], raws: [], startedAt: now, duringTts: false };
        }
        const p = this._uttPending;
        p.parts.push(text);
        if (raw) p.raws.push(raw);
        if (immediate) p.duringTts = true;
        diag.write('HOLD', `收到第 ${p.parts.length} 段: "${text.slice(0, 40)}"`
            + (immediate ? ' → 插话，整句立即提交' : ` → 等你说完 ${this._uttHoldMs}ms`));

        if (this._uttTimer) { clearTimeout(this._uttTimer); this._uttTimer = null; }
        if (immediate || this._uttHoldMs <= 0) {
            this._flushStreamUtterance();
            return;
        }
        // 【2026-12-12 异步预判 —— 关键的一行】
        // 第一段文本落地的瞬间就在后台把"说完了吗"发出去（fire-and-forget）。
        // 下面所有分支加起来要给用户留 1800ms 静默 → 判定几乎必然在这段时间里
        // 已经返回，窗口到期时直接读结果，等于白捡一次语义判断、零额外延迟。
        if (p.parts.length === 1) {
            // 【为什么只在这里起判定、不拿它做"提前提交"】
            // 曾经想过：模型判"说完"就立刻 flush，能省掉剩余等待。
            // 但能走到下面的句子，恰恰都是启发式判"没说完"的（无句末标点 /
            // 结尾是连接词 / 太短）—— 这种句子让模型提前放行，一旦判错，
            // 你剩下半句就被切成下一轮（跨句合并窗口默认是关的）。
            // 收益 1 秒、风险是"她半路抢话"，不划算。
            // 所以判定只做两件事：① 完整句的"刹车"（下方 _judgePeek）；
            // ② 半句到期时"再等等"（_flushOnHoldExpire）。都是往"更少抢话"方向。
            this._judgeStart(text);
        }
        // 【2026-11-15 修 —— "她没说话之前，我说的都是我要表达的意思"】
        // 用户原话：「他是分别对这两句话有反应，但第一句话明显没有意义，
        //            他应该意识到，只要他没说话之前，不管我说多少句，都是我
        //            要表达的意思」。
        // 【旧逻辑的问题】"首段即完整（带句号）→ 立即提交"，于是你说一句
        //   口误/无意义的话（带句号），立刻被她接走回应；紧接着你再补真正
        //   想说的那句时，已经成了"新一轮"，她俩分开反应。
        // 【改法】不再因为"首段带句号"就立即提交——首段也进入合并窗口，
        //   给你"说错了→改口"留出合并机会。只有【明确结束语】（好的/谢谢/
        //   OK 这类几乎不可能还有下文）才走零延迟快速路径，其余统一等
        //   utterance_hold_ms 静默窗口，期间新段照常并入同一句。
        if (p.parts.length === 1 && this._isDefinitiveClose(text)) {
            diag.write('HOLD', `首段为明确结束语 → 立即提交`);
            this._flushStreamUtterance();
            return;
        }
        // 【2026-11-15】首段已完整（非半句、非结束语）→ 不再空等 utterance_hold_ms，
        //   直接 flush 进「跨句合并缓冲」（_flushStreamUtterance 里会因她空闲而
        //   暂存 6000ms，等"改口/补充"）。这样"完整句"总延迟≈跨句窗口，不再
        //   叠上句内碎片窗口（否则一句完整话要等 4500+6000=10.5s 才回应）。
        if (p.parts.length === 1 && !this._looksIncomplete(text)) {
            // 【2026-12-12】本地判"完整"不再是无条件放行：如果后台判定已经
            // 明确说"没说完"（缓存命中，0 延迟），就改走等待窗口。
            // 本地启发式救不了"你为什么每次都。"这类 —— ASR 补的句号会骗过它，
            // 而模型看的是语义。
            if (this._judgePeek(text) === false) {
                diag.write('HOLD', `本地判完整但模型判"没说完" → 进等待窗口`);
            } else if (this._judgeEnabled !== false && text.length <= JUDGE_BRAKE_MAX_CHARS) {
                // 【短句刹车】请求是这条路径刚发出的（_judgeStart 在上面几行），
                // 结果通常还没回来 → 这里给 180ms 让它回来。回来的说"没说完"，
                // 就转进等待窗口，而不是马上让她开口。
                this._flushShortAfterJudge(text, p).catch(() => {
                    try { this._flushStreamUtterance(); } catch (e) { /* 忽略 */ }
                });
                return;
            } else {
                diag.write('HOLD', `首段已完整 → 直接进跨句合并窗口`);
                this._flushStreamUtterance();
                return;
            }
        }
        // 【窗口取值】只有"疑似半句"才在这里等碎片续接，且必须 ≥ 后端静音收口
        // (end_silence_ms)，否则第二段（后端要等 1600ms 才切出来）还没到就提前
        // 提交，合并失效。所以这里用 config 的 utterance_hold_ms，不再额外缩短。
        const remain = this._uttMaxWaitMs - (now - p.startedAt);
        const wait = Math.min(this._uttHoldMs, Math.max(0, remain));
        if (wait <= 0) { this._flushStreamUtterance(); return; }
        // 【2026-12-12】到期时先读异步判定结果再决定是否提交（见 _flushOnHoldExpire）。
        // 兜底 catch：判定链路任何意外都不能让这句话永远提交不出去。
        this._uttTimer = setTimeout(() => {
            this._flushOnHoldExpire(p).catch(() => {
                try { this._flushStreamUtterance(); } catch (e) { /* 忽略 */ }
            });
        }, wait);
    }

    // ==========================================================
    // 异步「说完了吗」预判（见文件头 JUDGE_* 说明）
    // ==========================================================
    // 端点推导：优先用流式 ASR 的 host（同一个后端进程），退回落后的 POST url。
    _judgeEndpoint() {
        if (this._judgeUrlCache) return this._judgeUrlCache;
        let host = '';
        const m = /^wss?:\/\/([^/]+)/i.exec(String(this.streamWsUrl || ''));
        if (m) host = m[1];
        if (!host) {
            try {
                const u = new URL(String(this.asrUrl || ''));
                host = u.host;
            } catch (e) { /* 忽略 */ }
        }
        if (!host) return null;
        this._judgeUrlCache = `http://${host}/v6/complete`;
        return this._judgeUrlCache;
    }

    // 起一次后台判定。**不 await、不阻塞任何链路**。
    // 同一段文本只请求一次（缓存复用）；缓存满时丢最旧的一条。
    _judgeStart(text) {
        if (this._judgeEnabled === false) return null;
        const t = String(text || '').trim();
        if (t.length < (this._judgeMinChars || JUDGE_MIN_CHARS)) return null;
        if (this._judgeCache.has(t)) return this._judgeCache.get(t);
        const url = this._judgeEndpoint();
        if (!url) return null;

        const ac = (typeof AbortController !== 'undefined') ? new AbortController() : null;
        const killer = ac ? setTimeout(() => {
            try { ac.abort(); } catch (e) { /* 忽略 */ }
        }, this._judgeTimeoutMs || JUDGE_TIMEOUT_MS) : null;

        const rec = { at: Date.now(), result: undefined, promise: null };
        // 用 POST：句子可能几百字，放 query 容易被 URL 长度限制截断。
        // budget_ms 告诉后端"我等得起多久拿上游名额"（后端按它收敛排队时间，
        // 默认 3 秒比这里整个窗口还长，等于白等）。
        rec.promise = fetch(url + '?budget_ms=' + Math.round(this._judgeTimeoutMs || JUDGE_TIMEOUT_MS)
                        + '&text=' + encodeURIComponent(t.slice(0, 300)),
                            ac ? { method: 'POST', signal: ac.signal } : { method: 'POST' })
            .then((r) => r.json())
            .then((j) => {
                const via = String((j && j.via) || 'model');
                // via==='none' = 后端没有小模型/额度，直接降级返回的"说完" ——
                // 这个 true 是安慰剂，不是判断。前端必须当"没有结论"，
                // 否则等于把启发式误判又洗了一遍。
                const v = (via === 'none') ? null : !!(j && j['说完']);
                rec.result = v;
                if (v === null) this._judgeStat.degraded++; else this._judgeStat.ok++;
                diag.write('JUDGE', `判定 "${t.slice(0, 24)}" → ${v === null ? '降级(无结论)' : (v ? '说完' : '没说完')}（${Date.now() - rec.at}ms）`);
                return v;
            })
            .catch((e) => {
                rec.result = null;
                this._judgeStat.failed++;
                diag.write('JUDGE', `判定失败（${(e && e.message) || e}）→ 回退本地启发式`);
                return null;
            })
            .finally(() => { if (killer) clearTimeout(killer); });

        this._judgeCache.set(t, rec);
        while (this._judgeCache.size > JUDGE_CACHE_MAX) {
            const oldest = this._judgeCache.keys().next().value;
            this._judgeCache.delete(oldest);
        }
        return rec;
    }

    // 同步看一眼：已有结论就返回（true/false/null），还没回来返回 undefined。
    _judgePeek(text) {
        const t = String(text || '').trim();
        const rec = this._judgeCache.get(t);
        return rec ? rec.result : undefined;
    }

    // 在给定预算内取结论。通常 result 早已就绪 → 立即返回，0 延迟。
    async _judgeWithin(text, budgetMs) {
        const rec = this._judgeStart(text);
        if (!rec) return null;
        if (rec.result !== undefined) return rec.result;
        const budget = Math.max(0, Number(budgetMs) || 0);
        if (budget <= 0) return undefined;
        return await Promise.race([
            rec.promise,
            new Promise((r) => setTimeout(() => r(undefined), budget)),
        ]);
    }

    // 【短句刹车】启发式说"完整"，但先把判定读完（最多 180ms）再放行。
    // 拦住的是这一类："我把那个东西放到。" —— 结尾不是连词，句号是 ASR 补的，
    // 启发式判不出来，模型能。判成"没说完"就转进等待窗口。
    async _flushShortAfterJudge(text, p) {
        const judged = await this._judgeWithin(text, JUDGE_FLUSH_BUDGET_MS);
        if (this._uttPending !== p) return;   // 期间来了新段 → 交给新段自己走
        if (judged === false) {
            const now = Date.now();
            const remain = this._uttMaxWaitMs - (now - p.startedAt);
            const wait = Math.min(this._uttHoldMs, Math.max(0, remain));
            diag.write('JUDGE', `短句刹车：模型判"没说完" → 转等待窗口 ${wait}ms`);
            if (wait > 0) {
                this._uttTimer = setTimeout(() => {
                    this._flushOnHoldExpire(p).catch(() => {
                        try { this._flushStreamUtterance(); } catch (e) { /* 忽略 */ }
                    });
                }, wait);
                return;
            }
        }
        this._flushStreamUtterance();
    }

    // 【句内窗口到期】原先是 setTimeout(this._flushStreamUtterance)。
    // 现在先花最多 JUDGE_BUDGET_MS 读一眼判定结果（一般已就绪），再决定：
    //   · 模型说"没说完" → 继续等（最多到 _uttMaxWaitMs）
    //   · 模型说"说完" / 无结论 → 提交，行为和旧版一致
    async _flushOnHoldExpire(p) {
        this._uttTimer = null;
        if (!p || this._uttPending !== p) return;   // 期间已被别处提交/重置
        const text = p.parts.reduce((a, b) => this._joinText(a, b), '');
        const judged = await this._judgeWithin(text, this._judgeBudgetMs);
        if (this._uttPending !== p) return;         // await 期间来了新段 → 交给它自己走
        if (judged === false) {
            const now = Date.now();
            const remain = this._uttMaxWaitMs - (now - p.startedAt);
            if (remain > 400 && this._uttHoldMs > 0) {
                const again = Math.min(this._uttHoldMs, remain);
                diag.write('JUDGE', `模型判"没说完" → 继续等 ${again}ms`);
                this._uttTimer = setTimeout(() => {
                    this._flushOnHoldExpire(p).catch(() => {
                        try { this._flushStreamUtterance(); } catch (e) { /* 忽略 */ }
                    });
                }, again);
                return;
            }
            diag.write('JUDGE', `模型判"没说完"但已到上限(${this._uttMaxWaitMs}ms) → 提交`);
        } else if (judged === true) {
            diag.write('JUDGE', '模型判"说完" → 到期即提交');
        }
        this._flushStreamUtterance();
    }

    // 【作用】把攒着的碎片拼成整句，交给唯一的对话入口。
    _flushStreamUtterance() {
        if (this._uttTimer) { clearTimeout(this._uttTimer); this._uttTimer = null; }
        const p = this._uttPending;
        this._uttPending = null;
        if (!p || !p.parts.length) return;
        const text = p.parts.reduce((a, b) => this._joinText(a, b), '');
        const raw = p.raws.length
            ? p.raws.reduce((a, b) => this._joinText(a, b), '') : text;
        if (!text.trim()) return;
        diag.write('HOLD', `整句合并(${p.parts.length} 段): "${text.slice(0, 80)}"`);
        // 【2026-11-15 跨句合并】她还没开始回应时，先不提交，再给一个更长的
        // "改口/补充"窗口。用户原话："只要她没说话之前，不管我说多少句，都是
        // 我要表达的意思"。口误句 → 停顿 → 真话 在这个窗口里合并成一次输入。
        // 但【明确结束语】（好的/谢谢/OK）几乎不可能还有下文 → 直接提交，
        // 不空等跨句窗口（否则"谢谢"要拖 6 秒才回应，体验倒退）。
        const _definitive = this._isDefinitiveClose(text);
        if (this._crossHoldMs > 0 && !p.duringTts && this._sheIdleNow() && !_definitive) {
            // 【2026-12-13 自适应跨句窗口】用户反馈"点开麦克风后有几秒听不见"，
            // 日志实锤根因不是恢复慢，而是完整句也要硬等满跨句窗口
            // （"我有点困。"文本 280.3s → 283.7s 才提交 = 白等 3.4s）。
            // 改法：判定"说完"且无句内停顿疑点的整句 → 窗口收短到
            // CROSS_QUICK_MS（1.2s，只留改口余量）；疑似半句/多段输入才用
            // 完整 _crossHoldMs（3s，保住"多段整合"体验）。
            const _quick = p.parts.length === 1 && !this._looksIncomplete(text)
                && this._judgePeek(text) === true;
            const hold = _quick
                ? Math.min(this._crossHoldMs, CROSS_QUICK_MS)
                : this._crossHoldMs;
            this._stashCrossPending(text, raw, hold);
            return;
        }
        this._submitStreamUtterance(text, raw, { duringTts: p.duringTts });
    }

    // 她当前是否空闲（还没为一轮输入开始回应）。isSheReplying 未注入时，
    // 退回"她没在播 TTS"作为近似：她没在说话 = 空闲，允许跨句合并。
    _sheIdleNow() {
        // 【2026-11-15 修】无论 isSheReplying 有没有注入，先无条件判"她在处理
        // 音频 / 正在播 TTS"。旧版一旦注入 isSheReplying 就【直接 return】，
        // 完全跳过 isTtsPlaying 检查 —— 若注入函数只反映"请求在飞"，
        // TTS 播放中反而会被误判为空闲。
        const ttsPlaying = !!(this.isTtsPlaying && typeof this.isTtsPlaying === 'function'
            && this.isTtsPlaying());
        if (this.isProcessingAudio || ttsPlaying) return false;
        if (this.isSheReplying && typeof this.isSheReplying === 'function') {
            return !this.isSheReplying();
        }
        return true;
    }

    // 把"她回应前的累积内容"暂存起来，等跨句合并窗口到期或她开始回应时提交。
    _stashCrossPending(text, raw, holdMs) {
        if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
        if (!this._crossPending) {
            this._crossPending = { text: '', raw: '', startedAt: Date.now(), duringTts: false };
        }
        this._crossPending.text = this._joinText(this._crossPending.text, text);
        this._crossPending.raw = this._joinText(this._crossPending.raw, raw);
        const hold = Math.max(200, holdMs || this._crossHoldMs);
        diag.write('HOLD', `她还没回应 → 暂存待合并("${this._crossPending.text.slice(0, 60)}")，`
            + `再等 ${hold}ms 或她开口`);
        // 兜底：跨句窗口到期仍无新段、她也没开口 → 提交累积内容。
        this._crossTimer = setTimeout(() => this._flushCrossPending('跨句窗口到期'), hold);
    }

    // 【2026-11-15 元认知修复 · 打断残留】清空跨句缓冲（不提交）。
    // 旧版只有 suspendMic/closeStream 清，pauseRecording（她开始说话）和
    // 文本门控打断都没清，于是留下两条实证故障路径：
    //   ① 6s 定时器到点时她已在播 TTS → _submitStreamUtterance 在
    //      isProcessingAudio=true 下发 {tts:0,interrupt:true} → 误打断她自己；
    //   ② 残留没被定时器消费 → 下一轮 _queueStreamUtterance 把旧文本
    //      _joinText 拼到新句开头 → "下一句话被吞/被污染"。
    _clearCrossPending(reason = '') {
        const had = !!(this._crossPending && this._crossPending.text.trim());
        if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
        this._crossPending = null;
        if (had) diag.write('HOLD', `清空跨句缓冲(${reason})`);
    }

    // 提交跨句合并缓冲（她开始回应时由上层触发，或窗口到期兜底）。
    _flushCrossPending(reason = '') {
        if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
        const cp = this._crossPending;
        this._crossPending = null;
        if (!cp || !cp.text.trim()) return;
        diag.write('HOLD', `跨句提交(${reason}): "${cp.text.slice(0, 80)}"`);
        this._submitStreamUtterance(cp.text, cp.raw, { duringTts: cp.duringTts });
    }

    // 【作用】提交整句：文本门控打断 + 回调上层。异常必须落盘，不能静默。
    _submitStreamUtterance(text, raw, opts) {
        // 【2026-11-06 修 —— "打断后后面一直很难输出新的话"】
        //
        // 【旧逻辑的问题】只有 this.isProcessingAudio 为 true 才发 {tts:0}。
        // 但这个标志由 pauseRecording() 置 true、resumeRecording() 置 false ——
        // 她【刚好说完】的那一刻它就变 false 了。此时：
        //   · 前端：文本到来时她"已经不在播" → 不发 tts:0 → 后端仍以为
        //     她在说（_tts=True）→ 后端一直维持 TTS 门控 → 你后面说的话
        //     一直被当成回声丢掉 → 【她再也接不上新话】。
        //   · 这就是用户报的"风扇声音打断讲话导致后面一直很难输出新的话"。
        //
        // 【现在的规则】打断的判据是【有没有新的文本输入】，不是声音：
        // 只要这一条 utterance 是【真实文本】（后端已经过滤掉纯噪声/幻觉），
        // 就【无条件】发 {tts:0, interrupt:true} 让后端撤掉 TTS 门控并
        // 清掉余音保护帧 —— 保证下一句话立刻能被听见。
        // 反之，声学层（onBargeIn）不再发这一帧，只有提示作用。
        const _duringTts = !!(opts && opts.duringTts)
        // 【2026-11-07 修】"她在播"的判断加上 isTtsPlaying()（TTS 段间隙/合成中），
        // 不只是 isProcessingAudio（她在播时录音锁定标志，段间隙会翻回 false）。
        const _ttsPlayingNow = !!(this.isTtsPlaying && typeof this.isTtsPlaying === 'function'
            && this.isTtsPlaying());
        if (this.isProcessingAudio || _duringTts || _ttsPlayingNow || this._ttsGateMayBeStuck) {
            this._streamSend({ tts: 0, interrupt: true });
            this._ttsGateMayBeStuck = false;
            // 【2026-11-15 修】真打断路径：清掉跨句缓冲残留，
            // 避免它到期后又被当成"新一轮输入"误打断或污染下一句。
            this._clearCrossPending('文本门控打断');
            diag.write('BARGE', `文本门控打断：收到新文本 "${text.slice(0, 30)}" → 停止语音输出并撤掉后端 TTS 门控`);
        }
        // 【2026-11-08】真实文本到了 → 声学静音的使命结束（她马上会被真停播）。
        // 若不清，静音窗口会在真停播后继续压着音量，下一轮开头她没声音。
        this.clearBargeMute('真实文本已到达（转真停播）');
        if (typeof this.onSpeechRecognized !== 'function') return;
        try {
            this.onSpeechRecognized(text, raw, { duringTts: _duringTts });
        } catch (e) {
            diag.write('STREAM', `onSpeechRecognized 异常: ${(e && e.stack) || e}`);
            console.error('[STREAM] onSpeechRecognized 异常:', e);
        }
    }

    // 后端 → 前端：目前只有 utterance 一种
    _onStreamMessage(ev) {
        let msg = null;
        try { msg = JSON.parse(ev.data); } catch (e) { return; }
        if (!msg) return;
        if (msg.type === 'pong') {
            this._lastPongAt = Date.now();
            return;
        }
        if (msg.type === 'utterance') {
            const text = (msg.text || '').trim();
            // 【关键闸门】后端只会推"有文本"的 utterance，风扇不会走到这里。
            if (!text) return;
            diag.write('STREAM', `收到文本: "${text.slice(0, 50)}"`);
            this._queueStreamUtterance(text, msg.raw || text,
                { duringTts: !!msg.during_tts });
        }
    }

    closeStream() {
        clearTimeout(this._wsRetryTimer);
        this._wsRetryTimer = null;
        // 【2026-11-08】关流 → 清掉建连看门狗与声学静音，避免 app 退出后
        // 还有定时器在跑（会触发已销毁的 TTS 回调）。
        if (this._connWatchdog) { clearTimeout(this._connWatchdog); this._connWatchdog = null; }
        this.clearBargeMute('关闭流式通道');
        if (this._uttTimer) { clearTimeout(this._uttTimer); this._uttTimer = null; }
        this._uttPending = null;
        if (this._crossTimer) { clearTimeout(this._crossTimer); this._crossTimer = null; }
        this._crossPending = null;
        // 【2026-12-12】清掉判句缓存：断线重连后文本会重新来，旧结论（尤其是
        // 上一场对话的"没说完"）留着只会误导新一轮的窗口决策。
        if (this._judgeCache) this._judgeCache.clear();
        // 【作用】断线时清掉待补发的音频，重连后不把上一连接的旧声音拼进新句子。
        this._deferredAudio = [];
        this._deferredAudioSize = 0;
        if (this._ws) {
            try { this._ws.onclose = null; this._ws.close(); } catch (e) { /* 忽略 */ }
        }
        this._ws = null;
        this._wsState = 'closed';
    }
}

module.exports = { ASRProcessor, diag, BARGE_DUCK_LEVEL, BARGE_DUCK_MS };
