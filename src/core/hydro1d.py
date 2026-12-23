import math
from typing import Optional

from .model import (HYDRO_MAX_ITER_DEFAULT, HydroConfig, HydroResult,
                    ProfileLine, Section, clamp_max_iter)
from .terrain import analyze_terrain, TerrainInfo
from .config import Config

def _downstream_index(sections: list[Section], infos: list[TerrainInfo],
                      hydro: Optional[HydroConfig] = None) -> int:
    """返回最下游断面的索引。

    hydro.downstream_kind：
        "lowest"（默认）河底最低点；"first" 首个断面；"last" 末个断面；
        "name" 按 hydro.downstream_name 精确匹配断面名。
    非法或找不到时回退为 "lowest"。
    """
    kind = getattr(hydro, "downstream_kind", "lowest") if hydro is not None else "lowest"

    if kind == "first":
        return 0
    if kind == "last":
        return len(sections) - 1
    if kind == "name":
        name = getattr(hydro, "downstream_name", None)
        if name:
            for i, s in enumerate(sections):
                if s.name == name:
                    return i
        # 找不到 -> 回退 lowest（调用方会补 warning）

    idx = 0
    mz = infos[0].dmin
    for i in range(1, len(sections)):
        if infos[i].dmin < mz:
            mz = infos[i].dmin
            idx = i
    return idx

from .chainage import thalweg_point

def _reach_chainage(line: ProfileLine, infos: list[TerrainInfo], ds_idx: int) -> list[float]:
    """给 RASlite 用的 chainage：沿流向递增（下游最大）。

    RASlite 约定 chainage 大 = 下游，因此最上游=0、最下游=最大。
    """
    sections = line.sections
    n = len(sections)
    dist_to_prev = [0.0] * n

    for i in range(1, n):
        if line.profile and len(line.profile_dist) == n:
            dist_to_prev[i] = abs(line.profile_dist[i] - line.profile_dist[i - 1])
        else:
            p1 = thalweg_point(sections[i-1], infos[i-1])
            p2 = thalweg_point(sections[i], infos[i])
            dist_to_prev[i] = math.hypot(p2[0] - p1[0], p2[1] - p1[1])

    cumulative = [0.0] * n
    for i in range(1, n):
        cumulative[i] = cumulative[i-1] + dist_to_prev[i]

    res = [abs(c - cumulative[ds_idx]) for c in cumulative]
    # 反转为"沿流向里程"：下游最大（RASlite 约定），最上游=0
    max_d = max(res)
    return [max_d - di for di in res]

def _loss_coef(hydro: HydroConfig, sec_name: str) -> tuple[float, float]:
    """取某断面的 (收缩系数, 扩张系数)。

    查找顺序：逐断面覆盖 `loss_overrides[断面名]` → 线级默认 `c_contract/c_expand`。
    覆盖值非法（NaN / 负数 / 结构不对）时静默回退到线级默认——系数只在
    一维推算里用，一个脏值不该让整条线算不出来。

    另见 `HydroConfig.loss_overrides` 的说明：无键 = 用默认，这是"留空"的语义基础。
    """
    dc = getattr(hydro, "c_contract", 0.1)
    de = getattr(hydro, "c_expand", 0.3)
    if dc is None or dc != dc or dc < 0:
        dc = 0.1
    if de is None or de != de or de < 0:
        de = 0.3

    overrides = getattr(hydro, "loss_overrides", None) or {}
    pair = overrides.get(sec_name)
    if not pair:
        return dc, de
    try:
        c, e = float(pair[0]), float(pair[1])
    except (TypeError, IndexError, ValueError):
        return dc, de
    if c != c or c < 0:
        c = dc
    if e != e or e < 0:
        e = de
    return c, e


def _to_cross_section(sec: Section, info: TerrainInfo, dist_ds: float,
                      c_contract: float = 0.1, c_expand: float = 0.3):
    from raslite import CrossSection
    points = [(float(s), float(z)) for s, z in zip(sec.s, sec.z)]
    p = sec.params
    n = p.roughness if p.roughness and p.roughness == p.roughness else 0.03
    n_main = p.roughness_main if p.roughness_main and p.roughness_main == p.roughness_main else n

    L, R = info.zone_left_idx, info.zone_right_idx
    if L is None and R is None:
        bl, br = sec.s[0], sec.s[-1]
    elif R is None:
        bl, br = sec.s[L], sec.s[-1]
    elif L is None:
        bl, br = sec.s[0], sec.s[R]
    else:
        bl, br = sec.s[L], sec.s[R]

    return CrossSection(
        name=sec.name,
        points=points,
        bank_left=bl, bank_right=br,
        n_main=n_main,
        n_left=p.roughness_left if p.roughness_left and p.roughness_left == p.roughness_left else n_main,
        n_right=p.roughness_right if p.roughness_right and p.roughness_right == p.roughness_right else n_main,
        reach_lengths=(dist_ds, dist_ds, dist_ds),
        c_contract=c_contract, c_expand=c_expand,
    )

def _boundary(hydro: HydroConfig, sec_bound: Section, q: float, warnings=None) -> tuple:
    kind, val = hydro.boundary_kind, hydro.boundary_value

    if kind == "critical":
        return ("critical",)

    s0 = sec_bound.params.slope
    if s0 != s0 or s0 is None or s0 <= 0:
        s0 = 0.001

    if hydro.boundary_kind == "normal" and val == val and val > 0:
        s0 = val

    if kind == "ws":
        if val == val and val is not None:
            return ("ws", val)
        if warnings is not None:
            warnings.append(
                f"{sec_bound.name}: 已知水位留空，已退化为正常水深边界"
                f"（比降 {s0:.6g}）")
        return ("normal", s0)

    return ("normal", s0)

