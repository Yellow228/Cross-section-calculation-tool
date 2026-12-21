"""主窗口：顶部菜单栏 + 左侧纵断面线/断面树，右侧三个可视化 Tab。

「计算设置」与「批量参数设置」放在顶部菜单栏，点一下弹出**非模态**面板——
调阈值时要能一边改一边看右侧三张图跟着变，模态窗口会把交互挡死。
"""

from __future__ import annotations

import os
import sys
import traceback

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QDialog, QFileDialog, QGroupBox, QHBoxLayout, QLabel,
                              QListWidget, QListWidgetItem, QMainWindow,
                              QMessageBox, QPushButton, QSplitter, QTabWidget,
                              QVBoxLayout, QWidget)

from core import params as P
from core import project_io
from core import slope as slope_mod
from core.config import Config
from core.exporter import (COORD_SYSTEMS, export_all,
                           export_bridge_dam_csv)
from core.model import Project, SectionResult, TerrainInfo
from core.reader import load_folder
from core.solver import solve_section
from core import version as version_mod

from core.chainage import compute_chainage
from .dialogs import (AboutDialog, BatchDialog, DisasterDialog,
                      SettingsDialog, SlopeDialog, ZoneDialog,
                      ExportOptionsDialog, XYOrderDialog)
from .param_panel import ParamPanel
from .profile_view import ProfileView
from .rating_view import RatingView
from .section_editor import SectionEditorDialog
from .section_view import PICK_LABELS, SectionView
from .loss_dialog import LossDialog
from .bridge_dialog import BridgeDialog
from .bridge_outline_dialog import BridgeOutlineDialog
from .dam_dialog import DamDialog
from core.bridge_outline import (analyze_dam_for_section,
                                analyze_outline_for_section,
                                clamp_backwater_ratio,
                                validate_dam_name,
                                validate_name as validate_bridge_name)
from core.model import BridgeOutline, DamOutline

# 载入数据后自动填补空参数用的默认值（原「参数集 xlsx」不提供，见 Q12）。
# 只是让三张图不至于空着的兜底值，用户需按实际取值修改。
DEFAULT_ROUGHNESS = 0.03
DEFAULT_SLOPE = 0.005
DEFAULT_DESIGN_Q = 50.0


def _try_apply_override(sec, **changes) -> list[str]:
    """把一处手动设定"试装"到断面上，校验通过才留下；不通过则原样还原。

    为什么不做"先检查再写入"的写法：手动设定是**互相耦合**的三个值
    （深泓点 / 两侧分区边界 / 成灾水位），合法性只能整组判断——
    例如把深泓点挪到左边界右侧，单独看每个值都合理，合起来却讲不通。
    所以干脆先写进去、跑一遍 `Section.override_errors()`、有错再回滚。

    返回错误列表；空列表表示已写入。
    """
    old = {k: getattr(sec, k) for k in changes}
    for k, v in changes.items():
        setattr(sec, k, v)
    errs = sec.override_errors()
    if errs:
        for k, v in old.items():
            setattr(sec, k, v)
    return errs


def _write_params(sec, rec: dict, zone: bool) -> None:
    """把批量填写表格的一行写进断面参数。

    **NaN 表示「该字段不动」**——表格里留空就是不改这一项，
    这样从 Excel 粘一列时不会顺手把别的列清掉。

    糙率分区：勾选了分区就写三个分区糙率；没勾选则把它们清回 `None`。
    注意 `None` 的语义是「留空、回退统一糙率」，与 NaN（未填写）不同，
    不能混为一谈。
    """
    p = sec.params
    for key in ("design_q", "slope", "roughness"):
        v = rec.get(key)
        if v is not None and v == v:            # 非 NaN
            setattr(p, key, float(v))
    if zone:
        for key in ("roughness_main", "roughness_left", "roughness_right"):
            v = rec.get(key)
            setattr(p, key, None if (v is None or v != v) else float(v))
    else:
        p.roughness_main = None
        p.roughness_left = None
        p.roughness_right = None


