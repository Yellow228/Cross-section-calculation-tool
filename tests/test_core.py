"""core 层单元测试。

仅用标准库，不需要安装任何依赖即可运行：
    python tests/test_core.py
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

from core.config import Config
from core.geom import section_geom, surface_span, wetted_polygons
from core.interp import find_water_edge, interp1_linear_extrap
from core.model import Section, SectionParams, SectionResult, TerrainInfo
from core.rating import compute_rating_curve, hvec_row_counts, matlab_colon
from core.solver import solve_section
from core.terrain import analyze_terrain
from core.chainage import chainage_at_distance, compute_chainage, rebase_chainage
from core.model import (HYDRO_MAX_ITER_DEFAULT, HYDRO_MAX_ITER_MAX,
                        HYDRO_MAX_ITER_MIN, HydroConfig, ProfileData,
                        ProfileLine, Project, clamp_max_iter)
from core.reader import (_dedupe_names, blocks_to_sections, classify,
                         detect_xy_order, split_blocks)
from core.spatial import assign_by_intersection, find_intersection, segment_intersection
from core import edit, exporter, params, project_io, slope, version
from core import bridge_outline as bridge_mod
from core.bridge_outline import (analyze_bridge_outline, line_bridge_names,
                                 prepare_polyline, suggest_name, validate_name)
from core.model import BridgeOutline, DamOutline
from core.bridge_outline import (analyze_dam_for_section, analyze_dam_outline,
                                 suggest_dam_name, trim_to_ground,
                                 validate_dam_name)

TOL = 1e-9


def make_compound_section() -> Section:
    """人工复式断面：有明显主槽 + 左右岸坡 + 平缓滩地。

    起点距 s:  0    20    25   30   40    45    65
    高程   z: 102  102.5  98   97   98  102.5  102.8
    深泓在 index 3 (s=30, z=97)
    """
    x = [500.0, 520.0, 525.0, 530.0, 540.0, 545.0, 565.0]
    y = [100.0, 120.0, 125.0, 130.0, 140.0, 145.0, 165.0]
    s = [0.0, 20.0, 25.0, 30.0, 40.0, 45.0, 65.0]
    z = [102.0, 102.5, 98.0, 97.0, 98.0, 102.5, 102.8]
    return Section(name="CS01", x=x, y=y, s=s, z=z,
                   params=SectionParams(name="CS01", slope=0.005, roughness=0.03, design_q=50.0))


def _solve_rows(sec: Section, cfg: Config) -> tuple[int, object]:
    """解一遍断面，返回 (H~Q 水位行数, TerrainInfo)。"""
    info = analyze_terrain(sec, cfg)
    hvec, *_ = compute_rating_curve(sec, info, cfg)
    return len(hvec), info


class TestSectionGeom(unittest.TestCase):
    """section_geom 的解析解校验：V 形断面"""

    def test_v_shape_analytic(self):
        x = [0.0, 10.0, 20.0]
        z = [100.0, 95.0, 100.0]
        A, P, B = section_geom(x, z, 97.5)
        # 湿润区：两个直角三角形，各底 5、高 2.5
        self.assertAlmostEqual(A, 12.5, places=9)                     # 2 * 0.5*5*2.5
        self.assertAlmostEqual(P, 2 * math.sqrt(5**2 + 2.5**2), places=9)
        self.assertAlmostEqual(B, 10.0, places=9)

    def test_dry_and_full(self):
        x = [0.0, 10.0, 20.0]
        z = [100.0, 95.0, 100.0]
        self.assertEqual(section_geom(x, z, 90.0), (0.0, 0.0, 0.0))   # 全干
        A, P, B = section_geom(x, z, 100.0)                           # 刚好齐平
        self.assertGreater(A, 0.0)

    def test_surface_span(self):
        x = [0.0, 10.0, 20.0]
        z = [100.0, 95.0, 100.0]
        xl, xr = surface_span(x, z, 97.5)
        self.assertAlmostEqual(xl, 5.0, places=9)
        self.assertAlmostEqual(xr, 15.0, places=9)


def _poly_area(poly: list[tuple[float, float]]) -> float:
    a = 0.0
    for i in range(len(poly)):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % len(poly)]
        a += x1 * y2 - x2 * y1
    return abs(a) / 2.0


class TestWettedPolygons(unittest.TestCase):
    """水位填充多边形必须收在**插值交点**上，不能漫到外侧采样点。

    这是曾经踩过的坑：用 fill_between(x, minimum(z,H), H, where=z<=H) 时，
    minimum 把岸上地形截断成水位高度，填充下边界变成"截断后的地形"，
    水面就一路铺到最外侧采样点，看起来两岸都被淹了。
    """

    def test_v_shape_ends_at_interpolated_points(self):
        x = [0.0, 10.0, 20.0]
        z = [100.0, 95.0, 100.0]
        polys = wetted_polygons(x, z, 97.5)
        self.assertEqual(len(polys), 1)
        xs = [p[0] for p in polys[0]]
        self.assertAlmostEqual(min(xs), 5.0, places=9)     # 不是 0
        self.assertAlmostEqual(max(xs), 15.0, places=9)    # 不是 20

    def test_asymmetric_interpolation(self):
        x = [0.0, 30.0, 40.0, 60.0]
        z = [100.0, 96.0, 98.0, 100.0]
        polys = wetted_polygons(x, z, 98.5)
        self.assertEqual(len(polys), 1)
        xs = [p[0] for p in polys[0]]
        self.assertAlmostEqual(min(xs), 11.25, places=9)   # t=(98.5-100)/(96-100)=0.375
        self.assertAlmostEqual(max(xs), 45.0, places=9)    # t=(98.5-98)/(100-98)=0.25

    def test_area_matches_computed_wetted_area(self):
        """填充多边形面积必须等于 section_geom 算出的过水面积（关键交叉验证）"""
        x = [0.0, 30.0, 40.0, 60.0, 80.0]
        z = [102.0, 96.0, 94.0, 98.0, 103.0]
        for H in (94.5, 96.0, 97.0, 99.0, 101.0):
            A, _P, _B = section_geom(x, z, H)
            total = sum(_poly_area(p) for p in wetted_polygons(x, z, H))
            self.assertAlmostEqual(total, A, places=9,
                                   msg=f"H={H} 时填充面积 {total} != 过水面积 {A}")

    def test_island_yields_two_polygons(self):
        x = [0.0, 10.0, 20.0, 30.0, 40.0]
        z = [100.0, 95.0, 105.0, 95.0, 100.0]     # 中间露出的江心洲
        polys = wetted_polygons(x, z, 97.0)
        self.assertEqual(len(polys), 2)
        spans = sorted((min(p[0] for p in poly), max(p[0] for p in poly))
                       for poly in polys)
        self.assertAlmostEqual(spans[0][0], 6.0, places=9)      # 手算交点
        self.assertAlmostEqual(spans[0][1], 12.0, places=9)
        self.assertAlmostEqual(spans[1][0], 28.0, places=9)
        self.assertAlmostEqual(spans[1][1], 34.0, places=9)

    def test_dry_returns_empty(self):
        self.assertEqual(wetted_polygons([0.0, 10.0], [100.0, 95.0], 90.0), [])

    def test_fully_submerged_uses_sample_extent(self):
        x = [0.0, 10.0, 20.0]
        z = [100.0, 95.0, 100.0]
        polys = wetted_polygons(x, z, 105.0)     # 全淹，水面到不了岸顶
        self.assertEqual(len(polys), 1)
        xs = [p[0] for p in polys[0]]
        self.assertAlmostEqual(min(xs), 0.0, places=9)
        self.assertAlmostEqual(max(xs), 20.0, places=9)


class TestMatlabColon(unittest.TestCase):

    def test_basic(self):
        v = matlab_colon(0.0, 0.1, 1.0)
        self.assertEqual(len(v), 11)
        self.assertAlmostEqual(v[0], 0.0)
        self.assertAlmostEqual(v[-1], 1.0)

    def test_empty(self):
        self.assertEqual(matlab_colon(5.0, 0.1, 1.0), [])


class TestTerrain(unittest.TestCase):

    def setUp(self):
        self.sec = make_compound_section()
        self.cfg = Config()
        self.info = analyze_terrain(self.sec, self.cfg)

    def test_thalweg(self):
        self.assertEqual(self.info.dmin_idx, 3)
        self.assertAlmostEqual(self.info.dmin, 97.0)

    def test_peaks(self):
        self.assertEqual(self.info.zmax_idx, 1)
        self.assertAlmostEqual(self.info.zmax, 102.5)
        self.assertEqual(self.info.ymax_idx, 6)
        self.assertAlmostEqual(self.info.ymax, 102.8)
        self.assertAlmostEqual(self.info.zymin, 102.5)

    def test_turning_points(self):
        self.assertEqual(self.info.left_turn_idx, 1)
        self.assertEqual(self.info.right_turn_idx, 5)

    def test_disaster_level(self):
        self.assertAlmostEqual(self.info.disaster_level, 102.5)
        self.assertEqual(self.info.disaster_idx, 1)

    def test_zones_share_boundary_points(self):
        """分区共享转折点（{1:i1, i1:i2, i2:n}）。

        绝不能改成不重叠的 {1:i1, i1+1:i2, i2+1:n}：
        那样转折点两侧的线段不属于任何分区，会整段漏算面积。
        """
        self.assertEqual(self.info.zones, [(0, 2), (1, 6), (5, 7)])

    def test_zones_cover_every_segment(self):
        """核心不变量：所有床面线段必须被分区**不重不漏**地覆盖。

        曾经把分区改成不重叠，索引覆盖看着是完整的，但线段只覆盖 4/6，
        漏掉了转折点两侧的 (1,2) 与 (5,6)。面积因此少算最多 19%。
        所以这里断言的是**线段**覆盖，而不是索引覆盖。
        """
        n = self.sec.n_points
        segs = set()
        for a, b in self.info.zones:
            for i in range(a, b - 1):
                segs.add((i, i + 1))
        self.assertEqual(segs, {(i, i + 1) for i in range(n - 1)})

    def test_zones_cover_every_segment_single_turning_point(self):
        """只有一个转折点时同样要覆盖全部线段"""
        s = [0.0, 20.0, 25.0, 30.0, 40.0, 45.0, 65.0]
        z = [102.0, 102.5, 98.0, 97.0, 98.0, 102.5, 101.0]
        sec = Section(name="ONE", x=list(s), y=[0.0] * len(s), s=s, z=z,
                      params=SectionParams(name="ONE"))
        info = analyze_terrain(sec, Config())
        n = sec.n_points
        segs = set()
        for a, b in info.zones:
            for i in range(a, b - 1):
                segs.add((i, i + 1))
        self.assertEqual(segs, {(i, i + 1) for i in range(n - 1)})

    def test_zone_area_sum_equals_whole_section(self):
        """分区求和面积 == 整断面面积（跨水位全范围）。

        这是锁住"线段漏算"最有力的断言：只要有任何线段没被某个分区计入，
        求和就会小于整断面面积，立刻报错。
        """
        lo, hi = self.info.dmin, self.info.zymin
        for k in range(1, 20):
            H = lo + (hi - lo) * k / 20.0
            A_whole, P_whole, B_whole = section_geom(self.sec.s, self.sec.z, H)
            A_sum = P_sum = B_sum = 0.0
            for a, b in self.info.zones:
                if b - a < 2:
                    continue
                aa, pp, bb = section_geom(self.sec.s[a:b], self.sec.z[a:b], H)
                A_sum += aa; P_sum += pp; B_sum += bb
            self.assertAlmostEqual(A_sum, A_whole, places=9,
                                   msg=f"H={H:.3f} 时分区面积和 {A_sum} != 整断面 {A_whole}")
            self.assertAlmostEqual(P_sum, P_whole, places=9, msg=f"H={H:.3f} 湿周不一致")
            self.assertAlmostEqual(B_sum, B_whole, places=9, msg=f"H={H:.3f} 顶宽不一致")


class TestRating(unittest.TestCase):

    def setUp(self):
        self.sec = make_compound_section()
        self.cfg = Config()
        self.info = analyze_terrain(self.sec, self.cfg)

    def test_geometry_at_known_level(self):
        """H = 98.0 时，仅中间分区过水，手工核算 A / P / B"""
        hvec, qvec, avec, pvec, bvec = compute_rating_curve(self.sec, self.info, self.cfg)
        idx = min(range(len(hvec)), key=lambda i: abs(hvec[i] - 98.0))
        self.assertAlmostEqual(hvec[idx], 98.0, places=9)

        # 主槽区 (2,6)：s=[25,30,40,45], z=[98,97,98,102.5]
        #   25->30 全淹没: A+=2.5,  P+=sqrt(26)
        #   30->40 全淹没: A+=5.0,  P+=sqrt(101)
        #   40->45 全在水上（H <= min(98,102.5)）：跳过
        exp_a = 2.5 + 5.0
        exp_p = math.sqrt(5**2 + 1**2) + math.sqrt(10**2 + 1**2)
        exp_b = 5.0 + 10.0
        self.assertAlmostEqual(avec[idx], exp_a, places=9)
        self.assertAlmostEqual(pvec[idx], exp_p, places=9)
        self.assertAlmostEqual(bvec[idx], exp_b, places=9)

    def test_manning_formula_per_zone(self):
        """核对分区求和逻辑：Q = Σ Q_zone，每区独立套曼宁公式。

        注意：复式断面不能用「总 A / 总 P」套一次公式，那是错的——
        这正是原 MATLAB 把断面分区的原因（滩地流速远低于主槽）。
        """
        hvec, qvec, *_ = compute_rating_curve(self.sec, self.info, self.cfg)
        zones = self.info.zones
        for i, H in enumerate(hvec):
            q_ref = 0.0
            for a, b in zones:
                if b - a < 2:
                    continue
                A, P, _B = section_geom(self.sec.s[a:b], self.sec.z[a:b], H)
                if A <= 0:
                    continue
                R = A / P
                q_ref += (1.0 / 0.03) * A * (R ** (2.0 / 3.0)) * math.sqrt(0.005)
            self.assertAlmostEqual(qvec[i], q_ref,
                                   delta=abs(q_ref) * 1e-12 + 1e-12,
                                   msg=f"H={H:.4f} 处分区求和不一致")

    def test_single_zone_level_matches_total_formula(self):
        """只有一个分区过水时，分区求和应退化为整体一次曼宁公式"""
        hvec, qvec, avec, pvec, *_ = compute_rating_curve(self.sec, self.info, self.cfg)
        idx = min(range(len(hvec)), key=lambda i: abs(hvec[i] - 98.0))
        self.assertAlmostEqual(hvec[idx], 98.0, places=9)
        R = avec[idx] / pvec[idx]
        q_ref = (1.0 / 0.03) * avec[idx] * (R ** (2.0 / 3.0)) * math.sqrt(0.005)
        self.assertAlmostEqual(qvec[idx], q_ref, delta=abs(q_ref) * 1e-12 + 1e-12)

    def test_curve_monotonic(self):
        hvec, qvec, *_ = compute_rating_curve(self.sec, self.info, self.cfg)
        for i in range(1, len(qvec)):
            self.assertGreaterEqual(qvec[i], qvec[i - 1] - 1e-12,
                                    f"Q 在索引 {i} (H={hvec[i]:.3f}) 处下降")

    def test_single_mode_zone(self):
        cfg = Config(compound_mode=False)
        hvec, qvec, *_ = compute_rating_curve(self.sec, self.info, cfg)
        self.assertEqual(len(hvec), len(qvec))
        self.assertGreater(len(hvec), 1)

    def test_single_mode_top_width_is_span(self):
        """单断面模式的顶宽 = 水面左右交点跨度（x_right - x_left）。

        用一个"江心洲"断面制造不连续水面：两种口径必须不同，
        否则说明模式切换没生效。
        """
        s = [0.0, 10.0, 20.0, 30.0, 40.0]
        z = [100.0, 95.0, 105.0, 95.0, 100.0]      # 中间 105 露出水面
        sec = Section(name="ISLAND", x=list(s), y=[0.0] * 5, s=s, z=z,
                      params=SectionParams(name="ISLAND", slope=0.005,
                                           roughness=0.03, design_q=10.0))
        info = analyze_terrain(sec, Config())

        cfg = Config(compound_mode=False)
        hvec, _q, _a, _p, bvec = compute_rating_curve(sec, info, cfg)
        i = min(range(len(hvec)), key=lambda k: abs(hvec[k] - 97.0))

        # 水面交点：左 6，右 34 -> 跨度 28
        self.assertAlmostEqual(bvec[i], 28.0, places=6)

        # 对照：逐段 dx 累加口径为 12（不含中间干出的洲）
        _A, _P, B_acc = section_geom(sec.s, sec.z, hvec[i])
        self.assertAlmostEqual(B_acc, 12.0, places=6)
        self.assertNotAlmostEqual(bvec[i], B_acc, places=3)

    def test_compound_mode_top_width_is_dx_accumulation(self):
        """复式模式的顶宽 = 各分区逐段 dx 累加"""
        hvec, _q, _a, _p, bvec = compute_rating_curve(self.sec, self.info,
                                                      Config(compound_mode=True))
        i = min(range(len(hvec)), key=lambda k: abs(hvec[k] - 98.0))
        self.assertAlmostEqual(bvec[i], 15.0, places=6)   # 5 + 10


class TestInterp(unittest.TestCase):

    def test_inside(self):
        self.assertAlmostEqual(interp1_linear_extrap([0.0, 10.0], [0.0, 20.0], 5.0), 10.0)

    def test_extrap_below(self):
        self.assertAlmostEqual(interp1_linear_extrap([0.0, 10.0], [0.0, 20.0], -5.0), -10.0)

    def test_extrap_above(self):
        self.assertAlmostEqual(interp1_linear_extrap([0.0, 10.0], [0.0, 20.0], 15.0), 30.0)

    def test_water_edge(self):
        z = [102.0, 102.5, 98.0, 97.0, 98.0, 102.5, 102.8]
        # 向左：从 index 3 出发，z[2]=98 <= 100 且 z[1]=102.5 > 100
        self.assertEqual(find_water_edge(z, 100.0, 3, "left"), (2, 1))
        # 向右：z[5]=102.5 > 100 -> 继续; z[5] 不满足，先查 z[4]=98<=100, z[5]=102.5>100
        self.assertEqual(find_water_edge(z, 100.0, 3, "right"), (4, 5))


class TestSolver(unittest.TestCase):

    def setUp(self):
        self.sec = make_compound_section()
        self.cfg = Config()

    def test_full_solve(self):
        res, info = solve_section(self.sec, self.cfg)
        self.assertEqual(len(res.hvec), len(res.qvec))
        self.assertTrue(math.isfinite(res.design_level))
        self.assertAlmostEqual(res.design_level_plus, res.design_level + 1.0)
        self.assertIsNotNone(res.left_point)
        self.assertIsNotNone(res.right_point)
        self.assertIn(res.left_status, (self.cfg.ICON_FOUND, self.cfg.ICON_NOT_FOUND))
        self.assertIn(res.right_status, (self.cfg.ICON_FOUND, self.cfg.ICON_NOT_FOUND))

    def test_raise_level_configurable(self):
        """加高水位 = 设计水位 + 加高幅度，幅度可配置（原固定 +1.0）。"""
        cfg = Config()
        cfg.raise_level = 2.5
        res, _ = solve_section(self.sec, cfg)
        self.assertAlmostEqual(res.design_level_plus, res.design_level + 2.5)

    def test_raise_enabled_only_affects_drawing(self):
        """关闭加高水位线开关只隐藏线，不改变计算结果（Hs1 仍 = Hs + 幅度）。"""
        cfg_on = Config()
        cfg_on.raise_level = 1.5
        cfg_on.raise_enabled = True
        res_on, _ = solve_section(self.sec, cfg_on)

        cfg_off = Config()
        cfg_off.raise_level = 1.5
        cfg_off.raise_enabled = False
        res_off, _ = solve_section(self.sec, cfg_off)

        # 计算结果必须一致（开关仅影响绘图）
        self.assertAlmostEqual(res_on.design_level_plus, res_off.design_level_plus)
        self.assertAlmostEqual(res_off.design_level_plus,
                               res_off.design_level + 1.5)

    def test_validate(self):
        self.assertEqual(self.sec.validate(), [])

    def test_bad_section_reports(self):
        bad = Section(name="BAD", x=[0.0, 1.0], y=[0.0, 1.0], s=[0.0, 1.0], z=[10.0, 9.0],
                      params=SectionParams(name="BAD"))
        errs = bad.validate()
        self.assertTrue(any("糙率" in e for e in errs))
        self.assertTrue(any("比降" in e for e in errs))
        self.assertTrue(any("设计流量" in e for e in errs))


class TestChainage(unittest.TestCase):
    """Q5/Q9：每条纵断面线独立编桩号，原点 = 该线内深泓高程最低的断面"""

    def _mk(self, name, px, py, dmin_z):
        return (Section(name=name, x=[px], y=[py], s=[0.0], z=[dmin_z],
                        params=SectionParams(name=name)), px, py, dmin_z)

    def test_origin_at_lowest(self):
        from core.model import TerrainInfo
        secs, infos = [], []
        for name, px, py, dz in [("A", 0.0, 0.0, 100.0),
                                 ("B", 30.0, 40.0, 95.0),
                                 ("C", 30.0, 90.0, 98.0)]:
            s = Section(name=name, x=[px], y=[py], s=[0.0], z=[dz],
                        params=SectionParams(name=name))
            i = TerrainInfo(dmin=dz, dmin_idx=0)
            secs.append(s)
            infos.append(i)
        ch = compute_chainage(secs, infos, origin="lowest")
        self.assertAlmostEqual(ch[1], 0.0)          # B 最低 -> 原点
        self.assertAlmostEqual(ch[0], 50.0)         # A 到 B 距离 sqrt(30^2+40^2)
        self.assertAlmostEqual(ch[2], 50.0)         # C 到 B 距离
        self.assertTrue(all(c >= 0 for c in ch))

    def test_origin_first(self):
        from core.model import TerrainInfo
        secs, infos = [], []
        for name, px, py, dz in [("A", 0.0, 0.0, 100.0),
                                 ("B", 30.0, 40.0, 95.0)]:
            secs.append(Section(name=name, x=[px], y=[py], s=[0.0], z=[dz],
                                params=SectionParams(name=name)))
            infos.append(TerrainInfo(dmin=dz, dmin_idx=0))
        ch = compute_chainage(secs, infos, origin="first")
        self.assertAlmostEqual(ch[0], 0.0)
        self.assertAlmostEqual(ch[1], 50.0)


class TestLossCoefficients(unittest.TestCase):
    """局部损失系数（收缩 / 扩张）的覆盖机制。

    两条容易搞错的语义，这里各钉一条：
    1. 系数存在**上游断面**、作用于「本断面 → 下游断面」这一跨；
    2. 没写键 = 用线级默认（0.1 / 0.3）。**"留空"与"显式填成默认值"不同**：
       后者会把该断面钉死，将来改默认不再跟随。
    """

    @staticmethod
    def _line(q: float = 300.0) -> ProfileLine:
        """窄(40m) → 宽(120m) → 中(80m) 的矩形渠道，缓流、有明显缩扩。"""
        def rect(name, width, z_bed, y0):
            return Section(
                name=name, x=[0.0, 0.0, width, width], y=[y0] * 4,
                s=[0.0, 0.01, width + 0.01, width + 0.02],
                z=[z_bed + 12.0, z_bed, z_bed, z_bed + 12.0],
                params=SectionParams(name=name, slope=0.001,
                                     roughness=0.03, design_q=q))

        secs = [rect("S1", 40, 100.0, 0.0),
                rect("S2", 120, 99.9, 150.0),
                rect("S3", 80, 99.8, 300.0)]
        return ProfileLine(name="L1", sections=secs,
                           chainage=[0.0, 100.0, 200.0])

    def test_default_coefficients(self):
        """默认就是 HEC-RAS 常用值 0.1 / 0.3，没写键的断面取它。"""
        from core.hydro1d import _loss_coef

        cfg = HydroConfig()
        self.assertEqual(cfg.c_contract, 0.1)
        self.assertEqual(cfg.c_expand, 0.3)
        self.assertEqual(_loss_coef(cfg, "任意断面"), (0.1, 0.3))

    def test_override_reaches_engine(self):
        """覆盖值必须真的改变水面线——只存进配置不算数。"""
        from core.hydro1d import compute_line_profile

        cfg = Config()
        base = dict(regime="subcritical", boundary_kind="normal",
                    boundary_value=float("nan"))
        line = self._line()
        r0, _ = compute_line_profile(line, cfg, HydroConfig(**base))
        r1, _ = compute_line_profile(
            line, cfg, HydroConfig(loss_overrides={"S2": (0.5, 0.3)}, **base))
        ws0 = {r.name: r.ws for r in r0}
        ws1 = {r.name: r.ws for r in r1}
        self.assertGreater(abs(ws1["S2"] - ws0["S2"]), 1e-3,
                           "把 S2 的收缩系数从 0.1 调到 0.5，水位应当有可见变化")

    def test_invalid_override_falls_back(self):
        """NaN / 负数一律回退默认，不让一个脏值把整条线算废。"""
        from core.hydro1d import _loss_coef

        cfg = HydroConfig(loss_overrides={
            "S1": (float("nan"), -1.0),     # 两个都不合法
            "S2": ("x", 0.4),               # 结构不对
        })
        self.assertEqual(_loss_coef(cfg, "S1"), (0.1, 0.3))
        self.assertEqual(_loss_coef(cfg, "S2"), (0.1, 0.3))

    def test_dangling_key_warns(self):
        """断面改名/删除后，残留的键要报出来，否则用户以为设置还在生效。"""
        from core.hydro1d import compute_line_profile

        line = self._line()
        _, warns = compute_line_profile(
            line, Config(),
            HydroConfig(regime="subcritical", boundary_kind="normal",
                        boundary_value=float("nan"),
                        loss_overrides={"GONE": (0.2, 0.4)}))
        self.assertTrue(any("未生效" in w for w in warns), warns)

    def test_project_roundtrip(self):
        """工程文件往返：dict 里的 tuple 会变成 JSON 数组，读回要还原成 tuple。"""
        import tempfile

        line = self._line()
        line.hydro_config = HydroConfig(loss_overrides={"S2": (0.25, 0.45)})
        proj = Project(profile_lines=[line])

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "loss.dmprj")
            project_io.save_project(path, proj, Config())
            back, _, _ = project_io.load_project(path)

        hc = back.profile_lines[0].hydro_config
        self.assertEqual(hc.loss_overrides, {"S2": (0.25, 0.45)})
        # 旧工程没有这两个键时，读出来是默认值
        self.assertEqual(hc.c_contract, 0.1)
        self.assertEqual(hc.c_expand, 0.3)


class TestHydroMaxIter(unittest.TestCase):
    """一维水面线迭代次数：按组可调，默认 40，脏值回退/夹取。"""

    @staticmethod
    def _line() -> ProfileLine:
        def rect(name, width, z_bed, y0):
            return Section(
                name=name, x=[0.0, 0.0, width, width], y=[y0] * 4,
                s=[0.0, 0.01, width + 0.01, width + 0.02],
                z=[z_bed + 12.0, z_bed, z_bed, z_bed + 12.0],
                params=SectionParams(name=name, slope=0.001,
                                     roughness=0.03, design_q=300.0))

        secs = [rect("S1", 40, 100.0, 0.0),
                rect("S2", 120, 99.9, 150.0),
                rect("S3", 80, 99.8, 300.0)]
        return ProfileLine(name="L1", sections=secs,
                           chainage=[0.0, 100.0, 200.0])

    def test_default_and_clamp(self):
        self.assertEqual(HYDRO_MAX_ITER_DEFAULT, 40)
        self.assertEqual(HydroConfig().max_iter, 40)
        self.assertEqual(HYDRO_MAX_ITER_MIN, 5)
        self.assertEqual(HYDRO_MAX_ITER_MAX, 500)
        # 非法值回退默认
        for bad in (None, float("nan"), "abc", [1], float("inf")):
            self.assertEqual(clamp_max_iter(bad), 40, bad)
        # 超范围夹取
        self.assertEqual(clamp_max_iter(0), 5)
        self.assertEqual(clamp_max_iter(-20), 5)
        self.assertEqual(clamp_max_iter(1), 5)
        self.assertEqual(clamp_max_iter(9999), 500)
        # 合法值保留（浮点四舍五入取整）
        self.assertEqual(clamp_max_iter(40), 40)
        self.assertEqual(clamp_max_iter(7.6), 8)
        self.assertEqual(clamp_max_iter("25"), 25)

    def test_max_iter_reaches_engine(self):
        """配置里的迭代次数必须真的传到 SteadyProfile，而不是还停在默认 40。"""
        from unittest.mock import patch

        import raslite
        from core.hydro1d import compute_line_profile

        captured = {}

        class FakeProfile:
            def __init__(self, **kw):
                captured.update(kw)

            def run(self):
                return []

        line = self._line()
        base = dict(regime="subcritical", boundary_kind="normal",
                    boundary_value=float("nan"))
        with patch.object(raslite, "SteadyProfile", FakeProfile):
            compute_line_profile(line, Config(), HydroConfig(max_iter=7, **base))
            self.assertEqual(captured["max_iter"], 7)
            # 脏值 0 在传给引擎前先夹到下限
            compute_line_profile(line, Config(), HydroConfig(max_iter=0, **base))
            self.assertEqual(captured["max_iter"], 5)

    def test_engine_rejects_too_small_max_iter(self):
        from raslite import CrossSection, SteadyProfile

        cs = CrossSection(name="S1", points=[(0.0, 0.0), (10.0, 0.0)],
                          bank_left=0.0, bank_right=10.0, n_main=0.03)
        cs.chainage = 0.0
        self.assertEqual(SteadyProfile([cs], 10.0).max_iter, 40)
        self.assertEqual(SteadyProfile([cs], 10.0, max_iter=80).max_iter, 80)
        with self.assertRaises(ValueError):
            SteadyProfile([cs], 10.0, max_iter=2)
        with self.assertRaises(ValueError):
            SteadyProfile([cs], 10.0, max_iter="abc")

    def test_project_roundtrip_and_old_project_default(self):
        line = self._line()
        line.hydro_config = HydroConfig(loss_overrides={"S2": (0.25, 0.45)},
                                        max_iter=123)
        proj = Project(profile_lines=[line])
        data = project_io.project_to_dict(proj, Config())
        hc_dict = data["profile_lines"][0]["hydro1d"]
        self.assertEqual(hc_dict["max_iter"], 123)

        back, _, _ = project_io.dict_to_project(data)
        hc = back.profile_lines[0].hydro_config
        self.assertEqual(hc.max_iter, 123)
        self.assertEqual(hc.loss_overrides, {"S2": (0.25, 0.45)})

        # 旧工程（没有 max_iter 键）-> 默认 40
        hc_dict.pop("max_iter")
        old, _, _ = project_io.dict_to_project(data)
        self.assertEqual(old.profile_lines[0].hydro_config.max_iter, 40)

        # 手改坏了的工程文件 -> 脏值回退/夹取，不抛异常
        for raw, expect in (("oops", 40), (0, 5), (9999, 500), (None, 40)):
            hc_dict["max_iter"] = raw
            p, _, _ = project_io.dict_to_project(data)
            self.assertEqual(p.profile_lines[0].hydro_config.max_iter, expect, raw)


class TestProfileViewX(unittest.TestCase):
    """纵剖面图横坐标：横断面按「与纵断面的真实交点」排列。

    口径：横断面取 `profile_dist`（沿纵断面、从起点累计的距离），
    河底线取 `prof.dist`，两者同一坐标系才能对齐；
    只要有一个断面缺交点距离（整条线）就退回 `chainage`，绝不混用两套坐标。
    """

    @staticmethod
    def _prof() -> ProfileData:
        return ProfileData(x=[0.0, 100.0, 200.0], y=[0.0, 0.0, 0.0],
                           dist=[0.0, 100.0, 200.0], z=[10.0, 9.0, 8.0],
                           chainage=[200.0, 100.0, 0.0], origin="lowest")

    @staticmethod
    def _sec(name: str):
        return Section(name=name, x=[0.0, 1.0], y=[0.0, 0.0],
                       s=[0.0, 1.0], z=[5.0, 5.0])

    def test_uses_intersection_positions(self):
        from core.chainage import profile_view_x

        line = ProfileLine(name="L", sections=[self._sec("S1"), self._sec("S2")],
                           chainage=[0.0, 67.0], profile=self._prof(),
                           profile_dist=[150.0, 30.0])
        bed_x, sec_x, use_x = profile_view_x(line)
        self.assertTrue(use_x)
        self.assertEqual(bed_x, [0.0, 100.0, 200.0])   # 河底线用 prof.dist
        self.assertEqual(sec_x, [150.0, 30.0])         # 断面用交点距离

    def test_falls_back_without_profile(self):
        from core.chainage import profile_view_x

        line = ProfileLine(name="L", sections=[self._sec("S1"), self._sec("S2")],
                           chainage=[0.0, 67.0])
        bed_x, sec_x, use_x = profile_view_x(line)
        self.assertFalse(use_x)
        self.assertEqual(bed_x, [])
        self.assertEqual(sec_x, [0.0, 67.0])

    def test_falls_back_when_intersection_missing(self):
        """profile_dist 为空 / 含 NaN → 整条线退回桩号，不能一半新一半旧。"""
        from core.chainage import profile_view_x

        for pd in ([], [150.0, float("nan")]):
            line = ProfileLine(
                name="L", sections=[self._sec("S1"), self._sec("S2")],
                chainage=[0.0, 67.0], profile=self._prof(), profile_dist=pd)
            bed_x, sec_x, use_x = profile_view_x(line)
            self.assertFalse(use_x, pd)
            self.assertEqual(bed_x, [200.0, 100.0, 0.0])   # prof.chainage
            self.assertEqual(sec_x, [0.0, 67.0])           # line.chainage


class TestFlowMatch(unittest.TestCase):
    """按地理位置匹配流量：深泓点平面坐标 → 最近点位，超出最大距离不算匹配。"""

    @staticmethod
    def _write_csv(path, rows, encoding):
        import csv
        with open(path, "w", encoding=encoding, newline="") as f:
            csv.writer(f).writerows(rows)

    @staticmethod
    def _line() -> ProfileLine:
        """两个断面，深泓点分别在 (110, 0)、(210, 0)。

        注意 z 的最低点在索引 1，但 `TerrainInfo.dmin_idx` 可以不是它——
        匹配必须用**套用人工覆盖之后**的索引（见 test_thalweg_uses_effective_index）。
        """
        s1 = Section(name="S1", x=[100.0, 110.0, 120.0], y=[0.0, 0.0, 0.0],
                     s=[0.0, 10.0, 20.0], z=[10.0, 5.0, 8.0],
                     params=SectionParams(name="S1", design_q=50.0))
        s2 = Section(name="S2", x=[200.0, 210.0, 220.0], y=[0.0, 0.0, 0.0],
                     s=[0.0, 10.0, 20.0], z=[9.0, 4.0, 7.0],
                     params=SectionParams(name="S2", design_q=50.0))
        return ProfileLine(name="L", sections=[s1, s2], chainage=[0.0, 100.0])

    def test_read_gbk_and_utf8(self):
        """现场表常是 GBK，项目导出是 utf-8-sig，两种都要能读。"""
        import tempfile
        from core.flow_match import read_flow_points

        rows = [["名称", "平面坐标X", "平面坐标Y", "流量"],
                ["p1", "100.5", "200.5", "12.5"],
                ["p2", "110", "210", "30"]]
        with tempfile.TemporaryDirectory() as td:
            for enc in ("gbk", "utf-8-sig"):
                p = os.path.join(td, "pts_" + enc + ".csv")
                self._write_csv(p, rows, enc)
                pts = read_flow_points(p)
                self.assertEqual([x.name for x in pts], ["p1", "p2"])
                self.assertAlmostEqual(pts[0].x, 100.5)
                self.assertAlmostEqual(pts[1].q, 30.0)

    def test_bad_header_rejected(self):
        import tempfile
        from core.flow_match import read_flow_points

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bad.csv")
            self._write_csv(p, [["名字", "X", "Y", "Q"], ["a", "1", "2", "3"]],
                            "utf-8-sig")
            with self.assertRaises(ValueError):
                read_flow_points(p)

    def test_thalweg_uses_effective_index(self):
        from core.flow_match import thalweg_xy

        s1 = self._line().sections[0]
        self.assertEqual(thalweg_xy(s1, TerrainInfo(dmin_idx=2)), (120.0, 0.0))
        # info 缺失时回退到"高程最低的测点"（索引 1）
        self.assertEqual(thalweg_xy(s1, None), (110.0, 0.0))

    def test_nearest_and_max_distance(self):
        from core.flow_match import FlowPoint, match_project

        proj = Project(profile_lines=[self._line()])
        pts = [FlowPoint("A", 115.0, 0.0, 88.0), FlowPoint("B", 215.0, 0.0, 77.0)]
        infos = {"S1": TerrainInfo(dmin_idx=1), "S2": TerrainInfo(dmin_idx=1)}

        rows = match_project(proj, infos, pts, 50.0)
        self.assertEqual([r.point.name for r in rows], ["A", "B"])
        self.assertAlmostEqual(rows[0].dist, 5.0)
        self.assertTrue(rows[0].ok and rows[1].ok)
        self.assertAlmostEqual(rows[0].current_q, 50.0)

        # 阈值收紧到 3 m：两个都判为未匹配，但仍给出最近点与距离
        rows2 = match_project(proj, infos, pts, 3.0)
        self.assertFalse(rows2[0].ok)
        self.assertEqual(rows2[0].point.name, "A")
        self.assertAlmostEqual(rows2[0].dist, 5.0)

    def test_apply_only_given_rows(self):
        """只写调用方给的行（= 用户勾选的行），且只写匹配上的。"""
        from core.flow_match import FlowPoint, apply_matches, match_project

        proj = Project(profile_lines=[self._line()])
        pts = [FlowPoint("A", 115.0, 0.0, 88.0), FlowPoint("B", 215.0, 0.0, 77.0)]
        rows = match_project(proj, {"S1": TerrainInfo(dmin_idx=1),
                                    "S2": TerrainInfo(dmin_idx=1)}, pts, 50.0)

        changed = apply_matches(rows[:1])            # 只勾了第一行
        self.assertEqual(changed, 1)
        self.assertAlmostEqual(proj.profile_lines[0].sections[0].params.design_q, 88.0)
        self.assertAlmostEqual(proj.profile_lines[0].sections[1].params.design_q, 50.0)

        # 未匹配的行即使传进来也不写
        unmatched = match_project(proj, {"S1": TerrainInfo(dmin_idx=1),
                                         "S2": TerrainInfo(dmin_idx=1)}, pts, 3.0)
        self.assertEqual(apply_matches(unmatched), 0)

    def test_detect_swap_by_axis_order(self):
        """工程 x=北、y=东；点位表若写成 X=东、Y=北，应自动判出要交换。"""
        from core.flow_match import FlowPoint, detect_swap

        proj = Project(profile_lines=[self._line()])
        infos = {"S1": TerrainInfo(dmin_idx=1), "S2": TerrainInfo(dmin_idx=1)}
        # 同约定：点位 (X, Y) 直接等于工程 (x, y)
        same = [FlowPoint("A", 110.0, 0.0, 88.0), FlowPoint("B", 210.0, 0.0, 77.0)]
        self.assertFalse(detect_swap(proj, same, infos))

        # 轴序相反：点位写成 (Y, X) —— 交换后才对得上工程的深泓点
        swapped_pts = [FlowPoint("A", 0.0, 110.0, 88.0),
                       FlowPoint("B", 0.0, 210.0, 77.0)]
        self.assertTrue(detect_swap(proj, swapped_pts, infos))

    def test_match_with_swap_xy(self):
        """swap_xy=True 时点位按 (Y, X) 与工程 (x, y) 比较。"""
        from core.flow_match import FlowPoint, match_project

        proj = Project(profile_lines=[self._line()])
        infos = {"S1": TerrainInfo(dmin_idx=1), "S2": TerrainInfo(dmin_idx=1)}
        # 点位表的 X=东(0)，Y=北(110/210)；交换后才对得上深泓点 (110,0)/(210,0)
        pts = [FlowPoint("A", 0.0, 115.0, 88.0), FlowPoint("B", 0.0, 215.0, 77.0)]

        rows_raw = match_project(proj, infos, pts, 50.0, swap_xy=False)
        self.assertTrue(all(not r.ok for r in rows_raw))
        self.assertGreater(rows_raw[0].dist, 100.0)

        rows = match_project(proj, infos, pts, 50.0, swap_xy=True)
        self.assertEqual([r.point.name for r in rows], ["A", "B"])
        self.assertAlmostEqual(rows[0].dist, 5.0)
        self.assertTrue(all(r.ok for r in rows))


class TestBridgeProjection(unittest.TestCase):
    """桥断面投影：保留桥块、中点→深泓点距离、投影到目标断面、解析与持久化。"""

    @staticmethod
    def _target():
        """横断面：沿 y 方向的直线 x=100，深泓点在 (100, 10)。"""
        return Section(name="S1", x=[100.0, 100.0, 100.0], y=[0.0, 10.0, 20.0],
                       s=[0.0, 10.0, 20.0], z=[10.0, 5.0, 9.0],
                       params=SectionParams(name="S1", design_q=50.0))

    @staticmethod
    def _bridge(name="桥1", x=105.0, y=(2.0, 10.0, 18.0)):
        return Section(name=name, x=[x] * len(y), y=list(y),
                       s=[max(v, 0.0) for v in y], z=[11.0, 6.0, 10.0],
                       params=SectionParams(name=name))

    def test_midpoint_is_arc_length_middle(self):
        from core.bridge_match import bridge_midpoint
        # 不等间距点：弧长一半落在 y=10 与 y=20 的中点附近
        b = Section(name="b", x=[0.0, 0.0, 0.0], y=[0.0, 10.0, 30.0],
                    s=[0.0, 10.0, 30.0], z=[1.0, 2.0, 3.0])
        mx, my = bridge_midpoint(b)
        self.assertAlmostEqual(mx, 0.0)
        self.assertAlmostEqual(my, 15.0)          # 总长 30 的一半 = 15

    def test_distance_midpoint_to_thalweg(self):
        from core.bridge_match import bridge_to_section_distance
        d = bridge_to_section_distance(self._bridge(), self._target(),
                                       TerrainInfo(dmin_idx=1))
        self.assertAlmostEqual(d, 5.0)            # (105,10) → (100,10)

    def test_projection_maps_to_target_s_and_keeps_z(self):
        from core.bridge_match import project_bridge
        s_t, z = project_bridge(self._bridge(), self._target())
        self.assertEqual(len(s_t), 3)
        for got, want in zip(s_t, [2.0, 10.0, 18.0]):
            self.assertAlmostEqual(got, want, places=6)
        self.assertEqual(z, [11.0, 6.0, 10.0])    # 高程用桥自己的

    def test_projection_extends_beyond_ends(self):
        """超出断面两端的点沿端段方向延长，不堆在端点。"""
        from core.bridge_match import project_bridge
        b = self._bridge(x=105.0, y=(-5.0, 10.0, 25.0))
        s_t, z = project_bridge(b, self._target())
        self.assertAlmostEqual(s_t[0], -5.0, places=6)
        self.assertAlmostEqual(s_t[2], 25.0, places=6)

    def test_resolve_default_auto_manual(self):
        from core.bridge_match import resolve_projections
        sec = self._target()
        near, far = self._bridge("近桥", x=105.0), self._bridge("远桥", x=200.0)
        line = ProfileLine(name="L", sections=[sec], bridges=[near, far])
        infos = {"S1": TerrainInfo(dmin_idx=1)}
        cfg = Config()                             # bridge_max_dist = 20
        self.assertEqual(cfg.bridge_max_dist, 20.0)

        # 默认不投影
        self.assertEqual(resolve_projections(line, sec, infos, cfg), [])
        # auto：取 ≤20 m 的最近桥
        line.bridge_links = {"S1": "auto"}
        got = resolve_projections(line, sec, infos, cfg)
        self.assertEqual([g[0] for g in got], ["近桥"])
        # auto 阈值收紧到 1 m：无匹配
        cfg.bridge_max_dist = 1.0
        self.assertEqual(resolve_projections(line, sec, infos, cfg), [])
        # 手动指定远桥允许超限
        cfg.bridge_max_dist = 20.0
        line.bridge_links = {"S1": "远桥"}
        got = resolve_projections(line, sec, infos, cfg)
        self.assertEqual([g[0] for g in got], ["远桥"])
        # 指定的桥不存在 → 不画，且 missing_links 能报出来
        line.bridge_links = {"S1": "不存在"}
        self.assertEqual(resolve_projections(line, sec, infos, cfg), [])
        from core.bridge_match import missing_links
        self.assertEqual(missing_links(line), [("S1", "不存在")])

    def test_reader_keeps_bridge_blocks(self):
        from core.reader import Block, blocks_to_sections
        cfg = Config()
        rows = [[101.0, 1.0, 0.0, 10.0], [101.0, 5.0, 4.0, 8.0]]
        blocks = [
            Block(name="桥1", rows=rows, kind="skip",
                  header=["X坐标", "Y坐标", "起点距", "高程"]),
            Block(name="说明", rows=rows, kind="skip",
                  header=["X坐标", "Y坐标", "起点距", "高程"]),
        ]
        parsed = blocks_to_sections(blocks, cfg)
        self.assertEqual([b.name for b in parsed.bridges], ["桥1"])
        self.assertEqual(len(parsed.bridges[0].z), 2)
        # 非桥的非编号块仍然只记名字丢弃
        self.assertEqual(parsed.skipped, ["说明"])

    def test_attach_bridges_assigns_nearest_line(self):
        from core.reader import ParsedBlocks, _attach_bridges
        l1 = ProfileLine(name="L1", sections=[self._target()])
        l2 = ProfileLine(name="L2", sections=[
            Section(name="S9", x=[1000.0, 1000.0], y=[10.0, 20.0],
                    s=[0.0, 10.0], z=[5.0, 6.0])])
        parsed = ParsedBlocks(bridges=[self._bridge("桥1", x=105.0)])
        _attach_bridges([l1, l2], [("f", parsed)])
        self.assertEqual([b.name for b in l1.bridges], ["桥1"])
        self.assertEqual(l2.bridges, [])

    def test_project_io_roundtrip_bridges(self):
        line = ProfileLine(name="L", sections=[self._target()],
                           bridges=[self._bridge("桥1")],
                           bridge_links={"S1": "桥1"})
        proj = Project(profile_lines=[line])
        cfg = Config()
        data = project_io.project_to_dict(proj, cfg)
        back, cfg2, _meta = project_io.dict_to_project(data)
        ln = back.profile_lines[0]
        self.assertEqual([b.name for b in ln.bridges], ["桥1"])
        self.assertEqual(ln.bridges[0].z, [11.0, 6.0, 10.0])
        self.assertEqual(ln.bridge_links, {"S1": "桥1"})
        # 旧工程（无这两个键）读出空
        data2 = project_io.project_to_dict(
            Project(profile_lines=[ProfileLine(name="L",
                                               sections=[self._target()])]), cfg)
        for ld in data2["profile_lines"]:
            ld.pop("bridges", None)
            ld.pop("bridge_links", None)
        old, _c, _m = project_io.dict_to_project(data2)
        self.assertEqual(old.profile_lines[0].bridges, [])
        self.assertEqual(old.profile_lines[0].bridge_links, {})


class TestShowLegendSetting(unittest.TestCase):
    """图例开关：Config 默认开、随工程保存/还原；旧工程缺键按默认开。"""

    def test_default_and_roundtrip(self):
        cfg = Config()
        self.assertTrue(cfg.show_legend)
        cfg.show_legend = False
        proj = Project(profile_lines=[ProfileLine(name="L", sections=[])])
        data = project_io.project_to_dict(proj, cfg)
        self.assertFalse(data["config"]["show_legend"])
        _p, cfg2, _m = project_io.dict_to_project(data)
        self.assertFalse(cfg2.show_legend)
        # 旧工程没有该键 -> 走默认（开）
        data["config"].pop("show_legend", None)
        _p, cfg3, _m = project_io.dict_to_project(data)
        self.assertTrue(cfg3.show_legend)


class TestBridgeMetrics(unittest.TestCase):
    """桥涵附加指标：沟宽/沟深/断面面积/雍水比降/长度/阻水面积比/库容。"""

    def test_single_span_metrics(self):
        ground_s = [0.0, 10.0]
        ground_z = [0.0, 0.0]
        outline = BridgeOutline("B", [(2, 3), (8, 3)], [(1, 5), (9, 5)])
        r = analyze_bridge_outline(ground_s, ground_z, outline,
                                   slope=0.01, thalweg_s=5.0, thalweg_z=0.0)
        self.assertAlmostEqual(r.trench_width, 6.0, places=9)
        self.assertAlmostEqual(r.trench_depth, 5.0, places=9)
        self.assertAlmostEqual(r.section_area, r.s_upper, places=9)
        self.assertAlmostEqual(r.section_area, 40.0, places=9)
        self.assertAlmostEqual(r.slope_j, 0.01, places=12)
        self.assertAlmostEqual(r.backwater_ratio, 0.5, places=12)
        self.assertAlmostEqual(r.backwater_slope, 0.005, places=12)
        expected_l = 5.0 / 0.005 * math.sqrt(1.0 + 0.005 ** 2)
        self.assertAlmostEqual(r.backwater_length, expected_l, places=6)
        self.assertAlmostEqual(r.blockage_ratio, 22.0 / 40.0, places=9)
        self.assertAlmostEqual(r.storage, 40.0 * expected_l / 3.0 / 10000.0,
                               places=9)

    def test_multi_span_width_includes_pier_and_ratio_clamped(self):
        lower = [(1, -1), (1, 4), (3, 4), (3, 0), (4, 0), (4, 4),
                 (6, 4), (6, -1)]
        outline = BridgeOutline("B", lower, [(0, 6), (12, 6)],
                                backwater_ratio=0.2)
        r = analyze_bridge_outline([0.0, 12.0], [0.0, 0.0], outline,
                                   slope=0.02, thalweg_s=2.0, thalweg_z=0.0)
        # 最右孔右边界 6 - 最左孔左边界 1 = 5（含墩宽 1）
        self.assertAlmostEqual(r.trench_width, 5.0, places=9)
        self.assertAlmostEqual(r.trench_depth, 6.0, places=9)
        self.assertAlmostEqual(r.backwater_ratio, 1.0 / 3.0, places=12)
        self.assertAlmostEqual(r.backwater_slope, 0.02 / 3.0, places=12)
        self.assertAlmostEqual(r.blockage_ratio, 56.0 / 72.0, places=9)
        self.assertGreater(r.storage, 0.0)
        # 超上限 / 非法值夹取到 [1/3, 1/2]
        self.assertAlmostEqual(bridge_mod.clamp_backwater_ratio(0.9), 0.5)
        self.assertAlmostEqual(bridge_mod.clamp_backwater_ratio(0.1), 1.0 / 3.0)
        self.assertAlmostEqual(
            bridge_mod.clamp_backwater_ratio(float("nan")), 0.5)
        self.assertAlmostEqual(bridge_mod.clamp_backwater_ratio("bad"), 0.5)

    def test_trench_depth_takes_highest_upper_at_thalweg(self):
        """深泓点 s 处上缘线有多个高度（非单调/回折）时取最高点。"""
        upper = [(0, 4), (8, 4), (8, 6), (4, 6)]
        outline = BridgeOutline("U", [(2, 3), (8, 3)], upper)
        r = analyze_bridge_outline([0.0, 10.0], [0.0, 0.0], outline,
                                   slope=0.01, thalweg_s=4.0, thalweg_z=0.0)
        self.assertAlmostEqual(r.trench_depth, 6.0, places=9)

    def test_manual_thalweg_and_missing_slope(self):
        sec = Section(name="S1",
                      x=[float(i) for i in range(11)], y=[0.0] * 11,
                      s=[float(i) for i in range(11)],
                      z=[5, 4, 3, 2, 1, 0, 1, 2, 3, 4, 5],
                      params=SectionParams(name="S1", slope=0.005,
                                           roughness=0.03, design_q=10.0))
        sec.thalweg_manual = 2          # s=2, z=3（生效深泓点优先手动）
        sec.bridge_outlines = [BridgeOutline("B", [(2, 3), (8, 3)],
                                             [(1, 6), (9, 6)])]
        r = bridge_mod.analyze_outline_for_section(sec, sec.bridge_outlines[0])
        self.assertAlmostEqual(r.trench_depth, 3.0, places=9)
        self.assertAlmostEqual(r.trench_width, 6.0, places=9)
        self.assertAlmostEqual(r.slope_j, 0.005, places=12)
        self.assertAlmostEqual(r.backwater_length,
                               3.0 / 0.0025 * math.sqrt(1 + 0.0025 ** 2),
                               places=4)
        # 比降缺失/非正：雍水比降/长度/库容为 NaN 并告警；比降无关项照算
        sec.params.slope = float("nan")
        r2 = bridge_mod.analyze_outline_for_section(sec, sec.bridge_outlines[0])
        self.assertTrue(math.isnan(r2.backwater_slope))
        self.assertTrue(math.isnan(r2.backwater_length))
        self.assertTrue(math.isnan(r2.storage))
        self.assertAlmostEqual(r2.blockage_ratio, r.blockage_ratio, places=9)
        self.assertTrue(any("断面比降" in w for w in r2.warnings))

    def test_thalweg_outside_upper_range(self):
        outline = BridgeOutline("B", [(2, 3), (8, 3)], [(3, 5), (7, 5)])
        r = analyze_bridge_outline([0.0, 10.0], [0.0, 0.0], outline,
                                   slope=0.01, thalweg_s=1.0, thalweg_z=0.0)
        self.assertTrue(math.isnan(r.trench_depth))
        self.assertTrue(math.isnan(r.backwater_length))
        self.assertTrue(math.isnan(r.storage))
        self.assertAlmostEqual(r.trench_width, 6.0, places=9)
        self.assertTrue(any("深泓点不在上缘线" in w for w in r.warnings))

    def test_ratio_project_roundtrip_and_old_default(self):
        sec = make_compound_section()
        sec.bridge_outlines = [BridgeOutline(
            "B", [(25, 98), (35, 98)], [(24, 100), (36, 100)],
            backwater_ratio=0.4)]
        proj = Project(profile_lines=[ProfileLine("L", sections=[sec])])
        data = project_io.project_to_dict(proj, Config())
        self.assertAlmostEqual(
            data["profile_lines"][0]["sections"][0]["bridge_outlines"][0]
            ["backwater_ratio"], 0.4)
        proj2, _c, _m = project_io.dict_to_project(data)
        self.assertAlmostEqual(
            proj2.profile_lines[0].sections[0].bridge_outlines[0]
            .backwater_ratio, 0.4)
        # 旧工程缺 backwater_ratio -> 默认 0.5
        for sd in data["profile_lines"][0]["sections"]:
            for bo in sd.get("bridge_outlines", []):
                bo.pop("backwater_ratio", None)
        proj3, _c3, _m3 = project_io.dict_to_project(data)
        self.assertAlmostEqual(
            proj3.profile_lines[0].sections[0].bridge_outlines[0]
            .backwater_ratio, 0.5)


class TestShowBridgeOutlinesSetting(unittest.TestCase):
    """隐藏桥涵开关：Config 默认显示、随工程保存/还原；旧工程缺键按默认显示。"""

    def test_default_and_roundtrip(self):
        cfg = Config()
        self.assertTrue(cfg.show_bridge_outlines)
        cfg.show_bridge_outlines = False
        proj = Project(profile_lines=[ProfileLine(name="L", sections=[])])
        data = project_io.project_to_dict(proj, cfg)
        self.assertFalse(data["config"]["show_bridge_outlines"])
        _p, cfg2, _m = project_io.dict_to_project(data)
        self.assertFalse(cfg2.show_bridge_outlines)
        # 旧工程没有该键 -> 走默认（显示）
        data["config"].pop("show_bridge_outlines", None)
        _p, cfg3, _m = project_io.dict_to_project(data)
        self.assertTrue(cfg3.show_bridge_outlines)


class TestBridgeDamExport(unittest.TestCase):
    """「桥坝信息表」CSV：按纵断面线（组）分文件导出，桥涵(A)与坝(B)同表。"""

    def _line(self, line_name="L1", slope=0.02,
              bridge_name="桥涵1", dam_name="坝1"):
        s = [float(i) for i in range(11)]
        sec_name = f"{line_name}-1"
        sec = Section(name=sec_name, x=s, y=[0.0] * 11, s=s, z=[0.0] * 11,
                      params=SectionParams(sec_name, slope, 0.03, 10.0))
        sec.thalweg_manual = 5
        if bridge_name:
            sec.bridge_outlines = [BridgeOutline(
                bridge_name, [(2, 3), (8, 3)], [(1, 5.5), (9, 5.5)])]
        if dam_name:
            sec.dam_outlines = [DamOutline(dam_name, [(2, 6), (8, 6)])]
        return ProfileLine(line_name, [sec])

    def _project(self, slope=0.02):
        return Project(profile_lines=[self._line("L1", slope)])

    def test_csv_header_rows_and_formats(self):
        import csv as _csv
        import tempfile
        line = self._project().profile_lines[0]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "L1桥坝信息表.csv")
            n = exporter.export_bridge_dam_csv(p, line, Config())
            self.assertEqual(n, 2)
            raw = open(p, "rb").read()
            self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))  # UTF-8 BOM
            with open(p, encoding="utf-8-sig", newline="") as f:
                rows = list(_csv.reader(f))
        self.assertEqual(rows[0], [
            "名称", "类型", "沟宽", "沟深", "断面形态", "断面面积",
            "雍水水面比降", "雍水深泓线长度", "阻水面积比", "库容"])
        self.assertEqual(len(rows), 3)
        b, d = rows[1], rows[2]
        self.assertEqual((b[0], b[1], b[4]), ("桥涵1", "A", "E"))
        self.assertEqual((d[0], d[1], d[4]), ("坝1", "B", "E"))
        self.assertEqual(b[2], "6.00")          # 沟宽
        self.assertEqual(b[3], "5.50")          # 沟深
        self.assertEqual(b[5], "44.00")         # 断面面积 = S_上
        self.assertEqual(b[6], "0.01000")       # 雍水水面比降 = 0.5*0.02
        exp_l = 5.5 / 0.01 * math.sqrt(1.0 + 0.01 ** 2)
        self.assertEqual(b[7], f"{exp_l:.2f}")
        self.assertEqual(b[8], "59%")           # 阻水面积比 = 26/44 的整数百分比
        exp_storage = 44.0 * exp_l / 3.0 / 10000.0
        self.assertEqual(b[9], f"{exp_storage:.3f}")   # 库容保留 3 位小数
        # 坝：S_下=0、S_结构=S_上 -> 阻水面积比 100%
        self.assertEqual(d[2], "6.00")
        self.assertEqual(d[3], "6.00")
        self.assertEqual(d[5], "36.00")
        self.assertEqual(d[8], "100%")

    def test_uncomputable_fields_are_blank(self):
        import csv as _csv
        import tempfile
        line = self._project(slope=float("nan")).profile_lines[0]
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "L1桥坝信息表.csv")
            exporter.export_bridge_dam_csv(p, line, Config())
            with open(p, encoding="utf-8-sig", newline="") as f:
                rows = list(_csv.reader(f))
        # 比降缺失：雍水水面比降 / 长度 / 库容写空；沟宽沟深与几何面积照算
        for row in rows[1:]:
            self.assertEqual(row[6], "")
            self.assertEqual(row[7], "")
            self.assertEqual(row[9], "")
            self.assertNotEqual(row[5], "")
        self.assertEqual(rows[1][8], "59%")

    def _opts(self):
        opts = {k: False for k in (
            "inundation", "rating", "endpoint", "endpoint_html",
            "range_raised", "range_design", "disaster", "hydro1d",
            "hydro_range")}
        opts["bridge_dam"] = True
        return opts

    def test_export_all_splits_by_profile_line(self):
        """与其它 CSV 一致：多组时每组一个子目录 <线名>/<线名>桥坝信息表.csv。"""
        import csv as _csv
        import tempfile
        l1 = self._line("L1", bridge_name="桥涵1", dam_name="坝1")
        l2 = self._line("L2", bridge_name="桥涵2", dam_name="坝2")
        proj = Project(profile_lines=[l1, l2])
        results, infos = {}, {}
        for ln in proj.profile_lines:
            sec = ln.sections[0]
            results[sec.name], infos[sec.name] = solve_section(sec, Config())
        with tempfile.TemporaryDirectory() as td:
            written = exporter.export_all(
                proj, results, infos, Config(), out_dir=td,
                options=self._opts())
            self.assertEqual(len(written), 2)
            p1 = os.path.join(td, "L1", "L1桥坝信息表.csv")
            p2 = os.path.join(td, "L2", "L2桥坝信息表.csv")
            self.assertEqual(written, [p1, p2])
            self.assertFalse(os.path.exists(os.path.join(td, "桥坝信息表.csv")))
            with open(p1, encoding="utf-8-sig", newline="") as f:
                rows1 = list(_csv.reader(f))
            with open(p2, encoding="utf-8-sig", newline="") as f:
                rows2 = list(_csv.reader(f))
        self.assertEqual([r[0] for r in rows1[1:]], ["桥涵1", "坝1"])
        self.assertEqual([r[0] for r in rows2[1:]], ["桥涵2", "坝2"])

    def test_export_all_single_line_in_root_with_line_name(self):
        """只有一个组时不建子目录，直接写在导出根目录 <线名>桥坝信息表.csv。"""
        import tempfile
        proj = self._project()
        sec = proj.profile_lines[0].sections[0]
        res, info = solve_section(sec, Config())
        with tempfile.TemporaryDirectory() as td:
            written = exporter.export_all(
                proj, {sec.name: res}, {sec.name: info}, Config(),
                out_dir=td, options=self._opts())
            expected = os.path.join(td, "L1桥坝信息表.csv")
            self.assertEqual(written, [expected])
            self.assertTrue(os.path.isfile(expected))


class TestExporter(unittest.TestCase):

    def test_csv_outputs(self):
        import tempfile
        sec = make_compound_section()
        cfg = Config()
        res, info = solve_section(sec, cfg)

        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "inund.csv")
            exporter.export_inundation_csv(p1, [sec], [res], [info], cfg)
            with open(p1, encoding="utf-8-sig") as f:
                lines = f.read().strip().splitlines()
            self.assertEqual(lines[0], "名称,平面坐标X,平面坐标Y,图标样式")
            self.assertTrue(lines[1].startswith("CS01Z"))
            self.assertTrue(lines[2].startswith("CS01Y"))

            p2 = os.path.join(td, "rating.csv")
            exporter.export_rating_csv(p2, [sec], [res])
            with open(p2, encoding="utf-8-sig") as f:
                txt = f.read()
            self.assertIn("断面=CS01", txt)
            self.assertIn("水位/m,流量/m3/s,面积/m2,湿周,顶宽/m", txt)

            p3 = os.path.join(td, "endpoint.csv")
            exporter.export_endpoint_csv(p3, [sec], [res])
            with open(p3, encoding="utf-8-sig") as f:
                lines = f.read().strip().splitlines()
            self.assertEqual(lines[0], "名称,平面坐标[X + Y],百年一遇水位（m）")
            # 默认导出坐标系 = 测量坐标系，X/Y 就是内部的 x/y（x 是北），故不换
            self.assertIn('"500.000,100.000;565.000,165.000"', lines[1])

    def test_endpoint_html_csv(self):
        """带预览版：表头固定、前两列与普通版逐字一致、Comment 是单行 HTML。

        三条断言各自对应一个真实踩点：
        - 前两列必须与 `export_endpoint_csv` 完全一致（同名同格式），下游才能互换；
        - HTML 必须**单行**，否则按逗号切分的下游工具会被单元格里的换行带偏；
        - HTML 里**不能出现 `//`**，压成一行后它会把后面整段脚本注释掉。
        """
        import csv as _csv
        import tempfile

        sec = make_compound_section()
        cfg = Config()
        res, info = solve_section(sec, cfg)

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "endpoint_html.csv")
            exporter.export_endpoint_html_csv(p, [sec], [res], [info], cfg)
            with open(p, encoding="utf-8-sig", newline="") as f:
                rows = list(_csv.reader(f))

        self.assertEqual(rows[0], ["名称", "平面坐标[X + Y]", "Comment"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][0], "CS01")
        self.assertEqual(rows[1][1], "500.000,100.000;565.000,165.000")

        doc = rows[1][2]
        self.assertTrue(doc.startswith("<!doctype html>"))
        self.assertNotIn("\n", doc)
        self.assertNotIn("//", doc)
        self.assertIn("CS01", doc)
        self.assertIn("var S=[0", doc)                       # 几何已注入
        self.assertIn(str(round(res.design_level, 6)), doc)  # 设计水位取自结果

    def test_section_html_zone_bands_no_overshoot(self):
        """分区色带右端必须是 `stop - 1`，不能把开区间上界当节点下标用。

        `_build_zones` 生成的是「共享边界点」写法：
            [(0, left+1), (left, right+1), (right, n)]
        即分区覆盖的**节点**是 0..left / left..right / right..n-1。
        以 TYSQ1-1 实测的 [(0,3),(2,7),(6,10)]、n=10 为例，正确色带是
            0..2 / 2..6 / 6..9
        曾经直接写 `s[stop]`，每条色带右移一段，相邻色带叠出深色。
        """
        from core.model import TerrainInfo
        from core.section_html import _norm_zones

        info = TerrainInfo()
        info.zones = [(0, 3), (2, 7), (6, 10)]
        bands, bounds = _norm_zones(info, 10)
        self.assertEqual(bands, [[0, 2], [2, 6], [6, 9]])
        self.assertEqual(bounds, [2, 6])

        # 无分区信息时退化成整断面一条带
        empty, no_bounds = _norm_zones(TerrainInfo(), 10)
        self.assertEqual(empty, [[0, 9]])
        self.assertEqual(no_bounds, [])

    def test_section_html_tick_labels_keep_trailing_zeros(self):
        """回归：整数刻度文本不能把末尾的 0 去掉（10 -> 1、750 -> 75）。

        以前 `_tick_labels` 对 nd == 0 也做 `rstrip("0")`，导致横断面预览图
        坐标轴整数刻度的数字缺 0；只有带小数位时才允许去尾零。
        """
        from core.section_html import _tick_labels

        # nd == 0：尾零必须保留
        got = _tick_labels([0.0, 10.0, 20.0, 100.0, 750.0, 1000.0], 10.0)
        self.assertEqual([t for _, t in got],
                         ["0", "10", "20", "100", "750", "1000"])
        self.assertEqual(_tick_labels([100.0, 200.0], 5.0)[0][1], "100")
        self.assertEqual(_tick_labels([0.0, 1.0, 2.0], 1.0),
                         [[0.0, "0"], [1.0, "1"], [2.0, "2"]])
        # nd == 1：去掉多余小数零，但整数尾零保留
        self.assertEqual([t for _, t in _tick_labels([750.0, 750.5, 10.0], 0.5)],
                         ["750", "750.5", "10"])
        # nd == 2
        self.assertEqual([t for _, t in _tick_labels([10.0, 10.25, 0.1], 0.05)],
                         ["10", "10.25", "0.1"])
        # 值本身仍为数值（供 JS 定位用），只有文本被格式化
        self.assertEqual(got[1][0], 10.0)

    def test_export_default_is_survey_system(self):
        """默认导出坐标系 = 测量坐标系：X 写 sec.x（北）、Y 写 sec.y（东）。

        内部恒为测量坐标系，所以这一档是"原样写出"；`math` 档才交换。
        三个写坐标的入口都要钉住——改错了不会报错，只会让坐标悄悄镜像。
        """
        import tempfile
        sec = make_compound_section()
        cfg = Config()                     # 默认 export_coord_system = "survey"
        self.assertEqual(cfg.export_coord_system, "survey")
        res, info = solve_section(sec, cfg)
        self.assertNotEqual(sec.x[0], sec.y[0])   # 前提：两轴数值可区分

        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "inund.csv")
            exporter.export_inundation_csv(p1, [sec], [res], [info], cfg)
            rows = open(p1, encoding="utf-8-sig").read().strip().splitlines()
            self.assertEqual(rows[0].split(",")[1:3],
                             ["平面坐标X", "平面坐标Y"])

            i_d = info.disaster_idx
            dis = [r for r in rows if "成灾水位" in r]
            if dis:
                got = dis[0].split(",")
                self.assertAlmostEqual(float(got[1]), sec.x[i_d], places=6)
                self.assertAlmostEqual(float(got[2]), sec.y[i_d], places=6)

            zrow = [r for r in rows if r.startswith(f"{sec.name}Z")]
            if zrow and res.left_point is not None:
                got = zrow[0].split(",")
                self.assertAlmostEqual(float(got[1]), res.left_point[0], places=6)
                self.assertAlmostEqual(float(got[2]), res.left_point[1], places=6)

            p3 = os.path.join(td, "endpoint.csv")
            exporter.export_endpoint_csv(p3, [sec], [res],
                                         coord_system=cfg.export_coord_system)
            pair = open(p3, encoding="utf-8-sig").read().strip().splitlines()[1].split('"')[1]
            for chunk, (px, py) in zip(pair.split(";"), ((sec.x[0], sec.y[0]),
                                                         (sec.x[-1], sec.y[-1]))):
                self.assertAlmostEqual(float(chunk.split(",")[0]), px, places=3)
                self.assertAlmostEqual(float(chunk.split(",")[1]), py, places=3)

    def test_csv_has_utf8_bom(self):
        """回归：中文 Windows 的 Excel 按 ANSI(GBK) 解 CSV，无 BOM 就全乱码。

        必须以 EF BB BF 开头，Excel/WPS 才会按 UTF-8 解码。
        这条一旦被改回 "utf-8" 会立刻报错——这是用户实际踩过的坑。
        """
        import tempfile
        sec = make_compound_section()
        cfg = Config()
        res, info = solve_section(sec, cfg)
        self.assertEqual(cfg.csv_encoding, "utf-8-sig")   # 默认值本身也是断言点

        with tempfile.TemporaryDirectory() as td:
            for fn, call in (
                ("a.csv", lambda p: exporter.export_inundation_csv(
                    p, [sec], [res], [info], cfg)),
                ("b.csv", lambda p: exporter.export_rating_csv(
                    p, [sec], [res], cfg.csv_encoding)),
                ("c.csv", lambda p: exporter.export_endpoint_csv(
                    p, [sec], [res], cfg.csv_encoding)),
            ):
                p = os.path.join(td, fn)
                call(p)
                with open(p, "rb") as f:
                    head = f.read(3)
                self.assertEqual(head, b"\xef\xbb\xbf",
                                 f"{fn} 缺少 UTF-8 BOM，Excel 打开会乱码")

                # 模拟 Excel：按 GBK 解读无 BOM 文件得到的正是乱码形态，
                # 有了 BOM 则应能按 UTF-8 正确还原中文
                with open(p, encoding="utf-8-sig") as f:
                    txt = f.read()
                self.assertNotIn("\ufffd", txt)
                self.assertTrue(any(ch in txt for ch in "名称断面水位"),
                                f"{fn} 未还原出中文")

    def test_csv_gbk_option(self):
        """切换到 GBK 时不应写 BOM，且中文可按 GBK 正确解码。"""
        import tempfile
        sec = make_compound_section()
        cfg = Config(csv_encoding="gbk")
        res, info = solve_section(sec, cfg)

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "gbk.csv")
            exporter.export_inundation_csv(p, [sec], [res], [info], cfg)
            with open(p, "rb") as f:
                raw = f.read()
            self.assertNotEqual(raw[:3], b"\xef\xbb\xbf")
            self.assertIn("名称", raw.decode("gbk"))

    def test_range_csv_design_vs_raised(self):
        """设计水位(Hs)与设计水位加高(Hs1)是两套淹没交点。

        关键不变量：加高幅度为 0 时 Hs1 == Hs，两套交点必须完全重合。
        这条能兜住"导出时拿错了水位口径"。
        """
        import tempfile
        sec = make_compound_section()
        cfg = Config()
        res, info = solve_section(sec, cfg)

        self.assertIsNotNone(res.left_point_hs)
        self.assertIsNotNone(res.right_point_hs)
        # 默认加高 1 m：水位更高 -> 交点更靠岸，必然与 Hs 的不同
        self.assertNotEqual(res.left_point, res.left_point_hs)
        self.assertNotEqual(res.right_point, res.right_point_hs)

        with tempfile.TemporaryDirectory() as td:
            p_raise = os.path.join(td, "raised.csv")
            exporter.export_range_csv(p_raise, [sec], [res], cfg, raised=True)
            p_design = os.path.join(td, "design.csv")
            exporter.export_range_csv(p_design, [sec], [res], cfg, raised=False)
            with open(p_raise, encoding="utf-8-sig") as f:
                r_rows = f.read().strip().splitlines()
            with open(p_design, encoding="utf-8-sig") as f:
                d_rows = f.read().strip().splitlines()

            head = "名称,平面坐标X,平面坐标Y,图标样式"
            self.assertEqual(r_rows[0], head)
            self.assertEqual(d_rows[0], head)
            # 只有 Z/Y 两行，不含成灾水位
            self.assertEqual(len(r_rows), 3)
            self.assertEqual(len(d_rows), 3)
            self.assertTrue(r_rows[1].startswith("CS01Z"))
            self.assertTrue(r_rows[2].startswith("CS01Y"))
            self.assertNotIn("成灾", "".join(r_rows))
            self.assertNotIn("成灾", "".join(d_rows))

        # 加高幅度 0 -> Hs1 == Hs，两套交点重合
        cfg0 = Config(raise_level=0.0)
        res0, _ = solve_section(sec, cfg0)
        self.assertAlmostEqual(res0.design_level_plus, res0.design_level)
        self.assertAlmostEqual(res0.left_point[0], res0.left_point_hs[0], places=9)
        self.assertAlmostEqual(res0.left_point[1], res0.left_point_hs[1], places=9)
        self.assertAlmostEqual(res0.right_point[0], res0.right_point_hs[0], places=9)
        self.assertAlmostEqual(res0.right_point[1], res0.right_point_hs[1], places=9)

    def test_disaster_csv_uses_own_section_index(self):
        """回归：成灾坐标必须取**本断面**的 disaster_idx。

        旧实现遍历全部 infos 取最后一个满足边界条件的，索引会串到别的断面，
        同一条线上各断面点数相近时几乎每个都错；单断面测试恰好掩盖了它。
        """
        import tempfile
        z = [105.0, 101.0, 100.0, 101.0, 105.0]
        s = [0.0, 1.0, 2.0, 3.0, 4.0]
        sec_a = Section(name="A", x=[0.0, 1.0, 2.0, 3.0, 4.0],
                        y=[0.0, 1.0, 2.0, 3.0, 4.0], s=s, z=z,
                        params=SectionParams(name="A"))
        sec_b = Section(name="B", x=[100.0, 101.0, 102.0, 103.0, 104.0],
                        y=[200.0, 201.0, 202.0, 203.0, 204.0], s=s, z=z,
                        params=SectionParams(name="B"))
        # 两个断面的成灾索引故意不同（1 与 3）
        info_a = TerrainInfo(disaster_idx=1, disaster_level=101.0)
        info_b = TerrainInfo(disaster_idx=3, disaster_level=101.0)

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "disaster.csv")
            exporter.export_disaster_csv(p, [sec_a, sec_b],
                                         [SectionResult(), SectionResult()],
                                         [info_a, info_b], Config())
            with open(p, encoding="utf-8-sig") as f:
                rows = f.read().strip().splitlines()

        self.assertEqual(rows[0], "名称,平面坐标X,平面坐标Y,图标样式")
        self.assertEqual(len(rows), 3)
        # A 用 idx=1 -> x=1,y=1（两者相等，看不出列序）
        # B 用 idx=3 -> x=103（北）,y=203（东）；默认测量坐标系下直接写 x,y
        self.assertTrue(rows[1].startswith("A成灾水位"))
        self.assertIn("1.000000,1.000000", rows[1])
        self.assertTrue(rows[2].startswith("B成灾水位"))
        self.assertIn("103.000000,203.000000", rows[2])

    def test_export_all_writes_six_files(self):
        """每条纵断面线现在输出 6 个文件（原 3 个 + 新增 3 个）。

        成灾水位开关关掉时少 1 个。
        """
        import tempfile
        sec = make_compound_section()
        cfg = Config()
        res, info = solve_section(sec, cfg)
        line = ProfileLine(name="L1", sections=[sec])
        proj = Project(profile_lines=[line])

        with tempfile.TemporaryDirectory() as td:
            written = exporter.export_all(proj, {sec.name: res}, {sec.name: info},
                                          cfg, td)
            names = sorted(os.path.basename(p) for p in written)
            self.assertEqual(len(names), 6)
            self.assertIn("L1设计水位加高淹没范围坐标.csv", names)
            self.assertIn("L1设计水位淹没范围坐标.csv", names)
            self.assertIn("L1成灾水位坐标.csv", names)
            self.assertIn("L1水位流量关系曲线.csv", names)

            cfg2 = Config(output_disaster_level=False)
            written2 = exporter.export_all(proj, {sec.name: res}, {sec.name: info},
                                           cfg2, os.path.join(td, "n2"))
            names2 = sorted(os.path.basename(p) for p in written2)
            self.assertEqual(len(names2), 5)
            self.assertNotIn("L1成灾水位坐标.csv", names2)


def make_raw_two_blocks() -> list[list]:
    """模拟真实表结构：块与块紧贴、无空行。

    行1 断面编号|secB-1   行2 列头   行3-4 数据
    行5 断面编号|secB-2   行6 列头   行7-8 数据
    """
    return [
        ["断面编号", "secB-1"],
        ["X坐标", "Y坐标", "起点距", "高程"],
        ["1", "2", "0", "10"],
        ["1", "2", "1", "9"],
        ["断面编号", "secB-2"],
        ["X坐标", "Y坐标", "起点距", "高程"],
        ["1", "2", "0", "8"],
        ["1", "2", "1", "7"],
    ]


class TestBlockSplit(unittest.TestCase):
    """切块 + 分类（Q11 非编号块排除，D9 末测点开关）"""

    def test_classify(self):
        cfg = Config()
        self.assertEqual(classify("secB-1", cfg), "cross")
        self.assertEqual(classify("secC-12", cfg), "cross")
        self.assertEqual(classify("纵断面", cfg), "profile")
        self.assertEqual(classify("桥", cfg), "skip")

    def test_classify_numbered_profile_blocks(self):
        """带编号的纵剖面块也要认出来（sample_a有 纵断面1/2/3）。

        曾用精确相等匹配，导致这些块被当成"非编号块"排除，
        整个文件的横断面都找不到归属的纵断面。
        """
        cfg = Config()
        self.assertEqual(classify("纵断面1", cfg), "profile")
        self.assertEqual(classify("纵断面2", cfg), "profile")
        self.assertEqual(classify("纵断面12", cfg), "profile")
        self.assertEqual(classify("纵断面数据", cfg), "profile")

    def test_classify_bridge_with_number_still_skipped(self):
        """桥1/桥2 仍按 Q11 排除（不符合「前缀-序号」的横断面命名）"""
        cfg = Config()
        self.assertEqual(classify("桥1", cfg), "skip")
        self.assertEqual(classify("桥", cfg), "skip")

    def test_keep_all_points_by_default(self):
        cfg = Config()                       # compat_drop_last_point 默认 False
        blocks = split_blocks(make_raw_two_blocks(), cfg)
        self.assertEqual([b.name for b in blocks], ["secB-1", "secB-2"])
        self.assertEqual([len(b.rows) for b in blocks], [2, 2])

    def test_compat_drop_last_point(self):
        """D9：打开开关后应与 MATLAB 一致——非末尾块少一行，末尾块完整"""
        cfg = Config(compat_drop_last_point=True)
        blocks = split_blocks(make_raw_two_blocks(), cfg)
        self.assertEqual([len(b.rows) for b in blocks], [1, 2])

    def test_non_numbered_excluded(self):
        """非编号块：「桥」保留为桥断面（投影用）；其余非编号块照旧排除；「纵断面」转剖面。"""
        raw = make_raw_two_blocks() + [
            ["断面编号", "桥"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["1", "2", "0", "5"],
            ["1", "2", "1", "4"],
            ["断面编号", "说明"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["1", "2", "0", "5"],
            ["1", "2", "1", "4"],
            ["断面编号", "纵断面"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["1", "2", "0", "100"],
            ["1", "2", "50", "95"],
            ["1", "2", "90", "90"],
        ]
        cfg = Config()
        blocks = split_blocks(raw, cfg)
        parsed = blocks_to_sections(blocks, cfg)

        self.assertEqual([s.name for s in parsed.sections], ["secB-1", "secB-2"])
        self.assertEqual(parsed.skipped, ["说明"])
        self.assertEqual([b.name for b in parsed.bridges], ["桥"])
        self.assertEqual(parsed.bridges[0].z, [5.0, 4.0])
        self.assertEqual(len(parsed.profiles), 1)
        self.assertEqual(parsed.profiles[0].dist, [0.0, 50.0, 90.0])
        self.assertEqual(parsed.profiles[0].z, [100.0, 95.0, 90.0])

    def test_first_col_is_north_maps_x_to_col1(self):
        """first_col_is_north=True -> x 取第 1 列（北）、y 取第 2 列（东）。"""
        cfg = Config(first_col_is_north=True)
        secs = blocks_to_sections(split_blocks(make_raw_two_blocks(), cfg), cfg).sections
        self.assertEqual(secs[0].x, [1.0, 1.0])
        self.assertEqual(secs[0].y, [2.0, 2.0])

    def test_first_col_is_east_maps_x_to_col2(self):
        """first_col_is_north=False -> x 仍取**北**那列（此时在北在第 2 列）。"""
        cfg = Config(first_col_is_north=False)
        secs = blocks_to_sections(split_blocks(make_raw_two_blocks(), cfg), cfg).sections
        self.assertEqual(secs[0].x, [2.0, 2.0])
        self.assertEqual(secs[0].y, [1.0, 1.0])

    def test_multiple_profile_blocks_preserved(self):
        """一个文件含多个「纵断面」块时，全部保留（曾经只留最后一个）。

        真实情况：sample_a.xlsx 有 3 个纵断面块、sample_e 有 2 个。
        """
        raw = [
            ["断面编号", "纵断面"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["0", "0", "0", "100"],
            ["0", "0", "50", "95"],
            ["断面编号", "A-1"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["0", "0", "0", "10"],
            ["0", "0", "1", "9"],
            ["断面编号", "纵断面"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["0", "0", "0", "200"],
            ["0", "0", "30", "190"],
            ["断面编号", "A-2"],
            ["X坐标", "Y坐标", "起点距", "高程"],
            ["0", "0", "0", "20"],
            ["0", "0", "1", "19"],
        ]
        cfg = Config()
        parsed = blocks_to_sections(split_blocks(raw, cfg), cfg)
        self.assertEqual(len(parsed.profiles), 2)
        self.assertEqual(parsed.profiles[0].z, [100.0, 95.0])
        self.assertEqual(parsed.profiles[1].z, [200.0, 190.0])
        self.assertEqual([s.name for s in parsed.sections], ["A-1", "A-2"])
        # 顺序信息：纵断面0, 断面A-1, 纵断面1, 断面A-2
        self.assertEqual(parsed.seq,
                         [("profile", 0), ("cross", 0), ("profile", 1), ("cross", 1)])

    def test_build_lines_multi_profile_spatial(self):
        """一个文件含 2 条纵断面线时，按相交关系把横断面分给各自那条。

        模拟 sample_a.xlsx：一个文件里 3 个「纵断面」块、11 个横断面。
        """
        from core.reader import _build_lines, ParsedBlocks
        from core.model import ProfileData

        # 纵断面 A 在 y=0，纵断面 B 在 y=100，都是沿 x 的水平线
        pA = ProfileData(x=[0.0, 100.0], y=[0.0, 0.0],
                         dist=[0.0, 100.0], z=[50.0, 45.0])
        pB = ProfileData(x=[0.0, 100.0], y=[100.0, 100.0],
                         dist=[0.0, 100.0], z=[60.0, 55.0])

        def mk(name, y0):
            return Section(name=name, x=[10.0, 10.0], y=[y0 - 5, y0 + 5],
                           s=[0.0, 10.0], z=[0.0, 0.0],
                           params=SectionParams(name=name))

        secs = [mk("secA-1", 0.0), mk("secA-2", 0.0), mk("secA-3", 100.0)]
        parsed = ParsedBlocks(sections=secs, profiles=[pA, pB],
                              seq=[("profile", 0), ("cross", 0), ("cross", 1),
                                   ("profile", 1), ("cross", 2)])
        cfg = Config()
        warnings: list[str] = []
        lines = _build_lines([("sample_a", parsed)], cfg, warnings)

        self.assertEqual(len(lines), 2)
        by_members = {tuple(s.name for s in ln.sections) for ln in lines}
        self.assertIn(("secA-1", "secA-2"), by_members)
        self.assertIn(("secA-3",), by_members)
        # 两条线同名 -> 加 -段N
        self.assertEqual(sorted(ln.name for ln in lines), ["secA-段1", "secA-段2"])

    def test_duplicate_line_names_get_segment_suffix(self):
        """同名纵断面线加 -段N 后缀，避免下拉框里分不清"""
        out = _dedupe_names(["secA", "secB", "secA", "secA"])
        self.assertEqual(out, ["secA-段1", "secB", "secA-段2", "secA-段3"])


class TestDedupeSectionNames(unittest.TestCase):
    """重名横断面必须在分组前自动改名（`reader._dedupe_section_names`）。

    为什么这事很严重：`MainWindow.results` / `infos` 都是 `{断面名: 结果}`，
    `exporter.export_all` 也一律按名字取。
    两个同名断面会让**后载入的静默覆盖先载入的**——导出 CSV 里两个断面的
    水位/流量来自同一份结果，全程不报错，
    图上还看不出来（两条线各画各的，只是数值同源）。
    纵断面线名早就有 `_dedupe_names`，断面名一直没有，这里补上那一半。

    ⚠ 用"方案 A"：**只在真重名时改名**。不重名的数据一个字符都不动，
      否则会把下游按断面名对账的脚本、以及工程文件里的参数记录全部弄断链。
    """

    @staticmethod
    def _drop_temp_xlsx(folder: str) -> None:
        for fn in os.listdir(folder):
            try:
                os.remove(os.path.join(folder, fn))
            except OSError:
                pass

    def _sheet_src(self, xlsx_path: str, sec_names: list[str]) -> None:
        """写一个最小可解析的 xlsx：一个纵断面块 + 若干同名/异名横断面块。

        列头写成 [X坐标, Y坐标, 起点距, 高程]，让列序判定走量级层而不是歧义层。
        """
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "断面数据"
        ws.append(["断面编号", "纵断面1"])
        ws.append(["X坐标", "Y坐标", "起点距", "高程"])
        ws.append([0.0, 0.0, 0.0, 100.0])
        ws.append([0.0, 0.0, 50.0, 95.0])
        for nm in sec_names:
            ws.append(["断面编号", nm])
            ws.append(["X坐标", "Y坐标", "起点距", "高程"])
            for k, (sx, zz) in enumerate([(0.0, 10.0), (5.0, 9.0), (10.0, 10.0)]):
                ws.append([0.0, float(k * 5), sx, zz])
        wb.save(xlsx_path)

    def test_duplicate_names_across_files_get_file_suffix(self):
        """两个文件各有 `secA-1` -> 都改名并带上来源文件名，params.name 同步。"""
        import tempfile
        from core.reader import load_folder

        folder = tempfile.mkdtemp()
        try:
            self._sheet_src(os.path.join(folder, "a.xlsx"), ["secA-1"])
            self._sheet_src(os.path.join(folder, "b.xlsx"), ["secA-1"])

            proj, warns = load_folder(folder, Config(), param_path=None)
            secs = [s for ln in proj.profile_lines for s in ln.sections]
            names = sorted(s.name for s in secs)

            self.assertEqual(names, ["secA-1@a", "secA-1@b"])
            # params.name 必须跟着改，否则参数面板/导出按旧名找不到，改名反而
            # 制造出"参数丢失"
            self.assertEqual(sorted(s.params.name for s in secs), names)
            # 必须留下告警，不能悄悄改
            self.assertTrue(any("重名" in w for w in warns), warns)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_same_file_duplicate_gets_serial_suffix(self):
        """同一个文件里出现两次 `secA-1` -> 补 `-2` 序号，不能撞成同一个名字。"""
        import tempfile
        from core.reader import load_folder

        folder = tempfile.mkdtemp()
        try:
            self._sheet_src(os.path.join(folder, "a.xlsx"), ["secA-1", "secA-1"])

            proj, _warns = load_folder(folder, Config(), param_path=None)
            names = [s.name for ln in proj.profile_lines for s in ln.sections]

            self.assertEqual(len(names), 2)
            self.assertEqual(len(set(names)), 2, f"改完还有重名：{names}")
            self.assertEqual(sorted(names), ["secA-1@a", "secA-1@a-2"])
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_unique_names_are_untouched(self):
        """不重名的断面**一个字符都不许动**（方案 A 的底线）。

        这是防止"为了修重名顺手把所有名字都加后缀"这种过度修正——
        那会把下游按断面名对账的脚本全部弄断链。
        """
        import tempfile
        from core.reader import load_folder

        folder = tempfile.mkdtemp()
        try:
            self._sheet_src(os.path.join(folder, "a.xlsx"), ["secA-1", "secC-1"])

            proj, warns = load_folder(folder, Config(), param_path=None)
            names = sorted(s.name for ln in proj.profile_lines for s in ln.sections)

            self.assertEqual(names, ["secA-1", "secC-1"])
            self.assertFalse(any("重名" in w for w in warns), warns)
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def test_dedupe_runs_before_grouping(self):
        """改名必须在分组**之前**完成，否则分组/桩号/参数全按错名字办事。"""
        import tempfile
        from core.reader import load_folder

        folder = tempfile.mkdtemp()
        try:
            self._sheet_src(os.path.join(folder, "a.xlsx"), ["secA-1"])
            self._sheet_src(os.path.join(folder, "b.xlsx"), ["secA-1"])

            proj, _warns = load_folder(folder, Config(), param_path=None)
            # 分组后每条线里的断面名都必须是已改好的新名（不含任何裸 secA-1）
            for ln in proj.profile_lines:
                for s in ln.sections:
                    self.assertNotEqual(s.name, "secA-1",
                                        "分组时拿到的还是旧名，说明改名时机错了")
        finally:
            shutil.rmtree(folder, ignore_errors=True)


class TestXYOrder(unittest.TestCase):
    """导入时自动判定 X/Y 列序（列头名 + 数值量级互证）。

    核心事实：**互换前两列 = 平面关于 y=x 镜像**，距离与相交关系全部保持，
    所以判错不影响水位/流量等任何计算结果，只让**导出的平面坐标** x/y 互换。
    判定要解决的就是后者。

    另一条必须记住的：**裸 X / Y 不构成证据**——中国测量惯例 X=北，
    而数学/CAD 习惯 X 常指东，两种文件在文字层面完全一样。
    """

    #: 北坐标 3325293、东坐标 576949（真实数据的量级）
    ROWS_NORTH = [[3325293.71, 576949.407, 0, 745.4],
                  [3325282.846, 576967.079, 20.7, 744.9],
                  [3325272.000, 576980.000, 40.0, 744.1]]
    #: 同一批点，但东坐标在前
    ROWS_EAST = [[r[1], r[0], r[2], r[3]] for r in ROWS_NORTH]

    def _blocks(self, header, rows, nblocks=1, rows2=None):
        raw = []
        for k in range(nblocks):
            fname = f"A-{k + 1}"
            rr = rows if (k == 0 or rows2 is None) else rows2
            raw.append(["断面编号", fname])
            if header:
                raw.append(list(header))
            raw += [list(r) for r in rr]
        return split_blocks(raw, Config())

    def _detect(self, header, rows, **kw):
        return detect_xy_order(self._blocks(header, rows, **kw))

    # ---------------- 层 1：列头名 ----------------

    def test_header_strong_north(self):
        """列头写「北坐标/东坐标」-> 第 1 列是北。"""
        d = self._detect(["北坐标", "东坐标", "起点距", "高程"], self.ROWS_NORTH)
        self.assertTrue(d.first_is_north)
        self.assertTrue(d.confident)
        self.assertFalse(d.conflict)
        self.assertIn("列头", d.source)

    def test_header_strong_east(self):
        """列头写「东坐标/北坐标」-> 第 1 列是东。"""
        d = self._detect(["东坐标", "北坐标", "起点距", "高程"], self.ROWS_EAST)
        self.assertFalse(d.first_is_north)
        self.assertTrue(d.confident)

    def test_bare_xy_is_not_evidence(self):
        """裸 X / Y 不算强信号：东坐标在前、列头仍写 X/Y 时，必须按量级判出东在前。

        这正是用户遇到的情况——"有些 X、Y 坐标本来就是对的，无需颠倒"。
        """
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], self.ROWS_EAST)
        self.assertFalse(d.first_is_north)
        self.assertTrue(d.confident)
        self.assertEqual(d.source, "量级")

    # ---------------- 层 2：数值量级 ----------------

    def test_magnitude_north_first(self):
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], self.ROWS_NORTH)
        self.assertTrue(d.first_is_north)
        self.assertEqual(d.source, "量级")

    def test_magnitude_north_only(self):
        """第 2 列不在任何已知量级区间，只要第 1 列命中北坐标区间即可定论。"""
        rows = [[r[0], 7.5, r[2], r[3]] for r in self.ROWS_NORTH]
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], rows)
        self.assertTrue(d.first_is_north)
        self.assertTrue(d.confident)

    def test_east_with_zone_prefix(self):
        """含带号的东坐标（8 位，如 34500000）单独即可定论为「第 1 列是东」。"""
        rows = [[34500000.0 + i, 3325293.71 + i, i * 5.0, 745.4 - i]
                for i in range(4)]
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], rows)
        self.assertFalse(d.first_is_north)
        self.assertTrue(d.confident)

    def test_east_plain_alone_is_not_enough(self):
        """不含带号的东坐标（约 5.0e5）排他性弱，单独一列不足以定论。"""
        rows = [[500000.0 + i, 7.5, i * 5.0, 745.4 - i] for i in range(4)]
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], rows)
        self.assertFalse(d.confident)
        self.assertIn("无法自动判定", d.note)

    # ---------------- 合并与冲突 ----------------

    def test_magnitude_beats_wrong_header(self):
        """列头与量级矛盾 -> 按量级（硬证据），并标矛盾。"""
        d = self._detect(["东坐标", "北坐标", "起点距", "高程"], self.ROWS_NORTH)
        self.assertTrue(d.first_is_north)         # 数据是北在前
        self.assertEqual(d.source, "量级")
        self.assertTrue(d.conflict)
        self.assertIn("不一致", d.note)

    def test_header_self_contradiction(self):
        """两列列头都指同一边 -> 列头作废，交给量级，并标矛盾。"""
        d = self._detect(["北坐标", "北边", "起点距", "高程"], self.ROWS_NORTH)
        self.assertTrue(d.confident)     # 量级能救回来
        self.assertTrue(d.conflict)

    def test_local_coordinates_undetermined(self):
        """局部/施工坐标：两列都是小数值 -> 判不出来，必须交由用户确认。"""
        rows = [[10.0 + i, 20.0 + i, i * 5.0, 100.0 - i] for i in range(4)]
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], rows)
        self.assertFalse(d.confident)
        self.assertEqual(d.source, "未判定")
        self.assertIn("无法自动判定", d.note)

    def test_blocks_disagree(self):
        """同一个文件内两块列序相反 -> 判不出来且标矛盾，不静默选一个。"""
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], self.ROWS_NORTH,
                         nblocks=2, rows2=self.ROWS_EAST)
        self.assertFalse(d.confident)
        self.assertTrue(d.conflict)

    def test_no_header_row(self):
        """没有列头行时不会误判：reader 按约定跳过标题行下一行，
        剩下的样本不足 -> 报"判不出来"，而不是随便给个结论。"""
        raw = [["断面编号", "A-1"]] + [list(r) for r in self.ROWS_NORTH]
        d = detect_xy_order(split_blocks(raw, Config()))
        self.assertFalse(d.confident)

    # ---------------- 内部坐标系：x 恒为北 ----------------

    def test_undetermined_leaves_it_to_ui(self):
        """判不出来时 first_is_north=None 且 confident=False ——
        界面据此弹窗问用户（这是删掉「计算设置 → 坐标列序」后唯一的人工兜底）。"""
        rows = [[10.0 + i, 20.0 + i, i * 5.0, 100.0 - i] for i in range(4)]
        d = self._detect(["X坐标", "Y坐标", "起点距", "高程"], rows)
        self.assertIsNone(d.first_is_north)
        self.assertFalse(d.confident)

    def test_internal_x_is_always_north(self):
        """**内部一律是测量坐标系**：不管输入前两列谁在前，`x` 都是北、`y` 都是东。

        这条是本次改造的核心契约：读入时按判定结果把"北列"映射到 x。
        """
        for first_is_north, rows in ((True, self.ROWS_NORTH), (False, self.ROWS_EAST)):
            cfg = Config(first_col_is_north=first_is_north)
            secs = blocks_to_sections(
                self._blocks(["X坐标", "Y坐标", "起点距", "高程"], rows), cfg).sections
            north = [r[0] if first_is_north else r[1] for r in rows]
            east = [r[1] if first_is_north else r[0] for r in rows]
            self.assertEqual(secs[0].x, north, f"first_col_is_north={first_is_north}")
            self.assertEqual(secs[0].y, east, f"first_col_is_north={first_is_north}")

    def test_two_input_orders_give_identical_geometry(self):
        """同一批点做成"北在前"与"东在前"两份数据 -> 读进来后 x/y **完全相同**。

        几何量与水力结果因此不可能受影响，这也正是"内部统一坐标系"的意义。
        """
        hdr = ["X坐标", "Y坐标", "起点距", "高程"]
        a = blocks_to_sections(self._blocks(hdr, self.ROWS_NORTH),
                               Config(first_col_is_north=True)).sections[0]
        b = blocks_to_sections(self._blocks(hdr, self.ROWS_EAST),
                               Config(first_col_is_north=False)).sections[0]
        self.assertEqual(a.x, b.x)
        self.assertEqual(a.y, b.y)
        self.assertEqual(a.s, b.s)
        self.assertEqual(a.z, b.z)


class TestExportCoordSystem(unittest.TestCase):
    """导出坐标系：只影响写出去的两列内容，不影响任何计算结果。

    内部恒为测量坐标系（x=北、y=东）；导出按 `cfg.export_coord_system`：
      survey（默认）-> 原样；math -> 交换。
    """

    def test_out_xy_survey_is_identity(self):
        self.assertEqual(exporter.out_xy(500.0, 100.0, "survey"), (500.0, 100.0))
        self.assertEqual(exporter.out_xy(500.0, 100.0), (500.0, 100.0))   # 默认档

    def test_out_xy_math_swaps(self):
        self.assertEqual(exporter.out_xy(500.0, 100.0, "math"), (100.0, 500.0))

    def test_csv_two_columns_follow_setting(self):
        """同一份数据换导出坐标系 -> 只有两列内容互换，行数/名称/图标都不变。"""
        import tempfile
        sec = make_compound_section()
        res, info = solve_section(sec, Config())

        def write(system):
            cfg = Config(export_coord_system=system)
            with tempfile.TemporaryDirectory() as td:
                p = os.path.join(td, "inund.csv")
                exporter.export_inundation_csv(p, [sec], [res], [info], cfg)
                with open(p, encoding="utf-8-sig") as f:
                    return f.read().strip().splitlines()

        survey = write("survey")
        math = write("math")
        self.assertEqual(survey[0], math[0])          # 列名不变
        self.assertEqual(len(survey), len(math))
        for ls, lm in zip(survey[1:], math[1:]):
            a, b = ls.split(","), lm.split(",")
            self.assertEqual(a[0], b[0])              # 名称不变
            self.assertEqual(a[3], b[3])              # 图标样式不变
            self.assertEqual(a[1], b[2])              # X/Y 互换
            self.assertEqual(a[2], b[1])

    def test_endpoint_str_follows_setting(self):
        sec = make_compound_section()
        s = exporter.endpoint_xy_str(sec, "survey")
        m = exporter.endpoint_xy_str(sec, "math")
        # survey: 起点X=sec.x[0], 起点Y=sec.y[0]
        self.assertEqual(s.split(";")[0], f"{sec.x[0]:.3f},{sec.y[0]:.3f}")
        self.assertEqual(m.split(";")[0], f"{sec.y[0]:.3f},{sec.x[0]:.3f}")

    def test_coord_system_keys_are_complete(self):
        """界面文案表的键必须与允许的取值一致（防呆：改名后忘了改界面）。"""
        self.assertEqual(set(exporter.COORD_SYSTEMS), {"survey", "math"})


class TestChainageOrigin(unittest.TestCase):
    """Q10：起始桩号端点可选"""

    def setUp(self):
        self.dist = [0.0, 10.0, 20.0]
        self.z = [100.0, 95.0, 90.0]      # 最低点在末端

    def test_origin_start(self):
        self.assertEqual(rebase_chainage(self.dist, self.z, "start"), [0.0, 10.0, 20.0])

    def test_origin_end(self):
        self.assertEqual(rebase_chainage(self.dist, self.z, "end"), [20.0, 10.0, 0.0])

    def test_origin_lowest(self):
        # 最低点在末端 -> 与 "end" 同向
        self.assertEqual(rebase_chainage(self.dist, self.z, "lowest"), [20.0, 10.0, 0.0])

    def test_origin_lowest_middle(self):
        # 最低点在中间 -> 从该点向两侧递增，恒非负
        z = [100.0, 90.0, 95.0]
        self.assertEqual(rebase_chainage(self.dist, z, "lowest"), [10.0, 0.0, 10.0])

    def test_unknown_origin(self):
        with self.assertRaises(ValueError):
            rebase_chainage(self.dist, self.z, "middle")


def _sec(name, xs, ys):
    """用平面坐标快速造一个断面（s/z 给占位值，本组测试只关心几何相交）"""
    return Section(name=name, x=list(xs), y=list(ys),
                   s=[0.0, float(len(xs) - 1)], z=[0.0] * len(xs),
                   params=SectionParams(name=name))


class TestSpatial(unittest.TestCase):
    """横断面 × 纵断面 相交判定与空间分组"""

    def test_segment_intersection(self):
        self.assertIsNotNone(segment_intersection((0, 0), (10, 0), (5, -1), (5, 1)))
        self.assertIsNone(segment_intersection((0, 0), (10, 0), (0, 5), (10, 5)))  # 平行
        self.assertIsNone(segment_intersection((0, 0), (1, 0), (5, 0), (6, 0)))    # 不重叠

    def test_find_intersection_position(self):
        prof = [(0.0, 0.0), (50.0, 0.0), (100.0, 0.0)]
        sec = [(20.0, -10.0), (20.0, 10.0)]
        r = find_intersection(prof, sec)
        self.assertIsNotNone(r)
        d_along, gap, pt = r
        self.assertAlmostEqual(d_along, 20.0, places=6)
        self.assertAlmostEqual(gap, 0.0, places=9)
        self.assertAlmostEqual(pt[0], 20.0, places=6)

    def test_tolerance_for_near_miss(self):
        prof = [(0.0, 0.0), (100.0, 0.0)]
        sec = [(50.0, 2.0), (50.0, 10.0)]      # 差 2 m 没碰到
        self.assertIsNone(find_intersection(prof, sec, tol=1.0))
        r = find_intersection(prof, sec, tol=3.0)
        self.assertIsNotNone(r)
        self.assertAlmostEqual(r[0], 50.0, places=6)

    def test_assign_by_intersection(self):
        pa = ProfileData(x=[0.0, 50.0, 100.0], y=[0.0, 0.0, 0.0],
                         dist=[0.0, 50.0, 100.0], z=[100.0, 95.0, 90.0])
        pb = ProfileData(x=[0.0, 50.0, 100.0], y=[50.0, 50.0, 50.0],
                         dist=[0.0, 50.0, 100.0], z=[80.0, 75.0, 70.0])
        secs = [
            _sec("A-1", [20, 20], [-10, 10]),      # 交 pa
            _sec("A-2", [70, 70], [-10, 10]),      # 交 pa
            _sec("A-3", [200, 200], [-10, 10]),    # 谁都不交
            _sec("B-1", [30, 30], [40, 60]),       # 交 pb
        ]
        groups, details = assign_by_intersection(secs, [pa, pb], tol=1.0)

        self.assertEqual(groups[0], [0, 1])
        self.assertEqual(groups[1], [3])
        self.assertIsNone(details[2]["profile"])
        self.assertAlmostEqual(details[0]["dist"], 20.0, places=6)
        self.assertAlmostEqual(details[1]["dist"], 70.0, places=6)

    def test_sections_sorted_by_mileage(self):
        """交点里程应能排出沿河顺序"""
        pa = ProfileData(x=[0.0, 50.0, 100.0], y=[0.0, 0.0, 0.0],
                         dist=[0.0, 50.0, 100.0], z=[100.0, 95.0, 90.0],
                         chainage=[100.0, 50.0, 0.0], origin="lowest")
        # 故意乱序给出
        secs = [_sec("A-2", [70, 70], [-10, 10]),
                _sec("A-1", [20, 20], [-10, 10]),
                _sec("A-3", [45, 45], [-10, 10])]
        groups, details = assign_by_intersection(secs, [pa], tol=1.0)
        order = sorted(range(3), key=lambda i: details[i]["dist"])
        self.assertEqual([secs[i].name for i in order], ["A-1", "A-3", "A-2"])

    def test_chainage_at_distance(self):
        pa = ProfileData(x=[0.0, 50.0, 100.0], y=[0.0, 0.0, 0.0],
                         dist=[0.0, 50.0, 100.0], z=[100.0, 95.0, 90.0],
                         chainage=[100.0, 50.0, 0.0], origin="lowest")
        # 累计距离 20 落在 [0,50] 段，桩号从 100 线性降到 50 -> 80
        self.assertAlmostEqual(chainage_at_distance(pa, 20.0), 80.0, places=6)
        self.assertAlmostEqual(chainage_at_distance(pa, 75.0), 25.0, places=6)


class TestParams(unittest.TestCase):
    """Q12：参数手工填写 + 批量修改 + 后期导入合并"""

    def _secs(self):
        return [Section(name=f"CS{i}", x=[0.0, 1.0], y=[0.0, 1.0],
                        s=[0.0, 1.0], z=[10.0, 9.0],
                        params=SectionParams(name=f"CS{i}"))
                for i in range(3)]

    def test_set_one(self):
        secs = self._secs()
        params.set_one(secs[0], slope=0.005, roughness=0.03, design_q=50.0)
        self.assertAlmostEqual(secs[0].params.slope, 0.005)
        self.assertAlmostEqual(secs[0].params.roughness, 0.03)
        self.assertAlmostEqual(secs[0].params.design_q, 50.0)
        self.assertNotAlmostEqual(secs[1].params.slope, 0.005)

    def test_set_one_rejects_unknown(self):
        secs = self._secs()
        with self.assertRaises(KeyError):
            params.set_one(secs[0], bogus=1.0)

    def test_apply_batch(self):
        secs = self._secs()
        n = params.apply_batch(secs, roughness=0.035, slope=0.004)
        self.assertEqual(n, 3)
        for s in secs:
            self.assertAlmostEqual(s.params.roughness, 0.035)
            self.assertAlmostEqual(s.params.slope, 0.004)

    def test_apply_batch_only_missing(self):
        secs = self._secs()
        params.set_one(secs[0], roughness=0.05)          # 已填
        params.apply_batch(secs, roughness=0.03, only_missing=True)
        self.assertAlmostEqual(secs[0].params.roughness, 0.05)   # 不被覆盖
        self.assertAlmostEqual(secs[1].params.roughness, 0.03)   # 被填补

    def test_merge_keeps_override_and_fills_gaps(self):
        base = {"CS0": SectionParams("CS0", slope=0.004, roughness=0.03, design_q=40.0)}
        ov = {"CS0": SectionParams("CS0", slope=float("nan"), roughness=0.045,
                                   design_q=float("nan"))}
        merged = params.merge(base, ov)
        self.assertAlmostEqual(merged["CS0"].roughness, 0.045)   # 覆盖
        self.assertAlmostEqual(merged["CS0"].slope, 0.004)       # 留空则沿用
        self.assertAlmostEqual(merged["CS0"].design_q, 40.0)


class TestParamsCsvRoundtrip(unittest.TestCase):
    """参数 CSV 导出/导入的口径（对应「编辑」菜单下的 导出/导入参数数据）。

    这里不建 Qt 窗口，只锁住**导入导出共用的那套规则**，规则本体在
    `main_window._export_params_csv` / `_import_params_csv` 里。之所以要在
    这里守着，是因为这两条规则踩过一次：
      * 导出列取「主槽优先」而非「统一优先」——否则分区糙率回灌时会被冲掉；
      * 解析失败必须**跳过该字段并保留原值**，不能静默写 NaN。
    """

    def _export_cell(self, p: SectionParams) -> str:
        """复刻导出时「糙率」列的取值：主槽优先，没填才回退统一糙率。"""
        n_main = p.roughness_main
        if n_main is None or n_main != n_main:
            n_main = p.roughness
        return "" if n_main is None or n_main != n_main else f"{n_main:g}"

    def _parse_cell(self, text: str):
        """复刻导入时的单格解析：(值, 是否合法)。空白算「未填」=合法。"""
        s = text.strip()
        if not s:
            return None, True
        try:
            v = float(s)
        except ValueError:
            return None, False
        if v != v or v in (float("inf"), float("-inf")):
            return None, False
        return v, True

    def _apply_row(self, p: SectionParams, n_cell: str, left_cell: str,
                   right_cell: str) -> list:
        """复刻一行的导入：返回非法字段名列表。"""
        bad = []
        left, ok_l = self._parse_cell(left_cell)
        right, ok_r = self._parse_cell(right_cell)
        if not ok_l:
            bad.append("roughness_left")
            left = p.roughness_left
        if not ok_r:
            bad.append("roughness_right")
            right = p.roughness_right

        n_val, ok_n = self._parse_cell(n_cell)
        if not ok_n:
            bad.append("糙率")
            n_val = None

        zoned = left is not None or right is not None
        if n_val is not None:
            if zoned:
                p.roughness_main = n_val
            else:
                p.roughness = n_val
                p.roughness_main = None
        p.roughness_left = left
        p.roughness_right = right
        return bad

    def test_export_uses_main_roughness_not_unified(self):
        """主槽 0.030、统一 0.035 时，导出列必须是 0.030（能原样回灌）。"""
        p = SectionParams("A", roughness=0.035, roughness_main=0.030,
                          roughness_left=0.040, roughness_right=0.045)
        self.assertEqual(self._export_cell(p), "0.03")

    def test_export_falls_back_to_unified_when_no_zone(self):
        """没填主槽糙率时，导出列回退到统一糙率（此时它就是整断面糙率）。"""
        p = SectionParams("B", roughness=0.03, roughness_main=None)
        self.assertEqual(self._export_cell(p), "0.03")

    def test_export_blank_when_both_missing(self):
        p = SectionParams("C", roughness=float("nan"), roughness_main=None)
        self.assertEqual(self._export_cell(p), "")

    def test_zoned_roundtrip_is_lossless(self):
        """分区断面的四个值，往返一轮后必须逐位不变。"""
        p = SectionParams("A", roughness=0.035, roughness_main=0.030,
                          roughness_left=0.040, roughness_right=0.045)
        before = (p.roughness, p.roughness_main, p.roughness_left, p.roughness_right)
        # 导出 -> 回灌
        cell = self._export_cell(p)
        bad = self._apply_row(p, cell, "0.04", "0.045")
        self.assertEqual(bad, [])
        after = (p.roughness, p.roughness_main, p.roughness_left, p.roughness_right)
        self.assertEqual(before, after)

    def test_unzoned_roundtrip_keeps_zone_fields_none(self):
        """整断面断面往返后，三个分区字段应仍为 None（不该被写成数值）。"""
        p = SectionParams("B", roughness=0.03, roughness_main=None,
                          roughness_left=None, roughness_right=None)
        cell = self._export_cell(p)
        self._apply_row(p, cell, "", "")
        self.assertAlmostEqual(p.roughness, 0.03)
        self.assertIsNone(p.roughness_main)
        self.assertIsNone(p.roughness_left)
        self.assertIsNone(p.roughness_right)

    def test_unzoned_import_writes_unified_and_clears_zones(self):
        """左右滩留空 = 整断面模式：糙率列写 roughness，并清掉分区字段。"""
        p = SectionParams("D", roughness=0.03, roughness_main=0.03,
                          roughness_left=0.04, roughness_right=0.045)
        self._apply_row(p, "0.033", "", "")
        self.assertAlmostEqual(p.roughness, 0.033)
        self.assertIsNone(p.roughness_main)
        self.assertIsNone(p.roughness_left)
        self.assertIsNone(p.roughness_right)

    def test_invalid_roughness_is_skipped_not_written_nan(self):
        """糙率格非法 -> 跳过并报出，绝不能写 NaN 或覆盖原值。"""
        p = SectionParams("A", roughness=0.035, roughness_main=0.030,
                          roughness_left=0.040, roughness_right=0.045)
        bad = self._apply_row(p, "0.035。", "0.04", "0.045")
        self.assertIn("糙率", bad)
        self.assertAlmostEqual(p.roughness_main, 0.030)   # 原值保住
        self.assertAlmostEqual(p.roughness, 0.035)
        self.assertFalse(p.roughness_main != p.roughness_main)   # 不是 NaN

    def test_invalid_design_q_reports_and_keeps_old(self):
        """设计流量非法时必须报出来，不能静默写成 NaN。"""
        v, ok = self._parse_cell("120 m3/s")
        self.assertFalse(ok)
        self.assertIsNone(v)

    def test_parse_accepts_common_valid_forms(self):
        for raw, want in [("0.035", 0.035), ("1.2e2", 120.0),
                          ("１２０", 120.0), ("  0.03  ", 0.03)]:
            v, ok = self._parse_cell(raw)
            self.assertTrue(ok, f"{raw!r} 应被接受")
            self.assertAlmostEqual(v, want)

    def test_parse_rejects_nan_inf_literals(self):
        """`float()` 认 nan/inf，但它们不是有效参数，必须按非法处理。"""
        for raw in ["nan", "NaN", "inf", "-inf", "Infinity"]:
            v, ok = self._parse_cell(raw)
            self.assertFalse(ok, f"{raw!r} 应被拒绝")
            self.assertIsNone(v)

    def test_parse_blank_means_unfilled(self):
        for raw in ["", "   "]:
            v, ok = self._parse_cell(raw)
            self.assertTrue(ok)
            self.assertIsNone(v)


class TestParamsRowsHelpers(unittest.TestCase):
    """`params.to_rows` / `missing_params` 的既有契约（原属 TestParams）。"""

    def _secs(self):
        return [Section(name=f"CS{i}", x=[0.0, 1.0], y=[0.0, 1.0],
                        s=[0.0, 1.0], z=[10.0, 9.0],
                        params=SectionParams(name=f"CS{i}"))
                for i in range(3)]

    def test_to_rows_roundtrip(self):
        secs = self._secs()
        params.apply_batch(secs, slope=0.004, roughness=0.03, design_q=40.0)
        rows = params.to_rows(secs)
        d = params.from_rows(rows)
        self.assertEqual(sorted(d), ["CS0", "CS1", "CS2"])
        self.assertAlmostEqual(d["CS1"].roughness, 0.03)

    def test_missing_params_report(self):
        secs = self._secs()
        self.assertEqual(len(params.missing_params(secs)), 3)
        params.apply_batch(secs, slope=0.004, roughness=0.03, design_q=40.0)
        self.assertEqual(params.missing_params(secs), [])

    def test_loaded_folder_can_be_filled_by_defaults(self):
        """回归：导入数据后必须能用默认值把参数填齐，否则一个断面都算不出来。

        `reader.load_folder` 是纯数据层，按设计把糙率/比降/Qs 全留成 NaN——
        填默认值是**回调方**的责任。历史上主窗口 `_load()` 里做过这件事，
        后来新增的「导入 excel 数据…」对话框直接接管了 project、绕过了那段，
        于是导入完参数一片空白、三张图全空，用户看到的就是"导入之后不能算"。
        这里锁死契约：不管从哪条路进来，`load_folder` 的产物都必须能靠
        默认值补齐；补齐后 `missing_params` 必须为空。
        """
        from core.reader import load_folder
        folder = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "samples", "demo_data")
        if not os.path.isdir(folder):
            self.skipTest("没有 samples/demo_data 目录")
        proj, _ = load_folder(folder, Config())
        secs = list(proj.all_sections())
        self.assertGreater(len(secs), 0, "示范数据应至少解析出一个断面")

        # 前提：纯数据层确实把参数留空（这正是"必须有人来填"的原因）
        self.assertTrue(params.missing_params(secs),
                        "load_folder 不该自己填默认参数——那是调用方的事")

        # 契约：仅填补空白，且填完就不该再有缺口
        n = params.apply_batch(secs, only_missing=True,
                               roughness=0.03, slope=0.005, design_q=50.0)
        self.assertGreater(n, 0, "应至少填补一个断面")
        self.assertEqual(params.missing_params(secs), [],
                         "默认值没把参数填齐，导入后仍无法计算")

        # 已填的不能被默认值覆盖（only_missing 的语义）
        first = secs[0]
        params.set_one(first, roughness=0.045)
        params.apply_batch(secs, only_missing=True, roughness=0.03,
                           slope=0.005, design_q=50.0)
        self.assertAlmostEqual(first.params.roughness, 0.045,
                               msg="only_missing 不该覆盖已有取值")


class TestSlope(unittest.TestCase):
    """按纵断面推算平均比降（slope.py）。

    这是新增功能，口径由用户在界面上选（整线共用值 / 全部测点），
    所以测试重点是「两种口径各自算对」以及「二者必须不同」——
    如果哪天有人把它们合并成一个，下面的断言会立刻报错。
    """

    @staticmethod
    def _line(name="L1", dists=(0.0, 100.0, 200.0, 300.0, 400.0),
              zs=(100.0, 95.0, 90.0, 85.0, 80.0)):
        """构造一条纵断面线：直线河底，比降恰为 0.05。"""
        prof = ProfileData(x=[float(d) for d in dists],
                           y=[0.0] * len(dists),
                           dist=[float(d) for d in dists],
                           z=[float(v) for v in zs])
        s1 = Section(name="L1-1", x=[0.0, 1.0], y=[0.0, 0.0],
                     s=[0.0, 1.0], z=[100.0, 99.0],
                     params=SectionParams(name="L1-1"))
        s2 = Section(name="L1-2", x=[0.0, 1.0], y=[0.0, 0.0],
                     s=[0.0, 1.0], z=[90.0, 89.0],
                     params=SectionParams(name="L1-2", slope=0.999))
        ln = ProfileLine(name=name, sections=[s1, s2],
                         chainage=[0.0, 200.0], profile=prof,
                         profile_dist=[0.0, 200.0])
        return Project(profile_lines=[ln])

    # ---------------- 基础件 ----------------

    def test_clip_profile_inserts_endpoints(self):
        prof = self._line().profile_lines[0].profile
        ds, zs = slope.clip_profile(prof, 50.0, 250.0)
        self.assertEqual(ds[0], 50.0)
        self.assertEqual(ds[-1], 250.0)
        self.assertEqual(len(ds), len(zs))
        # 端点按线性插值：直线河底上，高程应为 97.5 / 87.5
        self.assertAlmostEqual(zs[0], 97.5, delta=TOL)
        self.assertAlmostEqual(zs[-1], 87.5, delta=TOL)

    def test_clip_profile_clamps_beyond_range(self):
        prof = self._line().profile_lines[0].profile
        ds, _ = slope.clip_profile(prof, -500.0, 9999.0)
        self.assertEqual((ds[0], ds[-1]), (0.0, 400.0))

    def test_clip_profile_empty_when_degenerate(self):
        prof = self._line().profile_lines[0].profile
        self.assertEqual(slope.clip_profile(prof, 100.0, 100.0), ([], []))

    def test_linear_fit_on_exact_line(self):
        k, r2 = slope.linear_fit([0.0, 1.0, 2.0, 3.0], [10.0, 8.0, 6.0, 4.0])
        self.assertAlmostEqual(k, 2.0, delta=TOL)     # 比降 = 2（取负号后）
        self.assertAlmostEqual(r2, 1.0, delta=TOL)

    def test_linear_fit_flat_returns_nan(self):
        k, r2 = slope.linear_fit([5.0, 5.0, 5.0], [1.0, 2.0, 3.0])
        self.assertTrue(math.isnan(k))
        self.assertTrue(math.isnan(r2))

    # ---------------- 两种口径 ----------------

    def test_straight_profile_both_modes_agree(self):
        """直线河底时两端点法与最小二乘必然一致（0.05）。"""
        prof = self._line().profile_lines[0].profile
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertTrue(est.ok)
        self.assertAlmostEqual(est.length, 400.0, delta=TOL)
        self.assertAlmostEqual(est.drop, 20.0, delta=TOL)
        self.assertAlmostEqual(est.slope_endpoints, 0.05, delta=TOL)
        self.assertAlmostEqual(est.slope_lsq, 0.05, delta=TOL)
        self.assertAlmostEqual(est.r2, 1.0, delta=TOL)

    def test_curved_profile_modes_differ(self):
        """河底带坡折时，两种口径**必须**给出不同结果。

        两端点法只看首末两点 → 0.05；
        最小二乘用全部测点，受中间平台段影响 → 更小。
        这条断言锁住"口径不能合并"，也保证界面上的选择是有意义的。
        """
        prof = self._line(dists=(0.0, 50.0, 100.0, 300.0, 400.0),
                          zs=(100.0, 99.0, 98.0, 90.0, 80.0)).profile_lines[0].profile
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertAlmostEqual(est.slope_endpoints, 0.05, delta=1e-12)
        self.assertAlmostEqual(est.slope_lsq, 0.04779661016949153, delta=1e-12)
        self.assertNotAlmostEqual(est.slope_endpoints, est.slope_lsq, places=4)
        self.assertTrue(0.0 < est.r2 < 1.0)

    # ---------------- 约翰斯通-克罗斯法（默认口径）----------------

    def test_jc_manual_formula(self):
        """手算核对：两段等长、比降 0.05 与 0.10。

        S = [ (100·√0.05 + 100·√0.10) / 200 ]²
          = [ (0.22360680 + 0.31622777) / 2 ]²
          = 0.26991729² = 0.07285534…
        """
        prof = ProfileData(x=[0.0, 100.0, 200.0], y=[0.0] * 3,
                           dist=[0.0, 100.0, 200.0], z=[100.0, 95.0, 85.0])
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertAlmostEqual(est.slope_jc, 0.07285534, delta=1e-8)
        self.assertEqual(est.jc_segments, 2)
        self.assertEqual(est.jc_skipped, 0)
        # 两端点法是 0.075，JC 必须更小
        self.assertAlmostEqual(est.slope_endpoints, 0.075, delta=TOL)
        self.assertLess(est.slope_jc, est.slope_endpoints)

    def test_jc_equals_endpoints_when_uniform(self):
        """各子段比降相同时三口径必须相等（凹加权的等号条件）。"""
        prof = self._line().profile_lines[0].profile        # 直线河底，比降恒 0.05
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertAlmostEqual(est.slope_jc, 0.05, delta=TOL)
        self.assertAlmostEqual(est.slope_jc, est.slope_endpoints, delta=TOL)
        self.assertAlmostEqual(est.slope_jc, est.slope_lsq, delta=TOL)

    def test_jc_le_endpoints_by_jensen(self):
        """√S 是凹函数 → (E√S)² ≤ E[S]，JC 恒 ≤ 两端点法（无倒坡段时）。

        这条锁住加权方式：若有人误改成线性加权 ΣL·S/ΣL，
        结果会恒等于两端点法，`places=6` 的断言立刻报错。
        """
        prof = self._line(dists=(0.0, 50.0, 100.0, 300.0, 400.0),
                          zs=(100.0, 99.0, 98.0, 90.0, 80.0)).profile_lines[0].profile
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertLess(est.slope_jc, est.slope_endpoints)
        self.assertNotAlmostEqual(est.slope_jc, est.slope_endpoints, places=4)
        # 线性加权与两端点法恒等（这是解析结论，不是巧合）
        linear = sum((prof.dist[i + 1] - prof.dist[i])
                     * (prof.z[i] - prof.z[i + 1]) / (prof.dist[i + 1] - prof.dist[i])
                     for i in range(prof.n_points - 1)) / (prof.dist[-1] - prof.dist[0])
        self.assertAlmostEqual(linear, est.slope_endpoints, delta=TOL)

    def test_jc_skips_reverse_segments(self):
        """倒坡段（S ≤ 0）无法开方，必须跳过并计数，且在 message 里说明。"""
        #   段1 下降 10 (S=0.10) → 参与
        #   段2 上升  5 (S=-0.05) → 跳过
        #   段3 下降 10 (S=0.10) → 参与
        prof = ProfileData(x=[0.0, 100.0, 200.0, 300.0], y=[0.0] * 4,
                           dist=[0.0, 100.0, 200.0, 300.0],
                           z=[100.0, 90.0, 95.0, 85.0])
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertEqual(est.jc_segments, 2)
        self.assertEqual(est.jc_skipped, 1)
        self.assertAlmostEqual(est.jc_skipped_len, 100.0, delta=TOL)
        # 剩下两段比降都是 0.10 → JC = 0.10
        self.assertAlmostEqual(est.slope_jc, 0.10, delta=TOL)
        self.assertIn("倒坡", est.message)
        self.assertIn("跳过", est.message)

    def test_jc_all_reverse_is_nan(self):
        """整段都是倒坡时 JC 无解，但其余口径仍可用，且 bad 标记要生效。"""
        prof = self._line(zs=(80.0, 85.0, 90.0, 95.0, 100.0)).profile_lines[0].profile
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertTrue(math.isnan(est.slope_jc))
        self.assertEqual(est.jc_segments, 0)
        self.assertFalse(math.isnan(est.slope_endpoints))

    def test_jc_is_default_mode(self):
        """Q13 确认：默认口径是约翰斯通-克罗斯法，且能写进断面参数。"""
        proj = self._line()
        props, ests = slope.propose_slopes(proj)          # 不传 mode
        self.assertEqual(slope.SLOPE_MODES[0], "jc")
        self.assertAlmostEqual(ests[0].slope("jc"), 0.05, delta=TOL)
        self.assertAlmostEqual(props[0].proposed, 0.05, delta=TOL)
        self.assertEqual(slope.apply_slopes(proj, props), 2)
        for sec in proj.all_sections():
            self.assertAlmostEqual(sec.params.slope, 0.05, delta=TOL)

    def test_mode_selector(self):
        prof = self._line().profile_lines[0].profile
        est = slope.estimate_line_slope(prof)
        self.assertAlmostEqual(est.slope("endpoints"), est.slope_endpoints, delta=TOL)
        self.assertAlmostEqual(est.slope("lsq"), est.slope_lsq, delta=TOL)
        with self.assertRaises(ValueError):
            est.slope("nonsense")

    def test_insufficient_points(self):
        prof = ProfileData(x=[0.0], y=[0.0], dist=[0.0], z=[100.0])
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertFalse(est.ok)
        self.assertTrue(est.message)
        self.assertTrue(math.isnan(est.slope_endpoints))

    def test_reverse_slope_flagged(self):
        """整段上坡（倒比降）要给出提示，而不是悄悄返回负值。"""
        prof = self._line(zs=(80.0, 85.0, 90.0, 95.0, 100.0)).profile_lines[0].profile
        est = slope.estimate_line_slope(prof, line_name="L1")
        self.assertLess(est.slope_endpoints, 0)
        self.assertIn("倒比降", est.message)

    # ---------------- 整线共用一个值 ----------------

    def test_one_value_shared_by_whole_line(self):
        proj = self._line()
        props, ests = slope.propose_slopes(proj, mode="endpoints")
        self.assertEqual(len(props), 2)
        self.assertEqual(len(ests), 1)
        vals = {p.proposed for p in props}
        self.assertEqual(len(vals), 1, "同一条线内所有断面必须共用一个比降")
        self.assertAlmostEqual(vals.pop(), 0.05, delta=TOL)

    def test_proposal_uses_section_span_by_default(self):
        """默认只用最上下游断面之间那段，不含断面范围之外的纵断面延伸段。

        纵剖面刻意做成非线性（首段平、末段陡），这样"限定范围"与"用全长"
        才会算出不同结果，否则测了等于没测。
        """
        prof = ProfileData(x=[0.0, 100.0, 200.0, 300.0, 400.0],
                           y=[0.0] * 5,
                           dist=[0.0, 100.0, 200.0, 300.0, 400.0],
                           z=[110.0, 100.0, 95.0, 90.0, 60.0])

        def _line_with(dists):
            secs = [Section(name=f"L1-{i}", x=[0.0, 1.0], y=[0.0, 0.0],
                            s=[0.0, 1.0], z=[100.0, 99.0],
                            params=SectionParams(name=f"L1-{i}"))
                    for i in range(len(dists))]
            return Project(profile_lines=[ProfileLine(
                name="L1", sections=secs, chainage=[0.0] * len(dists),
                profile=prof, profile_dist=list(dists))])

        # 断面在 100 与 300 → 只用 100~300 段：落差 10、长 200 → 0.05
        _, ests = slope.propose_slopes(_line_with([100.0, 300.0]),
                                       use_full_profile=False)
        self.assertAlmostEqual(ests[0].drop, 10.0, delta=TOL)
        self.assertAlmostEqual(ests[0].length, 200.0, delta=TOL)
        self.assertAlmostEqual(ests[0].slope_endpoints, 0.05, delta=TOL)

        # 用全长 → 110 到 60，落差 50、长 400 → 0.125，必须与上面不同
        _, ests_full = slope.propose_slopes(_line_with([100.0, 300.0]),
                                            use_full_profile=True)
        self.assertAlmostEqual(ests_full[0].length, 400.0, delta=TOL)
        self.assertAlmostEqual(ests_full[0].slope_endpoints, 0.125, delta=TOL)
        self.assertNotAlmostEqual(ests[0].slope_endpoints,
                                  ests_full[0].slope_endpoints, places=4)

    def test_single_section_falls_back_to_full_profile(self):
        """只有 1 个断面时无法限定河段，应回退到整条纵断面而不是报错。"""
        prof = ProfileData(x=[0.0, 400.0], y=[0.0, 0.0],
                           dist=[0.0, 400.0], z=[100.0, 60.0])
        s1 = Section(name="L1-1", x=[0.0, 1.0], y=[0.0, 0.0], s=[0.0, 1.0],
                     z=[100.0, 99.0], params=SectionParams(name="L1-1"))
        proj = Project(profile_lines=[ProfileLine(
            name="L1", sections=[s1], chainage=[0.0],
            profile=prof, profile_dist=[100.0])])
        props, ests = slope.propose_slopes(proj, use_full_profile=False)
        self.assertTrue(ests[0].ok)
        self.assertAlmostEqual(ests[0].length, 400.0, delta=TOL)
        self.assertAlmostEqual(ests[0].slope_endpoints, 0.1, delta=TOL)
        self.assertFalse(props[0].bad)

    def test_line_without_profile_is_flagged(self):
        s1 = Section(name="X-1", x=[0.0, 1.0], y=[0.0, 0.0], s=[0.0, 1.0],
                     z=[10.0, 9.0], params=SectionParams(name="X-1"))
        ln = ProfileLine(name="X", sections=[s1], chainage=[0.0], profile=None)
        proj = Project(profile_lines=[ln])
        props, ests = slope.propose_slopes(proj)
        self.assertFalse(ests[0].ok)
        self.assertTrue(props[0].bad)
        self.assertTrue(math.isnan(props[0].proposed))
        self.assertIn("纵断面", ests[0].message)

    def test_bad_mode_rejected(self):
        with self.assertRaises(ValueError):
            slope.propose_slopes(self._line(), mode="average")

    # ---------------- 应用 ----------------

    def test_apply_writes_to_all(self):
        proj = self._line()
        props, _ = slope.propose_slopes(proj)
        n = slope.apply_slopes(proj, props)
        self.assertEqual(n, 2)
        for sec in proj.all_sections():
            self.assertAlmostEqual(sec.params.slope, 0.05, delta=TOL)

    def test_apply_only_missing_keeps_hand_filled(self):
        proj = self._line()
        props, _ = slope.propose_slopes(proj)
        n = slope.apply_slopes(proj, props, only_missing=True)
        self.assertEqual(n, 1)                       # 只有 L1-1 是空的
        by = {s.name: s.params.slope for s in proj.all_sections()}
        self.assertAlmostEqual(by["L1-1"], 0.05, delta=TOL)
        self.assertEqual(by["L1-2"], 0.999)          # 手填值不动

    def test_apply_skips_bad_proposals(self):
        """倒比降的建议值不能写进参数——sqrt(S) 会算不出流量。"""
        prof = self._line(zs=(80.0, 85.0, 90.0, 95.0, 100.0)).profile_lines[0].profile
        s1 = Section(name="L1-1", x=[0.0, 1.0], y=[0.0, 0.0], s=[0.0, 1.0],
                     z=[100.0, 99.0], params=SectionParams(name="L1-1"))
        ln = ProfileLine(name="L1", sections=[s1], chainage=[0.0],
                         profile=prof, profile_dist=[0.0])
        proj = Project(profile_lines=[ln])
        props, _ = slope.propose_slopes(proj)
        self.assertTrue(props[0].bad)
        self.assertEqual(slope.apply_slopes(proj, props), 0)
        self.assertTrue(math.isnan(proj.profile_lines[0].sections[0].params.slope))


class TestProjectIO(unittest.TestCase):
    """工程文件（.dmprj，单个 JSON 文本）的保存与载入。"""

    @staticmethod
    def _project() -> Project:
        sec1 = Section(
            name="A-1", x=[1.0, 2.0, 3.0], y=[10.0, 11.0, 12.0],
            s=[0.0, 5.0, 10.0], z=[100.0, 95.0, 102.0],
            params=SectionParams(name="A-1", slope=0.012, roughness=0.035,
                                 design_q=48.0, roughness_main=0.030,
                                 roughness_left=None, roughness_right=0.040))
        sec2 = Section(                       # 参数全空 -> 应为 NaN
            name="A-2", x=[1.0, 2.0], y=[10.0, 11.0],
            s=[0.0, 5.0], z=[99.0, 97.0],
            params=SectionParams(name="A-2"))
        prof = ProfileData(x=[0.0, 100.0, 200.0], y=[0.0, 0.0, 0.0],
                           dist=[0.0, 100.0, 200.0], z=[100.0, 96.0, 90.0],
                           chainage=[200.0, 100.0, 0.0], origin="lowest")
        ln = ProfileLine(name="A", sections=[sec1, sec2],
                         chainage=[200.0, 100.0], order_source="spatial",
                         profile=prof, profile_dist=[0.0, 100.0])
        return Project(profile_lines=[ln])

    def test_roundtrip(self):
        import tempfile
        proj = self._project()
        cfg = Config(compound_mode=False, dH=0.25, chainage_origin="end",
                     steep_slope=0.33, turn_slope=0.02,
                     csv_encoding="gbk", intersection_tolerance=2.5)
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.dmprj")
            project_io.save_project(p, proj, cfg,
                                    source={"dir": "D:/x", "files": ["a.xlsx"]})
            proj2, cfg2, meta = project_io.load_project(p)

        # ---- 配置 ----
        self.assertFalse(cfg2.compound_mode)
        self.assertAlmostEqual(cfg2.dH, 0.25, delta=TOL)
        self.assertEqual(cfg2.chainage_origin, "end")
        self.assertAlmostEqual(cfg2.steep_slope, 0.33, delta=TOL)
        self.assertAlmostEqual(cfg2.turn_slope, 0.02, delta=TOL)
        self.assertEqual(cfg2.csv_encoding, "gbk")
        self.assertAlmostEqual(cfg2.intersection_tolerance, 2.5, delta=TOL)

        # ---- 结构 ----
        self.assertEqual(len(proj2.profile_lines), 1)
        ln2 = proj2.profile_lines[0]
        self.assertEqual(ln2.name, "A")
        self.assertEqual(ln2.order_source, "spatial")
        self.assertEqual(ln2.chainage, [200.0, 100.0])
        self.assertEqual(ln2.profile_dist, [0.0, 100.0])
        self.assertEqual([s.name for s in ln2.sections], ["A-1", "A-2"])

        # ---- 纵剖面 ----
        self.assertIsNotNone(ln2.profile)
        self.assertEqual(ln2.profile.dist, [0.0, 100.0, 200.0])
        self.assertEqual(ln2.profile.z, [100.0, 96.0, 90.0])
        self.assertEqual(ln2.profile.origin, "lowest")

        # ---- 几何 ----
        s1 = ln2.sections[0]
        self.assertEqual(s1.x, [1.0, 2.0, 3.0])
        self.assertEqual(s1.z, [100.0, 95.0, 102.0])

        # ---- 参数 ----
        p1 = s1.params
        self.assertAlmostEqual(p1.slope, 0.012, delta=TOL)
        self.assertAlmostEqual(p1.roughness, 0.035, delta=TOL)
        self.assertAlmostEqual(p1.design_q, 48.0, delta=TOL)
        self.assertAlmostEqual(p1.roughness_main, 0.030, delta=TOL)
        self.assertIsNone(p1.roughness_left)
        self.assertAlmostEqual(p1.roughness_right, 0.040, delta=TOL)

        # ---- 元信息 ----
        self.assertEqual(meta["source"]["files"], ["a.xlsx"])
        self.assertTrue(meta["saved_at"])

    def test_nan_survives_and_none_stays_none(self):
        """NaN 必须能往返，且不能与「留空的 None」混为一谈——两者语义不同。

        比降/糙率/设计流量：null 表示「未填写」，读回 NaN
        分区糙率：        null 表示「留空、回退统一糙率」，读回 None
        """
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.dmprj")
            project_io.save_project(p, self._project(), Config())
            proj2, _, _ = project_io.load_project(p)

        p2 = proj2.profile_lines[0].sections[1].params
        self.assertTrue(math.isnan(p2.slope))
        self.assertTrue(math.isnan(p2.roughness))
        self.assertTrue(math.isnan(p2.design_q))
        self.assertIsNone(p2.roughness_main)

        p1 = proj2.profile_lines[0].sections[0].params
        self.assertFalse(math.isnan(p1.slope))
        self.assertIsNone(p1.roughness_left)          # 留空，不是 NaN
        self.assertAlmostEqual(p1.roughness_right, 0.040, delta=TOL)

    def test_file_is_utf8_bom_json(self):
        """文件要带 BOM 的合法 JSON：记事本不乱码，其他工具也能解析。"""
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.dmprj")
            project_io.save_project(p, self._project(), Config())
            with open(p, "rb") as f:
                raw = f.read()
            self.assertEqual(raw[:3], b"\xef\xbb\xbf")
            data = json.loads(raw[3:].decode("utf-8"))
        self.assertEqual(data["format"], project_io.FORMAT_ID)
        self.assertEqual(data["version"], project_io.FORMAT_VERSION)
        self.assertEqual(data["profile_lines"][0]["name"], "A")
        # 不得出现 JSON 规范不认的 NaN/Infinity 字面量，
        # 否则别的工具（乃至别的语言）解析会直接失败
        text = json.dumps(data, ensure_ascii=False)
        for bad in ("NaN", "Infinity", "-Infinity"):
            self.assertNotIn(bad, text)

    def test_reject_wrong_format(self):
        with self.assertRaises(ValueError) as cm:
            project_io.dict_to_project({"format": "something-else"})
        self.assertIn("工程文件", str(cm.exception))

    def test_reject_future_version(self):
        with self.assertRaises(ValueError) as cm:
            project_io.dict_to_project({
                "format": project_io.FORMAT_ID,
                "version": project_io.FORMAT_VERSION + 1})
        self.assertIn("版本", str(cm.exception))

    def test_tolerate_unknown_config_field(self):
        """打开「更新版本写出」的文件时，多出来的设置项不该导致失败。"""
        proj, cfg, _ = project_io.dict_to_project({
            "format": project_io.FORMAT_ID,
            "version": project_io.FORMAT_VERSION,
            "config": {"dH": 0.2, "某个以后才有的设置项": 123},
            "profile_lines": [],
        })
        self.assertAlmostEqual(cfg.dH, 0.2, delta=TOL)
        self.assertEqual(proj.profile_lines, [])
        # 严格模式仍应拒绝未知字段（防止配置文件写歪）
        with self.assertRaises(ValueError):
            Config.from_dict({"不存在": 1})

    def test_raise_config_roundtrip(self):
        """加高水位的两个设置项要能随工程文件保存 / 读回。"""
        cfg = Config()
        cfg.raise_enabled = False
        cfg.raise_level = 2.5
        d = cfg.to_dict()
        self.assertEqual(d["raise_enabled"], False)
        self.assertAlmostEqual(d["raise_level"], 2.5)
        # 通过工程文件字典往返
        cfg2 = Config.from_dict(d, strict=False)
        self.assertFalse(cfg2.raise_enabled)
        self.assertAlmostEqual(cfg2.raise_level, 2.5)
        # 旧文件（无这两个字段）读回应取默认值
        cfg3 = Config.from_dict({"dH": 0.2}, strict=False)
        self.assertTrue(cfg3.raise_enabled)
        self.assertAlmostEqual(cfg3.raise_level, 1.0)

    def test_reject_broken_json(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "bad.dmprj")
            with open(p, "w", encoding="utf-8") as f:
                f.write("{ this is not json ")
            with self.assertRaises(ValueError) as cm:
                project_io.load_project(p)
            self.assertIn("JSON", str(cm.exception))

    def test_line_without_profile(self):
        """没有纵剖面数据的线也要能往返（回退编号分组时会出现）。"""
        import tempfile
        sec = Section(name="B-1", x=[0.0, 1.0], y=[0.0, 1.0],
                      s=[0.0, 1.0], z=[10.0, 9.0],
                      params=SectionParams(name="B-1"))
        proj = Project(profile_lines=[ProfileLine(name="B", sections=[sec])])
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "t.dmprj")
            project_io.save_project(p, proj, Config())
            proj2, _, _ = project_io.load_project(p)
        self.assertIsNone(proj2.profile_lines[0].profile)
        self.assertEqual(len(proj2.profile_lines[0].sections), 1)
        self.assertEqual(proj2.profile_lines[0].sections[0].z, [10.0, 9.0])

    def test_real_data_roundtrip(self):
        """用真实数据完整往返一遍：断面数、点数、坐标必须逐项一致。

        比逐字段比对更能抓出「只存了部分断面」这类结构性错误。
        """
        import tempfile
        from core.reader import load_folder

        folder = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data")
        if not os.path.isdir(folder):
            self.skipTest("没有 data 目录")

        proj, _ = load_folder(folder, Config())
        total = len(proj.all_sections())
        self.assertGreater(total, 0)

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "real.dmprj")
            project_io.save_project(p, proj, Config(dH=0.2))
            proj2, cfg2, _ = project_io.load_project(p)

        self.assertEqual(len(proj2.profile_lines), len(proj.profile_lines))
        self.assertEqual(len(proj2.all_sections()), total)
        self.assertAlmostEqual(cfg2.dH, 0.2, delta=TOL)

        for a, b in zip(proj.all_sections(), proj2.all_sections()):
            self.assertEqual(a.name, b.name)
            self.assertEqual(a.n_points, b.n_points)
            self.assertEqual(a.x, b.x)
            self.assertEqual(a.y, b.y)
            self.assertEqual(a.s, b.s)
            self.assertEqual(a.z, b.z)

        for la, lb in zip(proj.profile_lines, proj2.profile_lines):
            self.assertEqual(la.name, lb.name)
            self.assertEqual(la.chainage, lb.chainage)
            self.assertEqual(la.profile_dist, lb.profile_dist)
            if la.profile is not None:
                self.assertEqual(la.profile.dist, lb.profile.dist)
                self.assertEqual(la.profile.z, lb.profile.z)
                self.assertEqual(la.profile.x, lb.profile.x)

    def test_suggest_path(self):
        proj = self._project()
        p = project_io.suggest_path(proj, "D:/tmp")
        self.assertTrue(p.endswith(project_io.SUFFIX))
        self.assertIn("A", os.path.basename(p))
        self.assertEqual(
            project_io.default_project_name(Project()),
            f"未命名工程{project_io.SUFFIX}")


class TestManualOverrides(unittest.TestCase):
    """手动覆盖（Q14）：深泓点 / 分区边界 / 成灾水位。

    这三个字段是**互相耦合**的（改深泓点可能让边界失效；改边界会连带改掉
    自动成灾水位），合法性只能整组判断，所以测试也按"组合"写，
    而不是逐个字段孤立地验。
    """

    def setUp(self):
        self.sec = make_compound_section()
        self.cfg = Config()
        # 参考断面：s = 0,20,25,30,40,45,65
        #             z = 102,102.5,98,97,98,102.5,102.8
        self.auto = analyze_terrain(make_compound_section(), self.cfg)

    # ---------------- 深泓点 ----------------
    def test_no_override_then_auto_equals_effective(self):
        info = analyze_terrain(self.sec, self.cfg)
        self.assertEqual(info.dmin_idx, info.dmin_auto_idx)
        self.assertAlmostEqual(info.dmin, info.dmin_auto, delta=TOL)
        self.assertAlmostEqual(info.disaster_level, info.disaster_level_auto,
                               delta=TOL)

    def test_manual_thalweg_replaces_curve_start(self):
        """全面顶替：H~Q 曲线的起算水位必须跟着手动深泓点走。"""
        self.sec.thalweg_manual = 4                  # z=98.0，比最低点 97.0 高 1 m
        info = analyze_terrain(self.sec, self.cfg)
        self.assertEqual(info.dmin_idx, 4)
        self.assertAlmostEqual(info.dmin, 98.0, delta=TOL)
        self.assertEqual(info.dmin_auto_idx, 3)      # 自动值仍保留供对照
        self.assertAlmostEqual(info.dmin_auto, 97.0, delta=TOL)
        hvec, *_ = compute_rating_curve(self.sec, info, self.cfg)
        self.assertAlmostEqual(hvec[0], 98.0, delta=TOL)

    def test_manual_thalweg_recomputes_banks(self):
        """深泓点一动，左右岸顶必须**重新划分**，不能沿用旧的。

        用左右不对称的断面：全局最高点 105 在自动深泓点(4)的**左侧**，
        深泓点左移到 2 之后它落到右侧，于是左岸顶换人、水位上限跟着变。
        """
        def mk():
            return Section(name="T", x=[0.0] * 6, y=[0.0] * 6,
                           s=[0.0, 10.0, 20.0, 30.0, 40.0, 50.0],
                           z=[101.0, 100.0, 99.0, 105.0, 98.0, 104.0],
                           params=SectionParams(name="T", slope=0.005,
                                                roughness=0.03, design_q=50.0))

        info = analyze_terrain(mk(), self.cfg)
        self.assertEqual(info.dmin_idx, 4)
        self.assertEqual(info.zmax_idx, 3)
        self.assertAlmostEqual(info.zymin, 104.0, delta=TOL)

        sec = mk()
        sec.thalweg_manual = 2                       # z=99.0
        info2 = analyze_terrain(sec, self.cfg)
        self.assertEqual(info2.dmin_idx, 2)
        self.assertEqual(info2.zmax_idx, 0)          # 105 现在在右侧了
        self.assertAlmostEqual(info2.zmax, 101.0, delta=TOL)
        self.assertEqual(info2.ymax_idx, 3)
        self.assertAlmostEqual(info2.ymax, 105.0, delta=TOL)
        self.assertAlmostEqual(info2.zymin, 101.0, delta=TOL)

    def test_manual_thalweg_moves_turning_scan(self):
        """转折点是从深泓点向两侧扫出来的，扫描起点也跟着手动深泓点变。"""
        self.sec.thalweg_manual = 0                  # 最左端 -> 左侧无点可扫
        info = analyze_terrain(self.sec, self.cfg)
        self.assertIsNone(info.left_turn_idx)
        self.assertEqual(info.right_turn_idx, 5)
        self.assertEqual(info.zones, [(0, 6), (5, 7)])

    def test_row_counts_must_be_counted_not_estimated(self):
        """手动深泓点造成的曲线行数变化，必须**实际数**，不能用 ceil(Δ/dH) 估。

        构造一个"等差数列整体平移后，与上端 zymin 的对齐关系改变"的断面：
        起算水位抬高 0.2049 m，实际只少 2 行，而 ceil(0.2049/0.1) = 3。
        真实数据上 31 个断面里 21 个都会差 1 行——当时面板那句话就是这么错的。
        """
        sec = Section(name="R", x=[0.0] * 4, y=[0.0] * 4,
                      s=[0.0, 10.0, 20.0, 30.0],
                      z=[100.02, 99.0, 99.2049, 100.5],
                      params=SectionParams(name="R", slope=0.005,
                                           roughness=0.03, design_q=50.0))
        cfg = Config()
        rows_auto, auto = _solve_rows(sec, cfg)
        self.assertAlmostEqual(auto.zymin_auto, auto.zymin, delta=TOL)

        sec.thalweg_manual = 2
        rows_man, info = _solve_rows(sec, cfg)
        d = info.dmin - info.dmin_auto
        self.assertAlmostEqual(d, 0.2049, delta=1e-9)
        self.assertEqual(rows_auto - rows_man, 2)
        self.assertEqual(int(math.ceil(d / cfg.dH - 1e-9)), 3)   # 估算会多报 1 行
        # 界面显示的两个数必须与真实求解结果一致
        self.assertEqual(hvec_row_counts(info, cfg), (rows_auto, rows_man))

    def test_zymin_auto_follows_its_own_thalweg(self):
        """zymin_auto 必须按**自动**深泓点算，不能顺手用生效值的岸顶。"""
        sec = Section(name="Z", x=[0.0] * 6, y=[0.0] * 6,
                      s=[0.0, 10.0, 20.0, 30.0, 40.0, 50.0],
                      z=[101.0, 100.0, 99.0, 105.0, 98.0, 104.0],
                      params=SectionParams(name="Z"))
        auto = analyze_terrain(sec, Config())
        self.assertAlmostEqual(auto.zymin_auto, 104.0, delta=TOL)
        sec.thalweg_manual = 2
        info = analyze_terrain(sec, Config())
        self.assertAlmostEqual(info.zymin, 101.0, delta=TOL)
        self.assertAlmostEqual(info.zymin_auto, 104.0, delta=TOL)

    # ---------------- 分区边界 ----------------
    def test_manual_zone_boundaries(self):
        """手动分区边界只改分区，**不改转折点**（Q15）。"""
        self.sec.zone_manual = True
        self.sec.zone_left = 2
        self.sec.zone_right = 4
        info = analyze_terrain(self.sec, self.cfg)
        self.assertEqual(info.zone_left_idx, 2)
        self.assertEqual(info.zone_right_idx, 4)
        self.assertEqual(info.zones, [(0, 3), (2, 5), (4, 7)])
        # 转折点仍是自动扫描的结果（左 1 右 5），没被拖走
        self.assertEqual(info.left_turn_idx, 1)
        self.assertEqual(info.right_turn_idx, 5)

    def test_manual_zones_do_not_move_turning_points_or_disaster(self):
        """⚠ Q15 的核心断言：改分区**不得**影响转折点与成灾水位。

        最初把"转折点"和"分区边界"合成一对索引（图省事），导致手动调分区时
        转折点与成灾水位被一并拖走。用户指出这是两个概念，已拆开。
        这条测试就是防止以后有人再合回去。
        """
        info0 = analyze_terrain(make_compound_section(), self.cfg)

        sec = make_compound_section()
        sec.zone_manual = True
        sec.zone_left = 2
        sec.zone_right = 4
        info = analyze_terrain(sec, self.cfg)

        self.assertEqual(info.left_turn_idx, info0.left_turn_idx)
        self.assertEqual(info.right_turn_idx, info0.right_turn_idx)
        self.assertAlmostEqual(info.disaster_level, info0.disaster_level, delta=TOL)
        self.assertEqual(info.disaster_idx, info0.disaster_idx)
        self.assertAlmostEqual(info.disaster_level_auto,
                               info0.disaster_level_auto, delta=TOL)
        # 而分区确实变了，说明覆盖生效了（不是整体被忽略）
        self.assertNotEqual(info.zones, info0.zones)

    def test_default_zone_boundaries_equal_turning_points(self):
        """默认（不手动）时分区边界 = 转折点 —— 拆分后默认行为必须一字不变。"""
        info = analyze_terrain(make_compound_section(), self.cfg)
        self.assertEqual(info.zone_left_idx, info.left_turn_idx)
        self.assertEqual(info.zone_right_idx, info.right_turn_idx)
        self.assertEqual(info.zones, [(0, 2), (1, 6), (5, 7)])

    def test_manual_zones_none_none_means_one_zone(self):
        """两侧都不设边界 = 「不分区」（1 区）。

        它与"全自动"在**结果上**可能一样，但语义不同、且必须能表达：
        自动扫描找出 2 个转折点、而用户认为该断面不该分区，是真实需求。
        """
        self.sec.zone_manual = True                  # left / right 都留空
        info = analyze_terrain(self.sec, self.cfg)
        self.assertIsNone(info.zone_left_idx)
        self.assertIsNone(info.zone_right_idx)
        self.assertEqual(info.zones, [(0, 7)])
        # 转折点照旧（自动），成灾水位也照旧 —— 正是 Q15 要的
        self.assertEqual(info.left_turn_idx, 1)
        self.assertEqual(info.right_turn_idx, 5)
        self.assertAlmostEqual(info.disaster_level, 102.5, delta=TOL)

    def test_manual_single_sided_boundary(self):
        self.sec.zone_manual = True
        self.sec.zone_left = 1
        self.assertEqual(analyze_terrain(self.sec, self.cfg).zones,
                         [(0, 2), (1, 7)])
        self.sec.zone_left = None
        self.sec.zone_right = 5
        self.assertEqual(analyze_terrain(self.sec, self.cfg).zones,
                         [(0, 6), (5, 7)])

    def test_invalid_zone_override_falls_back_to_auto(self):
        """边界跑到深泓点同侧 -> 整体退回自动，并给出可读的原因。"""
        self.sec.zone_manual = True
        self.sec.zone_left = 5                       # 深泓点在 3，左边界须在它左侧
        self.sec.zone_right = 6
        self.assertEqual(analyze_terrain(self.sec, self.cfg).zones,
                         self.auto.zones)
        errs = self.sec.override_errors()
        self.assertTrue(errs)
        self.assertIn("左侧", "".join(errs))

    def test_manual_boundary_changes_zone_count_for_roughness(self):
        """分区数变了，糙率取哪一格也跟着变（3 区用主槽，2 区不用）——必须测到。"""
        self.sec.params.roughness_main = 0.010
        self.sec.params.roughness_left = 0.020
        self.sec.params.roughness_right = 0.040
        self.assertEqual(self.sec.params.roughness_for_zone(1, 3), 0.010)
        self.assertEqual(self.sec.params.roughness_for_zone(1, 2), 0.040)
        self.sec.zone_manual = True
        self.sec.zone_left = 1                       # 只有左边界 -> 2 区
        info = analyze_terrain(self.sec, self.cfg)
        self.assertEqual(len(info.zones), 2)

    # ---------------- 成灾水位 ----------------
    def test_manual_disaster_level(self):
        self.sec.disaster_idx_manual = 2             # z=98.0
        info = analyze_terrain(self.sec, self.cfg)
        self.assertAlmostEqual(info.disaster_level, 98.0, delta=TOL)
        self.assertEqual(info.disaster_idx, 2)
        self.assertAlmostEqual(info.disaster_level_auto, 102.5, delta=TOL)

    def test_auto_disaster_ignores_manual_zones(self):
        """成灾水位只由**转折点**决定，手动分区边界不得影响它（Q15）。

        （这条断言在 Q15 之前是**反的**：当时分区边界就是转折点，
          所以改分区会连带改成灾水位。拆分后行为反过来了。）
        """
        sec = make_compound_section()
        sec.zone_manual = True
        sec.zone_left = 2
        sec.zone_right = 5
        info = analyze_terrain(sec, self.cfg)
        # 自动成灾水位 = min(z[左转折], z[右转折]) = min(z[1], z[5]) = 102.5
        self.assertAlmostEqual(info.disaster_level, 102.5, delta=TOL)
        self.assertAlmostEqual(info.disaster_level_auto, 102.5, delta=TOL)
        self.assertEqual(info.disaster_idx, 1)
        # 而分区确实按新边界分了
        self.assertEqual(info.zones, [(0, 3), (2, 6), (5, 7)])

    # ---------------- 校验 ----------------
    def test_override_errors_kinds(self):
        cases = [
            ({"thalweg_manual": 99}, "深泓点"),
            ({"disaster_idx_manual": -1}, "成灾水位"),
            ({"zone_manual": True, "zone_left": 99}, "左边界"),
            ({"zone_manual": True, "zone_right": -1}, "右边界"),
            ({"zone_manual": True, "zone_left": 5, "zone_right": 2}, "未小于右边界"),
            ({"zone_manual": True, "zone_left": 3}, "左侧"),   # 与深泓点重合
        ]
        for changes, key in cases:
            sec = make_compound_section()
            for k, v in changes.items():
                setattr(sec, k, v)
            errs = sec.override_errors()
            self.assertTrue(errs, f"{changes} 应当报错")
            self.assertIn(key, "".join(errs))

    def test_has_manual_flag(self):
        sec = make_compound_section()
        self.assertFalse(sec.has_manual)
        sec.zone_manual = True
        self.assertTrue(sec.has_manual)
        sec2 = make_compound_section()
        sec2.disaster_idx_manual = 0
        self.assertTrue(sec2.has_manual)

    def test_thalweg_index_matches_terrain(self):
        """`Section.thalweg_index()` 必须与 terrain 定的深泓点完全一致。

        这两个值分别用于"校验手动边界"和"实际计算"，一旦取法不同就会出现
        「校验说没问题、算出来却退回自动」——界面上完全看不出来。
        所以这里逐个真实断面锁死它们相等。
        """
        from core.reader import load_folder
        folder = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data")
        if not os.path.isdir(folder):
            self.skipTest("没有 data 目录")
        proj, _ = load_folder(folder, Config())
        checked = 0
        for sec in proj.all_sections():
            info = analyze_terrain(sec, Config())
            self.assertEqual(sec.thalweg_index(), info.dmin_idx,
                             f"{sec.name}: 生效深泓点两处不一致")
            checked += 1
        self.assertGreater(checked, 0)

    def test_bool_is_not_a_valid_index(self):
        """JSON 里的 true 不能被当成索引 1 —— 那种错不报错也看不出来。"""
        sec = make_compound_section()
        sec.thalweg_manual = True
        self.assertTrue(sec.override_errors())
        self.assertNotEqual(sec.thalweg_index(), 1)
        sec2 = make_compound_section()
        sec2.zone_manual = True
        sec2.zone_right = True
        self.assertTrue(sec2.override_errors())
        # 工程文件读入时也要挡掉
        self.assertIsNone(project_io._oint(True))
        self.assertIsNone(project_io._oint(False))

    def test_bad_override_surfaces_as_warning(self):
        """不合法的手动值必须让用户看见，不能被静默吞掉。"""
        self.sec.thalweg_manual = 99
        res, _info = solve_section(self.sec, self.cfg)
        self.assertTrue(any("手动值已被忽略" in w for w in res.warnings),
                        res.warnings)

    # ---------------- 工程文件 ----------------
    def _roundtrip(self, sec):
        import tempfile
        proj = Project(profile_lines=[ProfileLine(name="L", sections=[sec])])
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "o.dmprj")
            project_io.save_project(p, proj, Config())
            proj2, _cfg2, _meta = project_io.load_project(p)
        return proj2.profile_lines[0].sections[0]

    def test_serialized_override_fields(self):
        sec = make_compound_section()
        sec.thalweg_manual = 2
        sec.zone_manual = True
        sec.zone_left = 1
        sec.zone_right = 5
        sec.disaster_idx_manual = 4
        s2 = self._roundtrip(sec)
        self.assertEqual(s2.thalweg_manual, 2)
        self.assertTrue(s2.zone_manual)
        self.assertEqual(s2.zone_left, 1)
        self.assertEqual(s2.zone_right, 5)
        self.assertEqual(s2.disaster_idx_manual, 4)
        self.assertEqual(s2.override_errors(), [])
        # 索引必须仍是 int：terrain 用 isinstance(idx, int) 判合法性，
        # 一旦读成 3.0 就会被判非法、静默退回自动 —— "存进去了却没生效"
        for v in (s2.thalweg_manual, s2.zone_left, s2.zone_right,
                  s2.disaster_idx_manual):
            self.assertIsInstance(v, int)

    def test_unset_overrides_default_to_auto(self):
        s2 = self._roundtrip(make_compound_section())
        self.assertIsNone(s2.thalweg_manual)
        self.assertFalse(s2.zone_manual)
        self.assertIsNone(s2.zone_left)
        self.assertIsNone(s2.zone_right)
        self.assertIsNone(s2.disaster_idx_manual)
        self.assertFalse(s2.has_manual)

    def test_v1_file_reads_as_all_auto(self):
        """v1 工程文件没有这几个字段，必须仍能打开并按"全自动"处理。"""
        data = {
            "format": project_io.FORMAT_ID,
            "version": 1,
            "config": {"dH": 0.2},
            "profile_lines": [{
                "name": "L",
                "sections": [{"name": "L-1", "x": [0.0, 1.0], "y": [0.0, 1.0],
                              "s": [0.0, 1.0], "z": [10.0, 9.0],
                              "params": {"name": "L-1"}}],
            }],
        }
        proj, cfg, meta = project_io.dict_to_project(data)
        self.assertEqual(meta["version"], 1)
        self.assertAlmostEqual(cfg.dH, 0.2, delta=TOL)
        self.assertFalse(proj.profile_lines[0].sections[0].has_manual)

    def test_zone_manual_only_accepts_json_true(self):
        """zone_manual 只认 JSON 的 true。

        手工把文件改成字符串 "false" 时，若写成 bool(v) 会判成 True，
        语义就从"不分区"翻成"手动分区"，而且界面上看不出来。
        """
        data = {
            "format": project_io.FORMAT_ID,
            "version": 2,
            "profile_lines": [{
                "name": "L",
                "sections": [{"name": "L-1", "x": [0.0, 1.0], "y": [0.0, 1.0],
                              "s": [0.0, 1.0], "z": [10.0, 9.0],
                              "zone_manual": "false",
                              "thalweg_manual": "3"}],
            }],
        }
        proj, _cfg, _meta = project_io.dict_to_project(data)
        s = proj.profile_lines[0].sections[0]
        self.assertFalse(s.zone_manual)
        self.assertEqual(s.thalweg_manual, 3)        # 数字字符串仍应接受

    def test_real_data_roundtrip_with_overrides(self):
        """真实数据上带手动设定往返一遍。"""
        import tempfile
        from core.reader import load_folder

        folder = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "data")
        if not os.path.isdir(folder):
            self.skipTest("没有 data 目录")

        proj, _ = load_folder(folder, Config())
        picked = []
        for ln in proj.profile_lines:
            for s in ln.sections:
                if 2 <= len(s.z) - 3:
                    info = analyze_terrain(s, Config())
                    ai = info.dmin_auto_idx
                    if 2 <= ai <= s.n_points - 3:
                        s.thalweg_manual = ai + 1
                        s.zone_manual = True
                        s.zone_left = ai - 2
                        s.zone_right = ai + 2
                        s.disaster_idx_manual = ai - 1
                        self.assertEqual(s.override_errors(), [])
                        picked.append((s.name, ai))
                        break
            if len(picked) >= 3:
                break
        self.assertTrue(picked, "没有找到可做试验的断面")

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "real_ov.dmprj")
            project_io.save_project(p, proj, Config())
            proj2, _cfg, _meta = project_io.load_project(p)

        by_name = {s.name: s for s in proj2.all_sections()}
        for name, ai in picked:
            s2 = by_name[name]
            self.assertEqual(s2.thalweg_manual, ai + 1)
            self.assertTrue(s2.zone_manual)
            self.assertEqual(s2.zone_left, ai - 2)
            self.assertEqual(s2.zone_right, ai + 2)
            self.assertEqual(s2.disaster_idx_manual, ai - 1)
            info2 = analyze_terrain(s2, Config())
            self.assertEqual(info2.dmin_idx, ai + 1)
            self.assertEqual(len(info2.zones), 3)


class TestVersion(unittest.TestCase):
    """版本号与构建信息（core/version.py）。

    加版本号的目的是"拿到一个 exe 能判断它是哪次提交的产物"，
    所以**版本号与构建哈希两样都必须拿得到**，缺一样这个能力就废了。
    """

    def test_version_is_semver(self):
        """版本号必须是 主.次.修 三段纯数字——标题栏和「关于」直接显示它。"""
        parts = version.VERSION.split(".")
        self.assertEqual(len(parts), 3, version.VERSION)
        self.assertTrue(all(p.isdigit() for p in parts), version.VERSION)

    def test_title_suffix_shows_version(self):
        self.assertIn(version.VERSION, version.title_suffix())

    def test_full_includes_version_and_runtime(self):
        txt = version.full()
        self.assertIn(version.VERSION, txt)
        self.assertIn(version.runtime(), txt)
        self.assertIn(version.APP_NAME, txt)

    def test_git_hash_not_unknown(self):
        """构建哈希不能是"未知"。

        源码运行时靠 _build_info.py（打包烘焙）或实时查 git 二选一；
        两者都没有才会是"未知"——那意味着 exe 看不出是哪一版，等于功能失效。
        """
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if not (os.path.isdir(os.path.join(repo, ".git")) or shutil.which("git")):
            self.skipTest("当前环境既不是 git 仓库也没有 git 命令")
        self.assertNotEqual(version.git_hash(), version.UNKNOWN)
        self.assertTrue(version.git_hash().strip())

    def test_build_time_is_string(self):
        """构建时间拿不到时返回"未知"而不是抛异常（不能因为查不到就崩界面）。"""
        self.assertIsInstance(version.build_time(), str)
        self.assertTrue(version.build_time().strip())

    def test_changelog_head_matches_version(self):
        """`CHANGELOG` 的第一条必须是当前版本号。

        发版最容易漏的就是这一步：进了各种功能、`VERSION` 也 bump 了，
        却忘了往历史表里加条目——用户打开「关于」看到的还是上一版的说明。
        """
        self.assertTrue(version.CHANGELOG, "版本历史是空的")
        self.assertEqual(version.CHANGELOG[0][0], version.VERSION,
                         f"版本历史最新一条是 {version.CHANGELOG[0][0]}，"
                         f"但 VERSION 已改成 {version.VERSION}")

    def test_changelog_entries_are_wellformed(self):
        """每条都要有版本号、日期、至少一条功能说明。

        空条目比没条目更糟：用户会以为"这版没加东西"。
        """
        for ver, date, items in version.CHANGELOG:
            with self.subTest(ver=ver):
                self.assertTrue(ver.strip())
                self.assertTrue(date.strip())
                self.assertIsInstance(items, list)
                self.assertTrue(items, f"{ver} 没有写任何功能说明")
                for it in items:
                    self.assertTrue(it.strip())
                    self.assertFalse(it.endswith(","), f"句末多余逗号：{it}")

    def test_changelog_is_newest_first(self):
        """正式版本号必须按语义化版本**由新到旧**排列。

        用户在「关于」里是自上而下读的，倒序会让人误以为"这个功能是最新版加的"。
        """
        vers = []
        for v, _d, _i in version.CHANGELOG:
            parts = v.split(".")
            # "1.0.0 之前" 这类非正式条目没有版本号语义，跳过
            if len(parts) == 3 and all(p.isdigit() for p in parts):
                vers.append(v)
        keys = [tuple(int(p) for p in v.split(".")) for v in vers]
        self.assertEqual(keys, sorted(keys, reverse=True), vers)
        self.assertEqual(vers[0], version.VERSION)

    def test_full_includes_changelog(self):
        """「关于」里必须能看到版本历史——这是用户查"我这版有没有某功能"的地方。"""
        self.assertIn("版本历史", version.full())
        for ver, _date, items in version.CHANGELOG:
            self.assertIn(ver, version.full())
            for it in items:
                self.assertIn(it, version.full())


def _straight_sec(name="T", n=6, span=50.0, ux=1.0, uy=0.0):
    """造一条平面上的直线断面：起点距 0..span 均分，x/y 沿 (ux,uy) 铺开。

    真实数据就是这种形态（实测 31 个断面：s[0]=0、严格递增、
    弧长÷弦长≈1.0000、偏离首末连线 ≤0.34 m），所以测例按真实形态建。
    """
    s = [span * i / (n - 1) for i in range(n)]
    z = [20.0 - 2.0 * math.sin(math.pi * i / (n - 1)) for i in range(n)]
    x = [10.0 + si * ux for si in s]
    y = [100.0 + si * uy for si in s]
    return Section(name=name, x=x, y=y, s=s, z=z,
                   params=SectionParams(name=name))


class TestSectionEdit(unittest.TestCase):
    """横断面编辑（core/edit.py）。

    这个模块的价值全在"改了一个值之后，别的东西有没有跟着对"——
    所以每个用例都盯住**联动**，而不是盯住那个被改的数本身。
    """

    def test_recompute_xy_is_exact_on_straight_section(self):
        """直线断面上，由 s 反推 x/y 必须与原始值逐点吻合。

        这是"改起点距后同步平面坐标"这条规则成立的前提：
        真实数据若是弯的，反推就会把点挪到错误的位置。
        """
        sec = _straight_sec(ux=0.6, uy=0.8)
        ox, oy = list(sec.x), list(sec.y)
        self.assertTrue(edit.recompute_xy(sec))
        for i in range(sec.n_points):
            self.assertAlmostEqual(sec.x[i], ox[i], places=9)
            self.assertAlmostEqual(sec.y[i], oy[i], places=9)

    def test_set_s_syncs_xy(self):
        """改起点距必须连带把 x/y 挪到位。

        只改 s 不改 x/y 的后果：桩号、水位交点平面坐标、成灾水位坐标导出
        全部留在旧位置——图上是新断面，导出是旧坐标。
        """
        sec = _straight_sec(ux=0.6, uy=0.8, span=50.0)
        sec.s[3] = 30.0                      # 原为 30.0 -> 先造一个已知状态
        edit.recompute_xy(sec)
        edit.set_s(sec, 3, 35.0)
        self.assertAlmostEqual(sec.s[3], 35.0)
        self.assertAlmostEqual(sec.x[3], sec.x[0] + 35.0 * 0.6, places=9)
        self.assertAlmostEqual(sec.y[3], sec.y[0] + 35.0 * 0.8, places=9)

    def test_set_s_keeps_strictly_increasing(self):
        """起点距被夹在相邻两点之间，绝不出现相等或倒序。

        一旦出现，`interp` 与分区判定会遇到 0 长度 / 负长度区间。
        """
        sec = _straight_sec()
        applied = edit.set_s(sec, 2, 999.0)      # 想拖到最右端之外
        self.assertLess(applied, sec.s[3])
        self.assertGreater(applied, sec.s[1])
        applied = edit.set_s(sec, 2, -999.0)     # 想拖到最左端之外
        self.assertGreater(applied, sec.s[1])
        for i in range(1, sec.n_points):
            self.assertGreater(sec.s[i], sec.s[i - 1])

    def test_set_z_does_not_touch_s_or_xy(self):
        """只改高程时，起点距与平面坐标一律不动——这是最安全的编辑路径。"""
        sec = _straight_sec()
        s0, x0, y0 = list(sec.s), list(sec.x), list(sec.y)
        edit.set_z(sec, 2, 12.34)
        self.assertEqual(sec.s, s0)
        self.assertEqual(sec.x, x0)
        self.assertEqual(sec.y, y0)
        self.assertAlmostEqual(sec.z[2], 12.34)

    def test_insert_keeps_shape_and_shifts_manual(self):
        """插入点不应改变断面形态，且之后的手动索引要 +1。"""
        sec = _straight_sec()
        sec.thalweg_manual = 3
        sec.zone_manual = True
        sec.zone_left = 1
        sec.zone_right = 4
        idx = edit.insert_point(sec, 3)
        self.assertEqual(idx, 3)
        self.assertEqual(sec.n_points, 7)
        self.assertEqual(sec.thalweg_manual, 4)     # >=3 的都要 +1
        self.assertEqual(sec.zone_left, 1)          # <3 的不动
        self.assertEqual(sec.zone_right, 5)
        for i in range(1, sec.n_points):
            self.assertGreater(sec.s[i], sec.s[i - 1])   # 仍然严格递增
        self.assertEqual([len(a) for a in (sec.x, sec.y, sec.s, sec.z)],
                         [7, 7, 7, 7])

    def test_delete_shifts_manual_and_clears_hit(self):
        """删点：后面的索引 -1；删掉的正好是被指定的那个则清空并报出来。"""
        sec = _straight_sec()
        sec.thalweg_manual = 4
        sec.disaster_idx_manual = 2
        cleared = edit.delete_point(sec, 2)
        self.assertEqual(cleared, ["手动成灾水位测点"])
        self.assertIsNone(sec.disaster_idx_manual)
        self.assertEqual(sec.thalweg_manual, 3)     # 4 -> 3
        self.assertEqual(sec.n_points, 5)

    def test_delete_refuses_below_two_points(self):
        sec = _straight_sec(n=3)
        self.assertEqual(edit.delete_point(sec, 1), [])
        self.assertEqual(sec.n_points, 2)
        self.assertEqual(edit.delete_point(sec, 0), ["至少要保留 2 个测点，不能继续删除"])
        self.assertEqual(sec.n_points, 2, "拒绝删除时不能把点也删掉")

    def test_snapshot_restore_roundtrip(self):
        """撤销依赖快照能完整还原：几何四列 + 全部手动覆盖。"""
        sec = _straight_sec()
        sec.thalweg_manual = 2
        sec.zone_manual = True
        sec.zone_left, sec.zone_right = 1, 4
        sec.disaster_idx_manual = 3
        snap = edit.snapshot(sec)
        edit.delete_point(sec, 1)
        edit.set_z(sec, 0, -999.0)
        edit.restore(sec, snap)
        self.assertEqual(sec.s, snap["s"])
        self.assertEqual(sec.z, snap["z"])
        self.assertEqual(sec.x, snap["x"])
        self.assertEqual(sec.y, snap["y"])
        self.assertEqual(sec.thalweg_manual, 2)
        self.assertTrue(sec.zone_manual)
        self.assertEqual((sec.zone_left, sec.zone_right), (1, 4))
        self.assertEqual(sec.disaster_idx_manual, 3)
        self.assertEqual(sec.validate(check_params=False), [])

    def test_editing_keeps_section_valid(self):
        """改完、插完、删完，`Section.validate` 的几何校验都必须还是空的。

        四列不等长是最容易制造出来的隐蔽错误：它不崩，
        但会让后续所有按索引取值的计算错位。
        """
        sec = _straight_sec()
        edit.set_z(sec, 1, 5.0)
        edit.set_s(sec, 2, 22.0)
        edit.insert_point(sec, 4)
        edit.delete_point(sec, 0)
        self.assertEqual(sec.validate(check_params=False), [])

    def test_batch_apply_of_pasted_values(self):
        """模拟"粘贴一列值进来"的批量写入，落点必须是逐点精确的。

        对话框里的粘贴（`SectionEditorDialog._paste_from_clipboard`）最终就是
        挨个调 `set_z` / `set_s`。这里在数据层把同一件事再验一遍：
        它不依赖 Qt，所以回归时跑得最快、定位最准。
        """
        sec = _straight_sec(ux=0.6, uy=0.8, span=50.0)
        n = sec.n_points
        # 起点距列整体重排（仍在原两点之间），高程列整体抬升
        new_s = [round(sec.s[i] * 0.9, 2) for i in range(n)]
        new_z = [round(sec.z[i] + 1.25, 2) for i in range(n)]
        # 起点距必须严格递增，否则会被夹——先保证输入本身合法
        for i in range(1, n):
            self.assertGreater(new_s[i], new_s[i - 1])
        for i in range(n):
            self.assertAlmostEqual(edit.set_s(sec, i, new_s[i]), new_s[i], places=9)
            edit.set_z(sec, i, new_z[i])
        for i in range(n):
            self.assertAlmostEqual(sec.s[i], new_s[i], places=9)
            self.assertAlmostEqual(sec.z[i], new_z[i], places=9)
            # 平面坐标必须跟着起点距落到直线上
            self.assertAlmostEqual(sec.x[i], sec.x[0] + new_s[i] * 0.6, places=9)
            self.assertAlmostEqual(sec.y[i], sec.y[0] + new_s[i] * 0.8, places=9)
        self.assertEqual(sec.validate(check_params=False), [])

    def test_batch_paste_is_atomic_by_convention(self):
        """批量写入的中途夹取是"就地生效"的，所以调用方必须先整批校验。

        这条测试是给对话框那侧立的规矩：`set_s` 会安静地把越界值夹掉，
        不会报错。若先写了一半才发现第 30 个值是脏数据，前面 29 个点
        已经被改掉了——图上只表现为"形状有点怪"，极难自查。
        所以粘贴必须**先全部解析校验、再统一写入**（见 `_paste_from_clipboard`）。
        """
        sec = _straight_sec()
        s_before = list(sec.s)
        # `set_s` 对越界值不报错，只夹取——这正是必须提前整批校验的原因
        got = edit.set_s(sec, 2, 1e9)
        self.assertLess(got, 1e9)
        self.assertNotEqual(sec.s, s_before, "set_s 会就地改掉数据，不可能自动回滚")
        # 而 NaN 会被原样挡回，不改数据
        s_now = list(sec.s)
        self.assertEqual(edit.set_s(sec, 2, float("nan")), sec.s[2])
        self.assertEqual(sec.s, s_now)

    def test_recompute_xy_after_span_change(self):
        """首末两端都被改动时，走向必须用**改动前**的方向。

        `set_s` 内部先在改 s 之前取好 u——顺序反了就会拿一个
        已经不成立的走向去反推，整条断面会斜掉。
        """
        sec = _straight_sec(ux=1.0, uy=0.0, span=10.0)
        x0 = sec.x[0]
        # 把末点往外推：整条断面应仍沿 +x 方向，只是被拉长
        edit.set_s(sec, sec.n_points - 1, 20.0)
        self.assertAlmostEqual(sec.x[-1], x0 + 20.0, places=9)
        for i in range(sec.n_points):
            self.assertAlmostEqual(sec.y[i], sec.y[0], places=9)

    def test_recompute_xy_on_degenerate_direction(self):
        """首末重合（方向退化为零向量）时不能除零，也不能乱改坐标。"""
        sec = _straight_sec()
        sec.x[-1], sec.y[-1] = sec.x[0], sec.y[0]
        self.assertEqual(edit.direction(sec), (0.0, 0.0))
        ox, oy = list(sec.x), list(sec.y)
        self.assertFalse(edit.recompute_xy(sec))
        self.assertEqual(sec.x, ox)
        self.assertEqual(sec.y, oy)


class TestBridgeOutline(unittest.TestCase):
    """手动桥涵轮廓：求交、分孔、面积、名称校验与工程读写。"""

    def test_multi_span_two_openings(self):
        """平地上两个"拱"、中间下探到地面以下 -> 识别为 2 孔，墩位不计入 S_下。"""
        ground_s = [0.0, 6.0]
        ground_z = [0.0, 0.0]
        lower = [(0, -1), (1, 1), (2, 1), (3, -1), (4, 1), (5, 1), (6, -1)]
        upper = [(0, 2), (6, 2)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("桥涵1", lower, upper))
        self.assertEqual(r.span_count, 2)
        self.assertAlmostEqual(r.s_lower, 3.0, places=9)   # 两孔各 1.5
        self.assertAlmostEqual(r.s_upper, 12.0, places=9)  # 无交点 -> 竖直闭合
        self.assertAlmostEqual(r.s_structure, 9.0, places=9)
        widths = [round(reg.width, 6) for reg in r.lower.regions]
        self.assertEqual(widths, [2.0, 2.0])
        for reg in r.lower.regions:
            self.assertAlmostEqual(reg.area, 1.5, places=9)
            self.assertAlmostEqual(reg.max_clearance, 1.0, places=9)
            self.assertFalse(reg.closed_left or reg.closed_right)
        # 上缘整段高于地面且与地面无交点 -> 按重叠范围竖直闭合并告警
        self.assertTrue(any("竖直闭合" in w for w in r.warnings))
        self.assertEqual(len(r.lower.intersections), 4)
        self.assertEqual(r.lower.intersections[0][0], 0.5)
        self.assertEqual(r.lower.intersections[-1][0], 5.5)

    def test_channel_with_buried_ends(self):
        """端点埋在岸坡土里（低于地面）：边界取与地面线的交点（截图为同一形态）。"""
        gs = [0, 3, 4, 6, 7, 10]
        gz = [10, 10, 2, 2, 10, 10]
        lower = [(3.1, 5.0), (3.5, 8.5), (6.5, 8.5), (6.9, 5.0)]
        upper = [(3.0, 9.0), (7.0, 9.0)]
        r = analyze_bridge_outline(gs, gz, BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 1)
        self.assertAlmostEqual(r.s_upper, 20.125, places=9)
        self.assertEqual(r.warnings, [])
        self.assertAlmostEqual(r.upper.regions[0].left[0], 3.125, places=9)
        self.assertAlmostEqual(r.upper.regions[0].right[0], 6.875, places=9)
        self.assertAlmostEqual(r.s_structure, r.s_upper - r.s_lower, places=9)
        # 交点落在陡壁上，在高程 7.194 附近，而不是画的端点高程 5.0
        self.assertAlmostEqual(r.lower.regions[0].left[0], 3.3507462686567164,
                               places=6)
        self.assertAlmostEqual(r.lower.regions[0].left[1], 7.1940298507462686,
                               places=6)

    def test_vertical_closure_when_no_intersection(self):
        ground_s = [0.0, 10.0]
        ground_z = [0.0, 0.0]
        lower = [(2, 3), (8, 3)]
        upper = [(1, 5), (9, 5)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertAlmostEqual(r.s_upper, 40.0, places=9)
        self.assertAlmostEqual(r.s_lower, 18.0, places=9)
        self.assertAlmostEqual(r.s_structure, 22.0, places=9)
        self.assertTrue(r.lower.regions[0].closed_left)
        self.assertTrue(r.lower.regions[0].closed_right)
        self.assertTrue(any("上缘线" in w and "竖直闭合" in w for w in r.warnings))
        self.assertTrue(any("下缘线" in w and "竖直闭合" in w for w in r.warnings))

    def test_lower_dip_below_ground_ignored(self):
        """下缘下探到地面以下的区段不计入孔（只算地面以上区间）。"""
        ground_s = [0.0, 6.0]
        ground_z = [0.0, 0.0]
        lower = [(0, 1), (2, 1), (2.5, -1), (3, 1), (4, 1)]
        upper = [(0, 2), (4, 2)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 2)
        # 左孔 [0, 2.25]：0~2 高 1，2~2.25 由 1 降到 0 -> 2.125
        # 右孔 [2.75, 4]：2.75~3 由 0 升到 1、3~4 高 1 -> 1.125
        self.assertAlmostEqual(r.lower.regions[0].area, 2.125, places=9)
        self.assertAlmostEqual(r.lower.regions[1].area, 1.125, places=9)

    def test_lower_above_upper_warns_and_not_counted(self):
        ground_s = [0.0, 10.0]
        ground_z = [0.0, 0.0]
        lower = [(1, 5), (9, 5)]
        upper = [(1, 3), (9, 3)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertAlmostEqual(r.s_upper, 24.0, places=9)
        self.assertAlmostEqual(r.s_lower, 40.0, places=9)
        self.assertAlmostEqual(r.s_structure, 0.0, places=9)
        self.assertTrue(any("下缘线高于上缘线" in w for w in r.warnings))

    def test_below_ground_entirely(self):
        """边线全在地面以下 -> 无孔、面积 0，并告警。"""
        r = analyze_bridge_outline([0, 10], [5, 5],
                                   BridgeOutline("B", [(2, 1), (8, 1)],
                                                 [(1, 2), (9, 2)]))
        self.assertEqual(r.span_count, 0)
        self.assertAlmostEqual(r.s_upper, 0.0, places=9)
        self.assertAlmostEqual(r.s_lower, 0.0, places=9)
        self.assertTrue(any("未高于地面线" in w for w in r.warnings))

    def test_prepare_polyline_allows_vertical_and_backtrack(self):
        """支持非单调折线：竖直段（桥台竖墙/桥墩侧壁）与回折都允许。"""
        pts, err = prepare_polyline([(1, 2), (1, 5)])
        self.assertIsNone(err)
        self.assertEqual(pts, [(1.0, 2.0), (1.0, 5.0)])
        pts, err = prepare_polyline([(0, 0), (2, 2), (1, 1)])
        self.assertIsNone(err)
        self.assertEqual(pts, [(0.0, 0.0), (2.0, 2.0), (1.0, 1.0)])
        # 连续重复点被丢弃，不足 2 点才报错
        pts, err = prepare_polyline([(1, 1), (1, 1), (2, 2)])
        self.assertIsNone(err)
        self.assertEqual(pts, [(1.0, 1.0), (2.0, 2.0)])
        _pts, err = prepare_polyline([(1, 1), (1, 1)])
        self.assertIsNotNone(err)

    def test_vertical_pier_multi_span(self):
        """竖直墩壁（同一 s 多个 z）的多跨下缘线：识别为多孔、墩身留在结构面积。"""
        ground_s = [0.0, 12.0]
        ground_z = [0.0, 0.0]
        # 左端竖墙入土 -> 孔1 满高 4；墩位 [3,4] 竖直下探到地面；孔2；右端竖墙入土
        lower = [(1, -1), (1, 4), (3, 4), (3, 0), (4, 0), (4, 4),
                 (6, 4), (6, -1)]
        upper = [(0, 6), (12, 6)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 2)
        self.assertAlmostEqual(r.s_lower, 16.0, places=9)   # 两孔各 2×4
        self.assertAlmostEqual(r.s_upper, 72.0, places=9)
        self.assertAlmostEqual(r.s_structure, 56.0, places=9)
        self.assertEqual([round(x.width, 6) for x in r.lower.regions],
                         [2.0, 2.0])
        for reg in r.lower.regions:
            self.assertAlmostEqual(reg.area, 8.0, places=9)
            self.assertAlmostEqual(reg.max_clearance, 4.0, places=9)
            self.assertFalse(reg.closed_left or reg.closed_right)
        self.assertFalse(any("墩底悬空" in w for w in r.warnings))

    def test_vertical_walls_three_spans_like_screenshot(self):
        """竖直侧壁的多孔轮廓（与截图中墩壁竖直的画法一致）。"""
        ground_s = [0.0, 20.0]
        ground_z = [0.0, 0.0]
        lower = [(2, -1), (2, 4), (4, 4), (4, 0), (5, 0), (5, 4),
                 (7, 4), (7, 0), (8, 0), (8, 4), (10, 4), (10, -1)]
        upper = [(1.5, 6), (10.5, 6)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 3)
        self.assertAlmostEqual(r.s_lower, 24.0, places=9)
        self.assertAlmostEqual(r.s_upper, 54.0, places=9)
        self.assertAlmostEqual(r.s_structure, 30.0, places=9)
        self.assertEqual([round(x.width, 6) for x in r.lower.regions],
                         [2.0, 2.0, 2.0])

    def test_non_monotonic_backtracking_lower(self):
        """下缘线回折（同一段 s 被来回覆盖）按奇偶规则只算一次。"""
        ground_s = [0.0, 10.0]
        ground_z = [0.0, 0.0]
        lower = [(1, 2), (8, 2), (8, 1), (2, 1)]   # 末段从右往左回折
        upper = [(0, 3), (10, 3)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 1)
        # 区域：s∈[1,2] 高 2 -> 2；s∈[2,8] 高 1 -> 6；合计 8
        self.assertAlmostEqual(r.s_lower, 8.0, places=9)
        self.assertAlmostEqual(r.s_upper, 30.0, places=9)
        self.assertAlmostEqual(r.s_structure, 22.0, places=9)

    def test_self_intersection_warns_and_even_odd(self):
        """自相交折线允许计算并告警；重叠区域按奇偶规则只算一次。"""
        ground_s = [0.0, 10.0]
        ground_z = [0.0, 0.0]
        lower = [(1, 1), (5, 3), (5, 1), (1, 3)]   # 蝴蝶结形，两段交叉
        upper = [(0, 4), (10, 4)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertAlmostEqual(r.s_lower, 4.0, places=9)   # 两个三角形各 2
        self.assertTrue(any("自相交" in w for w in r.warnings))

    def test_floating_pier_dip_warns_and_merges(self):
        """墩底没触地（悬空）：相邻孔连通成一个孔，并告警。"""
        ground_s = [0.0, 12.0]
        ground_z = [0.0, 0.0]
        lower = [(1, -1), (1, 4), (3, 4), (3.5, 0.5), (4, 4),
                 (6, 4), (6, -1)]
        upper = [(0, 6), (12, 6)]
        r = analyze_bridge_outline(ground_s, ground_z,
                                   BridgeOutline("B", lower, upper))
        self.assertEqual(r.span_count, 1)
        self.assertTrue(any("墩底悬空" in w for w in r.warnings))

    def test_trim_ends_to_ground(self):
        """两端埋入地面以下的部分剪到最近的地面交点；中间段不动。"""
        gs = [0, 3, 4, 6, 7, 10]
        gz = [10, 10, 2, 2, 10, 10]
        lower = [(3.1, 5.0), (3.5, 8.5), (6.5, 8.5), (6.9, 5.0)]
        upper = [(3.0, 9.0), (7.0, 9.0)]
        t_lo, ch_lo, w_lo = bridge_mod.trim_to_ground(lower, gs, gz)
        self.assertTrue(ch_lo)
        self.assertIsNone(w_lo)
        self.assertEqual(len(t_lo), 4)          # 中间两点保留
        self.assertAlmostEqual(t_lo[0][0], 3.3507462686567164, places=6)
        self.assertAlmostEqual(t_lo[0][1], 7.1940298507462686, places=6)
        self.assertAlmostEqual(t_lo[-1][0], 6.649253731343284, places=6)
        self.assertAlmostEqual(t_lo[-1][1], 7.1940298507462686, places=6)
        t_up, ch_up, w_up = bridge_mod.trim_to_ground(upper, gs, gz)
        self.assertTrue(ch_up)
        self.assertIsNone(w_up)
        self.assertEqual(len(t_up), 2)
        self.assertAlmostEqual(t_up[0][0], 3.125, places=9)
        self.assertAlmostEqual(t_up[0][1], 9.0, places=9)
        self.assertAlmostEqual(t_up[-1][0], 6.875, places=9)
        self.assertAlmostEqual(t_up[-1][1], 9.0, places=9)

    def test_trim_keeps_middle_pier_dips_and_above_ends(self):
        """中间墩位下探段保留；两端本来就在地面以上的不剪；整条埋地保留并告警。"""
        # 竖直墩壁多跨：两端(-1)埋地 -> 剪到 (1,0)/(6,0)；中间墩位段完整保留
        lower = [(1, -1), (1, 4), (3, 4), (3, 0), (4, 0), (4, 4),
                 (6, 4), (6, -1)]
        t, ch, w = bridge_mod.trim_to_ground(lower, [0, 12], [0, 0])
        self.assertTrue(ch)
        self.assertIsNone(w)
        self.assertEqual(len(t), 8)
        self.assertAlmostEqual(t[0][0], 1.0, places=9)
        self.assertAlmostEqual(t[0][1], 0.0, places=9)
        self.assertAlmostEqual(t[-1][0], 6.0, places=9)
        self.assertAlmostEqual(t[-1][1], 0.0, places=9)
        # 两端都高于地面：不变
        same, ch2, w2 = bridge_mod.trim_to_ground([(2, 20), (8, 20)],
                                                  [0, 10], [0, 0])
        self.assertFalse(ch2)
        self.assertIsNone(w2)
        self.assertEqual(same, [(2.0, 20.0), (8.0, 20.0)])
        # 整条在地面以下：保留原样 + 告警
        kept, ch3, w3 = bridge_mod.trim_to_ground([(2, -1), (8, -2)],
                                                  [0, 10], [0, 0])
        self.assertFalse(ch3)
        self.assertIsNotNone(w3)
        self.assertIn("不足 2 个点", w3)
        self.assertEqual(kept, [(2.0, -1.0), (8.0, -2.0)])
        # 分析结果里也会给出该告警
        r = analyze_bridge_outline(
            [0.0, 10.0], [0.0, 0.0],
            BridgeOutline("B", [(2, -1), (8, -2)], [(0, 5), (10, 5)]))
        self.assertTrue(any("下缘线" in w and "不足 2 个点" in w
                            for w in r.warnings))

    def test_structure_shading_polygons_match_area(self):
        """结构面积填充条带（灰色阴影用）的面积之和 = S_结构。"""
        def poly_area(poly):
            s = 0.0
            for i in range(len(poly)):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % len(poly)]
                s += x1 * y2 - x2 * y1
            return abs(s) / 2.0

        cases = [
            ([0, 10], [0, 0], [(2, 3), (8, 3)], [(1, 5), (9, 5)]),
            ([0, 12], [0, 0],
             [(1, -1), (1, 4), (3, 4), (3, 0), (4, 0), (4, 4),
              (6, 4), (6, -1)], [(0, 6), (12, 6)]),
            ([0, 6], [0, 0],
             [(0, -1), (1, 1), (2, 1), (3, -1), (4, 1), (5, 1), (6, -1)],
             [(0, 2), (6, 2)]),
        ]
        for gs, gz, lower, upper in cases:
            r = analyze_bridge_outline(gs, gz,
                                       BridgeOutline("B", lower, upper))
            total = sum(poly_area(p) for p in r.structure_polygons)
            self.assertAlmostEqual(total, r.s_structure, places=7)
            self.assertGreater(len(r.structure_polygons), 0)

    def test_name_validation_and_suggest(self):
        sec = make_compound_section()
        sec.bridge_outlines = [BridgeOutline("桥涵1", [(0, 1), (1, 1)],
                                             [(0, 2), (1, 2)])]
        line = ProfileLine(name="L", sections=[sec])
        self.assertEqual(line_bridge_names(line), ["桥涵1"])
        self.assertIsNotNone(validate_name(line, ""))
        self.assertIsNotNone(validate_name(line, "   "))
        self.assertIsNotNone(validate_name(line, "桥涵1"))
        self.assertIsNone(validate_name(line, "桥涵2"))
        # 重命名自身时排除旧名
        self.assertIsNone(validate_name(line, "桥涵1", exclude="桥涵1"))
        self.assertEqual(suggest_name(line), "桥涵2")

    def test_project_io_roundtrip_and_old_project_default(self):
        sec = make_compound_section()
        lower = [(25.0, 98.0), (27.0, 99.5), (33.0, 99.5), (35.0, 98.0)]
        upper = [(24.0, 100.0), (27.0, 101.0), (33.0, 101.0), (36.0, 100.0)]
        sec.bridge_outlines = [BridgeOutline("桥涵1", lower, upper)]
        line = ProfileLine(name="L1", sections=[sec])
        project = Project(profile_lines=[line])
        cfg = Config()
        data = project_io.project_to_dict(project, cfg)
        # 往返：名称与坐标原样还原
        proj2, _cfg2, _meta = project_io.dict_to_project(data)
        sec2 = proj2.profile_lines[0].sections[0]
        self.assertEqual(len(sec2.bridge_outlines), 1)
        b2 = sec2.bridge_outlines[0]
        self.assertEqual(b2.name, "桥涵1")
        self.assertEqual(b2.lower, [(25.0, 98.0), (27.0, 99.5),
                                    (33.0, 99.5), (35.0, 98.0)])
        self.assertEqual(b2.upper, [(24.0, 100.0), (27.0, 101.0),
                                    (33.0, 101.0), (36.0, 100.0)])
        # 旧工程（没有 bridge_outlines 键）-> 空列表
        for sd in data["profile_lines"][0]["sections"]:
            sd.pop("bridge_outlines", None)
        proj3, _cfg3, _meta3 = project_io.dict_to_project(data)
        self.assertEqual(proj3.profile_lines[0].sections[0].bridge_outlines, [])

    def test_analyze_bridge_against_real_section_shape(self):
        """用 make_compound_section 的真实断面形态做一次端到端验算。"""
        sec = make_compound_section()
        # 断面：左岸 102、河底 97（s=30）、右岸 102.8
        lower = [(20, 98.0), (25, 101.0), (45, 101.0), (50, 99.0)]
        upper = [(19, 101.5), (25, 103.0), (45, 103.0), (51, 101.0)]
        sec.bridge_outlines = [BridgeOutline("桥涵1", lower, upper)]
        r = analyze_bridge_outline(sec.s, sec.z, sec.bridge_outlines[0])
        self.assertEqual(r.span_count, 1)
        self.assertGreater(r.s_upper, 0.0)
        self.assertGreater(r.s_lower, 0.0)
        self.assertAlmostEqual(r.s_structure, r.s_upper - r.s_lower, places=9)
        self.assertEqual(len(bridge_mod.analyze_section(sec)), 1)


class TestDamOutline(unittest.TestCase):
    """坝轮廓（只有上缘线 / 坝顶线）：S_下=0、S_结构=S_上、阻水比 100%。"""

    def test_basic_metrics_and_service_polygons(self):
        gs = [0.0, 5.0, 10.0]
        gz = [10.0, 0.0, 10.0]
        dam = DamOutline("坝1", [(1.0, 6.0), (9.0, 6.0)])
        r = analyze_dam_outline(gs, gz, dam, slope=0.02,
                                thalweg_s=5.0, thalweg_z=0.0)
        # 地面线在 s=2 与 s=8 处高程为 6：坝体为底 6、高 6 的三角形
        self.assertAlmostEqual(r.s_upper, 18.0, places=9)
        self.assertEqual(r.s_lower, 0.0)
        self.assertAlmostEqual(r.s_structure, 18.0, places=9)
        self.assertEqual(r.span_count, 0)
        self.assertAlmostEqual(r.trench_width, 6.0, places=9)
        self.assertAlmostEqual(r.trench_depth, 6.0, places=9)
        self.assertAlmostEqual(r.section_area, 18.0, places=9)
        self.assertAlmostEqual(r.slope_j, 0.02, places=12)
        self.assertAlmostEqual(r.backwater_ratio, 0.5, places=12)
        self.assertAlmostEqual(r.backwater_slope, 0.01, places=12)
        L = 6.0 / 0.01 * math.sqrt(1.0 + 0.01 ** 2)
        self.assertAlmostEqual(r.backwater_length, L, places=6)
        self.assertAlmostEqual(r.blockage_ratio, 1.0, places=9)
        self.assertAlmostEqual(r.storage, 18.0 * L / 3.0 / 10000.0,
                               places=9)
        self.assertEqual(r.warnings, [])
        # 阴影多边形面积之和应等于 S_结构
        poly_area = 0.0
        for poly in r.structure_polygons:
            for i in range(len(poly)):
                x1, y1 = poly[i]
                x2, y2 = poly[(i + 1) % len(poly)]
                poly_area += 0.5 * (x1 * y2 - x2 * y1)
        self.assertAlmostEqual(abs(poly_area), r.s_structure, places=9)

    def test_stepped_crest_and_multi_region_width(self):
        # 非单调/带竖直段坝顶线：允许
        r = analyze_dam_outline(
            [0.0, 10.0], [0.0, 0.0],
            DamOutline("D", [(1, 4), (3, 4), (3, 6), (6, 6), (6, 4), (9, 4)]),
            slope=0.01, thalweg_s=5.0, thalweg_z=0.0)
        self.assertAlmostEqual(r.trench_width, 8.0, places=9)
        self.assertAlmostEqual(r.trench_depth, 6.0, places=9)
        self.assertAlmostEqual(r.s_upper, 38.0, places=9)
        self.assertAlmostEqual(r.s_structure, r.s_upper, places=9)
        self.assertAlmostEqual(r.blockage_ratio, 1.0, places=9)

        # 上缘中间下穿地面 -> 两个高于地面的连通区；沟宽取最左到最右（含缺口）
        gs = [0.0, 10.0, 11.0, 12.0, 13.0]
        gz = [0.0, 0.0, 5.0, 5.0, 0.0]
        r2 = analyze_dam_outline(gs, gz, DamOutline("D", [(0, 3), (13, 3)]),
                                 slope=0.01, thalweg_s=1.0, thalweg_z=0.0)
        self.assertEqual(len(r2.upper.regions), 2)
        self.assertAlmostEqual(r2.trench_width, 13.0, places=9)
        self.assertAlmostEqual(r2.s_upper, 31.8, places=9)

    def test_trim_names_independent_and_project_io(self):
        gs = [0.0, 5.0, 10.0]
        gz = [10.0, 0.0, 10.0]
        # 坝顶线两端埋在土体里 -> 剪切到与地面线的交点
        pts, changed, warn = trim_to_ground([(1.0, 6.0), (9.0, 6.0)], gs, gz)
        self.assertTrue(changed)
        self.assertIsNone(warn)
        self.assertAlmostEqual(pts[0][0], 2.0, places=9)
        self.assertAlmostEqual(pts[0][1], 6.0, places=9)
        self.assertAlmostEqual(pts[-1][0], 8.0, places=9)

        sec = Section(name="S1", x=gs, y=[0.0] * 3, s=gs, z=gz,
                      params=SectionParams("S1", 0.01, 0.03, 10.0))
        sec.bridge_outlines = [BridgeOutline("桥涵1", [(2, 1), (8, 1)],
                                             [(1, 5), (9, 5)])]
        sec.dam_outlines = [DamOutline("坝1", [(2, 6), (8, 6)],
                                       backwater_ratio=0.4)]
        line = ProfileLine("L", [sec])
        # 坝名与桥涵名各自独立、组内唯一
        self.assertIsNone(validate_dam_name(line, "桥涵1"))
        self.assertIsNotNone(validate_dam_name(line, "坝1"))
        self.assertIsNone(validate_dam_name(line, "坝1", exclude="坝1"))
        self.assertEqual(suggest_dam_name(line), "坝2")
        self.assertEqual(suggest_dam_name(
            ProfileLine("L2", [Section("S", gs, [0.0] * 3, gs, gz)])), "坝1")

        sec.bridge_outlines = []          # 便于检查纯坝项目往返
        proj = Project(profile_lines=[line])
        data = project_io.project_to_dict(proj, Config())
        sd = data["profile_lines"][0]["sections"][0]
        self.assertEqual(sd["dam_outlines"][0]["name"], "坝1")
        self.assertAlmostEqual(sd["dam_outlines"][0]["backwater_ratio"], 0.4)
        proj2, _c, _m = project_io.dict_to_project(data)
        d2 = proj2.profile_lines[0].sections[0].dam_outlines[0]
        self.assertEqual(d2.name, "坝1")
        self.assertEqual(d2.upper, [(2.0, 6.0), (8.0, 6.0)])
        self.assertAlmostEqual(d2.backwater_ratio, 0.4)
        # 旧工程缺 dam_outlines -> 空列表；缺 backwater_ratio -> 默认 0.5
        sd.pop("dam_outlines")
        proj3, _c3, _m3 = project_io.dict_to_project(data)
        self.assertEqual(proj3.profile_lines[0].sections[0].dam_outlines, [])
        data2 = project_io.project_to_dict(proj, Config())
        data2["profile_lines"][0]["sections"][0]["dam_outlines"][0].pop(
            "backwater_ratio", None)
        proj4, _c4, _m4 = project_io.dict_to_project(data2)
        self.assertAlmostEqual(
            proj4.profile_lines[0].sections[0].dam_outlines[0].backwater_ratio,
            0.5)

        # 断面上下文计算（深泓点 + 断面比降）
        sec2 = Section("S1", gs, [0.0] * 3, gs, gz,
                       params=SectionParams("S1", 0.02, 0.03, 10.0))
        sec2.dam_outlines = [DamOutline("坝1", [(2, 6), (8, 6)])]
        r = analyze_dam_for_section(sec2, sec2.dam_outlines[0])
        self.assertAlmostEqual(r.trench_depth, 6.0, places=9)
        self.assertAlmostEqual(r.backwater_slope, 0.01, places=12)
        self.assertAlmostEqual(r.blockage_ratio, 1.0, places=9)

    def test_show_dams_config_default_and_roundtrip(self):
        cfg = Config()
        self.assertTrue(cfg.show_dams)
        cfg.show_dams = False
        proj = Project(profile_lines=[ProfileLine(name="L", sections=[])])
        data = project_io.project_to_dict(proj, cfg)
        self.assertFalse(data["config"]["show_dams"])
        _p, cfg2, _m = project_io.dict_to_project(data)
        self.assertFalse(cfg2.show_dams)
        data["config"].pop("show_dams", None)
        _p, cfg3, _m = project_io.dict_to_project(data)
        self.assertTrue(cfg3.show_dams)


if __name__ == "__main__":
    unittest.main(verbosity=2)


