"""结果导出。CSV 部分仅用标准库；xlsx 部分惰性导入 openpyxl。

输出格式沿用原 MATLAB（文件名、列名、小数位数），保证下游流程无需改动。

⚠ **导出坐标的列序**（改动前务必读 `out_xy()` 的说明）：
  内部恒为**测量坐标系** `x=北坐标（纵向）、y=东坐标（横向）`；
  导出按 `Config.export_coord_system` 决定是"原样"还是"交换"。
  所有写坐标的地方都必须经过 `out_xy()`，否则导出坐标会和输入文件对不上
  （表现为关于 y=x 镜像）。**该选项只影响导出的两列内容，不影响任何计算结果。**

⚠ 待回归验证点：
  断面起终点坐标及水位.csv 的"百年一遇水位"一列，MATLAB 用 fprintf('%s', 数值)，
  实际走 num2str 的 short 格式（4 位小数）。此处用 matlab_num2str 近似，
  需用真实数据比对确认。

⚠ 编码：CSV 一律按 `Config.csv_encoding` 写出，默认 `utf-8-sig`（UTF-8 带 BOM）。
  中文 Windows 的 Excel / WPS 打开 CSV 时按系统 ANSI(GBK) 解码，无 BOM 的 UTF-8
  会被误判成 GBK，中文全部变乱码（"断面" → "鏂潰"）。带 BOM 即可正常识别。
  此处刻意**不沿用** MATLAB 的 GBK 行为——旧版 Excel 只认 ANSI，
  现代 Excel/WPS/其他工具都能正确读带 BOM 的 UTF-8，兼容面更宽。
"""

from __future__ import annotations

import csv
import math
import os
from typing import Optional

from .config import Config
from .model import ProfileLine, Project, Section, SectionResult, TerrainInfo, HydroResult
from .interp import edge_point
from .section_html import section_html
from .bridge_outline import analyze_dam_for_section, analyze_outline_for_section


def matlab_num2str(v: float) -> str:
    """近似 MATLAB num2str 的默认（short）格式：整数不带小数，其余 4 位小数。"""
    if v != v:
        return ""
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return f"{v:.4f}"


#: 导出坐标系的取值 -> 界面文案。改这里就够了，界面直接读它。
COORD_SYSTEMS: dict[str, str] = {
    "survey": "测量坐标系（X=北坐标·纵向，Y=东坐标·横向）",
    "math": "数学坐标系（X=横轴·东向，Y=纵轴·北向）",
}

#: 「一维水面线淹没范围坐标」专用的图标样式码，与设计水位那套 156/172 区分开。
ICON_HYDRO_RANGE_FOUND = 1432        # 求到了左右岸水面交点
ICON_HYDRO_RANGE_NOT_FOUND = 2014    # 该侧岸线全在水位以下，退回该侧岸顶


def out_xy(x: float, y: float, coord_system: str = "survey") -> tuple[float, float]:
    """内部坐标（x=北、y=东）-> 导出坐标。**所有写坐标的地方都必须经过它。**

    内部恒为**测量坐标系**（`x = 北坐标·纵向`、`y = 东坐标·横向`），
    导出按 `cfg.export_coord_system` 决定，见 `config.Config` 里该字段的说明：

      * `"survey"`（默认）—— 测量坐标系：X=北、Y=东 → **与内部一致，不换**
      * `"math"`          —— 数学坐标系：X=横轴(东)、Y=纵轴(北) → **交换**

    ⚠ 换与不换只影响写出去的两列内容，**不影响任何计算结果**。
      "内部什么就写什么"这个直觉在 `math` 档下是错的，别把分支删掉。
    """
    if coord_system == "math":
        return y, x
    return x, y


def endpoint_xy_str(sec: Section, coord_system: str = "survey") -> str:
    """断面起终点平面坐标串：'起点X,起点Y;终点X,终点Y'，三位小数。

    对应原 MATLAB `A.duanmianXY`，格式与列名沿用原程序；
    X/Y 的含义随导出坐标系（见 `out_xy`）。
    """
    x1, y1 = out_xy(sec.x[0], sec.y[0], coord_system)
    x2, y2 = out_xy(sec.x[-1], sec.y[-1], coord_system)
    return f"{x1:.3f},{y1:.3f};{x2:.3f},{y2:.3f}"


