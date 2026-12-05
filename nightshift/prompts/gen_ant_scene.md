# 任务：写一个 HTML 动画镜头（Claude Code 执行）

## 你要做的
写一个单文件自包含 HTML 动画，画「蚁群临界点」短片的第 1 镜头（约 7 秒）。
直接写到 `nightshift/ai_generated/sc01.html`。

## 旁白（画面必须语义对齐）
"不到18只蚂蚁，连一条路都选不出来——这不是段子，是双桥实验里的涌现门槛。"

## 画面要求
- 黑底极简，Y 形分叉桥（用**曲线**，不要用直线）
- 一只小蚂蚁（身长不超过 12px）停在岔口，触角试探
- 半透明数字 18 浮出、闪烁后定格
- 镜头缓慢推近
- 底部字幕按字级时间戳逐词上屏（已说=白，正在说=琥珀，未说=暗灰）

## 硬约束（违反则渲染失败）
1. 单文件自包含，禁止 CDN / 外部图片 / 外部字体 / 网络请求
2. 暴露 `window.seek(t)`（t 秒，范围 [0,7.24]）与 `window.DURATION = 7.24`
3. 同一 t 永远画同一帧：禁用 Date.now / performance.now / requestAnimationFrame / CSS动画 / setTimeout / Math.random（随机必须设种子）
4. 画布 `<canvas id="c" width="1280" height="720">`
5. 字幕安全区 y≥630 内不放其他场景元素

## 验收
写完后自己读一遍代码，确认 no Math.random、no rAF、no Date.now，然后报告文件路径。不要截图、不要调 ffmpeg。