def compute_line_profile(line: ProfileLine, cfg: Config, hydro: HydroConfig) -> tuple[list[HydroResult], list[str]]:
    """对一条纵断面线做一维水面线推算。"""
    warnings_out = []
    if not line.sections:
        return [], []

    infos = [analyze_terrain(s, cfg) for s in line.sections]
    ds_idx = _downstream_index(line.sections, infos, hydro)

    kind = getattr(hydro, "downstream_kind", "lowest")
    if kind == "name":
        name = getattr(hydro, "downstream_name", None)
        found = False
        if name:
            for s in line.sections:
                if s.name == name:
                    found = True
                    break
        if not found:
            warnings_out.append(
                f"[{line.name}] 未找到下游断面「{name}」，已回退为河底最低点断面")
            kind = "lowest"

    if kind == "lowest" and 0 < ds_idx < len(line.sections) - 1:
        warnings_out.append(
            f"[{line.name}] 自动判定的下游断面位于河道中部，"
            f"可能因中游深潭导致流向误判，建议手动指定下游断面")

    # 逐断面局部损失系数的"悬空键"：断面改过名 / 被删掉后，原来的覆盖值
    # 就成了死键——不报出来用户会以为设置还在生效。键本身保留（改名改回来还能用）。
    overrides = getattr(hydro, "loss_overrides", None) or {}
    if overrides:
        names = {s.name for s in line.sections}
        dangling = [k for k in overrides if k not in names]
        if dangling:
            head = "、".join(dangling[:3])
            more = f" 等 {len(dangling)} 个" if len(dangling) > 3 else ""
            warnings_out.append(
                f"[{line.name}] 有断面的局部损失系数未生效（断面名已不存在："
                f"{head}{more}）")

    ras_chainage = _reach_chainage(line, infos, ds_idx)

    # sorted_items 升序 = 上游→下游（chainage 下游最大，见 _reach_chainage）
    sorted_items = sorted(list(range(len(line.sections))), key=lambda i: ras_chainage[i])

    from raslite import SteadyProfile

    cross_sections = []
    n = len(sorted_items)

    q_val = hydro.q_override
    if q_val is None or q_val != q_val:
        top_sec = line.sections[sorted_items[0]]     # 最上游
        dq = top_sec.params.design_q
        q_val = dq if (dq is not None and dq == dq) else 50.0

    for sort_idx, original_idx in enumerate(sorted_items):
        sec = line.sections[original_idx]
        info = infos[original_idx]

        # dist_ds = 本断面到其下游断面的距离；最下游（sort_idx == n-1）为 0
        if sort_idx == n - 1:
            dist_ds = 0.0
        else:
            ds_neighbor = sorted_items[sort_idx + 1]   # 下游相邻
            dist_ds = ras_chainage[ds_neighbor] - ras_chainage[original_idx]

        # 局部损失系数：该断面 → 下游那一跨（最下游断面的值用不到，见 HydroConfig）
        c_c, c_e = _loss_coef(hydro, sec.name)
        xs = _to_cross_section(sec, info, dist_ds, c_c, c_e)
        xs.chainage = ras_chainage[original_idx]
        cross_sections.append(xs)

    if hydro.regime == "mixed":
        ds_sec = line.sections[sorted_items[-1]]    # 最下游
        us_sec = line.sections[sorted_items[0]]     # 最上游
        boundary_tuple = (_boundary(hydro, ds_sec, q_val, warnings_out),
                          _boundary(hydro, us_sec, q_val, warnings_out))
    else:
        boundary_sec = (line.sections[sorted_items[-1]] if hydro.regime != "supercritical"
                        else line.sections[sorted_items[0]])
        boundary_tuple = _boundary(hydro, boundary_sec, q_val, warnings_out)

    # 迭代次数按组配置（默认 40，对齐 HEC-RAS）；脏值在此收敛到合法范围
    max_iter = clamp_max_iter(getattr(hydro, "max_iter", HYDRO_MAX_ITER_DEFAULT))
    profile = SteadyProfile(
        sections=cross_sections,
        q=q_val,
        regime=hydro.regime,
        boundary=boundary_tuple,
        max_iter=max_iter,
    )

    ras_results = profile.run()

    hydro_results = [None] * len(line.sections)

    for r in ras_results:
        idx = next((i for i, s in enumerate(line.sections) if s.name == r.section.name), -1)
        if idx != -1:
            # 引擎的告警文本本身不含断面名（它挂在各自断面上），汇总到顶层时补上，
            # 否则"推算完成（含告警）"弹窗里只看到一串"默认取临界水深"，认不出是谁。
            warnings_out.extend(f"{r.section.name}: {w}" for w in r.warnings)
            hydro_results[idx] = HydroResult(
                name=r.section.name,
                chainage=line.chainage[idx] if len(line.chainage) > idx else ras_chainage[idx],
                ws=r.ws,
                crit_ws=r.crit_ws,
                q=r.q,
                area=r.area,
                velocity=r.velocity,
                froude=r.froude,
                alpha=r.alpha,
                conveyance=r.conveyance,
                total_head=r.total_head,
                top_width=r.top_width,
                depth=r.depth,
                defaulted_critical=r.defaulted_critical,
                warnings=r.warnings
            )

    return [res for res in hydro_results if res is not None], warnings_out
