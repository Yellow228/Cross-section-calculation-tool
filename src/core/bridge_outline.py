"""桥涵轮廓（手动点画）的几何计算：与地面线求交、分孔、面积。

口径（与用户确认一致）
----------------------
- 坐标即断面坐标：`(起点距 s, 高程 z)`；上缘线、下缘线各是一条折线。
- 折线**不要求** s 单调：允许竖直段（同一 s 多个 z，如桥台竖墙、桥墩竖直
  侧壁）与回折；仅丢弃连续重复点。面积按平面填充的**奇偶规则**计算
  （同一区域被来回画多次只算一次），自相交会给出告警。
- 端点允许画进岸坡土体（低于地面线）：实际边界取折线与地面线的**交点**。
- 边线高于地面线的每个连通区：
    * 下缘线（红）：每个连通区 = 一个"孔"；多跨桥涵就是多个孔；
      墩位处下缘下探到地面（或略入土）时，两孔自然分开，墩身不计入
      `S_下`，因此自然留在结构面积里；
    * 上缘线（绿）：各连通区求和 = S_上；
    * 多跨时 S_下 = Σ各孔面积。
- **S_结构 = S_上 − S_下**：按平面区域做差 `上缘填充区 \\ 下缘填充区`
  精确积分（正常情形与差值口径一致）；若下缘跑到上缘上方（画错），
  该段不计入并告警。
- 某条线在断面范围内与地面线没有任何交点、但整段高于地面时，
  按重叠 s 范围两端竖直闭合计算，并给出告警。
- 下缘线存在"下探尖角但没触地"（墩底悬空）时给出告警：此时相邻桥孔
  在几何上是连通的，会被当成一个孔。

几何内核采用**扫描线 / 梯形条带**分解：
- 竖向分界取所有顶点、交点（含自交点、两条边线的交点）的 s；
- 每个条带内各线段不再相交，按中点 s 处的 z 排序并用奇偶规则判定内部区间，
  沿条带对被积函数（线性）做精确梯形积分；
- 竖直段落在条带边界上，不贡献面积但决定拓扑。

本模块纯标准库、不依赖界面，可直接单测。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .model import BridgeOutline, DamOutline, Section

EPS = 1e-9
#: 交点 / 断点去重用的 s 容差 (m)
DEDUPE = 1e-7

#: 雍水水面比降系数 k = 雍水水面比降 / 断面比降，允许范围 [1/3, 1/2]
RATIO_MIN = 1.0 / 3.0
RATIO_MAX = 0.5
RATIO_DEFAULT = 0.5


def clamp_backwater_ratio(value) -> float:
    """把雍水比降系数夹到 [1/3, 1/2]；非法/NaN 回退默认 1/2。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return RATIO_DEFAULT
    if not math.isfinite(v):
        return RATIO_DEFAULT
    return min(max(v, RATIO_MIN), RATIO_MAX)


@dataclass
class BridgeRegion:
    """边线高于地面线的一个连通闭合区（下缘线的一孔，或上缘线的一段）。"""

    left: tuple[float, float]      # 左边界点 (s, z)，取边线上的点
    right: tuple[float, float]     # 右边界点 (s, z)
    width: float                   # 净宽 = s_right - s_left
    area: float                    # 面积 (m²)
    max_clearance: float           # 最大净高 = max(边线 - 地面) (m)
    closed_left: bool = False      # 左端无交点、按重叠端点竖直闭合
    closed_right: bool = False     # 右端无交点、按重叠端点竖直闭合


@dataclass
class EdgeArea:
    """一条边线（上缘或下缘）相对地面线的分析结果。"""

    regions: list[BridgeRegion] = field(default_factory=list)
    area: float = 0.0
    intersections: list[tuple[float, float]] = field(default_factory=list)
    closed: bool = False           # 存在无交点的竖直闭合区间


@dataclass
class BridgeOutlineResult:
    """一个桥涵轮廓的完整计算结果。"""

    name: str
    upper: EdgeArea = field(default_factory=EdgeArea)
    lower: EdgeArea = field(default_factory=EdgeArea)
    s_upper: float = 0.0
    s_lower: float = 0.0
    s_structure: float = 0.0
    span_count: int = 0
    warnings: list[str] = field(default_factory=list)

    # ---- 桥涵附加计算项（实时计算，不存工程快照；比例 k 存于 BridgeOutline）----
    trench_width: float = float("nan")       # 沟宽 (m)：单孔净宽；多孔取最左孔左边界→最右孔右边界
    trench_depth: float = float("nan")       # 沟深 (m)：上缘线在深泓点 s 处的最高点 - 深泓点高程
    section_area: float = float("nan")       # 断面面积 (m²) = S_上
    slope_j: float = float("nan")            # 断面比降 J（小数）
    backwater_ratio: float = RATIO_DEFAULT   # 雍水比降系数 k
    backwater_slope: float = float("nan")    # 雍水水面比降 Jb = k * J
    backwater_length: float = float("nan")   # 雍水深弘线长度 (m)
    blockage_ratio: float = float("nan")     # 阻水面积比 = S_结构 / S_上
    storage: float = float("nan")            # 库容（万 m³）= S_上 * L / 3 / 10000
    # 结构面积填充区域的四边形条带（断面坐标），供断面图绘制灰色阴影
    structure_polygons: list[list[tuple[float, float]]] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.warnings


# ---------------------------------------------------------------- 折线准备

