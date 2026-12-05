"""default_v2 —— 夜班流水线第二个风格包。"""
from .camera import Camera, camera_dolly, camera_pan, camera_shake
from .primitives import (
    apply_alpha, arrow_head, dashed_line, ease, fade_in, fade_out,
    glow_dot, morph_number, morph_text, parallax_layers, window_alpha,
)
from .palette import BG, W, H, FPS, FONT_PATH, F_TITLE, F_SUB, F_BODY, F_CAP, F_TAG

__all__ = [
    "Camera", "camera_dolly", "camera_pan", "camera_shake",
    "apply_alpha", "arrow_head", "dashed_line", "ease", "fade_in", "fade_out",
    "glow_dot", "morph_number", "morph_text", "parallax_layers", "window_alpha",
    "BG", "W", "H", "FPS", "FONT_PATH", "F_TITLE", "F_SUB", "F_BODY", "F_CAP", "F_TAG",
]