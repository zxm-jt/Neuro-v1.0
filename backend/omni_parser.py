"""omni_parser.py —— 第四层：本地界面元素检测（自绘/游戏 UI 的坐标来源）。"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional

_BACKEND = None
_TRIED = False
_LAST_ERR = ""

_MODELS_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "models", "omniparser"
)


def _cfg() -> dict:
    try:
        import json
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "config.json")
        with open(path, encoding="utf-8") as f:
            return ((json.load(f).get("vision") or {}).get("omni") or {})
    except Exception:
        return {}


def available() -> bool:
    """本地检测后端是否就绪。"""
    _load()
    return _BACKEND is not None


def last_error() -> str:
    return _LAST_ERR


def _find_model_files() -> Dict[str, str]:
    root = _cfg().get("models_dir") or _MODELS_DIR
    if not os.path.isabs(root):
        root = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", root)
    out = {}
    for name in ("icon_detect.onnx", "model.onnx", "icon_detect.pt", "model.pt"):
        p = os.path.join(root, name)
        if os.path.isfile(p):
            out["detect"] = p
            break
    if "detect" not in out and os.path.isdir(root):
        for cur, _dirs, files in os.walk(root):
            for fn in files:
                if fn.endswith((".onnx", ".pt")) and ("detect" in fn or fn == "model.onnx" or fn == "model.pt"):
                    out["detect"] = os.path.join(cur, fn)
                    return out
    return out


def _load() -> None:
    global _BACKEND, _TRIED, _LAST_ERR
    if _TRIED:
        return
    _TRIED = True
    files = _find_model_files()
    det = files.get("detect")
    if not det:
        _LAST_ERR = f"no model in {_MODELS_DIR} (run backend/setup_omni.py)"
        return
    try:
        if det.endswith(".onnx"):
            import onnxruntime as ort
            sess = ort.InferenceSession(det, providers=["CPUExecutionProvider"])
            _BACKEND = {"kind": "onnx", "sess": sess, "input": sess.get_inputs()[0].name}
        else:
            from ultralytics import YOLO
            _BACKEND = {"kind": "yolo", "model": YOLO(det)}
    except Exception as e:
        _LAST_ERR = f"load failed: {e}"
        _BACKEND = None


def _letterbox(img, new_size=640):
    import numpy as np
    h, w = img.shape[:2]
    scale = min(new_size / h, new_size / w)
    nh, nw = int(h * scale), int(w * scale)
    import cv2
    resized = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_LINEAR)
    canvas = np.full((new_size, new_size, 3), 114, dtype=img.dtype)
    dy, dx = (new_size - nh) // 2, (new_size - nw) // 2
    canvas[dy:dy + nh, dx:dx + nw] = resized
    return canvas, scale, dx, dy


def detect(image_bgr, min_score: Optional[float] = None, max_hits: int = 12) -> List[Dict[str, Any]]:
    """检测可点 UI 元素。返回 [{"x","y","w","h","score","label"}]，x/y 为中心。"""
    _load()
    if _BACKEND is None or image_bgr is None:
        return []
    thr = float(min_score if min_score is not None
                else _cfg().get("min_score", 0.35) or 0.35)
    try:
        if _BACKEND["kind"] == "yolo":
            return _detect_yolo(image_bgr, thr, max_hits)
        return _detect_onnx(image_bgr, thr, max_hits)
    except Exception as e:
        global _LAST_ERR
        _LAST_ERR = f"detect failed: {e}"
        return []


def _detect_yolo(img, thr, max_hits):
    import numpy as np
    res = _BACKEND["model"].predict(img, conf=thr, verbose=False)
    out = []
    if not res:
        return out
    r0 = res[0]
    boxes = getattr(r0, "boxes", None)
    if boxes is None:
        return out
    names = getattr(r0, "names", {}) or {}
    for b in boxes:
        try:
            xyxy = b.xyxy[0].tolist()
            conf = float(b.conf[0])
            cls = int(b.cls[0])
        except Exception:
            continue
        x0, y0, x1, y1 = [float(v) for v in xyxy]
        w, h = x1 - x0, y1 - y0
        if w < 4 or h < 4:
            continue
        out.append({
            "x": int((x0 + x1) / 2), "y": int((y0 + y1) / 2),
            "w": int(w), "h": int(h),
            "score": round(conf, 3),
            "label": str(names.get(cls, f"icon{cls}")),
        })
        if len(out) >= max_hits:
            break
    return out


def _detect_onnx(img, thr, max_hits):
    import numpy as np
    import cv2
    sess = _BACKEND["sess"]
    canvas, scale, dx, dy = _letterbox(img, 640)
    blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
    outs = sess.run(None, {_BACKEND["input"]: blob})
    pred = outs[0]
    if pred.ndim == 3 and pred.shape[1] < pred.shape[2]:
        pred = pred.transpose(0, 2, 1)
    pred = pred[0]
    boxes, scores = [], []
    for row in pred:
        x, y, w, h = row[:4]
        cls_scores = row[4:]
        if cls_scores.size == 0:
            continue
        ci = int(cls_scores.argmax())
        sc = float(cls_scores[ci])
        if sc < thr:
            continue
        x0 = (x - w / 2 - dx) / scale
        y0 = (y - h / 2 - dy) / scale
        x1 = (x + w / 2 - dx) / scale
        y1 = (y + h / 2 - dy) / scale
        boxes.append([x0, y0, x1, y1])
        scores.append(sc)
    idx = _nms(np.array(boxes), np.array(scores), 0.45) if boxes else []
    out = []
    for i in idx[:max_hits]:
        x0, y0, x1, y1 = boxes[i]
        w, h = x1 - x0, y1 - y0
        if w < 4 or h < 4:
            continue
        out.append({
            "x": int((x0 + x1) / 2), "y": int((y0 + y1) / 2),
            "w": int(w), "h": int(h),
            "score": round(scores[i], 3),
            "label": "icon",
        })
    return out


def _nms(boxes, scores, iou_thr):
    import numpy as np
    if len(boxes) == 0:
        return []
    x0, y0, x1, y1 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x1 - x0) * (y1 - y0)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx0 = np.maximum(x0[i], x0[order[1:]])
        yy0 = np.maximum(y0[i], y0[order[1:]])
        xx1 = np.minimum(x1[i], x1[order[1:]])
        yy1 = np.minimum(y1[i], y1[order[1:]])
        inter = np.maximum(0.0, xx1 - xx0) * np.maximum(0.0, yy1 - yy0)
        iou = inter / (areas[i] + areas[order[1:]] - inter + 1e-6)
        inds = np.where(iou <= iou_thr)[0]
        order = order[inds + 1]
    return keep


def locate_text(query: str, max_hits: int = 5, hwnd=None) -> str:
    """给 find_element 用：语义找可点元素的坐标。"""
    if not available():
        return f"L4 本地界面检测未就绪（{_LAST_ERR or 'no model'}）。请用 UIA/OCR 路径。"
    try:
        import cv2
        import mss
        import numpy as np
        with mss.MSS() as sct:
            mon = sct.monitors[0]
            shot = np.array(sct.grab(mon))
        img = shot[:, :, :3]
        hits = detect(img, max_hits=max_hits)
    except Exception as e:
        return f"L4 截图/检测失败：{e}"
    if not hits:
        return "L4 没检测到可点元素。"
    lines = []
    for i, h in enumerate(hits):
        lines.append(f"元素{i+1} 中心({h['x']},{h['y']}) 尺寸{h['w']}x{h['h']} 置信度{h['score']}")
    return "L4 检测到 " + str(len(hits)) + " 个可点区域：" + "；".join(lines)


if __name__ == "__main__":
    print("available:", available())
    print("error:", last_error())
    print("models:", _find_model_files())