def prepare_polyline(points) -> tuple[list[tuple[float, float]], Optional[str]]:
    """整理一个折线：校验数值、丢弃连续重复点；**允许竖直段与回折**。

    返回 `(整理后的点列, 错误信息)`；错误信息为 None 表示通过。
    """
    pts: list[tuple[float, float]] = []
    for p in points or []:
        try:
            s, z = float(p[0]), float(p[1])
        except (TypeError, ValueError, IndexError):
            return [], "坐标格式错误"
        if not (math.isfinite(s) and math.isfinite(z)):
            return [], "坐标含无效数值"
        if pts and abs(s - pts[-1][0]) <= EPS and abs(z - pts[-1][1]) <= EPS:
            continue
        pts.append((s, z))
    if len(pts) < 2:
        return [], "至少需要 2 个点"
    return pts, None


def _prepare_ground(sec_s, sec_z) -> list[tuple[float, float]]:
    """断面地面线 -> 严格 s 递增折线（跳过非有限值与非递增点）。"""
    pts: list[tuple[float, float]] = []
    for s, z in zip(sec_s or [], sec_z or []):
        try:
            s, z = float(s), float(z)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(s) and math.isfinite(z)):
            continue
        if pts and s <= pts[-1][0] + EPS:
            continue
        pts.append((s, z))
    return pts


# ---------------------------------------------------------------- 求交与基础

def _pt_on_segment(p, a, b, eps: float = DEDUPE) -> bool:
    """点 p 是否落在线段 ab 上（含端点）。"""
    px, py = p
    ax, ay = a
    bx, by = b
    dx, dy = bx - ax, by - ay
    length = math.hypot(dx, dy)
    if length <= EPS:
        return math.hypot(px - ax, py - ay) <= eps
    cross = (px - ax) * dy - (py - ay) * dx
    if abs(cross) > eps * length:
        return False
    dot = (px - ax) * dx + (py - ay) * dy
    return -eps * length <= dot <= length * length + eps * length


def _uniq_pts(points: Iterable[tuple[float, float]],
              eps: float = DEDUPE) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for p in points:
        if not any(abs(p[0] - q[0]) <= eps and abs(p[1] - q[1]) <= eps
                   for q in out):
            out.append((float(p[0]), float(p[1])))
    return out


def _segment_intersections(p1, p2, q1, q2) -> list[tuple[float, float]]:
    """两线段的交点（0/1 个；共线重叠时返回落在对方段上的端点）。

    线段输入为 (s, z)。使用参数方程；共线情形单独处理，避免把
    "下缘线贴着地面走一段"（墩基）误判成无穷多交点。
    """
    x1, y1 = p1
    x2, y2 = p2
    x3, y3 = q1
    x4, y4 = q2
    dx1, dy1 = x2 - x1, y2 - y1
    dx2, dy2 = x4 - x3, y4 - y3
    den = dx1 * dy2 - dy1 * dx2
    len1 = math.hypot(dx1, dy1)
    len2 = math.hypot(dx2, dy2)
    if len1 <= EPS or len2 <= EPS:
        return []

    if abs(den) <= 1e-14 * max(len1 * len2, 1.0):
        if abs((x3 - x1) * dy1 - (y3 - y1) * dx1) > DEDUPE * len1:
            return []
        cand = []
        for p in (p1, p2):
            if _pt_on_segment(p, q1, q2):
                cand.append(p)
        for p in (q1, q2):
            if _pt_on_segment(p, p1, p2):
                cand.append(p)
        return _uniq_pts(cand)

    t = ((x3 - x1) * dy2 - (y3 - y1) * dx2) / den
    u = ((x3 - x1) * dy1 - (y3 - y1) * dx1) / den
    if -1e-12 <= t <= 1.0 + 1e-12 and -1e-12 <= u <= 1.0 + 1e-12:
        t = min(max(t, 0.0), 1.0)
        return [(x1 + t * dx1, y1 + t * dy1)]
    return []


def polyline_intersections(ground: list[tuple[float, float]],
                           edge: list[tuple[float, float]]
                           ) -> list[tuple[float, float]]:
    """两条折线的全部交点，按 s 升序（已去重；不要求 s 单调）。"""
    out: list[tuple[float, float]] = []
    for i in range(len(ground) - 1):
        for j in range(len(edge) - 1):
            out.extend(_segment_intersections(ground[i], ground[i + 1],
                                              edge[j], edge[j + 1]))
    out = _uniq_pts(out)
    out.sort(key=lambda p: p[0])
    return out


def _self_intersections(pts: list[tuple[float, float]]
                        ) -> list[tuple[float, float]]:
    """折线自身的非相邻线段交点（相邻段共享端点不算）。"""
    out: list[tuple[float, float]] = []
    n = len(pts) - 1
    for i in range(n):
        for j in range(i + 2, n):
            out.extend(_segment_intersections(pts[i], pts[i + 1],
                                              pts[j], pts[j + 1]))
    return _uniq_pts(out)


def _seg_eval(seg, x: float) -> float:
    """线段在 x 处的线性插值（条带内使用；竖直段取平均高度）。"""
    (x1, z1), (x2, z2) = seg
    if abs(x2 - x1) <= EPS:
        return 0.5 * (z1 + z2)
    return z1 + (z2 - z1) * (x - x1) / (x2 - x1)


def _ground_at(ground_segs, x: float):
    """地面线在 x 处的 (z, 所在线段)；超出范围返回 None。"""
    for seg in ground_segs:
        (x1, _z1), (x2, _z2) = seg
        if x1 - DEDUPE <= x <= x2 + DEDUPE:
            return _seg_eval(seg, x), seg
    return None


# ---------------------------------------------------------------- 折线裁剪

