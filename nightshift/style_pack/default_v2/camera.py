"""default_v2 相机系统。"""
from .palette import W, H


class Camera:
    """正交 2D 相机：world→screen = (world - center) * zoom + pan + shake + (W/2,H/2)。"""

    def __init__(self, w=W, h=H):
        self.w, self.h = w, h
        self.cx, self.cy = w / 2, h / 2
        self.zoom = 1.0
        self.pan_x, self.pan_y = 0.0, 0.0
        self.shake_x, self.shake_y = 0.0, 0.0

    def project(self, x, y):
        """作用：世界坐标 → 屏幕坐标，返回 (int,int)。"""
        sx = (x - self.cx) * self.zoom + self.pan_x + self.shake_x + self.w / 2
        sy = (y - self.cy) * self.zoom + self.pan_y + self.shake_y + self.h / 2
        return int(round(sx)), int(round(sy))

    def scale(self, v):
        """作用：把世界空间长度（px）换算为屏幕长度 px。"""
        return max(1, int(round(v * self.zoom)))

    def points(self, pts):
        """作用：批量投影点列 [(x,y),...]。"""
        return [self.project(x, y) for x, y in pts]

    def reset(self):
        self.cx, self.cy = self.w / 2, self.h / 2
        self.zoom = 1.0
        self.pan_x = self.pan_y = 0.0
        self.shake_x = self.shake_y = 0.0
        return self


def camera_dolly(cam, p, z0=1.0, z1=1.0, target=(0, 0), pan=(0, 0)):
    """作用：推进/拉远镜头。p∈[0,1] 为镜头内归一化进度，缓动用 smoothstep。"""
    e = p * p * (3 - 2 * p)
    cam.zoom = z0 + (z1 - z0) * e
    cam.cx, cam.cy = target
    cam.pan_x, cam.pan_y = pan[0] * e, pan[1] * e
    return cam


def camera_pan(cam, p, dx=0.0, dy=0.0):
    """作用：镜头平移 dx/dy px（屏幕空间），p∈[0,1] 缓动。"""
    e = p * p * (3 - 2 * p)
    cam.pan_x, cam.pan_y = dx * e, dy * e
    return cam


def camera_shake(cam, p, amp=3.0, freq=18.0):
    """作用：确定性抖动。用 sin(p*freq*2π) 而非随机，保证帧是 t 的纯函数。"""
    import math
    cam.shake_x = amp * math.sin(p * freq * 2 * math.pi)
    cam.shake_y = amp * 0.6 * math.sin(p * freq * 2 * math.pi + 1.1)
    return cam