# 代码生成视频 · HTML 动画契约

> 作用：给 Claude Code（任何模型）的硬约束。AI 只写 HTML 动画代码，渲染由 html_renderer.mjs 负责。
> 这条路来自 Opus 5.5 短片工作流（《我从未见过太阳》片尾：0台摄影机·0帧手绘·14500行代码）。

## 分工

| 谁 | 做什么 | 不做什么 |
|---|---|---|
| AI（Claude Code） | 写单文件 HTML：分镜、构图、动效、配色、字幕 | 不截图、不调 ffmpeg、不假装看了图 |
| html_renderer.mjs | 加载 HTML、调 seek(t)、逐帧截图、编码 MP4 | 不改动画内容 |

## HTML 硬约束（违反即渲染失败）

1. **单文件自包含**：HTML/CSS/JS 全在一个文件里；禁止 CDN、外部图片、外部字体、网络请求。
2. **唯一入口 `window.seek(t)`**：t 单位秒，范围 [0, DURATION]。调用后必须画出该时刻的完整画面。
3. **确定性**：同一 t 永远画同一帧。
   - 禁用 `Date.now()`、`performance.now()`、`requestAnimationFrame()`、CSS transition/animation、setTimeout。
   - 所有随机数必须设种子（例如 `mulberry32(seed)`），不能用 `Math.random()`。
4. **画布**：`<canvas id="c" width="1280" height="720">`，尺寸与渲染参数一致。
5. **暴露时长**：`window.DURATION = 秒数`。

## 渲染命令

```bash
cd <repo>
node nightshift/html_renderer.mjs nightshift/<动画>.html nightshift/tasks/output/<成片>.mp4 \
  --duration 6 --fps 30 --w 1280 --h 720 [--audio 配音.mp3]
```

## 给 AI 的生成提示词模板

```
写一个单文件自包含 HTML 动画，讲【主题】，时长【N】秒。
硬性要求：
- 暴露 window.seek(t) 与 window.DURATION，t 为秒；禁用 Date.now/rAF/CSS动画/定时器/Math.random
- 画布 1280x720，canvas#c
- 配色【色值】，字体【字体名】，风格【描述】
- 所有元素是 t 的纯函数，逐帧确定性
- 分镜（秒→画面）：【列出】
- 字幕按字级时间戳逐词高亮，底部安全区 y≥630 内不放其他元素
先写 3 帧预览（t=0/中/末）的描述给我确认，再交付完整 HTML。
```

