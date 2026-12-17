"""桥断面投影：桥断面（与横断面同样是一条 x/y/s/z 折线）→ 挂到最近横断面 → 投影成断面上的折线。

口径（与产品约定一致）
----------------------
1. 距离 = **桥断面弧长中点** 到 **横断面深泓点** 的平面直线距离；
2. 自动匹配 = 距离 ≤ `Config.bridge_max_dist`（默认 20 m）的最近桥；
3. **默认不投影**：`ProfileLine.bridge_links` 没有该断面的键就不画；
   - 键值为 `"auto"` → 自动取上限内的最近桥；
   - 键值为桥名 → 手动指定（允许超出最大距离）；
4. 投影方式 = 把桥断面每个测点 (x, y) **逐点投影到目标横断面的平面折线**上，
   得到落在目标断面上的起点距 `s_proj`，高程沿用桥断面自己的 `z`；
   超出断面两端时沿端段方向线性延长，避免所有外侧点堆在端点。

本模块纯标准库、不依赖界面，可直接单测。
"""

from __future__ import annotations

import math
from typing import Optional

from .flow_match import thalweg_xy
from .model import Section

#: 同一断面挂多座桥时，按顺序轮换的虚线型（都是虚线，不填充）
#: 颜色定义在 app/canvas_base.COLOR_BRIDGE（#C2185B 玫红）
BRIDGE_DASHES = ("--", "-.", ":")

_EPS = 1e-12


# ---------------------------------------------------------------- 几何基础

def bridge_midpoint(sec: Section) -> tuple[float, float]:
    """桥断面的**弧长中点**平面坐标 (x, y)。

    按平面折线累计长度取一半处插值（对弯曲断面比"首尾坐标平均"更贴合
    "断面上半程"的位置）；平面坐标退化时退回首点/存点 `s` 中点。
    """
    x, y = sec.x, sec.y
    n = min(len(x), len(y))
    if n == 0:
        return float("nan"), float("nan")
    if n == 1:
        return float(x[0]), float(y[0])

    cum = [0.0]
    for i in range(1, n):
        cum.append(cum[-1] + math.hypot(x[i] - x[i - 1], y[i] - y[i - 1]))
    total = cum[-1]
    if total <= _EPS:
        return float(x[0]), float(y[0])

    half = total * 0.5
    for i in range(1, n):
        if cum[i] >= half:
            seg = cum[i] - cum[i - 1]
            t = 0.0 if seg <= _EPS else (half - cum[i - 1]) / seg
            return (x[i - 1] + t * (x[i] - x[i - 1]),
                    y[i - 1] + t * (y[i] - y[i - 1]))
    return float(x[-1]), float(y[-1])


def bridge_to_section_distance(bridge: Section, sec: Section, info) -> float:
    """桥断面中点到横断面深泓点的平面距离 (m)；坐标缺失返回 NaN。"""
    mx, my = bridge_midpoint(bridge)
    tx, ty = thalweg_xy(sec, info)
    if mx != mx or my != my or tx != tx or ty != ty:
        return float("nan")
    return math.hypot(mx - tx, my - ty)


def line_bridge_distances(line, sec: Section, infos: Optional[dict]
                          ) -> list[tuple[Section, float]]:
    """当前分组（纵断面线）的桥 → 到指定断面的距离，按距离升序。

    只含**当前分组**的桥（`line.bridges`）；距离为 NaN 的排在最后。
    """
    info = (infos or {}).get(sec.name)
    rows = [(b, bridge_to_section_distance(b, sec, info))
            for b in (line.bridges or [])]
    rows.sort(key=lambda r: (r[1] != r[1], r[1]))
    return rows


# ---------------------------------------------------------------- 投影

def project_bridge(bridge: Section, sec: Section
                   ) -> tuple[list[float], list[float]]:
    """把桥断面逐点平面投影到目标横断面折线上，返回 (s_proj, z)。

    - 对桥断面每个测点 (x, y)，在目标断面各线段上找最近点（`t` 夹在 [0,1]）；
    - 首段允许 t<0、末段允许 t>1 → **沿端段方向线性延长**，外侧点不会堆到端点；
    - 横向坐标取目标断面的 `s`（图上 x 轴就是它），纵向取桥自己的 z。
    """
    tx, ty, ts = sec.x, sec.y, sec.s
    n = min(len(tx), len(ty), len(ts))
    if n < 2 or not bridge.z:
        return [], []

    out_s: list[float] = []
    out_z: list[float] = []
    for bx, by, bz in zip(bridge.x, bridge.y, bridge.z):
        if bx != bx or by != by or bz != bz:
            continue
        best_d2 = float("inf")
        best_s = float("nan")
        for i in range(n - 1):
            ax, ay = tx[i], ty[i]
            vx, vy = tx[i + 1] - ax, ty[i + 1] - ay
            l2 = vx * vx + vy * vy
            if l2 <= _EPS:
                t = 0.0
            else:
                t = ((bx - ax) * vx + (by - ay) * vy) / l2
            if i == 0:
                t = min(t, 1.0)          # 起点外侧允许延长
            elif i == n - 2:
                t = max(t, 0.0)          # 终点外侧允许延长
            else:
                t = min(max(t, 0.0), 1.0)
            qx, qy = ax + t * vx, ay + t * vy
            d2 = (bx - qx) ** 2 + (by - qy) ** 2
            if d2 < best_d2:
                best_d2 = d2
                best_s = ts[i] + t * (ts[i + 1] - ts[i])
        if best_s == best_s:
            out_s.append(float(best_s))
            out_z.append(float(bz))
    return out_s, out_z


def resolve_projections(line, sec: Section, infos: Optional[dict], cfg
                        ) -> list[tuple[str, list[float], list[float]]]:
    """按 `line.bridge_links` 解析当前断面要画的桥：[(桥名, s_proj, z), ...]。

    - 没有键 / 键为空：**不投影**（默认）；
    - "auto"：取当前分组里距离 ≤ `cfg.bridge_max_dist` 的最近桥；没有则空；
    - 其他值当作桥名，在 `line.bridges` 里精确匹配（允许超距离）；
      找不到（桥被删/改名）→ 不画（界面由 `missing_links` 另行提示）。
    """
    link = (line.bridge_links or {}).get(sec.name)
    if not link:
        return []

    if link == "auto":
        max_dist = float(getattr(cfg, "bridge_max_dist", 20.0))
        rows = [r for r in line_bridge_distances(line, sec, infos) if r[1] == r[1]]
        if not rows or rows[0][1] > max_dist:
            return []
        target = rows[0][0]
    else:
        target = next((b for b in (line.bridges or []) if b.name == link), None)
        if target is None:
            return []

    sp, zp = project_bridge(target, sec)
    if not sp:
        return []
    return [(target.name, sp, zp)]


def missing_links(line) -> list[tuple[str, str]]:
    """返回失效的手动指定：[(断面名, 桥名), ...]。

    用于界面提示：断面改名或桥断面被删除后，键还挂在 `bridge_links` 里，
    但该组 `bridges` 中已没有这座桥——不提示用户会以为设置丢了/没生效。
    """
    names = {b.name for b in (line.bridges or [])}
    out = []
    for sec_name, link in (line.bridge_links or {}).items():
        if link and link != "auto" and link not in names:
            out.append((sec_name, link))
    return out