def _clip_polyline_x(pts: list[tuple[float, float]],
                     xmin: float, xmax: float
                     ) -> list[list[tuple[float, float]]]:
    """把折线裁剪到 x∈[xmin, xmax]，返回若干连续子折线。"""
    pieces: list[list[tuple[float, float]]] = []
    cur: list[tuple[float, float]] = []

    def _interp(p, q, t):
        return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))

    def _flush():
        nonlocal cur
        if len(cur) >= 2:
            pieces.append(cur)
        cur = []

    for i in range(len(pts) - 1):
        p, q = pts[i], pts[i + 1]
        x1, x2 = p[0], q[0]
        clipped = None
        if abs(x2 - x1) <= EPS:
            if xmin - DEDUPE <= x1 <= xmax + DEDUPE:
                clipped = (p, q)
        else:
            t0 = (xmin - x1) / (x2 - x1)
            t1 = (xmax - x1) / (x2 - x1)
            lo = max(0.0, min(t0, t1))
            hi = min(1.0, max(t0, t1))
            if hi - lo > 1e-12:
                a = _interp(p, q, lo)
                b = _interp(p, q, hi)
                if abs(a[0] - b[0]) > EPS or abs(a[1] - b[1]) > EPS:
                    clipped = (a, b)
        if clipped is None:
            _flush()
            continue
        a, b = clipped
        if (cur and abs(cur[-1][0] - a[0]) <= DEDUPE
                and abs(cur[-1][1] - a[1]) <= DEDUPE):
            if abs(cur[-1][0] - b[0]) > EPS or abs(cur[-1][1] - b[1]) > EPS:
                cur.append(b)
        else:
            _flush()
            cur = [a, b]
    _flush()
    return pieces


def _piece_closure_range(pts: list[tuple[float, float]]) -> tuple[float, float]:
    x0, x1 = pts[0][0], pts[-1][0]
    return (x0, x1) if x0 <= x1 else (x1, x0)


# ---------------------------------------------------------------- 扫描线条带

def _edge_crossings_at(pts: list[tuple[float, float]], x: float):
    """折线在竖直线 x 处的交点列表 [(z, seg)]（竖直段不穿过条带内部）。"""
    out = []
    for i in range(len(pts) - 1):
        p, q = pts[i], pts[i + 1]
        x1, x2 = p[0], q[0]
        if abs(x2 - x1) <= EPS:
            continue
        lo, hi = (x1, x2) if x1 < x2 else (x2, x1)
        if lo + 1e-12 < x < hi - 1e-12:
            seg = (p, q)
            out.append((_seg_eval(seg, x), seg))
    return out


def _crossings_at(piece: list[tuple[float, float]], ground_segs, x: float):
    """边线折线 + 闭合用地面线的全部 z 交点（升序）。"""
    entries = _edge_crossings_at(piece, x)
    lo, hi = _piece_closure_range(piece)
    if lo - DEDUPE <= x <= hi + DEDUPE:
        g = _ground_at(ground_segs, x)
        if g is not None:
            entries.append((g[0], g[1]))
    entries.sort(key=lambda e: e[0])
    return entries


def _above_intervals(piece: list[tuple[float, float]], ground_segs,
                     x: float) -> list[dict]:
    """竖直线 x 处、边线折线与地面线围成的**地面以上**区间。

    奇偶规则：闭合路径（边线 + 端点间地面线）的边界 z 交点自下而上成对
    取内部，再与 `z > 地面` 交集。
    """
    entries = _crossings_at(piece, ground_segs, x)
    g = _ground_at(ground_segs, x)
    if g is None or len(entries) < 2:
        return []
    gz, gseg = g
    out: list[dict] = []
    n = len(entries) - (len(entries) % 2)
    for k in range(0, n, 2):
        zlo, slo = entries[k]
        zhi, shi = entries[k + 1]
        if zhi - zlo <= 1e-12 or zhi <= gz + 1e-12:
            continue
        if zlo < gz:
            out.append({"zb": gz, "sb": gseg, "zt": zhi, "st": shi})
        else:
            out.append({"zb": zlo, "sb": slo, "zt": zhi, "st": shi})
    return out


def _subtract_intervals(u_ivs: list[dict], l_ivs: list[dict]
                        ) -> list[tuple[object, object]]:
    """区间集合差 U \\ L（条带内边界不交叉）：返回 [(底边界 seg, 顶边界 seg)]。

    两端 z 值只用于在中点处排序与分段；面积积分用边界线段的线性表达式。
    """
    events = []
    for iv in u_ivs:
        events.append((iv["zb"], iv["sb"], 1, 0))
        events.append((iv["zt"], iv["st"], -1, 0))
    for iv in l_ivs:
        events.append((iv["zb"], iv["sb"], 0, 1))
        events.append((iv["zt"], iv["st"], 0, -1))
    if not events:
        return []
    events.sort(key=lambda e: e[0])

    groups: list[list] = []
    for e in events:
        if groups and abs(e[0] - groups[-1][0][0]) <= 1e-9:
            groups[-1].append(e)
        else:
            groups.append([e])

    def _pick(grp, prefer):
        for ce in prefer:
            for _z, seg, du, dl in grp:
                kind = ("u+" if du > 0 else "u-" if du < 0
                        else "l+" if dl > 0 else "l-")
                if kind == ce:
                    return seg
        return grp[0][1] if grp else None

    au = al = 0
    out: list[tuple[object, object]] = []
    for k in range(len(groups)):
        grp = groups[k]
        for _z, _seg, du, dl in grp:
            au += du
            al += dl
        if k + 1 >= len(groups):
            break
        z_next = groups[k + 1][0][0]
        z_cur = grp[0][0]
        if z_next - z_cur <= 1e-12:
            continue
        if au > 0 and al == 0:
            bseg = _pick(grp, ("l-", "u+"))
            tseg = _pick(groups[k + 1], ("u-", "l+"))
            if bseg is not None and tseg is not None:
                out.append((bseg, tseg))
    return out


# ---------------------------------------------------------------- 单条边线面积

