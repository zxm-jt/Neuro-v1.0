"""setup_omni.py —— 下载第四层 OmniParser 检测模型到 models/omniparser/。

用法（项目 Python）：
  python backend/setup_omni.py

下载 microsoft/OmniParser-v2.0 的 icon_detect（YOLO，约 40MB）。
国内优先走 hf-mirror。下载失败不影响主链路（UIA/OCR 照常），
find_element 会如实说 L4 未就绪。
"""

from __future__ import annotations

import os
import shutil
import sys
import urllib.request

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
DEST = os.path.join(ROOT, "models", "omniparser")
REPO = "microsoft/OmniParser-v2.0"
FN = "model.pt"
SUB = "icon_detect"

# 国内镜像优先；官方偶发 502
BASES = (
    "https://hf-mirror.com",
    "https://huggingface.co",
)


def _have_model() -> str | None:
    for fn in ("icon_detect.onnx", "model.onnx", "model.pt", "icon_detect.pt"):
        p = os.path.join(DEST, fn)
        if os.path.isfile(p) and os.path.getsize(p) > 1_000_000:
            return p
    # hf_hub 子目录副本
    p = os.path.join(DEST, SUB, FN)
    if os.path.isfile(p) and os.path.getsize(p) > 1_000_000:
        return p
    return None


def _download(url: str, dest: str) -> int:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    os.makedirs(os.path.dirname(dest) or DEST, exist_ok=True)
    tmp = dest + ".part"
    with urllib.request.urlopen(req, timeout=180) as r, open(tmp, "wb") as f:
        while True:
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
    os.replace(tmp, dest)
    return os.path.getsize(dest)


def main() -> int:
    os.makedirs(DEST, exist_ok=True)
    existing = _have_model()
    if existing:
        print(f"already have {existing} ({os.path.getsize(existing) // 1024 // 1024} MB)")
        # 扁平化，方便 omni_parser 加载
        flat = os.path.join(DEST, FN)
        if os.path.abspath(existing) != os.path.abspath(flat):
            shutil.copy2(existing, flat)
            print(f"copied to {flat}")
        return 0

    for base in BASES:
        url = f"{base}/{REPO}/resolve/main/{SUB}/{FN}"
        print("try", url)
        try:
            n = _download(url, os.path.join(DEST, FN))
            print(f"OK {FN} ({n // 1024 // 1024} MB)")
            return 0
        except Exception as e:
            print("fail:", e)

    print("all sources failed — L4 stays disabled; UIA/OCR still work")
    return 2


if __name__ == "__main__":
    sys.exit(main())
