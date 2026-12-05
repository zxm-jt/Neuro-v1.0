# nightshift 当前状态与下次开工指引

> 更新时间：2026-12-05 04:00（GPT 全量版完成后）
> 读者：接手本项目的任何 AI / 人。读完这一页就能继续干。

## 一、当前成品

| 文件 | 内容 |
|---|---|
| `tasks/output/2026-12-04-ant01_gpt_final.mp4` | **最终成片** 2:14.14 / 1280x720@30fps / 18MB / 带音轨 |
| `tasks/output/2026-12-04-ant01_gpt_marked.mp4` | 同上 + AI 生成标识（合规） |
| `tasks/output/2026-12-04-ant01.mp4` | 首版（手写 PIL，被判不及格，保留作对比基线） |
| `tasks/output/2026-12-04-ant01_v2.mp4` | 第二版（手写 PIL v2，保留作对比基线） |
| `ai_generated/batch/scNN.html` | 22 个镜头的 AI 生成源码（可复现、可改） |

## 二、当前技术路线（2026-12-05 起的主线）

```
讲稿 + TTS字级时间戳
   ↓
L0 风格圣经 (prompts/STYLE_BIBLE.md) + L1 镜头卡 (prompts/scenes/scNN.card.md)
   ↓
GPT-6.2-sol 生成单文件 HTML（暴露 window.seek(t)）
   ↓
html_renderer.mjs：Playwright 逐帧 PNG → ffmpeg MP4
   ↓
compose_batch.mjs：22 段画面 + 旁白混音 → 成片
   ↓
add_ai_mark.mjs：写入 AI 生成标识（合规，不可配置）
```

## 三、必读文件（顺序固定）

1. `qc/ISSUES.md` —— 翻车台账，17 条，每条都有修法
2. `prompts/STYLE_BIBLE.md` —— 全局美学契约 + 变更日志
3. `prompts/scenes/scNN.card.md` —— 你要做的那个镜头
4. `HTML_ANIMATION_CONTRACT.md` —— 技术契约
5. `CLAUDE.md` —— 完整守则

## 四、下次开工，按这个顺序

### A. 先做质检，再做新内容
```bash
node nightshift/check_all_frames.mjs        # 全片动态体检（帧差分）
node nightshift/validate_html.mjs <html>    # 单镜头静态校验
```
动态体检报告：`qc/2026-12-05-动态体检.json`

### B. 要改某个镜头
1. 改 `prompts/scenes/scNN.card.md`（改语义/动态指标/负面清单）
2. 重新生成该镜头：
```bash
node nightshift/batch_generate.mjs --all --only scNN
```
3. 帧差分确认动态达标
4. 重新合成：`node nightshift/compose_batch.mjs`
5. 重新加标识：`node nightshift/add_ai_mark.mjs <成片> <输出>`

### C. 要做第二条片子（换题目）
1. 走 `steps/s10_script.py` 生成新讲稿 → `steps/s20_tts.py` 生成配音与字级时间戳
2. **改 `scene_spec.py`**：为新片子的镜头写显式规格（motif/forbid/camera/pacing/beats）
3. 用脚本从 spec + manifest 自动生成新的镜头卡（照搬 `scNN.card.md` 的生成逻辑）
4. 复用 STYLE_BIBLE.md，**只改色板/材质/贯穿线**（这是"厚提示词"的关键分层）

## 五、这一夜踩过的坑（都在 ISSUES.md 里，这里只列最高频的）

| 坑 | 一句话修法 |
|---|---|
| 提示词只写"画什么" → 静止图 | 必须量化动态指标；用帧差分验证（>2% 才算动） |
| GPT 逐个硬编码 → 输出爆炸卡死 | 提示词强制"≤350 行 + for 循环 + 复用绘制函数" |
| 输出被截断成空 | `max_output_tokens=48000` + `reasoning.effort=low` |
| 请求像卡住 | socket 超时 600s；系统提示放 `instructions` 不放 `input` 数组 |
| 并发触发限流 | 串行 + 重试一次 |

## 六、尚未解决

1. **跨镜头色差**：各镜头独立生成，色板仅靠提示词约束。需全片人眼过一遍
2. **语义 QC 未自动化**：目前只有人工抽检 5/22。VLM 看帧方案未做（智谱视觉 key 余额不足）
3. **发布器 publisher.py 尚未动工**：交接文档第七节的三档降级策略还没实现
4. **BGM 侧链未接**：目前成片无背景音乐
5. **数据回流未接**：果蝇脑 `/reward` 端点

## 七、模型接入现状

- 当前可用：`gpt-6.2-sol`（经 ps.air-outer.com，OpenAI Responses API）
- 换模型只改 `.claude/settings.json` 的 base_url / token / model，管线不动
- 密钥只存本地配置，不打印、不进日志