def _analyze_piece(piece: list[tuple[float, float]], ground, ground_segs,
                   xmin: float, xmax: float
                   ) -> tuple[list[BridgeRegion], float]:
    """一个（已裁剪到地面范围的）连续折线段 -> 连通区列表与总面积。"""
    xs = [xmin, xmax]
    for x, _z in ground:
        xs.append(x)
    for x, _z in piece:
        xs.append(x)
    for p in polyline_intersections(ground, piece):
        xs.append(p[0])
    for p in _self_intersections(piece):
        xs.append(p[0])
    lo, hi = _piece_closure_range(piece)
    xs.extend((lo, hi))
    xs = sorted(min(max(x, xmin), xmax) for x in xs)
    breaks: list[float] = []
    for v in xs:
        if not breaks or v - breaks[-1] > DEDUPE:
            breaks.append(v)

    inter_x = [p[0] for p in polyline_intersections(ground, piece)]
    comps: dict[int, dict] = {}
    next_id = 0
    prev: list[tuple[float, float, int]] = []   # (zb_at_xa, zt_at_xa, comp_id)

    for k in range(len(breaks) - 1):
        xa, xb = breaks[k], breaks[k + 1]
        if xb - xa <= 1e-12:
            continue
        xm = 0.5 * (xa + xb)
        ivs = _above_intervals(piece, ground_segs, xm)
        cur: list[tuple[float, float, int]] = []
        for iv in ivs:
            zb_a = _seg_eval(iv["sb"], xa)
            zt_a = _seg_eval(iv["st"], xa)
            zb_b = _seg_eval(iv["sb"], xb)
            zt_b = _seg_eval(iv["st"], xb)
            cid = None
            for pzb, pzt, pcid in prev:
                if min(zt_a, pzt) - max(zb_a, pzb) > 1e-7:
                    cid = pcid
                    break
            if cid is None:
                cid = next_id
                next_id += 1
                comps[cid] = {
                    "area": 0.0, "xmin": xa, "xmax": xb, "max_cl": 0.0,
                    "left_seg": iv["st"], "left_x": xa,
                    "right_seg": iv["st"], "right_x": xb,
                }
            comp = comps[cid]
            h_a = max(0.0, zt_a - zb_a)
            h_b = max(0.0, zt_b - zb_b)
            comp["area"] += 0.5 * (h_a + h_b) * (xb - xa)
            comp["max_cl"] = max(comp["max_cl"], h_a, h_b)
            comp["xmax"] = xb
            comp["right_seg"] = iv["st"]
            comp["right_x"] = xb
            cur.append((zb_b, zt_b, cid))
        prev = cur

    regions: list[BridgeRegion] = []
    for comp in sorted(comps.values(), key=lambda c: c["xmin"]):
        if comp["area"] <= 1e-12:
            continue
        lx = comp["left_x"]
        rx = comp["right_x"]
        left = (lx, _seg_eval(comp["left_seg"], lx))
        right = (rx, _seg_eval(comp["right_seg"], rx))
        closed_l = not any(abs(lx - ix) <= DEDUPE for ix in inter_x)
        closed_r = not any(abs(rx - ix) <= DEDUPE for ix in inter_x)
        regions.append(BridgeRegion(
            left=left, right=right,
            width=max(0.0, rx - lx),
            area=comp["area"],
            max_clearance=comp["max_cl"],
            closed_left=closed_l, closed_right=closed_r,
        ))
    return regions, sum(r.area for r in regions)


def _analyze_edge(ground: list[tuple[float, float]],
                  edge: list[tuple[float, float]],
                  label: str) -> tuple[EdgeArea, list[str]]:
    """一条边线相对地面线：交点、高于地面的连通区、各区面积（支持非单调）。"""
    warnings: list[str] = []
    result = EdgeArea()
    if len(ground) < 2 or len(edge) < 2:
        return result, warnings
    ground_segs = list(zip(ground[:-1], ground[1:]))
    xmin, xmax = ground[0][0], ground[-1][0]

    all_inter = polyline_intersections(ground, edge)
    result.intersections = all_inter

    pieces = _clip_polyline_x(edge, xmin, xmax)
    if not pieces:
        warnings.append(f"{label}超出地面线起点距范围，无法计算")
        return result, warnings
    clipped = (len(pieces) != 1
               or any(not (xmin - DEDUPE <= x <= xmax + DEDUPE) for x, _ in edge))

    all_regions: list[BridgeRegion] = []
    total = 0.0
    for piece in pieces:
        regs, area = _analyze_piece(piece, ground, ground_segs, xmin, xmax)
        all_regions.extend(regs)
        total += area
    all_regions.sort(key=lambda r: r.left[0])
    result.regions = all_regions
    result.area = total
    result.closed = any(r.closed_left or r.closed_right for r in all_regions)

    self_ints = _self_intersections(edge)
    if self_ints:
        warnings.append(f"{label}存在自相交，重叠区域按只算一次（奇偶规则）处理")

    if not all_regions:
        warnings.append(f"{label}未高于地面线，对应面积为 0")
    elif result.closed:
        if all_inter:
            warnings.append(
                f"{label}有区段超出地面线范围，已按重叠范围端点竖直闭合计算")
        else:
            warnings.append(
                f"{label}在断面范围内未与地面线相交，已按重叠范围两端竖直闭合计算")
    elif clipped:
        warnings.append(f"{label}超出地面线范围的部分已裁剪")

    if label == "下缘线":
        # 墩底悬空检测：折线内部的下探尖角（局部最低点）仍高于地面
        for i in range(1, len(edge) - 1):
            _s0, z0 = edge[i - 1]
            s1, z1 = edge[i]
            _s2, z2 = edge[i + 1]
            if z1 < z0 - EPS and z1 < z2 - EPS:
                g = _ground_at(ground_segs, s1)
                if g is not None and z1 > g[0] + 1e-6:
                    warnings.append(
                        "下缘线存在未触地的下探尖角（墩底悬空），"
                        "相邻桥孔可能被视为连通开口")
                    break
    return result, warnings


