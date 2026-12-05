"""gpt_fallback_gen —— GPT 额度/超时用尽时，用 config_bridge（DeepSeek/智谱）生成镜头 HTML。"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))

from nightshift import config_bridge  # noqa: E402

SYSTEM = """你是 HTML5 Canvas 动画工程师。只输出完整单文件 HTML 代码，不要任何解释。

硬约束（违反则渲染失败）：
1. 单文件自包含，禁止 CDN / 外部图片 / 外部字体 / 网络请求
2. 暴露 window.seek(t)（t 秒）与 window.DURATION
3. 同一 t 永远画同一帧：禁用 Date.now / performance.now / requestAnimationFrame / CSS动画 / setTimeout / Math.random（随机必须 mulberry32 固定种子）
4. 画布 <canvas id="c" width="1280" height="720">
5. 字幕安全区 y≥630 内不放其他场景元素
6. 字幕按 WORD_TS 三态：已说 AMBER(255,176,114) 正在说…未说 DIM(155,155,158) / LINE(230,230,230)——按镜头卡规则
7. 只用镜头卡/风格圣经里的色板，不引入蓝紫粉纯白
8. 动态要肉眼可见：zoom、形态、颜色随 t 变化，不能是静止幻灯片

只输出 HTML。"""


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _validate(html: str) -> str | None:
    if "<canvas" not in html:
        return "无 canvas"
    if "window.seek" not in html and "window.seek =" not in html and "seek=" not in html:
        return "无 window.seek"
    if len(html) < 3000:
        return f"过短 {len(html)}"
    return None


def _gen_one(scene, card_md: str, style_bible: str, dur: float) -> str:
    style = style_bible[:6000] if style_bible else ""
    card = card_md[:4000]
    user = (
        f"{style}\n\n{'='*50}\n\n{card}\n\n{'='*50}\n\n"
        f"## 本镜头视觉描述（必须严格对齐）\n{(scene.get('visual_hint') or '')[:500]}\n\n"
        f"## 输出\n只输出完整 HTML。window.DURATION = {dur:.3f}。不要任何解释文字。"
    )
    last_err = ""
    for attempt in range(2):
        raw = config_bridge.chat(
            [{"role": "system", "content": SYSTEM},
             {"role": "user", "content": user}],
            max_tokens=8000,
            json_mode=False,
            timeout=180,
            temperature=0.6,
            model="deepseek-chat",
        )
        raw = (raw or "").strip()
        fence = re.search(r"```(?:html)?\s*([\s\S]*?)```", raw)
        code = fence.group(1).strip() if fence else raw
        for marker in ("<!DOCTYPE", "<html", "<canvas"):
            i = code.find(marker)
            if i > 0:
                code = code[i:]
                break
        if "<canvas" in code and ("seek" in code):
            return code
        last_err = f"len={len(raw)} head={raw[:80]!r}"
        print(f"    第{attempt+1}次契约不符: {last_err}")
    return raw or f"<!-- GENERATE_FAILED: {last_err} -->"


def _render(html_path: Path, mp4_path: Path, dur: float):
    r = subprocess.run(
        ["node", str(ROOT / "html_renderer.mjs"), str(html_path), str(mp4_path),
         "--duration", f"{dur:.3f}", "--fps", "30"],
        cwd=str(ROOT.parent), capture_output=True, text=True, encoding="utf-8", timeout=600)
    return r.returncode == 0, (r.stderr or r.stdout or "")[-200:]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--task", required=True)
    ap.add_argument("--only", default=None)
    args = ap.parse_args()

    task_path = Path(args.task)
    task = _load(task_path)
    tid = task["id"]
    scenes = task["outputs"]["script"]["scenes"]
    manifest = {m["scene_id"]: m for m in json.loads(
        Path(task["outputs"]["tts"]["manifest"]).read_text(encoding="utf-8"))}
    gen_dir = ROOT / "ai_generated" / tid
    frames = ROOT / "tasks" / "frames" / tid
    cards_dir = ROOT / "tasks" / "cards" / tid
    gen_dir.mkdir(parents=True, exist_ok=True)
    frames.mkdir(parents=True, exist_ok=True)

    from nightshift.style_loader import load_style
    style = load_style(max_chars=6000)

    only = set(args.only.split(",")) if args.only else None
    targets = []
    for s in scenes:
        if only and s["id"] not in only:
            continue
        mp4 = frames / f"{s['id']}.mp4"
        if mp4.exists() and mp4.stat().st_size > 10000:
            print(f"[{s['id']}] 已有 mp4，跳过")
            continue
        targets.append(s)

    if not targets:
        print("无缺口，全部就绪")
        return

    print(f"DeepSeek 兜底生成 {len(targets)} 段: {', '.join(s['id'] for s in targets)}")
    ok_n = 0
    for s in targets:
        sid = s["id"]
        html = gen_dir / f"{sid}.html"
        mp4 = frames / f"{sid}.mp4"
        card = cards_dir / f"{sid}.card.md"
        card_md = card.read_text(encoding="utf-8") if card.exists() else s.get("visual_hint", "")
        m = manifest.get(sid) or {}
        dur = float(m.get("duration_s") or s.get("est_s") or 8)

        if not (html.exists() and html.stat().st_size > 3000):
            print(f"[{sid}] DeepSeek 生成中 ...")
            try:
                code = _gen_one(s, card_md, style, dur)
            except Exception as e:
                print(f"[{sid}] 生成异常: {e}")
                continue
            err = _validate(code)
            if err:
                print(f"[{sid}] 契约不符: {err} | 前200: {code[:200]!r}")
                continue
            html.write_text(code, encoding="utf-8")
            print(f"[{sid}] 生成 OK {len(code)} 字符")
        else:
            print(f"[{sid}] HTML 已有")

        if not (mp4.exists() and mp4.stat().st_size > 10000):
            print(f"[{sid}] 渲染 ...")
            ok, note = _render(html, mp4, dur)
            print(f"[{sid}] 渲染 {'OK' if ok else 'FAIL ' + note}")
            if ok:
                ok_n += 1
        else:
            ok_n += 1

    done = [s["id"] for s in scenes if (frames / f"{s['id']}.mp4").exists()
            and (frames / f"{s['id']}.mp4").stat().st_size > 10000]
    missing = [s["id"] for s in scenes if s["id"] not in done]
    print(f"\n就绪 {len(done)}/{len(scenes)}；仍缺: {missing or '无'}")
    if missing:
        sys.exit(1)


if __name__ == "__main__":
    main()