def _write_xy_rows(w, sec: Section, lp, ls, rp, rs,
                   coord_system: str = "survey") -> None:
    """写一个断面的左岸(Z)、右岸(Y)两条淹没交点记录。

    注意行首的 Z / Y 是原 MATLAB 的**岸别**记号（Z=左岸、Y=右岸），与坐标轴无关。
    """
    if lp is not None:
        ox, oy = out_xy(lp[0], lp[1], coord_system)
        w.writerow([f"{sec.name}Z", f"{ox:.6f}", f"{oy:.6f}", ls])
    if rp is not None:
        ox, oy = out_xy(rp[0], rp[1], coord_system)
        w.writerow([f"{sec.name}Y", f"{ox:.6f}", f"{oy:.6f}", rs])


def _disaster_row(sec: Section, res: SectionResult, info: TerrainInfo, cfg: Config):
    """成灾水位那一行；本断面没有合法成灾水位索引时返回 None。

    ⚠ 必须取**本断面**的 info。旧实现写成遍历全部 infos 取最后一个满足边界条件的，
      索引会串到别的断面，导致坐标算错——同一条纵断面线上各断面点数相近时，
      几乎每个断面都会错。单断面的测试恰好掩盖了这个问题。
    """
    if not (0 <= info.disaster_idx < sec.n_points):
        return None
    label = (f"{sec.name}成灾水位:{matlab_num2str(info.disaster_level)}"
             f"成灾流量:{matlab_num2str(res.disaster_flow)}")
    ox, oy = out_xy(sec.x[info.disaster_idx], sec.y[info.disaster_idx],
                    cfg.export_coord_system)
    return [label, f"{ox:.6f}", f"{oy:.6f}", cfg.ICON_DISASTER]