# ---------------------------------------------------------------- 结构面积

def _structure_area(ground: list[tuple[float, float]],
                    upper: list[tuple[float, float]],
                    lower: list[tuple[float, float]],
                    *, dam: bool = False) -> tuple[float, list[list[tuple[float, float]]], list[str]]:
    """结构自身面积：平面区域差 `上缘填充区 \\ 下缘填充区`（均在地面以上）。

    返回 `(面积, 填充条带多边形列表, 告警)`。正常情况下面积等于
    `S_上 − S_下`；下缘跑到上缘上方（画错）的区段不计入并告警。
    支持非单调边线与竖直段。`dam=True` 表示坝（只有上缘线，整个上缘线
    以下都是坝体）：不检查/告警下缘缺失，面积即上缘填充区面积。
    """
    warnings: list[str] = []
    polygons: list[list[tuple[float, float]]] = []
    if len(ground) < 2 or len(upper) < 2:
        return 0.0, polygons, warnings
    ground_segs = list(zip(ground[:-1], ground[1:]))
    xmin, xmax = ground[0][0], ground[-1][0]
    has_lower = len(lower) >= 2

    up_pieces = _clip_polyline_x(upper, xmin, xmax)
    lo_pieces = _clip_polyline_x(lower, xmin, xmax) if has_lower else []
    if not up_pieces:
        return 0.0, polygons, warnings

    xs = [xmin, xmax]
    for x, _z in ground:
        xs.append(x)
    for p in up_pieces + lo_pieces:
        for x, _z in p:
            xs.append(x)
        lo_s, hi_s = _piece_closure_range(p)
        xs.extend((lo_s, hi_s))
    for p in up_pieces:
        xs += [q[0] for q in polyline_intersections(ground, p)]
        xs += [q[0] for q in _self_intersections(p)]
    for p in lo_pieces:
        xs += [q[0] for q in polyline_intersections(ground, p)]
        xs += [q[0] for q in _self_intersections(p)]
    for pu in up_pieces:
        for pl in lo_pieces:
            xs += [q[0] for q in polyline_intersections(pu, pl)]
    xs = sorted(min(max(x, xmin), xmax) for x in xs)
    breaks: list[float] = []
    for v in xs:
        if not breaks or v - breaks[-1] > DEDUPE:
            breaks.append(v)

    area = 0.0
    inverted = False
    for k in range(len(breaks) - 1):
        xa, xb = breaks[k], breaks[k + 1]
        if xb - xa <= 1e-12:
            continue
        xm = 0.5 * (xa + xb)
        u_ivs: list[dict] = []
        for p in up_pieces:
            u_ivs.extend(_above_intervals(p, ground_segs, xm))
        l_ivs: list[dict] = []
        for p in lo_pieces:
            l_ivs.extend(_above_intervals(p, ground_segs, xm))
        if l_ivs:
            if not u_ivs:
                inverted = True
            else:
                max_u = max(iv["zt"] for iv in u_ivs)
                max_l = max(iv["zt"] for iv in l_ivs)
                if max_l > max_u + EPS:
                    inverted = True
        if not u_ivs:
            continue
        for bseg, tseg in _subtract_intervals(u_ivs, l_ivs):
            ba = _seg_eval(bseg, xa)
            bb = _seg_eval(bseg, xb)
            ta = _seg_eval(tseg, xa)
            tb = _seg_eval(tseg, xb)
            ha = max(0.0, ta - ba)
            hb = max(0.0, tb - bb)
            area += 0.5 * (ha + hb) * (xb - xa)
            if ha > 1e-12 or hb > 1e-12:
                polygons.append([(xa, ba), (xa, ta), (xb, tb), (xb, bb)])

    if inverted:
        warnings.append("下缘线高于上缘线（画错），该区段不计入结构面积")

    if not dam:
        if has_lower:
            # 下缘线端点悬空在地面以上（且上缘在地面以上）-> 视为没画完
            for pt in (lower[0], lower[-1]):
                g = _ground_at(ground_segs, pt[0])
                if g is not None and pt[1] > g[0] + EPS:
                    up_above = any(
                        q[1] > g[0] + EPS
                        for p in up_pieces for q in p)
                    if up_above:
                        warnings.append(
                            "下缘线未覆盖上缘线高于地面的全部区段，缺失段按地面线闭合")
                        break
            if not lo_pieces:
                warnings.append(
                    "下缘线未覆盖上缘线高于地面的全部区段，缺失段按地面线闭合")
        else:
            warnings.append(
                "下缘线未覆盖上缘线高于地面的全部区段，缺失段按地面线闭合")
    return area, polygons, warnings


# ---------------------------------------------------------------- 端部剪切

def _param_on_segment(p, q, r) -> float:
    """点 r（在线段 pq 上）对应的参数 t∈[0,1]（取跨度较大的坐标）。"""
    dx = q[0] - p[0]
    dz = q[1] - p[1]
    if abs(dx) >= abs(dz):
        if abs(dx) <= EPS:
            return 0.0
        return (r[0] - p[0]) / dx
    if abs(dz) <= EPS:
        return 0.0
    return (r[1] - p[1]) / dz


def _eval_path_key(pts: list[tuple[float, float]], key: float
                   ) -> tuple[float, float]:
    """按路径参数 key（顶点 i 处 = i）取折线上的点。"""
    nseg = len(pts) - 1
    if key <= 0.0:
        return pts[0]
    if key >= nseg:
        return pts[-1]
    i = int(math.floor(key))
    t = key - i
    p, q = pts[i], pts[i + 1]
    return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))


