"""按地理位置把「流量点位表」匹配到横断面。

背景
----
现场给的水流量点位是一张 CSV：`名称, 平面坐标X, 平面坐标Y, 流量`。

坐标轴序
--------
工程断面按测量坐标系存：`x` = 北坐标、`y` = 东坐标。但现场表的
「平面坐标X / Y」常写成数学/CAD 的「X=东、Y=北」，若直接相减会得到
√2 倍百万米级的假距离（用 `data/` 与 `流量计算点位.csv` 实测约 391 万 m）。
`detect_swap` 按两边坐标量级自动判定是否需要交换，`match_project(swap_xy=...)`
按 `(Y, X)` 比较；预览对话框里另有勾选框可手动覆盖。

匹配规则（用户确认，2026-12）
----------------------------
1. 每个断面取**套用人工「分区调节」之后**的深泓点（`TerrainInfo.dmin_idx`）
   的平面坐标；
2. 在点位表里找**平面直线距离最近**的一个点位；
3. 距离 ≤ 最大匹配距离才算匹配上；否则标「未匹配」，**不改动原设计流量**。

⚠ 这里**不判断"原来的流量是不是空的"**：载入数据时 `_fill_missing_params`
  会把缺失的设计流量物化成常量 50，之后分不清 50 是占位值还是真值。
  所以是否写回由调用方（预览对话框）逐行让用户勾选决定，`apply_matches`
  只负责照号写入。
"""

from __future__ import annotations

import csv
import io
import math
import statistics
from dataclasses import dataclass
from typing import Iterable, Optional

#: 流量点位表的表头（必须一致）
EXPECTED_HEADER = ("名称", "平面坐标X", "平面坐标Y", "流量")

#: 依次尝试的编码：项目导出默认 utf-8-sig，现场表常常是 GBK
_ENCODINGS = ("utf-8-sig", "gbk", "gb18030")

#: 默认最大匹配距离 (m)
DEFAULT_MAX_DIST = 200.0


@dataclass
class FlowPoint:
    name: str
    x: float
    y: float
    q: float


@dataclass
class MatchRow:
    """一个断面的匹配结果（供预览表逐行展示 / 勾选）。"""
    section: object               # Section
    line_name: str
    px: float                     # 深泓点 X
    py: float                     # 深泓点 Y
    point: Optional[FlowPoint]    # 最近的点位（可能超出最大距离）
    dist: float                   # 到最近点位的距离 (m)
    ok: bool                      # dist <= max_dist
    current_q: float              # 当前设计流量（可能为 NaN）


def _read_text(path: str) -> str:
    """读文本，依次试 utf-8-sig / gbk / gb18030。"""
    last: Exception | None = None
    for enc in _ENCODINGS:
        try:
            with open(path, "r", encoding=enc, newline="") as f:
                return f.read()
        except UnicodeDecodeError as e:
            last = e
    raise ValueError(f"无法识别文件编码（试过 {' / '.join(_ENCODINGS)}）：{last}")


def read_flow_points(path: str) -> list[FlowPoint]:
    """读流量点位表。表头必须是 `名称,平面坐标X,平面坐标Y,流量`。"""
    text = _read_text(path)
    rows = [r for r in csv.reader(io.StringIO(text))
            if any(c.strip() for c in r)]
    if not rows:
        raise ValueError("流量点位表是空的")

    header = tuple(c.strip() for c in rows[0][:4])
    if header != EXPECTED_HEADER:
        raise ValueError(
            "表头不符：需要「" + ",".join(EXPECTED_HEADER) + "」，"
            "实际是「" + ",".join(header) + "」")

    points: list[FlowPoint] = []
    bad: list[str] = []
    for i, r in enumerate(rows[1:], start=2):
        if len(r) < 4:
            bad.append(f"第 {i} 行列数不足")
            continue
        try:
            x, y, q = float(r[1]), float(r[2]), float(r[3])
        except ValueError:
            bad.append(f"第 {i} 行数值无法解析")
            continue
        points.append(FlowPoint(name=r[0].strip(), x=x, y=y, q=q))

    if bad:
        msg = "；".join(bad[:5])
        if len(bad) > 5:
            msg += f" 等 {len(bad)} 处"
        raise ValueError("流量点位表有问题：" + msg)
    if not points:
        raise ValueError("流量点位表里没有有效点位")
    return points