def export_inundation_csv(path: str, sections: list[Section],
                          results: list[SectionResult], infos: list[TerrainInfo],
                          cfg: Config) -> None:
    """淹没线坐标 CSV（原 MATLAB 口径）：名称,平面坐标X,平面坐标Y,图标样式

    内容为 Hs1（设计水位+加高）的左右岸交点，附可选的成灾水位行。
    """
    with open(path, "w", encoding=cfg.csv_encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(["名称", "平面坐标X", "平面坐标Y", "图标样式"])
        for sec, res, info in zip(sections, results, infos):
            _write_xy_rows(w, sec, res.left_point, res.left_status,
                           res.right_point, res.right_status,
                           cfg.export_coord_system)
            if cfg.output_disaster_level:
                row = _disaster_row(sec, res, info, cfg)
                if row is not None:
                    w.writerow(row)


def export_range_csv(path: str, sections: list[Section],
                     results: list[SectionResult], cfg: Config,
                     raised: bool) -> None:
    """淹没范围坐标 CSV（只含左右岸交点，不含成灾水位）。

    raised=True  -> 设计水位加高（Hs1 = Hs + 加高幅度）的淹没范围
    raised=False -> 设计水位（Hs）的淹没范围
    """
    with open(path, "w", encoding=cfg.csv_encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(["名称", "平面坐标X", "平面坐标Y", "图标样式"])
        for sec, res in zip(sections, results):
            if raised:
                _write_xy_rows(w, sec, res.left_point, res.left_status,
                               res.right_point, res.right_status,
                               cfg.export_coord_system)
            else:
                _write_xy_rows(w, sec, res.left_point_hs, res.left_status_hs,
                               res.right_point_hs, res.right_status_hs,
                               cfg.export_coord_system)


def export_disaster_csv(path: str, sections: list[Section],
                        results: list[SectionResult], infos: list[TerrainInfo],
                        cfg: Config) -> None:
    """成灾水位坐标 CSV：只含成灾水位那一行（格式同淹没线坐标）。"""
    with open(path, "w", encoding=cfg.csv_encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(["名称", "平面坐标X", "平面坐标Y", "图标样式"])
        for sec, res, info in zip(sections, results, infos):
            row = _disaster_row(sec, res, info, cfg)
            if row is not None:
                w.writerow(row)


def export_rating_csv(path: str, sections: list[Section],
                      results: list[SectionResult],
                      encoding: str = "utf-8-sig") -> None:
    """水位流量关系曲线 CSV：每断面一段，空行分隔。"""
    with open(path, "w", encoding=encoding, newline="") as f:
        for sec, res in zip(sections, results):
            f.write(f"断面={sec.name}\n")
            f.write("水位/m,流量/m3/s,面积/m2,湿周,顶宽/m\n")
            for h, q, a, p, b in zip(res.hvec, res.qvec, res.avec, res.pvec, res.bvec):
                f.write(f"{h:.6f},{q:.6f},{a:.6f},{p:.6f},{b:.6f}\n")
            f.write("\n")


def export_endpoint_csv(path: str, sections: list[Section],
                        results: list[SectionResult],
                        encoding: str = "utf-8-sig",
                        coord_system: str = "survey") -> None:
    """断面起终点坐标及水位 CSV：名称,平面坐标[X + Y],百年一遇水位（m）"""
    with open(path, "w", encoding=encoding, newline="") as f:
        f.write("名称,平面坐标[X + Y],百年一遇水位（m）\n")
        for sec, res in zip(sections, results):
            f.write(f'{sec.name},"{endpoint_xy_str(sec, coord_system)}",'
                    f'{matlab_num2str(res.design_level)}\n')


def export_endpoint_html_csv(path: str, sections: list[Section],
                             results: list[SectionResult],
                             infos: list[TerrainInfo],
                             cfg: Config) -> None:
    """断面起终点坐标及水位（带横断面预览）CSV。

    前两列与 `export_endpoint_csv` **完全一致**（名称、平面坐标[X + Y]），
    第三列名为 `Comment`，内容是该断面的**自包含单行 HTML**（`section_html`
    生成）——供支持富文本的查看端直接渲染，不依赖任何外部资源。

    ⚠ 第三列里既有逗号也有双引号，必须走 `csv.writer` 自动加引号/转义；
      手写 `f.write` 拼字符串会把整行拆散。
    """
    with open(path, "w", encoding=cfg.csv_encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(["名称", "平面坐标[X + Y]", "Comment"])
        for sec, res, info in zip(sections, results, infos):
            w.writerow([sec.name,
                        endpoint_xy_str(sec, cfg.export_coord_system),
                        section_html(sec, info, res, cfg)])


def export_hydro_csv(path: str, results: list[HydroResult]):
    """导出一维水面线推算结果表。

    列名沿用老版一维水面线要素表：断面名/里程/计算水位/临界水位/流量/过水面积/平均流速/动能修正系数/弗鲁德数/摩阻坡降/水头损失...
    NaN 写入为空字符串。
    """
    headers = [
        "断面名", "里程 (m)", "计算水位 (m)", "临界水位 (m)",
        "流量 (m³/s)", "过水面积 (m²)", "平均流速 (m/s)", "动能修正系数",
        "弗鲁德数", "输水能力", "总水头 (m)", "水面宽 (m)", "水深 (m)", "告警"
    ]

    def fmt(v: float) -> str:
        if v != v or v is None:
            return ""
        return f"{v:.4f}"

    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        for r in results:
            warnings_str = "; ".join(r.warnings) if r.warnings else ""
            if r.defaulted_critical:
                if warnings_str:
                    warnings_str = "Defaulted Critical; " + warnings_str
                else:
                    warnings_str = "Defaulted Critical"

            row = [
                r.name,
                fmt(r.chainage),
                fmt(r.ws),
                fmt(r.crit_ws),
                fmt(r.q),
                fmt(r.area),
                fmt(r.velocity),
                fmt(r.alpha),
                fmt(r.froude),
                fmt(r.conveyance),
                fmt(r.total_head),
                fmt(r.top_width),
                fmt(r.depth),
                warnings_str
            ]
            writer.writerow(row)


def export_hydro_range_csv(path: str, sections: list[Section],
                           hydro_results: list[Optional[HydroResult]],
                           infos: list[TerrainInfo],
                           cfg: Config) -> int:
    """一维水面线淹没范围坐标 CSV，返回跳过的断面数。

    格式与「设计水位淹没范围坐标」完全一致（名称 / 平面坐标X / 平面坐标Y / 图标样式），
    区别只有两点：
      1. 水面高程取**一维推算水位** `HydroResult.ws`（不是 Hs / Hs1）；
      2. 图标样式用专用码：
           1432 = 该侧求到了水面交点
           2014 = 该侧岸线全在水位以下，退回该侧岸顶（与 156/172 同一套"未找到"语义）

    `hydro_results` 需与 `sections` **逐项对齐**（缺项用 None 占位）；
    ws 为 NaN（推算失败）的断面整断面跳过，不写 Z/Y 行。
    """
    skipped = 0
    with open(path, "w", encoding=cfg.csv_encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(["名称", "平面坐标X", "平面坐标Y", "图标样式"])
        for sec, hr, info in zip(sections, hydro_results, infos):
            if hr is None or hr.ws != hr.ws:
                skipped += 1
                continue
            # 左岸记 Z、右岸记 Y（原 MATLAB 的岸别记号，与坐标轴无关）
            for side, suffix, fallback_idx in (("left", "Z", info.zmax_idx),
                                               ("right", "Y", info.ymax_idx)):
                pt, status = edge_point(sec, cfg, sec.z, hr.ws,
                                        info.dmin_idx, side, fallback_idx)
                if pt is None:
                    skipped += 1
                    continue
                icon = (ICON_HYDRO_RANGE_FOUND if status == cfg.ICON_FOUND
                        else ICON_HYDRO_RANGE_NOT_FOUND)
                ox, oy = out_xy(pt[0], pt[1], cfg.export_coord_system)
                w.writerow([f"{sec.name}{suffix}", f"{ox:.6f}", f"{oy:.6f}", icon])
    return skipped


#: 「桥坝信息表」列名（桥涵与坝导出为同一张表）。
BRIDGE_DAM_HEADER = [
    "名称", "类型", "沟宽", "沟深", "断面形态", "断面面积",
    "雍水水面比降", "雍水深泓线长度", "阻水面积比", "库容",
]


def _bd_num(value, nd: int) -> str:
    """桥坝信息表数值格式：NaN/Inf/非法值写空串，其余固定小数位。"""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(x):
        return ""
    return f"{x:.{nd}f}"


def _bd_ratio_pct(value) -> str:
    """阻水面积比按整数百分比（与界面显示一致，如 68%、100%）；无值写空。"""
    try:
        x = float(value)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(x):
        return ""
    return f"{x * 100.0:.0f}%"


def bridge_dam_rows(project: Project) -> list[list[str]]:
    """汇总整个工程所有桥涵（A）与坝（B）的桥坝信息表数据行。

    每个断面内先列桥涵（A）再列坝（B）；「断面形态」固定为 E。
    """
    rows: list[list[str]] = []
    for line in (getattr(project, "profile_lines", None) or []):
        for sec in (getattr(line, "sections", None) or []):
            for b in (getattr(sec, "bridge_outlines", None) or []):
                res = analyze_outline_for_section(sec, b)
                rows.append([
                    b.name, "A",
                    _bd_num(res.trench_width, 2),
                    _bd_num(res.trench_depth, 2),
                    "E",
                    _bd_num(res.section_area, 2),
                    _bd_num(res.backwater_slope, 5),
                    _bd_num(res.backwater_length, 2),
                    _bd_ratio_pct(res.blockage_ratio),
                    _bd_num(res.storage, 3),
                ])
            for d in (getattr(sec, "dam_outlines", None) or []):
                res = analyze_dam_for_section(sec, d)
                rows.append([
                    d.name, "B",
                    _bd_num(res.trench_width, 2),
                    _bd_num(res.trench_depth, 2),
                    "E",
                    _bd_num(res.section_area, 2),
                    _bd_num(res.backwater_slope, 5),
                    _bd_num(res.backwater_length, 2),
                    _bd_ratio_pct(res.blockage_ratio),
                    _bd_num(res.storage, 3),
                ])
    return rows


def export_bridge_dam_csv(path: str, project: Project,
                          cfg: Optional[Config] = None) -> int:
    """导出「桥坝信息表」CSV：桥涵与坝合为一张表，返回数据行数。

    列：名称、类型（桥 A / 坝 B）、沟宽、沟深、断面形态（全部 E）、断面面积、
    雍水水面比降、雍水深泓线长度、阻水面积比、库容。沟宽/沟深/断面面积/
    长度保留 2 位小数，比降 5 位小数，阻水面积比按整数百分比（如 68%），
    库容保留 3 位小数（万 m³）；无法计算的项写空。编码跟随
    `cfg.csv_encoding`（默认 UTF-8 带 BOM）。
    """
    encoding = getattr(cfg, "csv_encoding", "utf-8-sig") if cfg is not None else "utf-8-sig"
    rows = bridge_dam_rows(project)
    with open(path, "w", encoding=encoding, newline="") as f:
        w = csv.writer(f)
        w.writerow(BRIDGE_DAM_HEADER)
        w.writerows(rows)
    return len(rows)


def export_section_names_xlsx(path: str, names: list[str]) -> None:
    """断面编号参考 xlsx（对应原 xlswrite(..., 'A2')）。需要 openpyxl。"""
    try:
        from openpyxl import Workbook
    except ImportError as e:      # pragma: no cover - 依赖未装时
        raise RuntimeError("导出 xlsx 需要 openpyxl，请先安装依赖") from e

    wb = Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    for i, name in enumerate(names, start=2):
        ws.cell(row=i, column=1, value=name)
    wb.save(path)


def export_all(project: Project,
               results: dict[str, SectionResult],
               infos: dict[str, TerrainInfo],
               cfg: Config,
               out_dir: Optional[str] = None,
               options: Optional[dict[str, bool]] = None,
               warnings: Optional[list[str]] = None) -> list[str]:
    """按纵断面线分目录导出全部结果，返回生成的文件路径列表。

    warnings：出参。传入一个 list 时，会把"一维水面线要素表导出失败"这类
    **非致命**问题写进去（core 层不认识界面，所以用出参照搬，与
    `reader.load_folder` 的 `xy_report` 同一套路）。

    options 接受一个字典来控制哪些类型的文件被导出：
      'inundation': 淹没线坐标输出结果.csv
      'rating': 水位流量关系曲线.csv
      'endpoint': 断面起终点坐标及水位.csv
      'endpoint_html': 断面起终点坐标及水位（带横断面预览）.csv（Comment 列放单行 HTML）
      'range_raised': 设计水位加高淹没范围坐标.csv
      'range_design': 设计水位淹没范围坐标.csv
      'disaster': 成灾水位坐标.csv
      'hydro1d': 一维水面线要素表.csv
      'hydro_range': 一维水面线淹没范围坐标.csv（桌面默认不导出）
      'bridge_dam': 桥坝信息表.csv（整个工程一张表：桥=A、坝=B、断面形态=E）

    如果 options 为 None，默认全部导出（如果 cfg 及 line 允许的话）。
    """
    out_dir = out_dir or cfg.output_dir
    written: list[str] = []

    if options is None:
        options = {
            'inundation': True, 'rating': True, 'endpoint': True,
            'range_raised': True, 'range_design': True, 'disaster': True
        }

    for line in project.profile_lines:
        line_dir = out_dir if len(project.profile_lines) == 1 else os.path.join(out_dir, line.name)
        os.makedirs(line_dir, exist_ok=True)

        secs = line.sections
        res_list = [results[s.name] for s in secs]
        info_list = [infos[s.name] for s in secs]

        if options.get('inundation', True):
            p1 = os.path.join(line_dir, f"{line.name}淹没线坐标输出结果.csv")
            export_inundation_csv(p1, secs, res_list, info_list, cfg)
            written.append(p1)

        if options.get('rating', True):
            p2 = os.path.join(line_dir, f"{line.name}水位流量关系曲线.csv")
            export_rating_csv(p2, secs, res_list, cfg.csv_encoding)
            written.append(p2)

        if options.get('endpoint', True):
            p3 = os.path.join(line_dir, "断面起终点坐标及水位.csv")
            export_endpoint_csv(p3, secs, res_list, cfg.csv_encoding,
                                cfg.export_coord_system)
            written.append(p3)

        if options.get('endpoint_html', False):
            p3b = os.path.join(line_dir, "断面起终点坐标及水位（带横断面预览）.csv")
            try:
                export_endpoint_html_csv(p3b, secs, res_list, info_list, cfg)
                written.append(p3b)
            except Exception as e:
                if warnings is not None:
                    warnings.append(
                        f"{line.name}: 断面起终点坐标及水位（带横断面预览）导出失败（{e}）")

        if options.get('range_raised', True):
            p4 = os.path.join(line_dir, f"{line.name}设计水位加高淹没范围坐标.csv")
            export_range_csv(p4, secs, res_list, cfg, raised=True)
            written.append(p4)

        if options.get('range_design', True):
            p5 = os.path.join(line_dir, f"{line.name}设计水位淹没范围坐标.csv")
            export_range_csv(p5, secs, res_list, cfg, raised=False)
            written.append(p5)

        if cfg.output_disaster_level and options.get('disaster', True):
            p6 = os.path.join(line_dir, f"{line.name}成灾水位坐标.csv")
            export_disaster_csv(p6, secs, res_list, info_list, cfg)
            written.append(p6)

        # 一维推算：两个导出项共用**一次**重算（每线只跑一遍推算）
        need_hydro = (options.get('hydro1d', True)
                      or options.get('hydro_range', False))
        if need_hydro:
            from .hydro1d import compute_line_profile
            from .model import HydroConfig
            hydro_res: list = []
            try:
                hydro_cfg = (line.hydro_config if line.hydro_config is not None
                             else HydroConfig())
                hydro_res, _ = compute_line_profile(line, cfg, hydro_cfg)
            except Exception as e:
                if warnings is not None:
                    warnings.append(
                        f"{line.name}: 一维推算失败，一维相关的导出文件均未生成（{e}）")

            if hydro_res:
                if options.get('hydro1d', True):
                    p7 = os.path.join(line_dir, f"{line.name}一维水面线要素表.csv")
                    try:
                        export_hydro_csv(p7, hydro_res)
                        written.append(p7)
                    except Exception as e:
                        if warnings is not None:
                            warnings.append(
                                f"{line.name}: 一维水面线要素表导出失败（{e}）")

                if options.get('hydro_range', False):
                    # 按名字对齐到 secs：compute_line_profile 可能缺项，不能直接 zip
                    by_name = {r.name: r for r in hydro_res}
                    hr_list = [by_name.get(s.name) for s in secs]
                    p8 = os.path.join(
                        line_dir, f"{line.name}一维水面线淹没范围坐标.csv")
                    try:
                        skipped = export_hydro_range_csv(
                            p8, secs, hr_list, info_list, cfg)
                        written.append(p8)
                        if skipped and warnings is not None:
                            warnings.append(
                                f"{line.name}: 一维水面线淹没范围坐标有 {skipped} 处未写出"
                                f"（推算失败，或该侧岸线全在水位以下且无岸顶可退）")
                    except Exception as e:
                        if warnings is not None:
                            warnings.append(
                                f"{line.name}: 一维水面线淹没范围坐标导出失败（{e}）")

    # 桥坝信息表：整个工程汇总为一张表，写在导出根目录（不按纵断面线拆分）
    if options.get('bridge_dam', False):
        p_bd = os.path.join(out_dir, "桥坝信息表.csv")
        try:
            export_bridge_dam_csv(p_bd, project, cfg)
            written.append(p_bd)
        except Exception as e:
            if warnings is not None:
                warnings.append(f"桥坝信息表导出失败（{e}）")

    return written