def _ground_relation(p, ground_segs) -> int:
    """点相对地面线的位置：-1 低于地面（埋入），1 高于地面，0 在地面上/不确定。"""
    g = _ground_at(ground_segs, p[0])
    if g is None:
        return 0
    gz = g[0]
    if p[1] < gz - 1e-9:
        return -1
    if p[1] > gz + 1e-9:
        return 1
    return 0


def _trim_prepared_to_ground(pts: list[tuple[float, float]], ground,
                             ground_segs) -> tuple[list[tuple[float, float]],
                                                   bool, Optional[str]]:
    """把一个已整理的折线两端埋入地面线以下的部分剪掉（中间段不动）。

    只处理**首端/末端低于地面线**的情况：从端点沿路径往里走，剪到遇到的
    第一个"从地下穿出到地面以上"的交点为止；两端分别独立处理。若剪完不足
    2 个点（例如整条线都在地下），保留原样并返回告警文字。
    """
    nseg = len(pts) - 1
    if nseg < 1:
        return list(pts), False, None
    left_below = _ground_relation(pts[0], ground_segs) < 0
    right_below = _ground_relation(pts[-1], ground_segs) < 0
    if not left_below and not right_below:
        return list(pts), False, None

    # 路径事件：所有顶点 + 与地面线的全部交点（按路径参数排序）
    events = [float(i) for i in range(nseg + 1)]
    for i in range(nseg):
        p, q = pts[i], pts[i + 1]
        for j in range(len(ground) - 1):
            for r in _segment_intersections(p, q, ground[j], ground[j + 1]):
                t = min(max(_param_on_segment(p, q, r), 0.0), 1.0)
                events.append(i + t)
    events.sort()
    uniq: list[float] = []
    for k in events:
        if not uniq or k - uniq[-1] > 1e-9:
            uniq.append(k)

    # 每个相邻事件区间取中点判断在地下/地上
    status: list[int] = []
    for a, b in zip(uniq, uniq[1:]):
        if b - a <= 1e-12:
            status.append(0)
            continue
        mid = _eval_path_key(pts, 0.5 * (a + b))
        status.append(_ground_relation(mid, ground_segs))

    key_left = 0.0
    if left_below:
        k = next((i for i, st in enumerate(status) if st > 0), None)
        if k is None:
            return list(pts), False, "剪切后不足 2 个点，保留原样"
        key_left = uniq[k]

    key_right = float(nseg)
    if right_below:
        k = next((i for i in range(len(status) - 1, -1, -1)
                  if status[i] > 0), None)
        if k is None:
            return list(pts), False, "剪切后不足 2 个点，保留原样"
        key_right = uniq[k + 1]

    if key_right - key_left <= 1e-9:
        return list(pts), False, "剪切后不足 2 个点，保留原样"

    new_pts = [_eval_path_key(pts, key_left)]
    for i in range(1, nseg):
        if key_left + 1e-9 < i < key_right - 1e-9:
            new_pts.append(pts[i])
    new_pts.append(_eval_path_key(pts, key_right))

    cleaned: list[tuple[float, float]] = []
    for p in new_pts:
        if (not cleaned
                or abs(p[0] - cleaned[-1][0]) > 1e-9
                or abs(p[1] - cleaned[-1][1]) > 1e-9):
            cleaned.append((float(p[0]), float(p[1])))
    if len(cleaned) < 2:
        return list(pts), False, "剪切后不足 2 个点，保留原样"
    changed = (len(cleaned) != len(pts)
               or any(abs(a[0] - b[0]) > 1e-9 or abs(a[1] - b[1]) > 1e-9
                      for a, b in zip(cleaned, pts)))
    return cleaned, changed, None


def trim_to_ground(points, sec_s, sec_z
                   ) -> tuple[list[tuple[float, float]], bool, Optional[str]]:
    """对外接口：按断面地面线剪掉折线两端埋入土体的部分。

    返回 `(剪后点列, 是否发生变化, 告警文字)`；告警非空时保留原样。
    """
    raw = [tuple(p) for p in (points or [])]
    pts, err = prepare_polyline(raw)
    if err:
        return raw, False, None
    ground = _prepare_ground(sec_s, sec_z)
    if len(ground) < 2:
        return pts, False, None
    ground_segs = list(zip(ground[:-1], ground[1:]))
    return _trim_prepared_to_ground(pts, ground, ground_segs)


# ---------------------------------------------------------------- 对外接口

def _upper_z_values_at(pts: list[tuple[float, float]], s: float) -> list[float]:
    """上缘折线在起点距 s 处的全部高度（非单调时可能有多个；竖直段含两端）。"""
    vals: list[float] = []
    for i in range(len(pts) - 1):
        p, q = pts[i], pts[i + 1]
        x1, x2 = p[0], q[0]
        if abs(x2 - x1) <= EPS:
            if abs(s - x1) <= DEDUPE:
                vals.extend((p[1], q[1]))
            continue
        lo, hi = (x1, x2) if x1 < x2 else (x2, x1)
        if lo - DEDUPE <= s <= hi + DEDUPE:
            t = min(max((s - x1) / (x2 - x1), 0.0), 1.0)
            vals.append(p[1] + t * (q[1] - p[1]))
    return vals