def thalweg_xy(sec, info) -> tuple[float, float]:
    """断面的深泓点平面坐标（取**套用人工覆盖后**的 `info.dmin_idx`）。

    info 缺失或索引非法时退化为"高程最低的测点"，与 `chainage.thalweg_point`
    同一套兜底逻辑。
    """
    n = len(sec.x)
    idx = -1
    if info is not None and 0 <= getattr(info, "dmin_idx", -1) < n:
        idx = info.dmin_idx
    if idx < 0:
        if not sec.z:
            return float("nan"), float("nan")
        idx = min(range(min(len(sec.z), n)), key=lambda k: sec.z[k])
    return float(sec.x[idx]), float(sec.y[idx])


def _point_xy(p: FlowPoint, swap_xy: bool) -> tuple[float, float]:
    """点位参与比较用的 (x, y)。`swap_xy=True` 时按 (Y, X) 取。

    工程断面恒按「x=北坐标、y=东坐标」存（测量坐标系）。若点位表是
    「平面坐标X=东、Y=北」（数学/CAD 常见），直接相减会把北坐标和东坐标
    错位相减，距离会变成 √2 倍百万米；勾了交换就对齐了。
    """
    return (p.y, p.x) if swap_xy else (p.x, p.y)


def detect_swap(project, points: Iterable[FlowPoint],
                infos: Optional[dict] = None) -> bool:
    """自动判定点位表 X/Y 是否与工程相反（需不需要交换）。

    做法：对每个断面取深泓点（与匹配同口径），分别按「不交换」「交换」算
    到最近点位的距离，取**中位数**。交换后中位数不到不交换的一半，才认为
    确实反了 —— 避免两份数据本来就不在一块时被随机交换带偏。
    """
    pts = list(points)
    refs: list[tuple[float, float]] = []
    for line in project.profile_lines:
        for sec in line.sections:
            px, py = thalweg_xy(sec, (infos or {}).get(sec.name))
            if px == px and py == py:
                refs.append((px, py))
    if not refs or not pts:
        return False

    def median_nearest(swap: bool) -> float:
        best: list[float] = []
        for px, py in refs:
            best.append(min(
                math.hypot(_point_xy(p, swap)[0] - px,
                           _point_xy(p, swap)[1] - py)
                for p in pts))
        return statistics.median(best)

    direct = median_nearest(False)
    swapped = median_nearest(True)
    return swapped < direct * 0.5


def match_project(project, infos: Optional[dict], points: Iterable[FlowPoint],
                  max_dist: float, swap_xy: bool = False) -> list[MatchRow]:
    """逐断面找最近点位。返回与 `project` 断面顺序一致的结果行。

    `swap_xy=True` 时，点位按 (Y, X) 与工程 (x, y) 比较（见 `_point_xy`）。
    """
    pts = list(points)
    rows: list[MatchRow] = []
    for line in project.profile_lines:
        for sec in line.sections:
            info = (infos or {}).get(sec.name)
            px, py = thalweg_xy(sec, info)

            best: Optional[FlowPoint] = None
            best_d = float("inf")
            if px == px and py == py and pts:
                for p in pts:
                    ex, ey = _point_xy(p, swap_xy)
                    d = math.hypot(ex - px, ey - py)
                    if d < best_d:
                        best, best_d = p, d

            ok = best is not None and best_d <= max_dist
            q_now = sec.params.design_q if sec.params is not None else float("nan")
            rows.append(MatchRow(
                section=sec, line_name=line.name,
                px=px, py=py, point=best,
                dist=best_d if best is not None else float("nan"),
                ok=ok, current_q=q_now))
    return rows


def apply_matches(rows: Iterable[MatchRow]) -> int:
    """把给定行（用户勾选的）的流量写回断面，返回**值真的变了**的断面数。"""
    changed = 0
    for r in rows:
        if not r.ok or r.point is None:
            continue
        p = r.section.params
        if p is None:
            from .model import SectionParams
            p = SectionParams(name=r.section.name)
            r.section.params = p
        if p.design_q != r.point.q:
            changed += 1
        p.design_q = r.point.q
    return changed
