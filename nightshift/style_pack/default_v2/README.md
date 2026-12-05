# default_v2 风格包（夜班渲染默认）

> 2026-12-04 建。取代 render_default.py 的关键词盲匹配。
> 启用方式：任务单 `style_pack: "default_v2"`；渲染器 `from style_pack.default_v2 import ...`。

## 设计原则

1. **语义先于关键词**：`scene_spec.py` 为 22 镜头逐一显式写明「画什么 / 禁画什么 / 哪个原语 / 什么节奏」。
   关键词匹配只在表外镜头兜底。首版 sc22 讲行军却画大数字，根因就是 `临界|只` 先命中。
2. **帧是 t 的纯函数**：任何画面元素由 `manifest` 时间戳 + 镜头内进度 p 表达，不用随机态跨帧。
3. **字幕零溢出**：`caption.py` 确定性排版（安全区 + 标点合并 + 字级时间戳），边界可程序化校验。
4. **镜头有呼吸**：`pacing_profile()` 把 hook/dense/breath/close 翻译为密度曲线，不再匀速。

## 文件

| 文件 | 作用 |
|---|---|
| `palette.py` | 配色/字号/画布常量（1280x720@30fps） |
| `camera.py` | 世界→屏幕投影，推拉/平移/确定性抖动 |
| `primitives.py` | fade_in/out、morph_text、camera_dolly、parallax_layers、光点/虚线/箭头 |
| `scene_spec.py` | 22 镜头显式规格 + pacing 曲线 |
| `caption.py` | 确定性字幕排版 + 边界报告 |

## 变更日志

- 2026-12-04 v2 初建：原语库 + 相机 + 图层 + 22 镜头 spec + 节奏曲线。针对首版四条人工反馈。
- 2026-12-04 sc22 验收：`ant_parade` 母题纠错（首版误画大数字）、逐行渐变替代横条、25点平滑拱桥、近大远小纵深队列。单镜头 QC 通过。遗留：队列形态偏散点，下轮改贝塞尔等距排布。
- 2026-12-04 全量22镜头：新增 `motifs_v2.py`（22母题）、`render_v2.py`（隔离目录）、`qc_check.py`（确定性QC）、`compose_v2.py`（隔离成片）。修复 sc01 数字出画、sc21 标签压字幕。确定性 QC 22/22 通过。**主体锚点出画尚无程序化检查，见 ISSUES.md 第5条**。