def _attach_metrics(res: BridgeOutlineResult,
                    upper_pts: list[tuple[float, float]],
                    slope, thalweg_s, thalweg_z,
                    *, dam: bool = False) -> None:
    """附加计算：沟宽 / 沟深 / 断面面积 / 雍水比降 / 长度 / 阻水面积比 / 库容。

    全部按当前几何与断面比降实时计算；无法计算的项保持 NaN 并尽可能给出告警。
    """
    res.section_area = res.s_upper

    # ---- 沟宽：单孔=净宽，多孔=最右孔右边界 - 最左孔左边界（含墩宽）----
    # 坝没有下缘线/桥孔：沟宽 = 上缘高于地面的最左交点 → 最右交点（含中间
    # 下穿地面的缺口）。
    regs = res.upper.regions if dam else res.lower.regions
    if regs:
        left = min(r.left[0] for r in regs)
        right = max(r.right[0] for r in regs)
        res.trench_width = max(0.0, right - left)

    # ---- 沟深：上缘线在深泓点 s 处的最高点 - 深泓点高程 ----
    try:
        ts = float(thalweg_s)
        tz = float(thalweg_z)
    except (TypeError, ValueError):
        ts = tz = float("nan")
    if math.isfinite(ts) and math.isfinite(tz):
        if upper_pts:
            zs = _upper_z_values_at(upper_pts, ts)
            if zs:
                res.trench_depth = max(zs) - tz
            else:
                res.warnings.append(
                    "深泓点不在上缘线起点距范围内，沟深无法计算")
        else:
            res.warnings.append("上缘线无效，沟深无法计算")
    else:
        res.warnings.append("深泓点无效，沟深无法计算")

    # ---- 雍水水面比降：Jb = k × J ----
    try:
        J = float(slope)
    except (TypeError, ValueError):
        J = float("nan")
    if not math.isfinite(J) or J <= 0:
        res.slope_j = float("nan")
        res.warnings.append(
            "断面比降缺失或非正，雍水水面比降 / 雍水深泓线长度 / 库容无法计算")
    else:
        res.slope_j = J
        k = res.backwater_ratio
        Jb = k * J
        res.backwater_slope = Jb
        denom = J - Jb
        if (math.isfinite(res.trench_depth)
                and denom > EPS):
            res.backwater_length = (res.trench_depth / denom
                                    * math.sqrt(1.0 + Jb * Jb))
            if math.isfinite(res.s_upper):
                res.storage = (res.s_upper * res.backwater_length
                               / 3.0 / 10000.0)

    # ---- 阻水面积比：S_结构 / S_上（与比降无关）----
    if math.isfinite(res.s_upper) and res.s_upper > 0:
        res.blockage_ratio = res.s_structure / res.s_upper


def analyze_bridge_outline(sec_s, sec_z, outline: BridgeOutline,
                           *, slope=None, thalweg_s=None, thalweg_z=None,
                           ) -> BridgeOutlineResult:
    """计算一个桥涵轮廓的几何量（S_上 / S_下 / S_结构 / 各孔）与附加指标。

    `slope`、`thalweg_s`、`thalweg_z` 可选：传入时同时计算沟宽/沟深/雍水比降/
    长度/阻水面积比/库容；不传则只有几何量，附加项为 NaN。
    断面场景建议用 `analyze_outline_for_section(sec, outline)`，它会自动取
    生效深泓点（手动优先）与断面参数里的比降。
    """
    ground = _prepare_ground(sec_s, sec_z)
    res = BridgeOutlineResult(name=getattr(outline, "name", "") or "")
    res.backwater_ratio = clamp_backwater_ratio(
        getattr(outline, "backwater_ratio", RATIO_DEFAULT))
    if len(ground) < 2:
        res.warnings.append("断面地面线数据无效，无法计算桥涵面积")
        return res

    upper_pts, up_err = prepare_polyline(getattr(outline, "upper", None))
    lower_pts, lo_err = prepare_polyline(getattr(outline, "lower", None))

    if up_err:
        res.warnings.append(f"上缘线无效：{up_err}")
    else:
        res.upper, w = _analyze_edge(ground, upper_pts, "上缘线")
        res.s_upper = res.upper.area
        res.warnings.extend(w)

    if lo_err:
        res.warnings.append(f"下缘线无效：{lo_err}")
    else:
        res.lower, w = _analyze_edge(ground, lower_pts, "下缘线")
        res.s_lower = res.lower.area
        res.span_count = len(res.lower.regions)
        res.warnings.extend(w)

    # 两端埋入地面以下的部分本应被剪掉；若剪完不足 2 点（保留原样）则告警
    ground_segs = list(zip(ground[:-1], ground[1:]))
    for label, pts, err in (("上缘线", upper_pts, up_err),
                            ("下缘线", lower_pts, lo_err)):
        if not err and len(pts) >= 2:
            _t, _chg, warn = _trim_prepared_to_ground(pts, ground,
                                                      ground_segs)
            if warn:
                res.warnings.append(f"{label}：{warn}")

    if not up_err and len(ground) >= 2:
        res.s_structure, res.structure_polygons, w = _structure_area(
            ground, upper_pts, lower_pts)
        res.warnings.extend(w)
    else:
        res.s_structure = 0.0
        res.structure_polygons = []

    res.section_area = res.s_upper
    if slope is not None or thalweg_s is not None or thalweg_z is not None:
        _attach_metrics(res, upper_pts if not up_err else [],
                        slope, thalweg_s, thalweg_z)
    return res