def app_root() -> str:
    """程序根目录。打包后是 exe 所在目录，源码运行时是工程根目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def default_data_dir() -> str:
    """找一个合理的数据目录默认值（打包后 datas 可能在 _internal 下）。"""
    base = app_root()
    for cand in (os.path.join(base, "data"),
                 os.path.join(base, "_internal", "data"),
                 os.path.join(os.getcwd(), "data")):
        if os.path.isdir(cand):
            return cand
    return os.path.join(base, "data")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle(version_mod.APP_NAME + version_mod.title_suffix())
        self.resize(1500, 900)

        self.cfg = Config()
        self.cfg.output_dir = os.path.join(app_root(), "output")
        self.data_dir = default_data_dir()
        self.project: Project | None = None
        self.results: dict[str, SectionResult] = {}
        self.infos: dict[str, TerrainInfo] = {}
        self.warnings: list[str] = []

        # ---- 工程文件状态 ----
        self.current_path: str | None = None   # 当前 .dmprj 路径；None = 从未保存
        self.data_source: dict = {}            # {"dir": ..., "files": [...]}
        self._dirty = False                    # 有未保存改动

        self._build_ui()
        self._refresh_line_list()
        self._update_title()

    # ---------------- 界面 ----------------
    def _build_ui(self):
        # ---- 顶部菜单栏：设置面板都做成点开的非模态窗口 ----
        self.dlg_settings = SettingsDialog(self.cfg, self)
        self.dlg_batch = BatchDialog(self)
        self.dlg_slope = SlopeDialog(self)

        # 一维水面线推算窗口：与手动调节面板同款——只构造一次，
        # 由 set_project / set_current_line 推上下文，跟随左侧选中的线；
        # 窗口内换组时主界面左侧也跟着切（复用手动面板的处理器）。
        from .hydro1d_dialog import Hydro1DDialog
        self.dlg_hydro1d = Hydro1DDialog(self)
        self.dlg_hydro1d.config_applied.connect(self._on_hydro_applied)
        self.dlg_hydro1d.groupChanged.connect(self._on_manual_group_changed)

        # 逐断面局部损失系数（收缩/扩张）：与一维推算配套，只影响一维水面线
        self.dlg_loss = LossDialog(self)
        self.dlg_loss.applied.connect(self._on_loss_applied)
        self.dlg_loss.groupChanged.connect(self._on_manual_group_changed)

        # 桥断面投影面板：只影响断面图显示（不改计算结果）
        self.dlg_bridge = BridgeDialog(self)
        self.dlg_bridge.applied.connect(self._on_bridge_applied)
        self.dlg_bridge.groupChanged.connect(self._on_manual_group_changed)

        # 桥涵信息窗口：本组手动点画的桥涵（上/下缘轮廓）与面积统计
        self.dlg_bridge_outline = BridgeOutlineDialog(self)
        self.dlg_bridge_outline.createRequested.connect(self._on_bridge_outline_create)
        self.dlg_bridge_outline.editRequested.connect(self._on_bridge_outline_edit)
        self.dlg_bridge_outline.renameRequested.connect(self._on_bridge_renamed)
        self.dlg_bridge_outline.deleteRequested.connect(self._on_bridge_deleted)
        self.dlg_bridge_outline.locateRequested.connect(self._on_bridge_located)
        self.dlg_bridge_outline.ratioChanged.connect(self._on_bridge_ratio_changed)
        self.dlg_bridge_outline.visibilityChanged.connect(
            self._on_bridge_visibility_changed)
        self.dlg_bridge_outline.groupChanged.connect(self._on_manual_group_changed)
        self.dlg_bridge_outline.exportRequested.connect(
            self._export_bridge_dam_csv)

        # 坝信息窗口：本组手动点画的坝（只有坝顶线）与面积统计
        self.dlg_dam = DamDialog(self)
        self.dlg_dam.createRequested.connect(self._on_dam_outline_create)
        self.dlg_dam.editRequested.connect(self._on_dam_outline_edit)
        self.dlg_dam.renameRequested.connect(self._on_dam_renamed)
        self.dlg_dam.deleteRequested.connect(self._on_dam_deleted)
        self.dlg_dam.locateRequested.connect(self._on_dam_located)
        self.dlg_dam.ratioChanged.connect(self._on_dam_ratio_changed)
        self.dlg_dam.visibilityChanged.connect(self._on_dam_visibility_changed)
        self.dlg_dam.groupChanged.connect(self._on_manual_group_changed)
        self.dlg_dam.exportRequested.connect(self._export_bridge_dam_csv)

        self.dlg_settings.changed.connect(self._on_settings_changed)
        self.dlg_settings.thresholdsChanged.connect(self._on_thresholds_changed)
        self.dlg_settings.exportChanged.connect(self._on_export_settings_changed)
        self.dlg_settings.viewChanged.connect(self._on_view_settings_changed)
        self.dlg_settings.xyOrderRequested.connect(self._on_xy_order_requested)
        self.dlg_batch.applyRequested.connect(self._apply_batch_from_dialog)
        self.dlg_batch.groupChanged.connect(self._on_batch_group_changed)
        self.dlg_batch.zoneChanged.connect(self._on_batch_zone_changed)
        self.dlg_slope.applied.connect(self._on_slopes_applied)

        # ---- 手动调节（Q14）：两个面板都不提供数值输入，靠图上拾取 ----
        self.dlg_zone = ZoneDialog(self)
        self.dlg_disaster = DisasterDialog(self)
        self.dlg_about = AboutDialog(self)

        # ---- 横断面编辑（改测点高程 / 起点距 / 增删点）----
        self.dlg_edit = SectionEditorDialog(self)
        self.dlg_edit.edited.connect(self._on_section_edited)
        self.dlg_edit.notice.connect(self._on_section_edit_notice)

        for d in (self.dlg_zone, self.dlg_disaster):
            d.pickRequested.connect(self._on_manual_pick)
            d.clearRequested.connect(self._on_manual_cleared)
            d.resetGroupRequested.connect(self._on_manual_reset_group)
            d.groupChanged.connect(self._on_manual_group_changed)
            d.sectionActivated.connect(self._on_manual_section_activated)
            d.valuesChanged.connect(self._on_manual_values_changed)

        mb = self.menuBar()
        self._build_file_menu(mb)

        # 「编辑」管的是**断面几何本身**（测点的高程 / 起点距 / 增删点）；
        # 「分区调节」「成灾水位」管的是叠加在几何之上的手动覆盖值，两者不同。
        m_edit = mb.addMenu("编辑")
        act_edit_sec = m_edit.addAction("编辑当前横断面…")
        act_edit_sec.setToolTip("打开新窗口编辑选中横断面的测点："
                                "左侧表格直接改数值，右侧断面图可拖动测点")
        act_edit_sec.triggered.connect(self._open_section_editor)

        m_edit.addSeparator()

        act_export_params = m_edit.addAction("导出参数数据")
        act_export_params.setToolTip("将所有横断面的设计流量、糙率导出为 CSV 格式表格")
        act_export_params.triggered.connect(self._export_params_csv)

        act_import_params = m_edit.addAction("导入参数数据")
        act_import_params.setToolTip("从 CSV 格式表格导入并更新横断面的设计流量、糙率")
        act_import_params.triggered.connect(self._import_params_csv)

        act_match_q = m_edit.addAction("根据地理位置匹配流量")
        act_match_q.setToolTip(
            "用一张流量点位表（名称/平面坐标X/平面坐标Y/流量），按各断面深泓点的"
            "平面坐标就近匹配设计流量；先出预览表逐行确认，再写入。")
        act_match_q.triggered.connect(self._match_flow_by_location)

        act_set = mb.addAction("计算设置")
        act_set.setToolTip("断面模式 / 水位步长 / 桩号原点 / 陡坡·缓坡阈值 / CSV 编码")
        act_set.triggered.connect(self.dlg_settings.popup)
        # 批量参数设置：批量填写 + 按纵断面推算比降 + 局部损失系数
        m_batch = mb.addMenu("批量参数设置")
        m_batch.setToolTip("批量参数相关功能：批量填写、按纵断面推算比降、局部损失系数")
        act_batch = m_batch.addAction("批量填写")
        act_batch.setToolTip(
            "按页签（流量 / 比降 / 糙率）批量填写当前组的断面参数；支持从 Excel 粘贴")
        act_batch.triggered.connect(self._open_batch_dialog)
        act_slope = m_batch.addAction("按纵断面推算比降")
        act_slope.setToolTip("用纵断面实测数据推算各断面的河道平均比降（先出建议值再确认）")
        act_slope.triggered.connect(self._open_slope_dialog)
        act_loss = m_batch.addAction("局部损失系数")
        act_loss.setToolTip(
            "逐断面设置收缩/扩张系数。留空 = 用默认值（收缩 0.1 / 扩张 0.3）；"
            "系数作用于「本断面→下游断面」这一跨，最下游断面的值不生效。")
        act_loss.triggered.connect(self._open_loss_dialog)
        act_hydro = mb.addAction("一维水面线推算")
        act_hydro.setToolTip("RASlite 引擎：一维水面线推算")
        act_hydro.triggered.connect(self._open_hydro_dialog)
        act_zone = mb.addAction("分区调节")
        act_zone.setToolTip(
            "手动指定深泓点与分区边界。只能在断面形态图上拾取实测测点；"
            "跟随左侧当前选中的断面。")
        act_zone.triggered.connect(self._open_zone_dialog)
        act_disaster = mb.addAction("成灾水位")
        act_disaster.setToolTip(
            "手动指定成灾水位。只能在断面形态图上拾取实测测点；"
            "跟随左侧当前选中的断面。")
        act_disaster.triggered.connect(self._open_disaster_dialog)
        # 碍洪构筑物：桥断面投影 + 桥涵信息 + 坝信息归入同一菜单栏
        m_barrier = mb.addMenu("碍洪构筑物")
        m_barrier.setToolTip("碍洪构筑物相关功能：桥断面投影、桥涵信息、坝信息")
        act_bridge = m_barrier.addAction("桥断面投影")
        act_bridge.setToolTip(
            "把当前分组保留的桥断面投影叠加到断面图上：按桥断面中点→断面深泓点"
            "就近匹配（自动默认 ≤20 m），也可逐断面手动选择；默认不投影。")
        act_bridge.triggered.connect(self._open_bridge_dialog)
        act_bridge_outline = m_barrier.addAction("桥涵信息")
        act_bridge_outline.setToolTip(
            "本组所有横断面上手动点画的桥涵（下缘红、上缘绿）："
            "新建/重命名/删除/编辑顶点/定位，并展示沟宽、沟深、S_上、S_下、S_结构、"
            "阻水面积比、库容与各孔明细。")
        act_bridge_outline.triggered.connect(self._open_bridge_outline_dialog)
        act_dam = m_barrier.addAction("坝信息")
        act_dam.setToolTip(
            "本组所有横断面上手动点画的坝（只有坝顶线，紫实线；上缘线以下均为坝体）："
            "新建/重命名/删除/编辑顶点/定位，并展示沟宽、沟深、阻水面积比、库容、"
            "S_上、S_结构 与坝体区段明细。")
        act_dam.triggered.connect(self._open_dam_dialog)

        m_help = mb.addMenu("帮助")
        act_about = m_help.addAction("关于…")
        act_about.setToolTip("显示程序版本与构建信息（含 git 提交哈希，可复制）")
        act_about.triggered.connect(self._open_about_dialog)

        self.act_settings = act_set
        self.act_batch = act_batch
        self.act_slope = act_slope
        self.act_zone = act_zone
        self.act_disaster = act_disaster
        self.act_about = act_about
        self.act_edit_sec = act_edit_sec

        self.lst_lines = QListWidget()
        self.lst_lines.currentRowChanged.connect(self._on_line_changed)
        grp_line = QGroupBox("纵断面线")
        vl = QVBoxLayout()
        vl.addWidget(self.lst_lines)
        grp_line.setLayout(vl)

        self.lst_secs = QListWidget()
        self.lst_secs.currentRowChanged.connect(self._on_section_changed)
        # 双击直接开编辑窗口——改断面的入口就在断面列表上，不必去菜单栏找
        self.lst_secs.itemDoubleClicked.connect(
            lambda _item: self._open_section_editor())
        grp_sec = QGroupBox("横断面")
        vs = QVBoxLayout()
        vs.addWidget(self.lst_secs)
        grp_sec.setLayout(vs)

        self.param_panel = ParamPanel()
        self.param_panel.changed.connect(self._on_params_changed)

        left = QVBoxLayout()
        left.addWidget(grp_line, 1)
        left.addWidget(grp_sec, 2)
        left.addWidget(self.param_panel, 3)
        left_w = QWidget()
        left_w.setLayout(left)
        left_w.setMaximumWidth(430)

        # 右侧：三个可视化
        self.view_section = SectionView()
        self.view_rating = RatingView()
        self.view_profile = ProfileView()
        # 把当前 Config 引用注入两个视图：它们的水位线绘制要读 raise_enabled /
        # raise_level（cfg 原地改写，引用稳定即可）。下面两处替换 cfg 时会重绑。
        self.view_section.cfg = self.cfg
        self.view_profile.cfg = self.cfg
        # 断面图把"点了哪个测点"回报给主窗口，由主窗口负责写入与重算。
        # 注意必须在这里连（view_section 刚创建），不能提到上面去。
        self.view_section.picked.connect(self._on_section_picked)
        self.view_section.pickCancelled.connect(lambda: self._set_pick_hint(None))
        self.view_section.pickMissed.connect(self._on_pick_missed)
        self.view_section.bridgeCommitted.connect(self._on_bridge_committed)
        self.view_section.bridgeEdited.connect(self._on_bridge_edited)
        self.view_section.damCommitted.connect(self._on_dam_committed)
        self.view_section.damEdited.connect(self._on_dam_edited)
        self.view_section.bridgeNotice.connect(
            lambda msg: self.lbl_status.setText(msg))
        self.tabs = QTabWidget()
        self.tabs.addTab(self.view_section, "断面形态")
        self.tabs.addTab(self.view_rating, "水位–流量曲线")
        self.tabs.addTab(self.view_profile, "沿河纵剖面")

        split = QSplitter(Qt.Horizontal)
        split.addWidget(left_w)
        split.addWidget(self.tabs)
        split.setStretchFactor(1, 1)

        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 4, 8, 4)
        root.addWidget(split, 1)
        self.lbl_status = QLabel("就绪。请点「文件 → 导入excel数据…」。")
        self.lbl_status.setWordWrap(True)
        root.addWidget(self.lbl_status)

    # ---------------- 载入与计算 ----------------
    # ---------------- 文件菜单 ----------------
    def _build_file_menu(self, mb):
        """「文件」菜单：工程读写 + 数据载入/导出 + 退出。

        工程文件（.dmprj）保存的是**全量快照**——断面几何、纵剖面实测数据、
        每个断面的参数、全部计算设置。打开时不依赖原始 xlsx，
        所以原文件被删或被改都仍能完整还原。
        """
        m = mb.addMenu("文件")

        self.act_new = m.addAction("新建工程")
        self.act_new.setToolTip("清空当前工程，回到未载入状态")
        self.act_new.triggered.connect(self._new_project)

        self.act_open = m.addAction("打开工程…")
        self.act_open.setShortcut("Ctrl+O")
        self.act_open.setToolTip(f"打开工程文件（{project_io.SUFFIX}）")
        self.act_open.triggered.connect(self._open_project)

        m.addSeparator()

        self.act_save = m.addAction("保存")
        self.act_save.setShortcut("Ctrl+S")
        self.act_save.setToolTip("保存到当前工程文件；从未保存过则等同「另存为」")
        self.act_save.triggered.connect(self._save_project)

        self.act_saveas = m.addAction("另存为…")
        self.act_saveas.setShortcut("Ctrl+Shift+S")
        self.act_saveas.triggered.connect(self._save_project_as)

        m.addSeparator()

        self.act_data = m.addAction("导入excel数据…")
        self.act_data.setToolTip("选择存放 xlsx 的目录导入并管理数据")
        self.act_data.triggered.connect(self._pick_and_load)

        self.act_recalc = m.addAction("重新计算")
        self.act_recalc.setShortcut("Ctrl+R")
        self.act_recalc.setToolTip("基于当前参数重新计算")
        self.act_recalc.triggered.connect(self._recalc)

        self.act_export = m.addAction("导出结果…")
        self.act_export.setShortcut("Ctrl+E")
        self.act_export.triggered.connect(self._export)

        m.addSeparator()

        self.act_quit = m.addAction("退出")
        self.act_quit.setShortcut("Ctrl+Q")
        self.act_quit.triggered.connect(self.close)

        self.menu_file = m

    # ---------------- 工程文件读写 ----------------
    def _update_title(self):
        """标题里显示当前工程名与未保存标记。"""
        name = (os.path.basename(self.current_path)
                if self.current_path else "未命名工程")
        mark = " *" if self._dirty else ""
        self.setWindowTitle(f"{name}{mark} — "
                            f"{version_mod.APP_NAME}{version_mod.title_suffix()}")

    def _set_dirty(self, dirty: bool = True):
        if self._dirty != dirty:
            self._dirty = dirty
            self._update_title()

    def _maybe_save(self) -> bool:
        """有未保存改动时先问一句。返回 False 表示用户取消了当前操作。"""
        if self.project is None or not self._dirty:
            return True
        name = (os.path.basename(self.current_path)
                if self.current_path else "未命名工程")
        ans = QMessageBox.question(
            self, "尚未保存",
            f"工程「{name}」有改动尚未保存，是否先保存？",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save)
        if ans == QMessageBox.Cancel:
            return False
        if ans == QMessageBox.Save:
            return self._save_project()
        return True

    def _save_project(self) -> bool:
        if self.project is None:
            QMessageBox.information(self, "提示", "当前没有工程可保存。")
            return False
        if not self.current_path:
            return self._save_project_as()
        return self._write_project(self.current_path)

    def _save_project_as(self) -> bool:
        if self.project is None:
            QMessageBox.information(self, "提示", "当前没有工程可保存。")
            return False
        start = self.current_path or project_io.suggest_path(
            self.project, self.cfg.output_dir or app_root())
        path, _ = QFileDialog.getSaveFileName(
            self, "另存为工程文件", start, project_io.FILE_FILTER)
        if not path:
            return False
        if not path.lower().endswith(project_io.SUFFIX):
            path += project_io.SUFFIX
        return self._write_project(path)

    def _write_project(self, path: str) -> bool:
        self._sync_cfg()            # 保存前把界面上的设置收进配置
        try:
            project_io.save_project(path, self.project, self.cfg,
                                    source=self.data_source)
        except Exception as e:
            QMessageBox.critical(self, "保存失败",
                                 f"{e}\n\n{traceback.format_exc()}")
            return False
        self.current_path = path
        self._set_dirty(False)
        self.lbl_status.setText(
            f"已保存到 {path}　（{len(self.project.profile_lines)} 条纵断面线 / "
            f"{len(self.project.all_sections())} 个横断面，含参数与计算设置）")
        return True

    def _open_project(self):
        if not self._maybe_save():
            return
        start = (os.path.dirname(self.current_path)
                 if self.current_path else self.data_dir)
        path, _ = QFileDialog.getOpenFileName(
            self, "打开工程文件", start, project_io.FILE_FILTER)
        if not path:
            return
        try:
            project, cfg, meta = project_io.load_project(path)
        except Exception as e:
            QMessageBox.critical(self, "打开失败", f"{e}")
            return
        self._adopt_project(project, cfg, meta.get("source") or {}, path, meta)

    def _adopt_project(self, project: Project, cfg: Config, source: dict,
                       path: str | None, meta: dict | None = None):
        """把载入的工程装进界面。"""
        self.project = project
        self.cfg = cfg
        self.view_section.cfg = cfg
        self.view_profile.cfg = cfg
        self.data_source = source or {}
        self.current_path = path

        # 设置面板要刷成新配置，否则界面显示与实际不符。
        # sync_from 内部屏蔽了信号，不会触发重算。
        self.dlg_settings.sync_from(cfg)

        self._solve_all()
        self._refresh_line_list()
        self._refresh_current_views()
        self.param_panel.set_sections(project.all_sections())
        self._set_dirty(False)
        self._update_title()

        msg = (f"已打开 {os.path.basename(path) if path else '工程'}："
               f"{len(project.profile_lines)} 条纵断面线 / "
               f"{len(project.all_sections())} 个横断面。")
        desc = project_io.describe_source(meta or {})
        if desc:
            msg += "　" + desc
        # 工程文件忠实还原保存时的状态。若当时参数就是空的（例如用脚本
        # 直接由 xlsx 生成、跳过了界面的自动填补），这里必须说清，
        # 否则用户会以为「工程文件没保存参数」。
        miss = P.missing_params(project.all_sections())
        if miss:
            msg += (f"　⚠ 其中 {len(miss)} 个断面的参数为空，"
                    f"请用「批量填写」补齐后重新保存。")
        # v5 起内部坐标约定翻转为测量坐标系（x=北、y=东）。
        # 老工程文件里的 x/y 是按旧约定（x=东、y=北）写的，且**不做迁移**
        # （用户决定）：几何与水力结果不受影响（镜像是等距变换），
        # 但导出的平面坐标两列会反。这里只说一句，不擅自改数据。
        if meta and meta.get("version", 0) < 5:
            msg += ("　⚠ 该工程保存于旧格式（v%d），坐标按旧约定存储——"
                    "导出坐标的两列可能相反；如需准确坐标请重新载入原始数据。"
                    % meta.get("version", 0))
        self.lbl_status.setText(msg)

    def _new_project(self):
        if not self._maybe_save():
            return
        self.project = None
        self.results.clear()
        self.infos.clear()
        self.warnings = []
        self.current_path = None
        self.data_source = {}
        self.cfg = Config()
        self.cfg.output_dir = os.path.join(app_root(), "output")
        self.view_section.cfg = self.cfg
        self.view_profile.cfg = self.cfg
        self.dlg_settings.sync_from(self.cfg)
        self._refresh_line_list()
        self._refresh_current_views()
        self._set_dirty(False)
        self._update_title()
        self.lbl_status.setText(
            "已新建空工程。请用「文件 → 导入excel数据…」导入数据。")

    def _pick_and_load(self):
        """菜单「文件 → 导入excel数据…」：打开导入窗口，确认后装载到主界面。

        ⚠ 与 `_load()` 是**两条独立路径**，新导入窗口不会走 `_load()`。
        所以 `_load()` 里那些"载入后必须做的事"这里要自己补齐——
        最容易漏的是 `_fill_missing_params`：漏了它，从界面导入的数据
        参数全是空的，三张图一片空白却没有任何报错。
        """
        from .import_dialog import ImportDataDialog
        dlg = ImportDataDialog(self.project, self.data_dir, self.cfg, self)
        if dlg.exec() != QDialog.Accepted:
            return
        self._sync_cfg()

        # 列序已由对话框自己处理（判不出就当场问、并按用户答案重读，见
        # `ImportDataDialog._read_dir`），这里只接住"没确认"的记号，
        # 供状态栏提示 + 「计算设置 → 坐标列序…」复核。
        self._xy_pending = getattr(dlg, "xy_pending", None) or None

        self.project = dlg.get_project()
        if self.project is None:
            return
        # 导入窗口里选的目录记下来，供下次打开时定位
        if dlg.data_dir:
            self.data_dir = dlg.data_dir
        # 从数据目录载入/修改的数据，还没有对应的 .dmprj 文件
        self.current_path = None
        self.data_source = self._scan_source_files()
        self._set_dirty(True)

        all_secs = self.project.all_sections()
        filled = self._fill_missing_params(all_secs)
        if filled:
            self.dlg_batch.set_result(
                f"导入时自动填补了 {filled} 个断面的参数。请核实后按实际取值修改。",
                ok=False)

        self._solve_all()
        self._refresh_line_list()
        self.param_panel.set_sections(all_secs)

        msg = (f"数据导入完成：{len(self.project.profile_lines)} 条纵断面线，"
               f"{len(all_secs)} 个横断面。")
        if filled:
            msg += (f"　⚠ 参数集缺失，已用默认值（糙率 {DEFAULT_ROUGHNESS:g}、"
                    f"比降 {DEFAULT_SLOPE:g}、Qs {DEFAULT_DESIGN_Q:g}）填补 "
                    f"{filled} 个断面，**请核实后按实际取值修改**。")
        if self._xy_pending:
            msg += "　⚠ 坐标列序未确认，导出的平面坐标两列可能颠倒" \
                   "（可用「计算设置 → 坐标列序…」复核）。"
        self.lbl_status.setText(msg)
        self.dlg_settings.set_xy_status(
            self._xy_summary(getattr(dlg, "xy_report", [])).strip("　 "))
        self._update_title()

    def closeEvent(self, event):
        """关窗口前给未保存的改动一次机会。"""
        if self._maybe_save():
            event.accept()
        else:
            event.ignore()

    def _sync_cfg(self):
        self.dlg_settings.sync_to(self.cfg)

    def _ask_xy_order(self, ask) -> bool | None:
        """弹「坐标列序」确认框。

        返回 True/False = 输入第 1 列是/不是北坐标；None = 用户没确认（关掉了）。
        自动判定失败时由 `_load()` 调用，也可由设置面板的「坐标列序…」手动触发。
        """
        dlg = XYOrderDialog(ask, self)
        if dlg.exec() != QDialog.Accepted:
            return None
        choice = dlg.swap()
        if dlg.write_to_settings():
            # 固化兜底值：下次载入同一批数据不再问（这项没有界面入口）
            self.cfg.first_col_is_north = choice
        return choice

    def _on_xy_order_requested(self):
        """设置面板的「坐标列序…」：手动复核 / 更正输入列序。

        存在的意义：自动判定失败那次弹窗若被用户关掉，旧写法就再无入口——
        数据已按存疑列序载入并落盘，用户只能重开程序碰运气。这里补上正门。
        """
        self._sync_cfg()
        if self.project is None:
            QMessageBox.information(
                self, "坐标列序",
                "还没有载入数据。\n\n"
                "列序在载入时自动判定；判不出来才会弹窗问一次，\n"
                "之后也可以用这个按钮复核。")
            return

        # 让对话框显示"当前是按哪种列序读的"，而不是一张空表。
        cur = self.cfg.first_col_is_north
        pending = getattr(self, "_xy_pending", None) or []
        dlg = XYOrderDialog(pending if pending else
                            [("（当前数据）", None)], self)
        dlg.set_current_hint(
            f"当前按「输入第 1 列是{'北' if cur else '东'}坐标」读取。"
            + ("（该判定未确认——当初的弹窗被关掉了）" if pending else ""))
        if dlg.exec() != QDialog.Accepted:
            return
        choice = dlg.swap()
        if dlg.write_to_settings():
            self.cfg.first_col_is_north = choice
        self._xy_pending = None
        self._load(xy_override=choice)
        self.lbl_status.setText(
            "已按新的输入列序重新载入：输入第 1 列是"
            f"{'北' if choice else '东'}坐标。"
            "（导出的平面坐标两列随之更新，水力结果不受影响。）")

    def _on_settings_changed(self):
        """计算设置里任何一项改动都走这里。

        阈值与桩号原点会改变转折点 -> 分区 -> 整条曲线 -> 成灾水位，
        所以统一整体重算，并把「影响了什么」报出来——
        否则用户改完阈值若图上看不出变化，会以为控件没生效。
        """
        if self.project is None:
            self._sync_cfg()
            return
        self._recalc()
        msg = (f"已按新设置重算：断面模式＝"
               f"{'复式' if self.cfg.compound_mode else '单断面'}，"
               f"dH={self.cfg.dH:g}，陡坡阈值={self.cfg.steep_slope:g}，"
               f"缓坡阈值={self.cfg.turn_slope:g}。")
        self.lbl_status.setText(msg)
        self._set_dirty()          # 计算设置是工程数据的一部分

    def _on_export_settings_changed(self):
        """导出项（坐标系 / CSV 编码）变化：只同步配置，**不重算**。

        这两项都只影响写文件的字节，与几何/水力计算无关，
        重算 30 个断面纯属浪费，还会让状态栏冒出莫名其妙的"已重算"。
        """
        self._sync_cfg()
        show = {"utf-8-sig": "UTF-8 带 BOM", "utf-8": "UTF-8 无 BOM", "gbk": "GBK"}
        coord = COORD_SYSTEMS.get(self.cfg.export_coord_system,
                                 self.cfg.export_coord_system)
        self.lbl_status.setText(
            f"导出设置已更新：坐标系＝{coord}，"
            f"CSV 编码＝{show.get(self.cfg.csv_encoding, self.cfg.csv_encoding)}，"
            f"下次导出即生效（无需重算）。")
        self._set_dirty()

    def _on_view_settings_changed(self):
        """显示项（图例开关）变化：只同步配置并刷新视图，**不重算**。"""
        self._sync_cfg()
        if self.project is not None:
            self._refresh_current_views()
        self._set_dirty()
        self.lbl_status.setText(
            f"图例已{'开启' if self.cfg.show_legend else '关闭'}"
            f"（仅影响断面形态 / 沿河纵剖面图的显示，未重算）。")

    def _on_thresholds_changed(self):
        """仅阈值变化时的提示：突出受影响的断面数。"""
        if self.project is None:
            self._sync_cfg()
            return
        before = {n: i.disaster_level for n, i in self.infos.items()}
        self._recalc()
        changed = [n for n, i in self.infos.items()
                   if n in before and abs(i.disaster_level - before[n]) > 1e-9]
        msg = (f"已按新阈值重算：斜率 >{self.cfg.steep_slope:g} 判为陡坡，"
               f"<{self.cfg.turn_slope:g} 判为转折。")
        if changed:
            shown = "、".join(changed[:6]) + ("…" if len(changed) > 6 else "")
            msg += f"　{len(changed)} 个断面的成灾水位发生变化：{shown}"
        else:
            msg += "　所有断面的成灾水位未变（当前阈值下结果与之前相同）。"
        self.lbl_status.setText(msg)
        self._set_dirty()

    # ---------------- 批量填写 ----------------
    def _open_batch_dialog(self):
        """打开批量填写面板：先把工程与当前组喂进去，表格才有内容。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        self.dlg_batch.set_context(self.project, max(self.lst_lines.currentRow(), 0))
        self.dlg_batch.popup()

    def _on_batch_group_changed(self, index: int):
        """在批量填写窗口里换组时，主界面左侧列表跟着切——避免两处显示不一致。"""
        if self.project is None or index < 0:
            return
        if index < self.lst_lines.count() and self.lst_lines.currentRow() != index:
            self.lst_lines.setCurrentRow(index)

    def _on_batch_zone_changed(self, on: bool):
        """批量窗口的「分区填写」开关同步到主界面参数面板（用户要求的单向同步）。

        只改**显示**，不写数据——真正生效仍要用户点「应用到当前组」。
        粒度差异要留意：批量窗口的开关是**整组**的，参数面板是**当前断面**的，
        所以这里只是让两处看起来一致。
        """
        self.param_panel.set_zone_ui(on)

    def _apply_batch_from_dialog(self, to_all: bool = False):
        """把批量填写表格里的值写回断面参数。

        to_all=False  只写当前组（表格显示哪组就写哪组）
        to_all=True   把当前组的值套用到**所有**纵断面线

        「应用到全部组」需要一个统一值：各组断面数不同（2~7 个），无法逐行对位。
        所以本组该列有多个不同值时直接拒绝并说明原因，而不是替用户猜一个。
        """
        if self.project is None:
            self.dlg_batch.set_result("请先载入数据。", ok=False)
            return

        data = self.dlg_batch.collect()
        if not data:
            return

        if to_all:
            for field, label in (("design_q", "设计流量"), ("slope", "比降"),
                                 ("roughness", "糙率")):
                vals = {v for v in (rec.get(field) for rec in data.values())
                        if v is not None and v == v}
                if len(vals) > 1:
                    QMessageBox.information(
                        self, "需要一个统一值",
                        f"「{label}」在当前组里有 {len(vals)} 个不同的值，"
                        f"无法确定该用哪一个套用到全部组。\n\n"
                        f"「应用到全部组」是把一个统一值套到所有纵断面线的全部断面"
                        f"（各组断面数不同，无法逐行对位）；\n"
                        f"若要逐个断面填不同的值，请用「应用到当前组」。")
                    return

        zone = self.dlg_batch.zone_enabled()
        by_name = {s.name: s for s in self.project.all_sections()}

        if to_all:
            template: dict = {}
            for field in ("design_q", "slope", "roughness",
                          "roughness_main", "roughness_left", "roughness_right"):
                vs = {rec.get(field) for rec in data.values()}
                vs = {v for v in vs if v is not None and v == v}
                template[field] = next(iter(vs)) if len(vs) == 1 else float("nan")
            targets = self.project.all_sections()
            for sec in targets:
                _write_params(sec, template, zone)
            changed = len(targets)
        else:
            changed = 0
            for name, rec in data.items():
                sec = by_name.get(name)
                if sec is None:
                    continue
                _write_params(sec, rec, zone)
                changed += 1

        self._solve_all()
        self._refresh_current_views()
        self.param_panel.refresh_status()
        if self.dlg_batch.isVisible():
            self.dlg_batch.refresh_from_params()

        left = len(P.missing_params(self.project.all_sections()))
        scope = "全部纵断面线" if to_all else "当前组"
        txt = f"已更新 {changed} 个断面（{scope}）。"
        txt += f"仍有 {left} 个断面参数未填。" if left else "参数已全部填齐。"
        self.dlg_batch.set_result(txt, ok=(left == 0))
        self.lbl_status.setText(txt)
        if changed:
            self._set_dirty()

    def _scan_source_files(self) -> dict:
        """记录数据来源（目录 + xlsx 文件名），存进工程文件便于追溯。"""
        files: list[str] = []
        try:
            files = sorted(
                f for f in os.listdir(self.data_dir)
                if f.lower().endswith(".xlsx") and not f.startswith("~$"))
        except OSError:
            pass
        return {"dir": self.data_dir, "files": files}

    def _xy_summary(self, xy_report) -> str:
        """把各文件的输入列序判定汇总成状态栏的一句话。

        内部一律是测量坐标系，所以这里报的是"输入文件的前两列谁是谁"。
        目录内不一致要**明确说出来**：那种情况下必然有文件被当成了另一种列序读，
        静默按某一个值跑完全程是最坏的结果。
        """
        if not xy_report:
            return ""
        orders = {d.first_is_north for _fn, d in xy_report if d.first_is_north is not None}
        if len(orders) > 1:
            detail = "、".join(
                f"{fn}(第1列{'北' if d.first_is_north else '东'})"
                for fn, d in xy_report if d.first_is_north is not None)
            return ("　⚠ 目录内文件的坐标列序不一致：" + detail +
                    "。必然有文件被读成了错误的列序，请先统一数据格式。")
        d = xy_report[0][1]
        if d.confident:
            return f"　坐标列序（自动判定）：{d.describe()}。"
        # 存疑且**还没被确认过**：这时坐标可能整体镜像（只影响导出的两列，
        # 不影响水力结果），必须在状态栏留一句可操作的话，别让它悄悄过去。
        tail = ""
        if getattr(self, "_xy_pending", None):
            tail = "　⚠ 该判定未确认，导出的平面坐标可能两列颠倒——" \
                   "请用「计算设置」里的「坐标列序…」按钮确认一次。"
        return (f"　⚠ 坐标列序未能自动判定，暂按「输入第 1 列是"
                f"{'北' if d.first_is_north else '东'}坐标」读取。" + tail)

    def _fill_missing_params(self, secs) -> int:
        """用默认值填补参数为空的断面，返回填补的断面数。

        **为什么必须有这一步**：`reader.load_folder` 是纯数据层，出来的断面
        参数一律是空的（`nan`）——xlsx 里本来就只有 x/y/起点距/高程，没有糙率、
        比降、设计流量。参数只有两种来源：用户手填，或这里的默认值兜底。

        不填补的后果很隐蔽：三张图全是空白，但程序不报任何错，用户会以为程序坏了。
        所以**任何"把数据装进 self.project"的入口都必须调它**，不能只在某一条
        路径上调——历史上就漏过一次：PR #3 把载入入口从工具栏换成
        `ImportDataDialog` 后，新链路没调这一步，从界面导入数据后全部算不出结果。

        `only_missing=True` 是关键：只填空字段，绝不覆盖用户已填的值。
        （`apply_batch` 若不显式传字段值，一个都不会填，所以三个默认值必须写全。）
        """
        if not secs:
            return 0
        if not P.missing_params(secs):
            return 0
        return P.apply_batch(secs, only_missing=True,
                             roughness=DEFAULT_ROUGHNESS,
                             slope=DEFAULT_SLOPE,
                             design_q=DEFAULT_DESIGN_Q)

    def _load(self, xy_override: bool | None = None):
        """载入数据目录。

        内部一律按**测量坐标系**（x=北、y=东）读取，与输入前两列的顺序无关。
        xy_override：直接指定"输入的第 1 列是不是北坐标"，跳过自动判定；
        用于"用户刚在列序确认框里选过"的那一次重读，避免问了又判、判了又问。
        """
        self._sync_cfg()
        self._xy_pending = None      # 每次载入重新判定，上一轮的存疑不累积
        xy_report: list = []
        try:
            project, warnings = load_folder(self.data_dir, self.cfg,
                                            xy_override=xy_override,
                                            xy_report=xy_report)
        except Exception as e:
            QMessageBox.critical(self, "载入失败", f"{e}\n\n{traceback.format_exc()}")
            return

        # 有文件判不出列序 -> 先问一句再往下做，免得把一堆重活干完又得推倒重来。
        # 这是删掉「计算设置 → 坐标列序」之后唯一的人工兜底入口。
        ask = [(fn, d) for fn, d in xy_report if not d.confident]
        if ask and xy_override is None and not getattr(self, "_xy_asking", False):
            self._xy_asking = True
            try:
                choice = self._ask_xy_order(ask)
            finally:
                self._xy_asking = False
            if choice is not None:
                self._xy_pending = None      # 已确认，撤销存疑标记
                self._load(xy_override=choice)
                return
            # 用户没确认（关掉了对话框）就走默认判定继续。
            # ⚠ 但这批文件的列序**仍是存疑的**，必须留个记号：
            #   下面 `_pick_and_load()` 会再调一次 `_load()`，一旦这次
            #   `_xy_asking` 还是 True（旧写法就是这样），那次调用会走到
            #   这里又被这个 `not _xy_asking` 拦掉，于是**既不弹窗、也不记疑**，
            #   数据带着可能镜像的坐标静默载入，而且再没有任何入口能救回来。
            #   用户看到的是"自定义的坐标列序不弹出来"。
            self._xy_pending = ask
        elif ask and xy_override is None:
            # 嵌套调用（导入对话框触发的重载）：外层已经在问了，这里只记疑。
            self._xy_pending = ask

        self.project = project
        self.warnings = warnings
        self._xy_note = self._xy_summary(xy_report)
        # 设置面板里那行"当前列序"也要刷新，否则用户打开设置看到的还是上一次的判定
        try:
            self.dlg_settings.set_xy_status(self._xy_summary(xy_report).strip("　 "))
        except Exception:
            pass
        # 从数据目录载入的工程还没有对应的 .dmprj 文件
        self.current_path = None
        self.data_source = self._scan_source_files()

        # 参数集通常没有，载入后若参数为空，先用默认值填补，
        # 否则三张图都是空的，用户会以为程序坏了。
        # 这里用 only_missing=True，不会覆盖任何已填的值，并在状态栏明确告知。
        all_secs = project.all_sections()
        filled = self._fill_missing_params(all_secs)
        if filled:
            self.dlg_batch.set_result(
                f"载入时自动填补了 {filled} 个断面的参数。请核实后按实际取值修改。",
                ok=False)
        self.param_panel.set_sections(all_secs)

        self._solve_all()
        self._refresh_line_list()

        msg = (f"载入完成：{len(project.profile_lines)} 条纵断面线，"
               f"{len(all_secs)} 个横断面。")
        if filled:
            msg += (f"　⚠ 参数集缺失，已用默认值（糙率 {DEFAULT_ROUGHNESS:g}、"
                    f"比降 {DEFAULT_SLOPE:g}、Qs {DEFAULT_DESIGN_Q:g}）填补 "
                    f"{filled} 个断面，**请核实后按实际取值修改**。")
        if warnings:
            msg += "　告警：" + "；".join(warnings[:3])
        msg += self._xy_note
        self.lbl_status.setText(msg)
        self._set_dirty(True)      # 刚载入的数据还没保存成工程文件
        self._update_title()

    def _solve_all(self):
        if self.project is None:
            return
        self.results.clear()
        self.infos.clear()
        for ln in self.project.profile_lines:
            for sec in ln.sections:
                res, info = solve_section(sec, self.cfg)
                self.results[sec.name] = res
                self.infos[sec.name] = info

    def _recalc(self):
        if self.project is None:
            return
        self._sync_cfg()
        self._solve_all()
        self._refresh_current_views()
        self.lbl_status.setText("已按当前设置重新计算。")

    def _on_params_changed(self):
        self._recalc()
        self._set_dirty()

    # ---------------- 比降推算 ----------------
    def _open_hydro_dialog(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.profile_lines:
            QMessageBox.information(self, "提示", "工程里没有纵断面线。")
            return

        # 窗口只构造一次（__init__ 里已连好信号），打开时推入工程与当前组。
        # 线选择交给窗口顶部的下拉框（与「分区调节」同款交互），
        # 左侧换线时由 _refresh_manual_panels 推着跟随。
        self.dlg_hydro1d.set_project(self.project)
        self.dlg_hydro1d.set_current_line(max(self.lst_lines.currentRow(), 0))
        self.dlg_hydro1d.popup()

    def _on_hydro_applied(self, line_idx: int, cfg):
        if self.project is None:
            return
        if not (0 <= line_idx < len(self.project.profile_lines)):
            return

        line = self.project.profile_lines[line_idx]
        line.hydro_config = cfg
        self._dirty = True

        from core.hydro1d import compute_line_profile
        try:
            res_list, warns = compute_line_profile(line, self.cfg, cfg)
        except Exception as e:
            QMessageBox.warning(self, "推算失败", f"一维水面线推算发生错误:\n{e}")
            return

        # 结果存入 main_window 状态中供视图使用
        if not hasattr(self, "hydro_results"):
            self.hydro_results = {}
        self.hydro_results[line.name] = res_list

        if warns:
            QMessageBox.information(self, "推算完成（含告警）", "\n".join(warns))
        else:
            self.statusBar().showMessage(f"纵断面 {line.name} 一维水面线推算完成", 3000)

        # 左侧已在被推算的线上（窗口内换组时 groupChanged 已把左侧切过来，
        # 这里只是防线；重复 setCurrentRow 同值不触发信号）。
        if self.lst_lines.currentRow() != line_idx:
            self.lst_lines.setCurrentRow(line_idx)

        # 统一走 _refresh_current_views：它内部会带 hydro_results 刷纵剖面图，
        # 同时把横断面图的"一维推算水面线"也刷到当前断面（只刷 view_profile
        # 会漏掉横断面图）。
        self._refresh_current_views()

    def _open_loss_dialog(self):
        """打开逐断面局部损失系数面板（非模态，只影响一维推算）。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.profile_lines:
            QMessageBox.information(self, "提示", "工程里没有纵断面线。")
            return
        self.dlg_loss.set_context(self.project, self.infos,
                                  max(self.lst_lines.currentRow(), 0))
        self.dlg_loss.popup()

    def _open_bridge_dialog(self):
        """打开桥断面投影面板（非模态，只影响断面图显示）。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.profile_lines:
            QMessageBox.information(self, "提示", "工程里没有纵断面线。")
            return
        self.dlg_bridge.set_context(self.project, self.infos, self.cfg,
                                    max(self.lst_lines.currentRow(), 0))
        self.dlg_bridge.popup()

    def _on_bridge_applied(self, line_idx: int, links: dict, max_dist: float):
        """写回该线的 bridge_links 与全局最大距离；只刷新显示，不重算 H~Q。"""
        if self.project is None:
            return
        if not (0 <= line_idx < len(self.project.profile_lines)):
            return
        line = self.project.profile_lines[line_idx]
        line.bridge_links = dict(links or {})
        self.cfg.bridge_max_dist = float(max_dist)
        self._set_dirty()
        self._refresh_current_views()
        n = len(line.bridge_links)
        self.lbl_status.setText(
            f"「{line.name}」桥断面投影已更新：{n} 个断面已设置投影"
            f"（最大自动匹配距离 {max_dist:g} m）。")

    # ---------------- 桥涵信息（手动桥涵轮廓）----------------
    def _open_bridge_outline_dialog(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.profile_lines:
            QMessageBox.information(self, "提示", "工程里没有纵断面线。")
            return
        sec = self._current_section()
        self.dlg_bridge_outline.set_context(
            self.project, max(self.lst_lines.currentRow(), 0),
            sec.name if sec is not None else None,
            show_bridge=bool(getattr(self.cfg, "show_bridge_outlines", True)))
        self.dlg_bridge_outline.popup()

    # ---------------- 坝信息（手动坝轮廓，仅坝顶线）----------------
    def _open_dam_dialog(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.profile_lines:
            QMessageBox.information(self, "提示", "工程里没有纵断面线。")
            return
        sec = self._current_section()
        self.dlg_dam.set_context(
            self.project, max(self.lst_lines.currentRow(), 0),
            sec.name if sec is not None else None,
            show_dam=bool(getattr(self.cfg, "show_dams", True)))
        self.dlg_dam.popup()

    def _on_dam_ratio_changed(self, line_idx: int, sec_name: str, name: str,
                              ratio: float):
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        dam = next((d for d in sec.dam_outlines if d.name == name), None)
        if dam is None:
            return
        dam.backwater_ratio = clamp_backwater_ratio(ratio)
        self._set_dirty()
        self._refresh_current_views()
        self.lbl_status.setText(
            f"坝「{name}」雍水比降系数 k = {dam.backwater_ratio:.4f}"
            f"（Jb = k × 断面比降 J），相关数据已更新。")

    def _on_dam_visibility_changed(self, show: bool):
        """「坝信息」窗口的「隐藏坝」开关：只影响显示与绘制入口，不改数据。"""
        show = bool(show)
        self.cfg.show_dams = show
        was_draw = False
        vs = self.view_section
        if (not show and vs.bridge_mode is not None
                and vs.outline_kind == "dam"):
            if vs.bridge_mode == "edit":
                self._dam_edit_target = self._current_section()
                try:
                    vs.finish_bridge_edit()
                finally:
                    self._dam_edit_target = None
            else:
                was_draw = True
                vs.cancel_bridge_mode(notify=False, refresh=False)
        self._set_dirty()
        self._refresh_current_views()
        if show:
            self.lbl_status.setText(
                "已显示坝：断面形态图恢复显示坝顶线与坝体面积信息。")
        else:
            msg = ("已隐藏坝：断面形态图不再显示坝顶线与面积信息，"
                   "也不能新建/编辑顶点（数据与表格保留）。")
            if was_draw:
                msg += " 未完成的坝绘制已取消。"
            self.lbl_status.setText(msg)

    def _on_dam_outline_create(self, line_idx: int, sec_name: str, name: str):
        if self.project is None:
            return
        if not getattr(self.cfg, "show_dams", True):
            QMessageBox.information(
                self, "已隐藏坝",
                "当前已勾选「隐藏坝」。\n\n"
                "请先在「坝信息」窗口取消勾选「隐藏坝」，再新建坝。")
            return
        if not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        err = validate_dam_name(ln, name)
        if err:
            QMessageBox.warning(self, "无法新建坝", err)
            return
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            QMessageBox.warning(self, "无法新建坝",
                                f"找不到断面「{sec_name}」，它可能已被删除。")
            return
        if not self.view_section.begin_dam_draw(name):
            QMessageBox.warning(self, "无法开始绘制",
                                "当前没有可用的断面数据，无法开始画线。")
            return
        self.raise_()
        self.activateWindow()
        self.lbl_status.setText(
            f"正在新建坝「{name}」：请在「断面形态」图上逐点点击画"
            f"【坝顶线（紫色）】，右键或 Enter 完成保存。")

    def _on_dam_outline_edit(self, line_idx: int, sec_name: str, name: str):
        if not getattr(self.cfg, "show_dams", True):
            QMessageBox.information(
                self, "已隐藏坝",
                "当前已勾选「隐藏坝」。\n\n"
                "请先在「坝信息」窗口取消勾选「隐藏坝」，再编辑顶点。")
            return
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            QMessageBox.warning(self, "无法编辑",
                                f"找不到断面「{sec_name}」，它可能已被删除。")
            return
        if not self.view_section.begin_dam_edit(name):
            QMessageBox.warning(self, "无法编辑",
                                f"断面「{sec_name}」上找不到坝「{name}」，"
                                f"或它的轮廓数据无效。")
            return
        self.raise_()
        self.activateWindow()
        self.lbl_status.setText(
            f"正在编辑坝「{name}」：按住拖动紫色坝顶线的顶点微调；"
            f"Ctrl+Z 撤销；右键 / Enter / Esc 结束编辑。")

    def _on_dam_committed(self, name: str, upper):
        sec = self._current_section()
        if sec is None:
            return
        dam = DamOutline(name=name,
                         upper=[(float(p[0]), float(p[1])) for p in upper])
        existing = sec.dam_outlines
        for i, old in enumerate(existing):
            if old.name == name:
                existing[i] = dam
                break
        else:
            existing.append(dam)
        self._set_dirty()
        self._refresh_current_views()
        self.view_section.set_active_dam(name)
        self.dlg_dam.select_dam(sec.name, name)
        res = analyze_dam_for_section(sec, dam)
        msg = (f"坝「{name}」已保存到断面 {sec.name}："
               f"S上=S结构={res.s_structure:.2f} m²，"
               f"沟宽={res.trench_width:.2f} m，沟深={res.trench_depth:.2f} m。")
        if res.warnings:
            msg += " 告警：" + "；".join(res.warnings[:2])
        self.lbl_status.setText(msg)

    def _on_dam_edited(self, name: str, upper):
        target = getattr(self, "_dam_edit_target", None)
        sec = target if target is not None else self._current_section()
        if sec is None:
            return
        dam = next((d for d in sec.dam_outlines if d.name == name), None)
        if dam is None:
            return
        dam.upper = [(float(p[0]), float(p[1])) for p in upper]
        self._set_dirty()
        if target is not None:
            return
        self._refresh_current_views()
        res = analyze_dam_for_section(sec, dam)
        msg = (f"坝「{name}」轮廓已调整："
               f"S上=S结构={res.s_structure:.2f} m²，"
               f"沟宽={res.trench_width:.2f} m，沟深={res.trench_depth:.2f} m。")
        if res.warnings:
            msg += " 告警：" + "；".join(res.warnings[:2])
        self.lbl_status.setText(msg)

    def _on_dam_renamed(self, line_idx: int, sec_name: str, old: str, new: str):
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        err = validate_dam_name(ln, new, exclude=old)
        if err:
            QMessageBox.warning(self, "重命名失败", err)
            self._refresh_current_views()
            return
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        dam = next((d for d in sec.dam_outlines if d.name == old), None)
        if dam is None:
            self._refresh_current_views()
            return
        new_name = new.strip()
        vs = self.view_section
        if (vs.bridge_mode is not None and vs.outline_kind == "dam"
                and self._current_section() is sec):
            vs.cancel_bridge_mode(notify=False, refresh=False)
        dam.name = new_name
        self._set_dirty()
        self._refresh_current_views()
        self.dlg_dam.select_dam(sec_name, new_name)
        self.lbl_status.setText(
            f"已把断面 {sec_name} 的坝「{old}」重命名为「{new_name}」。")

    def _on_dam_deleted(self, line_idx: int, sec_name: str, name: str):
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        before = len(sec.dam_outlines)
        sec.dam_outlines[:] = [d for d in sec.dam_outlines if d.name != name]
        if len(sec.dam_outlines) == before:
            return
        vs = self.view_section
        if (vs.bridge_mode is not None and vs.outline_kind == "dam"
                and self._current_section() is sec):
            vs.cancel_bridge_mode(notify=False, refresh=False)
        self._set_dirty()
        self._refresh_current_views()
        self.lbl_status.setText(f"已删除断面 {sec_name} 的坝「{name}」。")

    def _on_dam_located(self, line_idx: int, sec_name: str, name: str):
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            return
        self.view_section.set_active_dam(name)
        self.lbl_status.setText(f"已定位到断面 {sec_name} 的坝「{name}」。")

    def _switch_to_section_for_bridge(self, line_idx: int, sec_name: str):
        """切到指定线/断面并刷新视图；找不到返回 None。"""
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return None
        ln = self.project.profile_lines[line_idx]
        row = next((i for i, s in enumerate(ln.sections) if s.name == sec_name), None)
        if row is None:
            return None
        if self.lst_lines.currentRow() != line_idx:
            self.lst_lines.setCurrentRow(line_idx)
        if 0 <= row < self.lst_secs.count() and self.lst_secs.currentRow() != row:
            self.lst_secs.setCurrentRow(row)
        self.tabs.setCurrentWidget(self.view_section)
        self._refresh_current_views()
        return ln.sections[row]

    def _on_bridge_ratio_changed(self, line_idx: int, sec_name: str, name: str,
                                 ratio: float):
        """修改单个桥涵的雍水比降系数 k（夹到 1/3~1/2），实时重算并标脏。"""
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        outline = next((b for b in sec.bridge_outlines if b.name == name), None)
        if outline is None:
            return
        outline.backwater_ratio = clamp_backwater_ratio(ratio)
        self._set_dirty()
        self._refresh_current_views()
        self.lbl_status.setText(
            f"桥涵「{name}」雍水比降系数 k = {outline.backwater_ratio:.4f}"
            f"（Jb = k × 断面比降 J），相关数据已更新。")

    def _on_bridge_visibility_changed(self, show: bool):
        """「桥涵信息」窗口的「隐藏桥涵」开关：只影响显示与绘制入口，不改数据。"""
        show = bool(show)
        self.cfg.show_bridge_outlines = show
        was_draw = False
        vs = self.view_section
        if (not show and vs.bridge_mode is not None
                and vs.outline_kind == "bridge"):
            if vs.bridge_mode == "edit":
                # 退出编辑状态：先剪切两端并写回，再隐藏
                self._bridge_edit_target = self._current_section()
                try:
                    vs.finish_bridge_edit()
                finally:
                    self._bridge_edit_target = None
            else:
                was_draw = True
                vs.cancel_bridge_mode(notify=False, refresh=False)
        self._set_dirty()
        self._refresh_current_views()
        if show:
            self.lbl_status.setText(
                "已显示桥涵：断面形态图恢复显示桥涵轮廓与面积信息。")
        else:
            msg = ("已隐藏桥涵：断面形态图不再显示桥涵轮廓与面积信息，"
                   "也不能新建/编辑顶点（数据与表格保留）。")
            if was_draw:
                msg += " 未完成的桥涵绘制已取消。"
            self.lbl_status.setText(msg)

    def _on_bridge_outline_create(self, line_idx: int, sec_name: str, name: str):
        if self.project is None:
            return
        if not getattr(self.cfg, "show_bridge_outlines", True):
            QMessageBox.information(
                self, "已隐藏桥涵",
                "当前已勾选「隐藏桥涵」。\n\n"
                "请先在「桥涵信息」窗口取消勾选「隐藏桥涵」，再新建桥涵。")
            return
        if not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        err = validate_bridge_name(ln, name)
        if err:
            QMessageBox.warning(self, "无法新建桥涵", err)
            return
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            QMessageBox.warning(self, "无法新建桥涵",
                                f"找不到断面「{sec_name}」，它可能已被删除。")
            return
        if not self.view_section.begin_bridge_draw(name):
            QMessageBox.warning(self, "无法开始绘制",
                                "当前没有可用的断面数据，无法开始画线。")
            return
        # 不隐藏「桥涵信息」窗口，只把主窗口置前，方便边看列表边画线
        self.raise_()
        self.activateWindow()
        self.lbl_status.setText(
            f"正在新建桥涵「{name}」：请先在「断面形态」图上逐点点击画"
            f"【下缘线（红色）】，右键或 Enter 完成后再画上缘线（绿色）。")

    def _on_bridge_outline_edit(self, line_idx: int, sec_name: str, name: str):
        if not getattr(self.cfg, "show_bridge_outlines", True):
            QMessageBox.information(
                self, "已隐藏桥涵",
                "当前已勾选「隐藏桥涵」。\n\n"
                "请先在「桥涵信息」窗口取消勾选「隐藏桥涵」，再编辑顶点。")
            return
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            QMessageBox.warning(self, "无法编辑",
                                f"找不到断面「{sec_name}」，它可能已被删除。")
            return
        if not self.view_section.begin_bridge_edit(name):
            QMessageBox.warning(self, "无法编辑",
                                f"断面「{sec_name}」上找不到桥涵「{name}」，"
                                f"或它的轮廓数据无效。")
            return
        # 不隐藏「桥涵信息」窗口，只把主窗口置前
        self.raise_()
        self.activateWindow()
        self.lbl_status.setText(
            f"正在编辑桥涵「{name}」：按住拖动红色/绿色线的顶点微调；"
            f"Ctrl+Z 撤销；右键 / Enter / Esc 结束编辑。")

    def _on_bridge_committed(self, name: str, lower, upper):
        """画线完成（下缘+上缘均有效）：写入断面并刷新。"""
        sec = self._current_section()
        if sec is None:
            return
        bridge = BridgeOutline(name=name,
                               lower=[(float(p[0]), float(p[1])) for p in lower],
                               upper=[(float(p[0]), float(p[1])) for p in upper])
        existing = sec.bridge_outlines
        for i, old in enumerate(existing):
            if old.name == name:
                existing[i] = bridge
                break
        else:
            existing.append(bridge)
        self._set_dirty()
        self._refresh_current_views()
        self.view_section.set_active_bridge(name)
        self.dlg_bridge_outline.select_bridge(sec.name, name)
        res = analyze_outline_for_section(sec, bridge)
        msg = (f"桥涵「{name}」已保存到断面 {sec.name}：S上={res.s_upper:.2f}，"
               f"S下={res.s_lower:.2f}，S结构={res.s_structure:.2f} m²"
               f"（{res.span_count} 孔）。")
        if res.warnings:
            msg += " 告警：" + "；".join(res.warnings[:2])
        self.lbl_status.setText(msg)

    def _finish_bridge_edit_before_switch(self):
        """离开当前断面前结束桥涵顶点编辑（剪切两端并写回旧断面）。

        `_on_bridge_edited` 在切换途中靠 `_bridge_edit_target` 定位旧断面，
        且跳过 `_refresh_current_views`（切完后的正常刷新会统一刷新）。
        """
        if self.view_section.bridge_mode != "edit":
            return
        old_sec = self.view_section.sec
        if old_sec is None:
            self.view_section.cancel_bridge_mode(notify=False, refresh=False)
            return
        self._bridge_edit_target = old_sec
        self._dam_edit_target = old_sec
        try:
            self.view_section.finish_bridge_edit()
        finally:
            self._bridge_edit_target = None
            self._dam_edit_target = None

    def _on_bridge_edited(self, name: str, lower, upper):
        """顶点拖动 / 撤销 / 退出编辑剪切后：把工作副本写回模型并刷新。"""
        target = getattr(self, "_bridge_edit_target", None)
        sec = target if target is not None else self._current_section()
        if sec is None:
            return
        outline = next((b for b in sec.bridge_outlines if b.name == name), None)
        if outline is None:
            return
        outline.lower = [(float(p[0]), float(p[1])) for p in lower]
        outline.upper = [(float(p[0]), float(p[1])) for p in upper]
        self._set_dirty()
        if target is not None:
            return                              # 切换途中：稍后的正常刷新会接管
        self._refresh_current_views()
        res = analyze_outline_for_section(sec, outline)
        msg = (f"桥涵「{name}」轮廓已调整：S上={res.s_upper:.2f}，"
               f"S下={res.s_lower:.2f}，S结构={res.s_structure:.2f} m²"
               f"（{res.span_count} 孔）。")
        if res.warnings:
            msg += " 告警：" + "；".join(res.warnings[:2])
        self.lbl_status.setText(msg)

    def _on_bridge_renamed(self, line_idx: int, sec_name: str, old: str, new: str):
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        err = validate_bridge_name(ln, new, exclude=old)
        if err:
            QMessageBox.warning(self, "重命名失败", err)
            self._refresh_current_views()
            return
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        outline = next((b for b in sec.bridge_outlines if b.name == old), None)
        if outline is None:
            self._refresh_current_views()
            return
        new_name = new.strip()
        vs = self.view_section
        if (vs.bridge_mode is not None and vs.outline_kind == "bridge"
                and self._current_section() is sec):
            vs.cancel_bridge_mode(notify=False, refresh=False)
        outline.name = new_name
        self._set_dirty()
        self._refresh_current_views()
        self.dlg_bridge_outline.select_bridge(sec_name, new_name)
        self.lbl_status.setText(
            f"已把断面 {sec_name} 的桥涵「{old}」重命名为「{new_name}」。")

    def _on_bridge_deleted(self, line_idx: int, sec_name: str, name: str):
        if self.project is None or not (0 <= line_idx < len(self.project.profile_lines)):
            return
        ln = self.project.profile_lines[line_idx]
        sec = next((s for s in ln.sections if s.name == sec_name), None)
        if sec is None:
            return
        before = len(sec.bridge_outlines)
        sec.bridge_outlines[:] = [b for b in sec.bridge_outlines if b.name != name]
        if len(sec.bridge_outlines) == before:
            return
        vs = self.view_section
        if (vs.bridge_mode is not None and vs.outline_kind == "bridge"
                and self._current_section() is sec):
            vs.cancel_bridge_mode(notify=False, refresh=False)
        self._set_dirty()
        self._refresh_current_views()
        self.lbl_status.setText(f"已删除断面 {sec_name} 的桥涵「{name}」。")

    def _on_bridge_located(self, line_idx: int, sec_name: str, name: str):
        sec = self._switch_to_section_for_bridge(line_idx, sec_name)
        if sec is None:
            return
        self.view_section.set_active_bridge(name)
        self.lbl_status.setText(f"已定位到断面 {sec_name} 的桥涵「{name}」。")

    def _on_loss_applied(self, line_idx: int, cfg):
        """写回该线的 loss_overrides。

        与「推算」按钮的区别：这里**不弹结果对话框**（用户可能连着调几次），
        只在已经推算过的线上静默重算一次，把新结果铺到图上。
        """
        if self.project is None:
            return
        if not (0 <= line_idx < len(self.project.profile_lines)):
            return

        line = self.project.profile_lines[line_idx]
        line.hydro_config = cfg
        self._set_dirty()

        if not hasattr(self, "hydro_results"):
            self.hydro_results = {}
        if line.name not in self.hydro_results:
            self.lbl_status.setText(
                f"「{line.name}」的局部损失系数已保存；该线尚未推算，点「一维水面线推算」查看结果。")
            return

        from core.hydro1d import compute_line_profile
        try:
            res_list, warns = compute_line_profile(line, self.cfg, cfg)
        except Exception as e:                       # noqa: BLE001
            self.lbl_status.setText(f"一维推算失败：{e}")
            return
        self.hydro_results[line.name] = res_list
        self._refresh_current_views()

        if warns:
            self.lbl_status.setText(
                f"局部损失系数已更新并重算；告警：" + "；".join(warns[:2]))
        else:
            self.lbl_status.setText(f"「{line.name}」局部损失系数已更新，一维水面线已重算。")

    def _open_slope_dialog(self):
        """打开比降推算面板。先把当前工程喂进去再弹，否则表是空的。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        self.dlg_slope.set_project(self.project)
        self.dlg_slope.popup()

    def _on_slopes_applied(self, only_missing: bool):
        """把建议比降写入断面参数并重算。

        比降是曼宁公式里的 sqrt(S)，直接决定流量；所以这里明确报出
        「改了几个 / 跳过几个」，不静默处理。
        """
        if self.project is None:
            return
        props = self.dlg_slope.proposals
        changed = slope_mod.apply_slopes(self.project, props,
                                         only_missing=only_missing)
        skipped = sum(1 for p in props if p.bad)

        self._recalc()

        # 左侧参数面板显示的是单个断面的比降，改了参数必须同步刷新，
        # 否则面板上还是旧值，看起来像没生效
        ln = self._current_line()
        row = self.lst_secs.currentRow()
        if ln is not None and 0 <= row < len(ln.sections):
            self.param_panel.set_current(ln.sections[row])
        # 表里的「当前比降 / 差异」也要跟着更新
        self.dlg_slope.refresh()

        if changed:
            msg = f"已用纵断面推算的比降更新 {changed} 个断面。"
        elif only_missing:
            msg = "没有需要填补的比降——所有断面都已填过。"
        else:
            msg = "没有断面被更新。"
        if skipped:
            msg += f"　跳过 {skipped} 个无效建议值（倒坡或数据不足）。"
        self.lbl_status.setText(msg)
        if changed:
            self._set_dirty()

    # ---------------- 手动调节（Q14）----------------
    def _open_zone_dialog(self):
        self._open_manual_dialog(self.dlg_zone)

    def _open_disaster_dialog(self):
        self._open_manual_dialog(self.dlg_disaster)

    def _open_about_dialog(self):
        """「关于」：不依赖工程是否已载入，随时可看自己跑的是哪一版。"""
        self.dlg_about.show()
        self.dlg_about.raise_()
        self.dlg_about.activateWindow()

    # ---------------- 横断面编辑（改几何本身）----------------
    def _open_section_editor(self):
        """打开编辑窗口。先把当前断面喂进去再弹，否则表格是空的。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        sec = self._current_section()
        if sec is None:
            QMessageBox.information(self, "提示", "请先在左侧选中一个横断面。")
            return
        # 每次**主动打开**都重新开启跟随：用户上次选了"留在原断面"之后
        # 又想让它跟着走了，再点一次菜单就该恢复正常行为。
        self.dlg_edit.follow_selection = True
        self.dlg_edit.set_context(sec, self._current_chainage())
        self.dlg_edit.popup()

    def _current_chainage(self):
        ln = self._current_line()
        row = self.lst_secs.currentRow()
        if ln is None or not ln.chainage or row >= len(ln.chainage):
            return None
        return ln.chainage[row]

    def _on_section_edited(self):
        """几何被改动：重算结果、重算桩号、刷新列表标签、标脏。

        四件事缺一件都是隐患：
        * 不重算 —— 右侧三张图与导出结果都还是旧的
        * 不重算桩号 —— `ln.chainage` 只在**载入时**算过，`_recalc()` 不管它
        * 不刷标签 —— 左侧列表里的"桩号 xx m"不会自己更新
        * 不标脏 —— 改完直接关程序，改动就没了
        """
        if self.project is None:
            return
        self._recalc()
        self._recompute_chainage()
        self._refresh_section_labels()
        self._set_dirty(True)
        self.dlg_edit.set_chainage(self._current_chainage())
        self.lbl_status.setText("横断面测点已修改，已重新计算。")

    def _on_section_edit_notice(self, msg: str):
        self.lbl_status.setText(msg)

    def _recompute_profile_dist(self, ln):
        """重求该线各横断面与纵断面的**交点距离**（`profile_dist`）。

        纵剖面图用横断面与纵断面的交点作横坐标（见 `chainage.profile_view_x`）。
        交点只由平面几何决定，但编辑断面的起点距会连带重算 x/y
        （`core.edit.recompute_xy`）——断面线一挪，交点位置也会变，
        所以必须跟着重求，否则图上的断面会停在旧位置。

        与载入时同一套算法（`spatial.assign_by_intersection`），只是只算这一条线。
        求不到交点的断面记 NaN：纵剖面图见到 NaN 会整条线退回桩号坐标系，
        不会出现"一半新一半旧"。
        """
        if ln.profile is None:
            return
        from core.spatial import assign_by_intersection
        try:
            _groups, details = assign_by_intersection(
                ln.sections, [ln.profile], self.cfg.intersection_tolerance)
        except Exception:                       # noqa: BLE001
            return
        ln.profile_dist = [(d["dist"] if d["dist"] is not None else float("nan"))
                           for d in details]

    def _recompute_chainage(self):
        """几何改动后重算交点位置与桩号。

        ⚠ 桩号取的是深泓点的**平面坐标**，而起点距被改时 `core.edit` 会连带
        重算 x/y——所以几何一改，桩号必须跟着重算，否则列表与导出里的
        桩号会停留在新断面出现之前的值上。
        """
        for ln in self.project.profile_lines:
            if ln.profile is None:
                continue
            self._recompute_profile_dist(ln)
            if not getattr(ln.profile, "chainage", None):
                continue
            infos = [self.infos[s.name] for s in ln.sections
                     if s.name in self.infos]
            if len(infos) != len(ln.sections):
                continue
            ln.chainage = compute_chainage(ln.sections, infos,
                                           origin=self.cfg.chainage_origin)

    def _refresh_section_labels(self):
        """只改列表项文字，不动选中行。

        ⚠ 不能用 `_refresh_line_list()`：它会 `setCurrentRow(0)` 把选中重置，
        正在编辑的断面会被跳到第一个去。
        """
        ln = self._current_line()
        if ln is None:
            return
        for row in range(self.lst_secs.count()):
            if row >= len(ln.sections):
                break
            ch = (ln.chainage[row] if ln.chainage and row < len(ln.chainage)
                  else None)
            label = ln.sections[row].name
            if ch is not None and ch == ch:
                label += f"　桩号 {ch:.1f} m"
            self.lst_secs.item(row).setText(label)

    def _open_manual_dialog(self, dlg):
        """弹出手动调节面板。先喂数据再弹，否则表格是空的。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        self._refresh_manual_panels()
        dlg.popup()

    def _refresh_manual_panels(self):
        """把当前工程 / 结果 / 设置 / 当前组 / 当前断面推给两个面板。

        面板不自己维护选中状态，全部由这里推——只有一处真相，
        不会出现"面板显示 secB-2、实际改到 secA-1"这种错位。
        """
        idx = max(self.lst_lines.currentRow(), 0)
        sec = self._current_section()
        for d in (self.dlg_zone, self.dlg_disaster):
            d.set_context(self.project, self.infos, self.results, self.cfg, idx)
            d.set_current(sec)
        # 一维推算窗口跟随当前组：与手动面板同款，每次刷新重建组下拉框
        # （project 为 None 时窗口自动清空并禁用「推算」）
        self.dlg_hydro1d.set_project(self.project)
        self.dlg_hydro1d.set_current_line(idx)
        # 局部损失系数面板：同一套"只推上下文、不自己维护选中"的做法。
        # 同一组重复推送时面板内部会跳过重建，不会抹掉用户正在编辑的格子。
        self.dlg_loss.set_context(self.project, self.infos, idx)
        self.dlg_bridge.set_context(self.project, self.infos, self.cfg, idx)
        self.dlg_bridge_outline.set_context(
            self.project, idx, sec.name if sec is not None else None,
            show_bridge=bool(getattr(self.cfg, "show_bridge_outlines", True)))
        self.dlg_dam.set_context(
            self.project, idx, sec.name if sec is not None else None,
            show_dam=bool(getattr(self.cfg, "show_dams", True)))

    def _current_section(self):
        ln = self._current_line()
        if ln is None:
            return None
        row = self.lst_secs.currentRow()
        if 0 <= row < len(ln.sections):
            return ln.sections[row]
        return None

    def _set_pick_hint(self, target: str | None):
        """把"正在拾取哪一个"同步给对应面板，另一个清掉。"""
        self.dlg_zone.set_picking(target if target in ("thalweg", "left", "right")
                                  else None)
        self.dlg_disaster.set_picking(target if target == "disaster" else None)

    def _on_manual_pick(self, target: str):
        if self.project is None:
            return
        if self._current_section() is None:
            QMessageBox.information(self, "提示", "请先在左侧选中一个横断面。")
            return
        # 单断面模式下 info.zones 被整个忽略（rating.py 里直接 zones=[(0,n)]），
        # 拾取边界不会有任何效果 —— 当场拦下，不让用户白点。
        # 注意深泓点**不**受此限制：它还决定 H~Q 曲线的起算水位，两种模式都用。
        if target in ("left", "right") and not self.cfg.compound_mode:
            QMessageBox.information(
                self, "当前是单断面模式",
                "单断面模式下分区不参与计算，拾取边界不会有任何效果。\n\n"
                "请先到「计算设置」把断面模式改为复式断面。")
            return
        # 同一个目标再点一次 = 取消
        if self.view_section.pick_mode == target:
            self.view_section.cancel_pick()
            return
        self.view_section.cancel_pick(notify=False)
        # 拾取必须看着断面图，否则用户不知道往哪点
        self.tabs.setCurrentWidget(self.view_section)
        if not self.view_section.begin_pick(target):
            return
        self._set_pick_hint(target)
        self.lbl_status.setText(
            f"拾取模式：请在「断面形态」图上点击一个测点，"
            f"把它设为【{PICK_LABELS[target]}】。")

    def _on_pick_missed(self):
        """点到了图上，但没落在任何实测测点上。

        这里**不能静默**：静默的结果就是用户反复点、以为功能坏了，
        却不知道自己只是没点准。明确说一句，并保留拾取模式让他再点一次。
        """
        self.lbl_status.setText(
            "没落在实测测点上——请把光标移到图上的小圆圈（测点）上再点。"
            "分区边界与深泓点只能选实测测点，不能选两点之间的位置。")

    def _on_section_picked(self, target: str, idx: int):
        """断面图回报：用户点了第 idx 个测点。"""
        self._set_pick_hint(None)
        sec = self._current_section()
        if sec is None:
            return
        if target == "thalweg":
            # 手动深泓点一并改掉曲线起算水位，所以必须先确认它不会与已有边界打架
            changes = {"thalweg_manual": idx}
        elif target == "left":
            changes = {"zone_manual": True, "zone_left": idx}
        elif target == "right":
            changes = {"zone_manual": True, "zone_right": idx}
        elif target == "disaster":
            changes = {"disaster_idx_manual": idx}
        else:
            return

        errs = _try_apply_override(sec, **changes)
        if errs:
            QMessageBox.warning(
                self, "无法写入",
                "这个测点与已有的手动设定冲突，未写入：\n\n"
                + "\n".join(errs)
                + "\n\n可先清除相关的手动值（面板上的「清除」），或另选一个测点。")
            self._refresh_manual_panels()
            return

        self._recalc()
        self._set_dirty()
        self.lbl_status.setText(
            f"{sec.name}：已把【{PICK_LABELS[target]}】设为第 {idx + 1} 个测点"
            f"（起点距 {sec.s[idx]:.1f} m，高程 {sec.z[idx]:.2f} m）。")

    def _on_manual_cleared(self, target: str):
        """清除某一项手动值。

        这里**不做校验**：清除只会减少约束，不该因为"清完之后剩下的手动值
        不自洽"而拒绝执行——那会让按钮看起来坏了。清除之后若真的不自洽，
        面板的警告条与断面图的告警框会把它显示出来。
        （可能的情形：手动深泓点被清掉后，自动深泓点恰好落在手动边界外侧。）
        """
        sec = self._current_section()
        if sec is None:
            return
        if target == "thalweg":
            sec.thalweg_manual = None
        elif target == "left":
            sec.zone_left = None
        elif target == "right":
            sec.zone_right = None
        elif target == "disaster":
            sec.disaster_idx_manual = None
        else:
            return
        self._recalc()
        self._set_dirty()
        self.lbl_status.setText(
            f"{sec.name}：已清除【{PICK_LABELS[target]}】的手动设定，改用自动推算值。")

    def _on_manual_reset_group(self):
        ln = self._current_line()
        if ln is None:
            return
        n = sum(1 for s in ln.sections if s.has_manual)
        if n == 0:
            self.lbl_status.setText(f"{ln.name}：本组没有任何手动设定。")
            return
        ans = QMessageBox.question(
            self, "恢复自动",
            f"「{ln.name}」有 {n} 个断面存在手动设定（深泓点 / 分区边界 / 成灾水位）。\n\n"
            f"确认全部清除、改回程序自动推算？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        for s in ln.sections:
            s.thalweg_manual = None
            s.zone_manual = False
            s.zone_left = None
            s.zone_right = None
            s.disaster_idx_manual = None
        self._recalc()
        self._set_dirty()
        self.lbl_status.setText(f"{ln.name}：已清除 {n} 个断面的手动设定，全部恢复自动推算。")

    def _on_manual_group_changed(self, index: int):
        """在手动调节面板里换组时，主界面左侧列表跟着切。"""
        if self.project is None or index < 0:
            return
        if index < self.lst_lines.count() and self.lst_lines.currentRow() != index:
            self.lst_lines.setCurrentRow(index)

    def _on_manual_section_activated(self, row: int):
        """双击状态表某行 -> 主界面切到该断面（面板顶部会跟着更新）。"""
        if 0 <= row < self.lst_secs.count():
            self.lst_secs.setCurrentRow(row)

    def _on_manual_values_changed(self):
        """面板内的非拾取类数值修改（如局部水头损失系数）。"""
        self._recalc()
        self._set_dirty()

    # ---------------- 列表 ----------------
    def _refresh_line_list(self):
        self.lst_lines.blockSignals(True)
        self.lst_lines.clear()
        if self.project:
            for ln in self.project.profile_lines:
                self.lst_lines.addItem(
                    QListWidgetItem(f"{ln.name}　({len(ln.sections)} 个断面)"))
        self.lst_lines.blockSignals(False)
        if self.lst_lines.count():
            self.lst_lines.setCurrentRow(0)
        else:
            self.lst_secs.clear()
            self.param_panel.set_sections([])

    def _current_line(self):
        if self.project is None or self.lst_lines.currentRow() < 0:
            return None
        return self.project.profile_lines[self.lst_lines.currentRow()]

    def _on_line_changed(self, row: int):
        # 换线/换断面前：若正在顶点编辑，先按地面线剪切两端并写回旧断面
        self._finish_bridge_edit_before_switch()
        # 纵剖面图直接跟随这里的选中项，不再单独设下拉框
        self.view_profile.set_line(max(row, 0))
        ln = self._current_line()
        self.lst_secs.blockSignals(True)
        self.lst_secs.clear()
        if ln is not None:
            for sec, ch in zip(ln.sections, ln.chainage or [None] * len(ln.sections)):
                label = sec.name
                if ch is not None and ch == ch:
                    label += f"　桩号 {ch:.1f} m"
                self.lst_secs.addItem(QListWidgetItem(label))
            self.param_panel.set_sections(ln.sections)
        self.lst_secs.blockSignals(False)
        if self.lst_secs.count():
            self.lst_secs.setCurrentRow(0)
        else:
            self.view_section.set_data(None, None, None)
            self.param_panel.set_current(None)

        # 批量填写窗口若开着，表格要跟着换到当前组（它只显示一组）
        if self.dlg_batch.isVisible():
            self.dlg_batch.set_group(max(row, 0))
        # 手动调节面板同理，且**必须无条件刷新**：
        # 上面 setCurrentRow(0) 在"行号本来就已经是 0"时不发信号，
        # 那条路径不会走到 _refresh_current_views，面板就会留在上一组。
        self._refresh_manual_panels()
        # 编辑窗口同理，也必须无条件同步：换线时 lst_secs 是**屏蔽信号**重建的，
        # setCurrentRow(0) 不会触发 _on_section_changed，光靠那里同步会漏掉
        # "换纵断面线"这条路径（表现为窗口还停在上一条线的断面上）。
        self._sync_editor_selection(self._current_section())

    def _on_section_changed(self, row: int):
        # 切走前若正在编辑桥涵顶点：先剪切两端并写回旧断面
        self._finish_bridge_edit_before_switch()
        ln = self._current_line()
        if ln is None or row < 0 or row >= len(ln.sections):
            self.param_panel.set_current(None)
            self._sync_editor_selection(None)
            return
        sec = ln.sections[row]
        self.param_panel.set_current(sec)
        self._refresh_current_views()
        self._sync_editor_selection(sec)

    def _sync_editor_selection(self, sec):
        """主界面换了断面 → 编辑窗口跟着换（窗口开着才管）。

        ⚠ 必须在 `_refresh_current_views()` **之后**调：`_current_chainage()`
        依赖当前行号与 `ln.chainage`，而链号可能刚被重算过。
        """
        if not self.dlg_edit.isVisible():
            return
        self.dlg_edit.follow(sec, self._current_chainage())

    def _refresh_current_views(self):
        ln = self._current_line()
        items = list(self.results.items())
        if self.project:
            ordered = [(s, self.results[s.name], self.infos[s.name])
                       for line in self.project.profile_lines for s in line.sections
                       if s.name in self.results]
        else:
            ordered = []

        row = self.lst_secs.currentRow()
        if ln is not None and 0 <= row < len(ln.sections):
            sec = ln.sections[row]
            ch = (ln.chainage[row] if ln.chainage and row < len(ln.chainage) else None)
            # 一维推算水面线：取当前线当前断面的推算水位（未推算过则无此线）
            hydro_list = getattr(self, "hydro_results", {}).get(ln.name, [])
            hy_lvl = (hydro_list[row].ws
                      if row < len(hydro_list) and hydro_list[row] is not None
                      else None)
            # 桥断面投影：按该断面 bridge_links 解析（默认不投影；"auto" 取
            # ≤bridge_max_dist 的最近桥；手动指定可超限）。
            from core.bridge_match import resolve_projections
            bridge_projs = resolve_projections(ln, sec, self.infos, self.cfg)
            self.view_section.set_data(sec, self.results[sec.name],
                                       self.infos[sec.name], ch,
                                       hydro1d_level=hy_lvl,
                                       bridge_projs=bridge_projs,
                                       bridge_visible=bool(getattr(
                                           self.cfg, "show_bridge_outlines", True)),
                                       dam_visible=bool(getattr(
                                           self.cfg, "show_dams", True)))
            self.view_rating.set_data(ordered, sec.name)
        else:
            self.view_rating.set_data(ordered, None)
        self.view_profile.set_data(
            self.project, self.results, self.infos,
            line_index=max(self.lst_lines.currentRow(), 0),
            hydro_results=getattr(self, "hydro_results", None)
        )
        # 两个手动调节面板也要跟着走，否则会出现"面板显示的是别的断面"
        self._refresh_manual_panels()

    # ---------------- 导出与导入参数 ----------------
    def _export_params_csv(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return

        start = project_io.suggest_path(self.project, self.cfg.output_dir or app_root())
        if start.endswith(project_io.SUFFIX):
            start = start[:-len(project_io.SUFFIX)]
        start += "_参数表.csv"

        path, _ = QFileDialog.getSaveFileName(self, "导出参数数据", start, "CSV 文件 (*.csv)")
        if not path:
            return

        import csv
        encoding = self.cfg.csv_encoding
        try:
            with open(path, "w", encoding=encoding, newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["横断面名称", "设计流量", "糙率", "左岸糙率", "右岸糙率"])
                for sec in self.project.all_sections():
                    p = sec.params

                    def fmt(val):
                        return "" if val is None or val != val else f"{val:g}"

                    # 「糙率」列 = 主槽糙率（导出**真实值**）。主槽没填(None/NaN)时
                    # 才回退到统一糙率，此时它也就是整断面糙率。
                    # ⚠ 优先顺序是「主槽优先」，不是 `dialogs` 显示那里的「统一优先」——
                    #    后者是给界面看的（两者本该同值），导出要保证能原样回灌。
                    n_main = p.roughness_main
                    if n_main is None or n_main != n_main:
                        n_main = p.roughness
                    writer.writerow([
                        sec.name,
                        fmt(p.design_q),
                        fmt(n_main),
                        fmt(p.roughness_left),
                        fmt(p.roughness_right)
                    ])
            self.lbl_status.setText(f"参数数据已导出到：{path}")
        except Exception as e:
            QMessageBox.critical(self, "导出失败", f"{e}\n\n{traceback.format_exc()}")

    def _import_params_csv(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return

        start = project_io.suggest_path(self.project, self.cfg.output_dir or app_root())
        if start.endswith(project_io.SUFFIX):
            start = start[:-len(project_io.SUFFIX)]
        start = os.path.dirname(start)

        path, _ = QFileDialog.getOpenFileName(self, "导入参数数据", start, "CSV 文件 (*.csv)")
        if not path:
            return

        import csv
        encoding = self.cfg.csv_encoding
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                reader = csv.reader(f)
                header = next(reader, None)
                if not header or header != ["横断面名称", "设计流量", "糙率", "左岸糙率", "右岸糙率"]:
                    raise ValueError("CSV表头不匹配，请使用导出的参数表格格式。")

                rows = list(reader)
        except Exception as e:
            QMessageBox.critical(self, "读取失败", f"{e}")
            return

        by_name = {sec.name: sec for sec in self.project.all_sections()}
        changed = 0
        missing = 0
        # 解析失败的格子：**跳过该字段、保留原值**，并把 (行号, 断面名, 字段名, 原文本)
        # 攒起来最后统一提示。绝不静默写 NaN——设计流量一旦变 NaN，后续计算会出错。
        bad_cells: list[tuple[int, str, str, str]] = []

        def parse_cell(text: str):
            """返回 (值, 是否合法)。空白 -> (None, True) 表示"未填"。

            `float()` 顺带接受 `nan` / `inf` 这类字面量，但它们不是有效参数，
            按非法处理——否则用户能从 CSV 里把 nan 灌进来。
            """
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

        for lineno, row in enumerate(rows, start=2):   # 第 1 行是表头
            if not row or len(row) < 5:
                continue
            name, s_design_q, s_roughness, s_left, s_right = row[:5]
            name = name.strip()
            if name not in by_name:
                missing += 1
                continue

            sec = by_name[name]
            p = sec.params

            def take(text: str, field_cn: str, cur):
                """解析一格：合法则返回新值，非法则记一笔并返回原值。"""
                v, ok = parse_cell(text)
                if not ok:
                    bad_cells.append((lineno, name, field_cn, text.strip()))
                    return cur
                return v

            # 设计流量 / 左右滩糙率：留空表示"未填"
            dq = take(s_design_q, "设计流量", p.design_q)
            p.design_q = dq if dq is not None else float("nan")

            left = take(s_left, "左岸糙率", p.roughness_left)
            right = take(s_right, "右岸糙率", p.roughness_right)

            # 「糙率」列 = 主槽糙率。左右滩填了 -> 分区糙率，写 roughness_main；
            # 左右滩都为空 -> 整断面糙率，写 roughness 并清掉分区字段。
            # （与 `dialogs.BatchDialog.collect` 按分区开关分流的口径一致；
            #  旧代码无条件 `roughness_main = roughness`，会把分区糙率冲掉。）
            n_val = take(s_roughness, "糙率", None)
            zoned = left is not None or right is not None
            if n_val is not None:
                if zoned:
                    p.roughness_main = n_val
                else:
                    p.roughness = n_val
                    p.roughness_main = None
            p.roughness_left = left
            p.roughness_right = right

            changed += 1

        if changed > 0:
            self._recalc()
            self._refresh_current_views()
            self.param_panel.refresh_status()
            if self.dlg_batch.isVisible():
                self.dlg_batch.refresh_from_params()
            self._set_dirty()

        msg = f"已从 CSV 导入更新了 {changed} 个断面的参数。"
        if missing > 0:
            msg += f" 有 {missing} 个断面在当前工程中未找到，已跳过。"
        if bad_cells:
            msg += f" 有 {len(bad_cells)} 个数值无法解析，已跳过（保留原值）。"
        self.lbl_status.setText(msg)

        if bad_cells:
            # 最多列 15 条，避免刷屏；超出只报个数。
            shown = bad_cells[:15]
            detail = "\n".join(
                f"　第 {ln} 行「{nm}」的{fd}：{raw!r} 不是有效数字，已跳过（保留原值）"
                for ln, nm, fd, raw in shown)
            if len(bad_cells) > len(shown):
                detail += f"\n　……另有 {len(bad_cells) - len(shown)} 处未列出"
            QMessageBox.warning(
                self, "部分数值未导入",
                f"以下单元格无法解析为数字，已跳过并保留原值：\n\n{detail}\n\n"
                f"其余数值已正常导入。")

    # ---------------- 按地理位置匹配流量 ----------------

    def _match_flow_by_location(self):
        """编辑 → 根据地理位置匹配流量：选流量点位表 → 预览确认 → 写入设计流量。

        ⚠ 不做"只填空值"的判断：载入时 `_fill_missing_params` 已把空的
          设计流量物化成常量 50，分不清占位值和真值。这里交给用户在预览表
          里逐行勾选（默认全选），所以不会误判。
        """
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        if not self.project.all_sections():
            QMessageBox.information(self, "提示", "工程里没有横断面。")
            return

        start = ""
        if getattr(self, "current_path", None):
            start = os.path.dirname(self.current_path)
        elif getattr(self, "data_dir", None):
            start = self.data_dir

        path, _ = QFileDialog.getOpenFileName(
            self, "选择流量点位表", start, "CSV 文件 (*.csv)")
        if not path:
            return

        from core.flow_match import read_flow_points
        try:
            points = read_flow_points(path)
        except Exception as e:                       # noqa: BLE001
            QMessageBox.critical(self, "读取失败", str(e))
            return

        from .flow_match_dialog import FlowMatchDialog
        dlg = FlowMatchDialog(self.project, self.infos, points, path, self)
        if dlg.exec() != QDialog.Accepted:
            return

        rows = dlg.selected_rows()
        if not rows:
            return

        from core.flow_match import apply_matches
        changed = apply_matches(rows)

        self._recalc()
        # 参数面板显示的是当前断面的设计流量，必须同步，否则看着像没生效
        ln = self._current_line()
        row = self.lst_secs.currentRow()
        if ln is not None and 0 <= row < len(ln.sections):
            self.param_panel.set_current(ln.sections[row])
        self._set_dirty(True)
        self.lbl_status.setText(
            f"已按地理位置写入 {len(rows)} 个断面的设计流量（其中 {changed} 个断面的值发生变化）。")

    # ---------------- 导出 ----------------
    def _export_bridge_dam_csv(self):
        """导出「桥坝信息表.csv」：整个工程的所有桥涵（A）与坝（B）合成一张表。"""
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return
        # 若当前正在编辑顶点，先结束编辑（剪切两端并写回），保证导出的是最新线形
        self._finish_bridge_edit_before_switch()
        start = os.path.join(self.cfg.output_dir or app_root(), "桥坝信息表.csv")
        path, _ = QFileDialog.getSaveFileName(
            self, "导出桥坝信息表", start, "CSV 文件 (*.csv)")
        if not path:
            return
        try:
            n = export_bridge_dam_csv(path, self.project, self.cfg)
        except Exception as e:
            QMessageBox.critical(self, "导出失败", f"{e}\n\n{traceback.format_exc()}")
            return
        self.lbl_status.setText(f"桥坝信息表已导出到：{path}（共 {n} 行）")
        if n == 0:
            QMessageBox.information(
                self, "导出完成",
                f"已生成表头，但当前工程没有桥涵或坝数据。\n{path}")

    def _export(self):
        if self.project is None:
            QMessageBox.information(self, "提示", "请先载入数据。")
            return

        # 先弹窗让用户选择要导出的文件种类
        dlg = ExportOptionsDialog(self)
        if dlg.exec() != QDialog.Accepted:
            return

        options = dlg.get_options()

        out = QFileDialog.getExistingDirectory(self, "选择导出目录", self.cfg.output_dir)
        if not out:
            return

        try:
            export_warns = []
            written = export_all(self.project, self.results, self.infos, self.cfg, out,
                                 options=options, warnings=export_warns)
        except Exception as e:
            QMessageBox.critical(self, "导出失败", str(e))
            return

        if not written:
            QMessageBox.information(self, "导出完成", "当前选择未生成任何文件。")
        else:
            msg = f"已生成 {len(written)} 个文件：\n" + "\n".join(written)
            if export_warns:
                msg += "\n\n⚠ " + "\n".join(export_warns)
            QMessageBox.information(self, "导出完成", msg)
