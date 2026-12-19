"""spatial_map.py —— 屏幕坐标 ↔ 视网膜格 ↔ 训练面板格 的唯一换算表。

【为什么需要】
6006 个感光细胞铺成 78×77 的采样阵列；OCR/UIA 拿到的文字框是屏幕像素；
训练面板是 80×80 的格子。三套坐标必须互相能定位，"文字在图里的位置"
和"该点哪个格子"才是同一个空间，不然大脑看见的亮格和鼠标点的格子永远对不上。

【约定】
· 屏幕空间：Windows 虚拟桌面物理像素，原点左上（mss monitors[0] 同款）。
· 视网膜空间：row 0 = 上、col 0 = 左，78 行 × 77 列，行主序一维索引 row*77+col。
· 面板空间：grid×grid 个格子（默认 80），(r, c) 均 0 基，r 向下、c 向右。

所有换算都是纯函数：rect 显式传入，方便单测，也不依赖 mss/wingui。
"""

from __future__ import annotations

ROWS = 78
COLS = 77
N_CELLS = ROWS * COLS
PANEL_GRID = 80


class Rect:
    """屏幕上的一个矩形（left/top/宽高，物理像素）。"""

    __slots__ = ("left", "top", "width", "height")

    def __init__(self, left: float, top: float, width: float, height: float):
        self.left = float(left)
        self.top = float(top)
        self.width = float(width)
        self.height = float(height)

    def to_dict(self) -> dict:
        return {"left": self.left, "top": self.top,
                "width": self.width, "height": self.height}

    def contains(self, x: float, y: float) -> bool:
        return (self.left <= x < self.left + self.width
                and self.top <= y < self.top + self.height)


def screen_rect() -> Rect:
    """当前虚拟桌面矩形。mss 优先（与 retina 抓屏同一坐标系），失败退回 win32。"""
    try:
        import mss
        with mss.mss() as inst:
            mon = inst.monitors[0]
            return Rect(mon["left"], mon["top"], mon["width"], mon["height"])
    except Exception:
        pass
    try:
        import ctypes
        u32 = ctypes.windll.user32
        l = u32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        t = u32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
        w = u32.GetSystemMetrics(78)   # SM_CXVIRTUALSCREEN
        h = u32.GetSystemMetrics(79)   # SM_CYVIRTUALSCREEN
        if w > 0 and h > 0:
            return Rect(l, t, w, h)
    except Exception:
        pass
    return Rect(0, 0, 1920, 1080)


# ---------------------------------------------------------------- 屏幕 ↔ 视网膜
def screen_to_cell(x: float, y: float, screen: Rect | None = None) -> tuple[int, int]:
    """屏幕像素 → (row, col)，越界时截到边缘格。"""
    s = screen or screen_rect()
    if s.width <= 0 or s.height <= 0:
        return 0, 0
    fx = (float(x) - s.left) / s.width
    fy = (float(y) - s.top) / s.height
    col = int(fx * COLS)
    row = int(fy * ROWS)
    return max(0, min(ROWS - 1, row)), max(0, min(COLS - 1, col))


def cell_center(row: int, col: int, screen: Rect | None = None) -> tuple[float, float]:
    """(row, col) → 该格中心的屏幕像素坐标。"""
    s = screen or screen_rect()
    x = s.left + (int(col) + 0.5) * s.width / COLS
    y = s.top + (int(row) + 0.5) * s.height / ROWS
    return x, y


def cell_index(row: int, col: int) -> int:
    """(row, col) → 一维感光细胞序号（row*77+col，0..6005）。"""
    r = max(0, min(ROWS - 1, int(row)))
    c = max(0, min(COLS - 1, int(col)))
    return r * COLS + c


def box_to_cells(x0: float, y0: float, x1: float, y1: float,
                 screen: Rect | None = None) -> tuple[int, int, int, int]:
    """OCR/UIA 文字框（屏幕像素）→ 视网膜格包围盒 (r0, c0, r1, c1)（闭区间）。"""
    r0, c0 = screen_to_cell(min(x0, x1), min(y0, y1), screen)
    r1, c1 = screen_to_cell(max(x0, x1), max(y0, y1), screen)
    return r0, c0, max(r0, r1), max(c0, c1)


def describe_box(x0: float, y0: float, x1: float, y1: float,
                 screen: Rect | None = None) -> str:
    """把一个屏幕矩形说成"格(r,c)"——给 [Now] 注入用的短锚点。"""
    r0, c0, r1, c1 = box_to_cells(x0, y0, x1, y1, screen)
    if (r0, c0) == (r1, c1):
        return f"格({r0},{c0})"
    return f"格({r0},{c0})~({r1},{c1})"


# ---------------------------------------------------------------- 屏幕 ↔ 面板格
def panel_cell(x: float, y: float, panel: Rect, grid: int = PANEL_GRID) -> tuple[int, int]:
    """屏幕像素 → 面板格 (r, c)。不在面板内返回 (-1, -1)。"""
    g = max(1, int(grid))
    if panel.width <= 0 or panel.height <= 0 or not panel.contains(x, y):
        return -1, -1
    fx = (float(x) - panel.left) / panel.width
    fy = (float(y) - panel.top) / panel.height
    c = int(fx * g)
    r = int(fy * g)
    return max(0, min(g - 1, r)), max(0, min(g - 1, c))


def panel_cell_center(r: int, c: int, panel: Rect, grid: int = PANEL_GRID) -> tuple[float, float]:
    """面板格 (r, c) → 格中心的屏幕像素坐标（注入鼠标用）。"""
    g = max(1, int(grid))
    x = panel.left + (int(c) + 0.5) * panel.width / g
    y = panel.top + (int(r) + 0.5) * panel.height / g
    return x, y


def panel_to_retina(r: int, c: int, panel: Rect, screen: Rect | None = None,
                    grid: int = PANEL_GRID) -> tuple[int, int]:
    """面板格 → 视网膜格（80×80 近 1:1 铺到 78×77，重采样而非丢弃）。"""
    x, y = panel_cell_center(r, c, panel, grid)
    return screen_to_cell(x, y, screen)