def analyze_dam_outline(sec_s, sec_z, dam: DamOutline,
                        *, slope=None, thalweg_s=None, thalweg_z=None,
                        ) -> BridgeOutlineResult:
    """计算一个坝（只有上缘线 / 坝顶线）的几何量与附加指标。

    坝体为整个上缘线以下（地面以上部分）：`S_上 = 坝体面积`，
    `S_下 = 0`，`S_结构 = S_上`，阻水面积比恒为 1（100%）。其余指标
    （沟宽 / 沟深 / 断面面积 / 雍水比降 / 雍水深泓线长度 / 库容）与桥涵
    同口径；`structure_polygons` 为坝体填充条带，供断面图绘制灰色阴影。
    """
    ground = _prepare_ground(sec_s, sec_z)
    res = BridgeOutlineResult(name=getattr(dam, "name", "") or "")
    res.backwater_ratio = clamp_backwater_ratio(
        getattr(dam, "backwater_ratio", RATIO_DEFAULT))
    if len(ground) < 2:
        res.warnings.append("断面地面线数据无效，无法计算坝面积")
        return res

    upper_pts, up_err = prepare_polyline(getattr(dam, "upper", None))
    if up_err:
        res.warnings.append(f"上缘线无效：{up_err}")
    else:
        res.upper, w = _analyze_edge(ground, upper_pts, "上缘线")
        res.s_upper = res.upper.area
        res.warnings.extend(w)

    # 两端埋入地面以下的部分本应被剪掉；若剪完不足 2 点（保留原样）则告警
    ground_segs = list(zip(ground[:-1], ground[1:]))
    if not up_err and len(upper_pts) >= 2:
        _t, _chg, warn = _trim_prepared_to_ground(upper_pts, ground,
                                                  ground_segs)
        if warn:
            res.warnings.append(f"上缘线：{warn}")

    if not up_err and len(ground) >= 2:
        res.s_structure, res.structure_polygons, w = _structure_area(
            ground, upper_pts, [], dam=True)
        res.warnings.extend(w)
    else:
        res.s_structure = 0.0
        res.structure_polygons = []
    res.s_lower = 0.0
    res.span_count = 0
    res.section_area = res.s_upper
    if slope is not None or thalweg_s is not None or thalweg_z is not None:
        _attach_metrics(res, upper_pts if not up_err else [],
                        slope, thalweg_s, thalweg_z, dam=True)
    return res


def analyze_dam_for_section(sec: Section, dam: DamOutline
                            ) -> BridgeOutlineResult:
    """按整个断面上下文计算坝（几何 + 比降/深泓相关指标）。"""
    ts, tz = section_thalweg(sec)
    slope = getattr(getattr(sec, "params", None), "slope", float("nan"))
    return analyze_dam_outline(sec.s, sec.z, dam,
                               slope=slope, thalweg_s=ts, thalweg_z=tz)


def analyze_dams_of_section(sec: Section) -> list[BridgeOutlineResult]:
    """一个断面上所有坝轮廓的计算结果（顺序与 `sec.dam_outlines` 一致）。"""
    return [analyze_dam_for_section(sec, d)
            for d in (getattr(sec, "dam_outlines", None) or [])]


def section_thalweg(sec: Section) -> tuple[float, float]:
    """断面当前生效深泓点的 (起点距 s, 高程 z)；无效返回 (NaN, NaN)。"""
    try:
        idx = sec.thalweg_index()
        if 0 <= idx < len(sec.s) and 0 <= idx < len(sec.z):
            return float(sec.s[idx]), float(sec.z[idx])
    except Exception:                           # pragma: no cover
        pass
    return float("nan"), float("nan")


def analyze_outline_for_section(sec: Section, outline: BridgeOutline
                                ) -> BridgeOutlineResult:
    """按整个断面上下文计算桥涵（几何 + 比降/深泓相关指标）。"""
    ts, tz = section_thalweg(sec)
    slope = getattr(getattr(sec, "params", None), "slope", float("nan"))
    return analyze_bridge_outline(sec.s, sec.z, outline,
                                  slope=slope, thalweg_s=ts, thalweg_z=tz)


def analyze_section(sec: Section) -> list[BridgeOutlineResult]:
    """一个断面上所有桥涵轮廓的计算结果（顺序与 `sec.bridge_outlines` 一致）。"""
    return [analyze_outline_for_section(sec, b)
            for b in (getattr(sec, "bridge_outlines", None) or [])]


# ---------------------------------------------------------------- 名称校验

def line_bridge_names(line) -> list[str]:
    """一条纵断面线（组）里所有桥涵的名称（跨断面）。"""
    out: list[str] = []
    for sec in (getattr(line, "sections", None) or []):
        for b in (getattr(sec, "bridge_outlines", None) or []):
            out.append(b.name)
    return out


def validate_name(line, name: str, exclude: Optional[str] = None) -> Optional[str]:
    """新建/重命名时的名称校验：非空 + 本组唯一。

    `exclude` 是重命名时排除自己原来的名字。返回错误信息；None 表示可用。
    """
    nm = (name or "").strip()
    if not nm:
        return "桥涵名称不能为空"
    if len(nm) > 60:
        return "桥涵名称过长（最多 60 个字符）"
    for other in line_bridge_names(line):
        if other == nm and other != exclude:
            return f"本组已有同名桥涵「{nm}」，请换一个名称"
    return None


def suggest_name(line) -> str:
    """给新建对话框一个默认名称：桥涵1、桥涵2…（避开本组已有的名字）。"""
    used = set(line_bridge_names(line))
    i = 1
    while f"桥涵{i}" in used:
        i += 1
    return f"桥涵{i}"


def line_dam_names(line) -> list[str]:
    """一条纵断面线（组）里所有坝的名称（跨断面，与桥涵名各自独立）。"""
    out: list[str] = []
    for sec in (getattr(line, "sections", None) or []):
        for d in (getattr(sec, "dam_outlines", None) or []):
            out.append(d.name)
    return out


def validate_dam_name(line, name: str, exclude: Optional[str] = None) -> Optional[str]:
    """新建/重命名坝时的名称校验：非空 + 本组坝名唯一（不与桥涵混用）。"""
    nm = (name or "").strip()
    if not nm:
        return "坝名称不能为空"
    if len(nm) > 60:
        return "坝名称过长（最多 60 个字符）"
    for other in line_dam_names(line):
        if other == nm and other != exclude:
            return f"本组已有同名坝「{nm}」，请换一个名称"
    return None


def suggest_dam_name(line) -> str:
    """新建坝对话框默认名称：坝1、坝2…（避开本组已有的坝名）。"""
    used = set(line_dam_names(line))
    i = 1
    while f"坝{i}" in used:
        i += 1
    return f"坝{i}"
