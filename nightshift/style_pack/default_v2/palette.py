"""default_v2 配色与字体常量。"""
from PIL import ImageFont

W, H, FPS = 1280, 720, 30
SAFE_L, SAFE_R = 80, 80
CAPTION_BOTTOM = 34

BG = (10, 10, 12)
LINE = (230, 230, 230)
DIM = (155, 155, 158)
AMBER = (255, 176, 114)
BLUE = (111, 168, 220)
GREEN = (90, 209, 200)
RED = (255, 107, 107)

FONT_PATH = "C:/Windows/Fonts/msyh.ttc"


def font(size):
    """作用：按 pt 取微软雅黑字体，避免各模块重复加载。"""
    return ImageFont.truetype(FONT_PATH, size)


F_TITLE = font(72)
F_SUB = font(40)
F_BODY = font(32)
F_CAP = font(34)
F_TAG = font(24)