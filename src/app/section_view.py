"""断面形态图：地面线 + 水位填充 + 关键点标注 + 分区 + 水位滑块 + 图上拾取。

拾取模式（Q14）说明
------------------
「分区调节」与「成灾水位」两个面板都不提供数值输入，一切靠**在图上点测点**。
本视图承担拾取：进入模式后把全部实测测点画成可点的小圈，
鼠标移动时吸附到最近的测点并显示它的起点距 / 高程 / 测点序号，
左键点击即发出 `picked(目标, 索引)`。

⚠ 只能落在**实测测点**上，没有测点之间的位置。
   分区边界与深泓点在程序里都是"测点索引"，落在两点之间表达不出来；
   成灾水位也约定取自某个测点的高程，否则会出现界面上无法还原的状态。
"""

from __future__ import annotations

import math

from matplotlib.collections import PolyCollection
import numpy as np
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QCheckBox, QHBoxLayout, QLabel, QPushButton,
                               QSlider, QVBoxLayout, QWidget)

from core.geom import section_geom, wetted_polygons
from core.bridge_match import BRIDGE_DASHES
from core.bridge_outline import (analyze_dam_for_section,
                                 analyze_outline_for_section, prepare_polyline,
                                 trim_to_ground)
from core.model import (BridgeOutline, DamOutline, Section, SectionResult,
                        TerrainInfo)

from .canvas_base import (COLOR_BED, COLOR_BRIDGE, COLOR_BRIDGE_FILL,
                          COLOR_BRIDGE_LOWER, COLOR_BRIDGE_UPPER,
                          COLOR_DAM_UPPER, COLOR_DESIGN, COLOR_DISASTER,
                          COLOR_PEAK, COLOR_PICK, COLOR_PLUS, COLOR_THALWEG,
                          COLOR_TURN, COLOR_WARN, COLOR_WATER, COLOR_HYDRO1D,
                          PlotPanel, place_hover_note)

#: 拾取目标 -> 中文名。键同时用作信号参数，务必与主窗口/面板保持一致。
PICK_LABELS = {
    "thalweg": "深泓点",
    "left": "左边界",
    "right": "右边界",
    "disaster": "成灾水位",
}

#: 吸附半径（屏幕像素）。太小则难点中，太大则容易选错相邻测点。
PICK_SNAP_PX = 14.0

COLOR_AUTO_MARK = "#888780"


class SectionView(QWidget):
    #: 拾取到测点：(目标, 测点索引)。目标取值见 PICK_LABELS 的键。
    picked = Signal(str, int)
    #: 用户按 Esc 或右键取消了拾取
    pickCancelled = Signal()
    #: 点到了图上，但没落在任何实测测点附近——不是静默，要给出提示。
    #  否则用户只会反复点、怀疑功能坏了，却不知道是没点准。
    pickMissed = Signal()
    #: 拾取模式开关变化（供面板同步提示条）
    pickModeChanged = Signal(object)   # str | None
    #: 画完一个桥涵（下缘+上缘均已有效）：(名称, 下缘点列, 上缘点列)
    bridgeCommitted = Signal(str, object, object)
    #: 拖动顶点 / 撤销后：(名称, 下缘点列, 上缘点列)
    bridgeEdited = Signal(str, object, object)
    #: 桥涵操作过程中的提示 / 错误（显示到状态栏）
    bridgeNotice = Signal(str)
    #: 桥涵/坝模式变化：None / "draw" / "edit"
    bridgeModeChanged = Signal(object)
    #: 画完一座坝（只有坝顶线）：(名称, 上缘点列)
    damCommitted = Signal(str, object)
    #: 拖动坝顶线顶点 / 撤销 / 退出编辑剪切后：(名称, 上缘点列)
    damEdited = Signal(str, object)

    #: 顶点吸附半径（屏幕像素）
    BRIDGE_SNAP_PX = 14.0

    def __init__(self, parent=None):
        super().__init__(parent)
        self.sec: Section | None = None
        self.res: SectionResult | None = None
        self.info: TerrainInfo | None = None
        self.cfg = None   # 主窗口在创建/载入工程后注入（见 main_window）
        # 要叠加的桥断面投影：[(桥断面名, s_proj, z), ...]，由主窗口按
        # bridge_links 解析后传入（见 core.bridge_match.resolve_projections）
        self._bridge_projs: list[tuple[str, list[float], list[float]]] = []

        self._pick_mode: str | None = None
        self._hover_idx: int | None = None
        self._pick_cids: list[int] = []
        self._cursor_before = None

        # ---- 手动桥涵轮廓（画线 / 拖动顶点）----
        self._bridge_mode: str | None = None      # None / "draw" / "edit"
        self._outline_kind: str = "bridge"        # 当前模式针对的构筑物："bridge" / "dam"
        self._bridge_name: str | None = None
        self._bridge_phase: str | None = None     # 画线阶段："lower" / "upper"
        self._bridge_lower: list[tuple[float, float]] = []
        self._bridge_upper: list[tuple[float, float]] = []
        self._bridge_active: str | None = None    # 定位/高亮的桥涵名
        self._dam_active: str | None = None       # 定位/高亮的坝名
        self._bridge_hover: tuple[float, float] | None = None
        self._bridge_hover_vertex: tuple[str, int] | None = None
        self._bridge_drag: dict | None = None
        self._bridge_undo: list[tuple[list, list]] = []
        self._bridge_cids: list[int] = []
        self._bridge_cursor_before = None
        # 是否显示手动桥涵 / 坝轮廓（分别由各自窗口的隐藏开关控制）
        self._bridge_visible = True
        self._dam_visible = True

        # 视口保持：同一断面内的刷新（画线/拖动顶点/水位滑块/显示开关等）
        # 不自动缩放坐标轴，保持当前视口；切到别的断面才重新自动拟合。
        self._view_sec = None
        self._view_limits: tuple[tuple[float, float], tuple[float, float]] | None = None

        self.plot = PlotPanel(self)

        # —— 水位滑块 ——
        self.slider = QSlider(Qt.Horizontal)
        self.slider.setMinimum(0)
        self.slider.setMaximum(1000)
        self.slider.setValue(0)
        self.slider.valueChanged.connect(self._on_slider)
        self.lbl_level = QLabel("预览水位: —")
        self.chk_marks = QCheckBox("显示关键点与分区")
        self.chk_marks.setChecked(True)
        self.chk_marks.toggled.connect(lambda _: self.refresh())

        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("水位预览"))
        ctrl.addWidget(self.slider, 1)
        ctrl.addWidget(self.lbl_level)
        ctrl.addWidget(self.chk_marks)

        btn_reset = QCheckBox("对齐到设计水位")
        btn_reset.setChecked(True)
        btn_reset.toggled.connect(self._reset_level)
        self.chk_reset = btn_reset
        ctrl.addWidget(btn_reset)

        # —— 拾取提示条（平时隐藏）——
        self.lbl_pick = QLabel("")
        self.lbl_pick.setWordWrap(True)
        self.lbl_pick.setStyleSheet(
            "background:#E6F1FB; color:#185FA5; padding:5px 8px; border-radius:5px;")
        self.lbl_pick.setVisible(False)
        self.btn_pick_cancel = QPushButton("取消拾取 (Esc)")
        self.btn_pick_cancel.setVisible(False)
        self.btn_pick_cancel.clicked.connect(self.cancel_pick)

        pick_row = QHBoxLayout()
        pick_row.addWidget(self.lbl_pick, 1)
        pick_row.addWidget(self.btn_pick_cancel)

        # —— 桥涵画线 / 顶点编辑提示条（平时隐藏）——
        self.lbl_bridge = QLabel("")
        self.lbl_bridge.setWordWrap(True)
        self.lbl_bridge.setStyleSheet(
            "background:#FFF4E5; color:#8A4B00; padding:5px 8px; border-radius:5px;")
        self.lbl_bridge.setVisible(False)
        self.btn_bridge_cancel = QPushButton("取消 (Esc)")
        self.btn_bridge_cancel.setVisible(False)
        self.btn_bridge_cancel.clicked.connect(self._on_bridge_cancel_button)
        bridge_row = QHBoxLayout()
        bridge_row.addWidget(self.lbl_bridge, 1)
        bridge_row.addWidget(self.btn_bridge_cancel)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self.plot, 1)
        lay.addLayout(pick_row)
        lay.addLayout(bridge_row)
        lay.addLayout(ctrl)

        self.plot.draw_placeholder()

    # ---------------- 外部接口 ----------------
    def set_data(self, sec: Section | None, res: SectionResult | None,
                 info: TerrainInfo | None, chainage: float | None = None,
                 hydro1d_level: float | None = None,
                 bridge_projs: list[tuple[str, list[float], list[float]]] | None = None,
                 bridge_visible: bool = True,
                 dam_visible: bool = True):
        old_sec = self.sec
        self._bridge_visible = bool(bridge_visible)
        self._dam_visible = bool(dam_visible)
        if self._bridge_mode is not None:
            hidden_now = ((self._outline_kind == "bridge" and not self._bridge_visible)
                          or (self._outline_kind == "dam" and not self._dam_visible))
            if hidden_now:
                self.cancel_bridge_mode(notify=False, refresh=False)
        if sec is not old_sec:
            was_draw = self._bridge_mode == "draw"
            was_kind = self._outline_kind
            if self._bridge_mode is not None:
                self.cancel_bridge_mode(notify=False, refresh=False)
            self._bridge_active = None
            self._dam_active = None
            # 换断面才重新自动拟合视口；同一断面内的刷新保持视口不动
            self._view_sec = None
            self._view_limits = None
            if was_draw:
                what = "坝" if was_kind == "dam" else "桥涵"
                self.bridgeNotice.emit(f"切换了断面，未完成的{what}绘制已取消。")
        self.sec, self.res, self.info = sec, res, info
        self._chainage = chainage
        self._hydro1d_level = hydro1d_level
        self._bridge_projs = list(bridge_projs or [])
        if sec is None or info is None:
            self._view_sec = None
            self._view_limits = None
            self.plot.draw_placeholder()
            return
        self._reset_level(True)

    # ---------------- 拾取模式 ----------------
    @property
    def pick_mode(self) -> str | None:
        return self._pick_mode

    def begin_pick(self, mode: str) -> bool:
        """进入拾取模式。返回 False 表示当前没有断面、进不去。"""
        if mode not in PICK_LABELS or self.sec is None or self.info is None:
            return False
        # 桥涵画线/编辑与拾取互斥
        if self._bridge_mode is not None:
            self.cancel_bridge_mode(notify=False, refresh=False)
        # ⚠ 必须先把导航工具栏从平移/缩放模式退回空闲。
        #   工具栏处于这两种模式时会**吃掉左键点击**，但 motion 事件照样发出来，
        #   于是表现成"悬浮吸附还在、点击却毫无反应"——用户几乎不可能自查出来
        #   （光标只变成小手）。所以进入拾取时强制复位。
        self._reset_toolbar()
        self._pick_mode = mode
        self._hover_idx = None
        self._pick_cids = []
        c = self.plot.canvas
        self._pick_cids = [
            c.mpl_connect("motion_notify_event", self._on_motion),
            c.mpl_connect("button_press_event", self._on_click),
            c.mpl_connect("key_press_event", self._on_key),
        ]
        self._cursor_before = c.cursor()
        c.setCursor(Qt.CrossCursor)
        self.lbl_pick.setText(
            f"拾取模式：正在拾取【{PICK_LABELS[mode]}】—— 在图上点击一个测点即可，"
            f"按 Esc 或右键取消。只能落在实测测点上，鼠标靠近会自动吸附。")
        self.lbl_pick.setVisible(True)
        self.btn_pick_cancel.setVisible(True)
        self.pickModeChanged.emit(mode)
        self.refresh()
        return True

    def cancel_pick(self, notify: bool = True):
        if self._pick_mode is None:
            return
        mode = self._pick_mode
        self._pick_mode = None
        self._hover_idx = None
        for cid in self._pick_cids:
            try:
                self.plot.canvas.mpl_disconnect(cid)
            except Exception:                       # pragma: no cover
                pass
        self._pick_cids = []
        if self._cursor_before is not None:
            self.plot.canvas.setCursor(self._cursor_before)
            self._cursor_before = None
        self.lbl_pick.setVisible(False)
        self.btn_pick_cancel.setVisible(False)
        self.pickModeChanged.emit(None)
        if notify:
            self.pickCancelled.emit()
        if self.sec is not None:
            self.refresh()

    # ---------------- 拾取事件 ----------------
    def _toolbar_idle(self) -> bool:
        """导航工具栏处于平移/缩放模式时不吃点击。

        否则用户想缩放一下看看，左键一按就被当成拾取，白白改掉一个值。
        （`begin_pick` 里已强制复位过，这里只是兜底。）
        """
        try:
            return not self.plot.toolbar.mode
        except Exception:                           # pragma: no cover
            return True

    def _reset_toolbar(self):
        """把导航工具栏从平移/缩放模式退回空闲；本就空闲则什么都不做。

        `NavigationToolbar2.mode` 在不同 matplotlib 版本里形态不一
        （老版本是字符串 `"pan"`，3.6+ 是 `_Mode.PAN`），所以这里按
        **名字**判断而不比较值。
        """
        tb = self.plot.toolbar
        try:
            mode = getattr(tb, "mode", None)
            if not mode:
                return
            name = (getattr(mode, "name", None) or str(mode)).upper()
            if "PAN" in name:
                tb.pan()                            # 再调一次 = 退出该模式
            elif "ZOOM" in name:
                tb.zoom()
        except Exception:                           # pragma: no cover
            pass

    def _nearest_point(self, event) -> int | None:
        """屏幕坐标 -> 最近测点索引；超出吸附半径返回 None。"""
        if self.sec is None or event.x is None or event.y is None:
            return None
        ax = self.plot.ax
        s = np.asarray(self.sec.s, dtype=float)
        z = np.asarray(self.sec.z, dtype=float)
        if s.size == 0:
            return None
        # 一次性把全部测点变换到屏幕坐标，避免逐个 transform 的开销
        pts = ax.transData.transform(np.column_stack([s, z]))
        d = np.hypot(pts[:, 0] - event.x, pts[:, 1] - event.y)
        i = int(np.argmin(d))
        return i if d[i] <= PICK_SNAP_PX else None

    def _on_motion(self, event):
        if self._pick_mode is None:
            return
        idx = self._nearest_point(event)
        if idx != self._hover_idx:
            self._hover_idx = idx
            self.refresh()

    def _on_click(self, event):
        if self._pick_mode is None:
            return
        if event.button == 3:                       # 右键：取消
            self.cancel_pick()
            return
        if event.button != 1 or not self._toolbar_idle():
            return
        # 优先用**当前正在吸附**的那一个：用户眼睛看到的是它，点下去就该是它。
        # 重新算一遍在"悬浮→点击"之间若图形被 tight_layout 轻微重排过，
        # 会算到相邻测点上去，表现为"点 A 却选中了 B"。
        idx = self._hover_idx
        if idx is None:
            idx = self._nearest_point(event)
        if idx is None:
            # 不静默：告诉用户没点准，并保持拾取模式让他再点一次
            self.pickMissed.emit()
            return
        mode = self._pick_mode
        self.cancel_pick(notify=False)
        self.picked.emit(mode, idx)

    def _on_key(self, event):
        if self._pick_mode is not None and event.key == "escape":
            self.cancel_pick()

    # ---------------- 桥涵轮廓：画线 / 顶点编辑 ----------------
    @property
    def bridge_mode(self) -> str | None:
        """当前轮廓模式：None / "draw" / "edit"（桥涵与坝共用同一套交互状态）。"""
        return self._bridge_mode

    @property
    def outline_kind(self) -> str:
        """当前（或最近一次）轮廓模式的构筑物类型："bridge" / "dam"。"""
        return self._outline_kind

    def begin_bridge_draw(self, name: str) -> bool:
        """进入新建桥涵画线模式：先下缘（红），再上缘（绿）。"""
        if self.sec is None or self.info is None:
            return False
        if not self._bridge_visible:
            self.bridgeNotice.emit(
                "当前已隐藏桥涵：请先在「桥涵信息」窗口取消勾选「隐藏桥涵」。")
            return False
        name = (name or "").strip()
        if not name:
            return False
        if self._bridge_mode is not None:
            self.cancel_bridge_mode(notify=False, refresh=False)
        self.cancel_pick(notify=False)
        self._reset_toolbar()
        self._outline_kind = "bridge"
        self._bridge_mode = "draw"
        self._bridge_name = name
        self._bridge_phase = "lower"
        self._bridge_lower = []
        self._bridge_upper = []
        self._bridge_active = name
        self._bridge_hover = None
        self._bridge_hover_vertex = None
        self._bridge_drag = None
        self._bridge_undo = []
        self._connect_bridge_events()
        self._bridge_cursor_before = self.plot.canvas.cursor()
        self.plot.canvas.setCursor(Qt.CrossCursor)
        self.lbl_bridge.setVisible(True)
        self.btn_bridge_cancel.setVisible(True)
        self._update_bridge_hint()
        self.bridgeModeChanged.emit("draw")
        self.refresh()
        return True

    def begin_dam_draw(self, name: str) -> bool:
        """进入新建坝画线模式：只有一条坝顶线（紫色），画完即提交。"""
        if self.sec is None or self.info is None:
            return False
        if not self._dam_visible:
            self.bridgeNotice.emit(
                "当前已隐藏坝：请先在「坝信息」窗口取消勾选「隐藏坝」。")
            return False
        name = (name or "").strip()
        if not name:
            return False
        if self._bridge_mode is not None:
            self.cancel_bridge_mode(notify=False, refresh=False)
        self.cancel_pick(notify=False)
        self._reset_toolbar()
        self._outline_kind = "dam"
        self._bridge_mode = "draw"
        self._bridge_name = name
        self._bridge_phase = "upper"
        self._bridge_lower = []
        self._bridge_upper = []
        self._dam_active = name
        self._bridge_hover = None
        self._bridge_hover_vertex = None
        self._bridge_drag = None
        self._bridge_undo = []
        self._connect_bridge_events()
        self._bridge_cursor_before = self.plot.canvas.cursor()
        self.plot.canvas.setCursor(Qt.CrossCursor)
        self.lbl_bridge.setVisible(True)
        self.btn_bridge_cancel.setVisible(True)
        self._update_bridge_hint()
        self.bridgeModeChanged.emit("draw")
        self.refresh()
        return True

    def begin_bridge_edit(self, name: str) -> bool:
        """进入现有桥涵的顶点编辑模式：拖动顶点微调，Ctrl+Z 撤销。"""
        if self.sec is None or self.info is None:
            return False
        if not self._bridge_visible:
            self.bridgeNotice.emit(
                "当前已隐藏桥涵：请先在「桥涵信息」窗口取消勾选「隐藏桥涵」。")
            return False
        outline = next((b for b in (getattr(self.sec, "bridge_outlines", None) or [])
                        if b.name == name), None)
        if outline is None:
            self.bridgeNotice.emit(f"当前断面上找不到桥涵「{name}」。")
            return False
        lo, e1 = prepare_polyline(outline.lower)
        up, e2 = prepare_polyline(outline.upper)
        if e1 or e2:
            self.bridgeNotice.emit("该桥涵轮廓数据无效，无法进入顶点编辑。")
            return False
        if self._bridge_mode is not None:
            self.cancel_bridge_mode(notify=False, refresh=False)
        self.cancel_pick(notify=False)
        self._reset_toolbar()
        self._outline_kind = "bridge"
        self._bridge_mode = "edit"
        self._bridge_name = name
        self._bridge_phase = None
        self._bridge_lower = [tuple(p) for p in lo]
        self._bridge_upper = [tuple(p) for p in up]
        self._bridge_active = name
        self._bridge_hover = None
        self._bridge_hover_vertex = None
        self._bridge_drag = None
        self._bridge_undo = []
        self._connect_bridge_events()
        self._bridge_cursor_before = self.plot.canvas.cursor()
        self.lbl_bridge.setVisible(True)
        self.btn_bridge_cancel.setVisible(True)
        self._update_bridge_hint()
        self.bridgeModeChanged.emit("edit")
        self.refresh()
        return True

    def begin_dam_edit(self, name: str) -> bool:
        """进入现有坝的顶点编辑模式：只拖动紫色坝顶线的顶点。"""
        if self.sec is None or self.info is None:
            return False
        if not self._dam_visible:
            self.bridgeNotice.emit(
                "当前已隐藏坝：请先在「坝信息」窗口取消勾选「隐藏坝」。")
            return False
        dam = next((d for d in (getattr(self.sec, "dam_outlines", None) or [])
                    if d.name == name), None)
        if dam is None:
            self.bridgeNotice.emit(f"当前断面上找不到坝「{name}」。")
            return False
        up, e = prepare_polyline(dam.upper)
        if e:
            self.bridgeNotice.emit("该坝轮廓数据无效，无法进入顶点编辑。")
            return False
        if self._bridge_mode is not None:
            self.cancel_bridge_mode(notify=False, refresh=False)
        self.cancel_pick(notify=False)
        self._reset_toolbar()
        self._outline_kind = "dam"
        self._bridge_mode = "edit"
        self._bridge_name = name
        self._bridge_phase = None
        self._bridge_lower = []
        self._bridge_upper = [tuple(p) for p in up]
        self._dam_active = name
        self._bridge_hover = None
        self._bridge_hover_vertex = None
        self._bridge_drag = None
        self._bridge_undo = []
        self._connect_bridge_events()
        self._bridge_cursor_before = self.plot.canvas.cursor()
        self.lbl_bridge.setVisible(True)
        self.btn_bridge_cancel.setVisible(True)
        self._update_bridge_hint()
        self.bridgeModeChanged.emit("edit")
        self.refresh()
        return True

    def set_active_bridge(self, name: str | None):
        """高亮定位某个桥涵（仅显示效果）。"""
        self._bridge_active = name
        if self.sec is not None:
            self.refresh()

    def set_active_dam(self, name: str | None):
        """高亮定位某座坝（仅显示效果）。"""
        self._dam_active = name
        if self.sec is not None:
            self.refresh()

    def cancel_bridge_mode(self, notify: bool = True, refresh: bool = True):
        """退出桥涵画线/顶点编辑模式（未提交的画线由调用方丢弃）。"""
        if self._bridge_mode is None:
            return
        was_draw = self._bridge_mode == "draw"
        self._detach_bridge_events()
        self._bridge_mode = None
        self._bridge_name = None
        self._bridge_phase = None
        self._bridge_lower = []
        self._bridge_upper = []
        self._bridge_hover = None
        self._bridge_hover_vertex = None
        self._bridge_drag = None
        self._bridge_undo = []
        self.bridgeModeChanged.emit(None)
        if notify and was_draw:
            what = "坝" if self._outline_kind == "dam" else "桥涵"
            self.bridgeNotice.emit(f"已取消{what}绘制。")
        if refresh and self.sec is not None:
            self.refresh()

    def _detach_bridge_events(self):
        for cid in self._bridge_cids:
            try:
                self.plot.canvas.mpl_disconnect(cid)
            except Exception:                       # pragma: no cover
                pass
        self._bridge_cids = []
        if self._bridge_cursor_before is not None:
            try:
                self.plot.canvas.setCursor(self._bridge_cursor_before)
            except Exception:                       # pragma: no cover
                pass
            self._bridge_cursor_before = None
        self.lbl_bridge.setVisible(False)
        self.btn_bridge_cancel.setVisible(False)

    def _connect_bridge_events(self):
        c = self.plot.canvas
        handlers = [("key_press_event", self._on_bridge_key),
                    ("motion_notify_event", self._on_bridge_motion),
                    ("button_press_event", self._on_bridge_press)]
        if self._bridge_mode == "edit":
            handlers.append(("button_release_event", self._on_bridge_release))
        for ev, fn in handlers:
            self._bridge_cids.append(c.mpl_connect(ev, fn))

    def _update_bridge_hint(self):
        if self._bridge_mode == "draw":
            name = self._bridge_name
            if self._outline_kind == "dam":
                txt = (f"新建坝「{name}」：正在绘制坝顶线（紫色）——左键逐点添加；"
                       f"右键 / Enter 完成并保存；Ctrl+Z 撤销上一点；Esc 取消。")
            elif self._bridge_phase == "lower":
                txt = (f"新建桥涵「{name}」：正在绘制下缘线（红色）——左键逐点添加；"
                       f"右键 / Enter 完成下缘；Ctrl+Z 撤销上一点；Esc 取消整个桥涵。")
            else:
                txt = (f"新建桥涵「{name}」：下缘线已完成。正在绘制上缘线（绿色）——"
                       f"左键逐点添加；右键 / Enter 完成并保存；"
                       f"Ctrl+Z 撤销上一点；Esc 取消。")
            self.btn_bridge_cancel.setText("取消 (Esc)")
        elif self._bridge_mode == "edit":
            if self._outline_kind == "dam":
                txt = (f"编辑坝「{self._bridge_name}」：按住拖动紫色坝顶线的顶点微调"
                       f"（可拖成竖直段/回折）；Ctrl+Z 撤销；"
                       f"右键 / Enter / Esc 结束编辑。")
            else:
                txt = (f"编辑桥涵「{self._bridge_name}」：按住拖动红色/绿色线的顶点微调"
                       f"（可拖成竖直段/回折，支持桥墩竖直侧壁）；Ctrl+Z 撤销；"
                       f"右键 / Enter / Esc 结束编辑。")
            self.btn_bridge_cancel.setText("结束编辑 (Esc)")
        else:
            return
        self.lbl_bridge.setText(txt)

    def _on_bridge_cancel_button(self):
        if self._bridge_mode == "draw":
            name = self._bridge_name
            what = "坝" if self._outline_kind == "dam" else "桥涵"
            self.cancel_bridge_mode(notify=False)
            self.bridgeNotice.emit(f"已取消新建{what}「{name}」（未保存）。")
        elif self._bridge_mode == "edit":
            self._end_bridge_edit()

    def _end_bridge_edit(self):
        self.finish_bridge_edit()

    def finish_bridge_edit(self):
        """退出顶点编辑：按地面线剪掉轮廓两端埋入段（变化则写回模型）。

        桥涵剪上下缘线，坝只剪上缘线（坝顶线）。编辑拖动过程中不剪；
        退出时统一剪一次。剪完不足 2 点时保留原样并提示。
        """
        if self._bridge_mode != "edit":
            return
        kind = self._outline_kind
        name = self._bridge_name
        lower = [tuple(p) for p in self._bridge_lower]
        upper = [tuple(p) for p in self._bridge_upper]
        changed = False
        warns: list[str] = []
        sec = self.sec
        if sec is not None:
            if kind == "bridge":
                lt, ch, w = trim_to_ground(lower, sec.s, sec.z)
                if w:
                    warns.append(f"下缘线：{w}")
                elif ch:
                    lower = list(lt)
                    changed = True
            ut, ch2, w2 = trim_to_ground(upper, sec.s, sec.z)
            if w2:
                warns.append(f"上缘线：{w2}")
            elif ch2:
                upper = list(ut)
                changed = True
        self.cancel_bridge_mode(notify=False, refresh=False)
        if kind == "dam":
            if changed:
                self.damEdited.emit(name, upper)
            else:
                self.refresh()
            msg = f"已结束坝「{name}」的顶点编辑。"
        else:
            if changed:
                self.bridgeEdited.emit(name, lower, upper)
            else:
                self.refresh()
            msg = f"已结束桥涵「{name}」的顶点编辑。"
        if changed:
            msg += " 已按地面线剪掉两端埋入部分。"
        if warns:
            msg += " " + "；".join(warns)
        self.bridgeNotice.emit(msg)

    def _on_bridge_key(self, event):
        if self._bridge_mode is None:
            return
        key = (getattr(event, "key", None) or "").lower()
        if key == "escape":
            self._on_bridge_cancel_button()
            return
        if key in ("ctrl+z", "cmd+z"):
            self._bridge_undo_step()
            return
        if key in ("enter", "return"):
            if self._bridge_mode == "draw":
                self._finish_bridge_phase()
            else:
                self._end_bridge_edit()

    def _finish_bridge_phase(self):
        """完成当前绘制阶段；上缘完成后提交整个桥涵。"""
        if self._bridge_mode != "draw":
            return
        phase = self._bridge_phase
        pts = self._bridge_lower if phase == "lower" else self._bridge_upper
        if self._outline_kind == "dam":
            label = "坝顶"
        else:
            label = "下缘" if phase == "lower" else "上缘"
        cleaned, err = prepare_polyline(pts)
        if err:
            self.bridgeNotice.emit(f"{label}线无效：{err}。请继续添加点，或用 Ctrl+Z 撤销。")
            return
        if self._outline_kind == "dam":
            # 坝只有一条坝顶线：完成后立即剪切两端并提交
            self._bridge_upper = cleaned
            name = self._bridge_name
            upper = [tuple(p) for p in cleaned]
            sec = self.sec
            if sec is not None:
                ut, ch, _w = trim_to_ground(upper, sec.s, sec.z)
                if not _w and ch:
                    upper = list(ut)
            self.cancel_bridge_mode(notify=False, refresh=False)
            self.damCommitted.emit(name, upper)
            return
        if phase == "lower":
            self._bridge_lower = cleaned
            self._bridge_phase = "upper"
            self._bridge_hover = None
            self._update_bridge_hint()
            self.refresh()
            return
        self._bridge_upper = cleaned
        name = self._bridge_name
        lower = [tuple(p) for p in self._bridge_lower]
        upper = [tuple(p) for p in cleaned]
        # 提交保存时直接剪掉上下缘线两端埋入地面以下的部分（中间段保留）；
        # 剪完不足 2 点则保留原样，告警由分析结果给出。
        sec = self.sec
        if sec is not None:
            lt, ch, _w = trim_to_ground(lower, sec.s, sec.z)
            if not _w and ch:
                lower = list(lt)
            ut, ch2, _w2 = trim_to_ground(upper, sec.s, sec.z)
            if not _w2 and ch2:
                upper = list(ut)
        self.cancel_bridge_mode(notify=False, refresh=False)
        self.bridgeCommitted.emit(name, lower, upper)

    def _bridge_undo_step(self):
        if self._bridge_mode == "draw":
            phase = self._bridge_phase
            if self._outline_kind == "dam":
                if self._bridge_upper:
                    self._bridge_upper.pop()
                    self.refresh()
                else:
                    self.bridgeNotice.emit("没有可撤销的点。")
                return
            if phase == "upper":
                if self._bridge_upper:
                    self._bridge_upper.pop()
                else:
                    # 上缘还没开始点：撤回下缘的最后一点，退回下缘阶段
                    self._bridge_phase = "lower"
                    if self._bridge_lower:
                        self._bridge_lower.pop()
                    else:
                        self.bridgeNotice.emit("没有可撤销的点。")
                self._update_bridge_hint()
                self.refresh()
            elif self._bridge_lower:
                self._bridge_lower.pop()
                self.refresh()
            else:
                self.bridgeNotice.emit("没有可撤销的点。")
            return
        if self._bridge_mode == "edit":
            if not self._bridge_undo:
                self.bridgeNotice.emit("没有可撤销的操作。")
                return
            low, up = self._bridge_undo.pop()
            self._bridge_lower = [tuple(p) for p in low]
            self._bridge_upper = [tuple(p) for p in up]
            self._bridge_drag = None
            self._bridge_hover_vertex = None
            if self._outline_kind == "dam":
                self.damEdited.emit(self._bridge_name,
                                    list(self._bridge_upper))
            else:
                self.bridgeEdited.emit(self._bridge_name, list(self._bridge_lower),
                                       list(self._bridge_upper))
            self.refresh()

    def _on_bridge_press(self, event):
        if self._bridge_mode is None:
            return
        if self._bridge_mode == "draw":
            if event.button == 3:                    # 右键：完成当前线
                self._finish_bridge_phase()
                return
            if event.button != 1 or not self._toolbar_idle():
                return
            if event.xdata is None or event.ydata is None:
                return
            pt = (float(event.xdata), float(event.ydata))
            if self._bridge_phase == "lower":
                self._bridge_lower.append(pt)
            else:
                self._bridge_upper.append(pt)
            self._bridge_hover = pt
            self.refresh()
            return

        # ---- 编辑模式：按住顶点开始拖动 ----
        if event.button == 3:
            self._end_bridge_edit()
            return
        if event.button != 1:
            return
        if not self._toolbar_idle():
            self.bridgeNotice.emit("导航工具栏正在平移/缩放，先退出该模式才能拖动顶点。")
            return
        v = self._nearest_bridge_vertex(event)
        if v is None:
            return
        which, idx = v
        src = self._bridge_lower if which == "lower" else self._bridge_upper
        if not (0 <= idx < len(src)):
            return
        if event.xdata is None or event.ydata is None:
            return
        self._bridge_drag = {
            "which": which, "idx": idx, "moved": False,
            "off_s": src[idx][0] - float(event.xdata),
            "off_z": src[idx][1] - float(event.ydata),
        }
        self._bridge_hover_vertex = v
        self.refresh()

    def _on_bridge_motion(self, event):
        if self._bridge_mode is None:
            return
        in_axes = (event.inaxes is not None
                   and event.xdata is not None and event.ydata is not None)
        if self._bridge_mode == "draw":
            new_hover = ((float(event.xdata), float(event.ydata))
                         if in_axes else None)
            if new_hover != self._bridge_hover:
                self._bridge_hover = new_hover
                self.refresh()
            return

        # ---- 编辑模式 ----
        if self._bridge_drag is not None:
            if not in_axes:
                return
            d = self._bridge_drag
            if not d["moved"]:
                self._bridge_undo.append(([tuple(p) for p in self._bridge_lower],
                                          [tuple(p) for p in self._bridge_upper]))
                if len(self._bridge_undo) > 50:
                    self._bridge_undo.pop(0)
                d["moved"] = True
            src = self._bridge_lower if d["which"] == "lower" else self._bridge_upper
            i = d["idx"]
            if not (0 <= i < len(src)):
                return
            ns = float(event.xdata) + d["off_s"]
            nz = float(event.ydata) + d["off_z"]
            # 自由拖动：允许竖直段与回折（几何内核已按一般平面折线支持）
            src[i] = (ns, nz)
            self.refresh()
            return
        v = self._nearest_bridge_vertex(event)
        if v != self._bridge_hover_vertex:
            self._bridge_hover_vertex = v
            self.refresh()

    def _on_bridge_release(self, event):
        if self._bridge_mode != "edit" or self._bridge_drag is None:
            return
        d = self._bridge_drag
        self._bridge_drag = None
        if d["moved"]:
            if self._outline_kind == "dam":
                self.damEdited.emit(self._bridge_name,
                                    list(self._bridge_upper))
            else:
                self.bridgeEdited.emit(self._bridge_name,
                                       list(self._bridge_lower),
                                       list(self._bridge_upper))
        self.refresh()

    def _nearest_bridge_vertex(self, event) -> tuple[str, int] | None:
        if event.x is None or event.y is None:
            return None
        best: tuple[str, int] | None = None
        best_d = self.BRIDGE_SNAP_PX
        pairs = (("upper", self._bridge_upper),) if self._outline_kind == "dam" \
            else (("lower", self._bridge_lower), ("upper", self._bridge_upper))
        for which, pts in pairs:
            if not pts:
                continue
            arr = np.asarray(pts, dtype=float)
            try:
                scr = self.plot.ax.transData.transform(arr)
            except Exception:                       # pragma: no cover
                continue
            d = np.hypot(scr[:, 0] - event.x, scr[:, 1] - event.y)
            i = int(np.argmin(d))
            if float(d[i]) <= best_d:
                best_d = float(d[i])
                best = (which, i)
        return best

    def _bridge_display_items(self):
        """当前要画的桥涵轮廓：[(名称, 下缘点列, 上缘点列, 是否高亮)]。

        画线/编辑中的桥涵用视图里的工作副本覆盖模型值。
        """
        outlines = list(getattr(self.sec, "bridge_outlines", None) or [])
        mode_name = (self._bridge_name
                     if (self._bridge_mode is not None
                         and self._outline_kind == "bridge") else None)
        items = []
        replaced = False
        for b in outlines:
            if mode_name is not None and b.name == mode_name:
                items.append((b.name, list(self._bridge_lower),
                              list(self._bridge_upper), True))
                replaced = True
            else:
                items.append((b.name, [tuple(p) for p in b.lower],
                              [tuple(p) for p in b.upper],
                              b.name == self._bridge_active))
        if mode_name is not None and not replaced:
            items.append((mode_name, list(self._bridge_lower),
                          list(self._bridge_upper), True))
        return items

    def _analyze_display_item(self, bname, lower, upper):
        """按当前显示用点列（工作副本/模型）计算桥涵结果；不完整返回 None。"""
        if self.sec is None or len(lower) < 2 or len(upper) < 2:
            return None
        b = BridgeOutline(name=bname, lower=lower, upper=upper)
        src_outline = next((x for x in (getattr(self.sec, "bridge_outlines", None) or [])
                            if x.name == bname), None)
        if src_outline is not None:
            b.backwater_ratio = src_outline.backwater_ratio
        return analyze_outline_for_section(self.sec, b)

    def _draw_bridge_outlines(self, ax):
        if self.sec is None or not self._bridge_visible:
            return
        items = self._bridge_display_items()
        for bname, lower, upper, active in items:
            lw = 2.4 if active else 2.0
            if len(lower) >= 2:
                ax.plot([p[0] for p in lower], [p[1] for p in lower],
                        color=COLOR_BRIDGE_LOWER, lw=lw, ls="-", zorder=4.6,
                        label=f"{bname} 下缘")
            elif len(lower) == 1:
                ax.plot([lower[0][0]], [lower[0][1]], ls="none", marker="o",
                        ms=4.8, color=COLOR_BRIDGE_LOWER, zorder=4.7)
            if len(upper) >= 2:
                ax.plot([p[0] for p in upper], [p[1] for p in upper],
                        color=COLOR_BRIDGE_UPPER, lw=lw, ls="-", zorder=4.6,
                        label=f"{bname} 上缘")
            elif len(upper) == 1:
                ax.plot([upper[0][0]], [upper[0][1]], ls="none", marker="o",
                        ms=4.8, color=COLOR_BRIDGE_UPPER, zorder=4.7)

            # 结构面积灰色阴影（约 30% 透明）：上下缘线都完整时绘制
            res = self._analyze_display_item(bname, lower, upper)
            if res is not None and res.structure_polygons:
                coll = PolyCollection(
                    res.structure_polygons, facecolors=COLOR_BRIDGE_FILL,
                    edgecolors="none", alpha=0.30, zorder=2.8,
                    antialiased=True)
                ax.add_collection(coll)

            if (self._bridge_mode is not None and self._outline_kind == "bridge"
                    and bname == self._bridge_name):
                for pts, color in ((lower, COLOR_BRIDGE_LOWER),
                                   (upper, COLOR_BRIDGE_UPPER)):
                    if pts:
                        ax.plot([p[0] for p in pts], [p[1] for p in pts],
                                ls="none", marker="o", ms=5.0, mfc="white",
                                mec=color, mew=1.4, zorder=4.8)
                hv = self._bridge_hover_vertex
                if self._bridge_drag is not None:
                    which = self._bridge_drag.get("which")
                    vi = self._bridge_drag.get("idx")
                    src = lower if which == "lower" else upper
                    if src and 0 <= vi < len(src):
                        c = (COLOR_BRIDGE_LOWER if which == "lower"
                             else COLOR_BRIDGE_UPPER)
                        ax.plot([src[vi][0]], [src[vi][1]], marker="o", ms=9,
                                color=c, mec="white", mew=1.6, zorder=5.2)
                elif hv is not None:
                    src = lower if hv[0] == "lower" else upper
                    if 0 <= hv[1] < len(src):
                        c = (COLOR_BRIDGE_LOWER if hv[0] == "lower"
                             else COLOR_BRIDGE_UPPER)
                        ax.plot([src[hv[1]][0]], [src[hv[1]][1]], marker="o",
                                ms=9, color=c, mec="white", mew=1.6, zorder=5.2)

        # 画线中的橡皮筋预览
        if (self._bridge_mode == "draw" and self._outline_kind == "bridge"
                and self._bridge_hover is not None):
            phase = self._bridge_phase
            pts = self._bridge_lower if phase == "lower" else self._bridge_upper
            color = (COLOR_BRIDGE_LOWER if phase == "lower"
                     else COLOR_BRIDGE_UPPER)
            if pts:
                last = pts[-1]
                ax.plot([last[0], self._bridge_hover[0]],
                        [last[1], self._bridge_hover[1]],
                        color=color, lw=1.2, ls="--", alpha=0.85, zorder=4.55)
            ax.plot([self._bridge_hover[0]], [self._bridge_hover[1]],
                    marker="+", ms=8, color=color, mew=1.2, zorder=4.9)

    def _bridge_info_lines(self) -> list[str]:
        """信息框里的桥涵面积行（含当前画线中的工作副本）。"""
        out: list[str] = []
        if self.sec is None or not self._bridge_visible:
            return out
        for bname, lower, upper, _active in self._bridge_display_items():
            if len(lower) < 2 or len(upper) < 2:
                if (self._bridge_mode == "draw" and self._outline_kind == "bridge"
                        and bname == self._bridge_name):
                    out.append(f"桥涵「{bname}」：绘制中…")
                continue
            r = self._analyze_display_item(bname, lower, upper)
            if r is None:
                continue
            out.append(
                f"桥涵「{bname}」：S上={r.s_upper:.2f}  S下={r.s_lower:.2f}  "
                f"S结构={r.s_structure:.2f} m²（{r.span_count} 孔）")
            for w in r.warnings:
                out.append(f"  [告警] {w}")
        return out

    # ---------------- 坝轮廓（只有一条坝顶线）----------------
    def _dam_display_items(self):
        """当前要画的坝：[(名称, 坝顶线点列, 是否高亮)]。

        画线/编辑中的坝用视图里的工作副本（`_bridge_upper`）覆盖模型值。
        """
        dams = list(getattr(self.sec, "dam_outlines", None) or [])
        mode_name = (self._bridge_name
                     if (self._bridge_mode is not None
                         and self._outline_kind == "dam") else None)
        items = []
        replaced = False
        for d in dams:
            if mode_name is not None and d.name == mode_name:
                items.append((d.name, list(self._bridge_upper), True))
                replaced = True
            else:
                items.append((d.name, [tuple(p) for p in d.upper],
                              d.name == self._dam_active))
        if mode_name is not None and not replaced:
            items.append((mode_name, list(self._bridge_upper), True))
        return items

    def _analyze_dam_display_item(self, name, upper):
        """按当前显示用点列计算坝结果；不完整返回 None。"""
        if self.sec is None or len(upper) < 2:
            return None
        d = DamOutline(name=name, upper=upper)
        src = next((x for x in (getattr(self.sec, "dam_outlines", None) or [])
                    if x.name == name), None)
        if src is not None:
            d.backwater_ratio = src.backwater_ratio
        return analyze_dam_for_section(self.sec, d)

    def _draw_dam_outlines(self, ax):
        if self.sec is None or not self._dam_visible:
            return
        for dname, upper, active in self._dam_display_items():
            lw = 2.4 if active else 2.0
            if len(upper) >= 2:
                ax.plot([p[0] for p in upper], [p[1] for p in upper],
                        color=COLOR_DAM_UPPER, lw=lw, ls="-", zorder=4.6,
                        label=f"{dname} 坝顶线")
            elif len(upper) == 1:
                ax.plot([upper[0][0]], [upper[0][1]], ls="none", marker="o",
                        ms=4.8, color=COLOR_DAM_UPPER, zorder=4.7)

            # 坝体（上缘线以下、地面以上）灰色半透明阴影
            res = self._analyze_dam_display_item(dname, upper)
            if res is not None and res.structure_polygons:
                coll = PolyCollection(
                    res.structure_polygons, facecolors=COLOR_BRIDGE_FILL,
                    edgecolors="none", alpha=0.30, zorder=2.8,
                    antialiased=True)
                ax.add_collection(coll)

            if (self._bridge_mode is not None and self._outline_kind == "dam"
                    and dname == self._bridge_name):
                if upper:
                    ax.plot([p[0] for p in upper], [p[1] for p in upper],
                            ls="none", marker="o", ms=5.0, mfc="white",
                            mec=COLOR_DAM_UPPER, mew=1.4, zorder=4.8)
                if self._bridge_drag is not None:
                    vi = self._bridge_drag.get("idx")
                    if upper and 0 <= vi < len(upper):
                        ax.plot([upper[vi][0]], [upper[vi][1]], marker="o",
                                ms=9, color=COLOR_DAM_UPPER, mec="white",
                                mew=1.6, zorder=5.2)
                elif self._bridge_hover_vertex is not None:
                    hv = self._bridge_hover_vertex
                    if 0 <= hv[1] < len(upper):
                        ax.plot([upper[hv[1]][0]], [upper[hv[1]][1]],
                                marker="o", ms=9, color=COLOR_DAM_UPPER,
                                mec="white", mew=1.6, zorder=5.2)

        # 画线中的橡皮筋预览（紫色）
        if (self._bridge_mode == "draw" and self._outline_kind == "dam"
                and self._bridge_hover is not None):
            if self._bridge_upper:
                last = self._bridge_upper[-1]
                ax.plot([last[0], self._bridge_hover[0]],
                        [last[1], self._bridge_hover[1]],
                        color=COLOR_DAM_UPPER, lw=1.2, ls="--", alpha=0.85,
                        zorder=4.55)
            ax.plot([self._bridge_hover[0]], [self._bridge_hover[1]],
                    marker="+", ms=8, color=COLOR_DAM_UPPER, mew=1.2,
                    zorder=4.9)

    def _dam_info_lines(self) -> list[str]:
        """信息框里的坝面积行（含当前画线中的工作副本）。"""
        out: list[str] = []
        if self.sec is None or not self._dam_visible:
            return out
        for dname, upper, _active in self._dam_display_items():
            if len(upper) < 2:
                if (self._bridge_mode == "draw" and self._outline_kind == "dam"
                        and dname == self._bridge_name):
                    out.append(f"坝「{dname}」：绘制中…")
                continue
            r = self._analyze_dam_display_item(dname, upper)
            if r is None:
                continue
            out.append(
                f"坝「{dname}」：S上={r.s_upper:.2f}  "
                f"S结构={r.s_structure:.2f} m²")
            for w in r.warnings:
                out.append(f"  [告警] {w}")
        return out
    def _reset_level(self, on: bool):
        if not on or self.res is None or self.info is None:
            return
        lo, hi = self.info.dmin, self.info.zymin
        if hi <= lo:
            return
        target = self.res.design_level
        if not (lo <= target <= hi):
            target = self.res.design_level_plus
        if not (lo <= target <= hi):
            target = lo + (hi - lo) * 0.5
        self.slider.setValue(int(round((target - lo) / (hi - lo) * 1000)))
        self.refresh()

    def _current_level(self) -> float:
        if self.info is None:
            return 0.0
        lo, hi = self.info.dmin, self.info.zymin
        return lo + (hi - lo) * self.slider.value() / 1000.0

    def _on_slider(self, _):
        self.refresh()

    # ---------------- 绘制 ----------------
    def refresh(self):
        if self.sec is None:
            self._view_sec = None
            self._view_limits = None
            self.plot.draw_placeholder()
            return

        sec, res, info = self.sec, self.res, self.info
        H = self._current_level()
        ax = self.plot.ax

        # ---- 视口保持 ----
        # 同一个断面内的刷新沿用当前坐标范围（含用户手动缩放/平移的结果）：
        # 画线时鼠标移到边缘，橡皮筋/光标等预览图元会参与 matplotlib 自动定
        # 范围，若每次刷新都重新自动拟合，画面就会随光标来回伸缩。这里在
        # clear 前取当前范围、绘制完再恢复，并关闭自动缩放。
        preserve = False
        xlim = ylim = None
        if self._view_sec is sec and self._view_limits is not None:
            try:
                cx = tuple(float(v) for v in ax.get_xlim())
                cy = tuple(float(v) for v in ax.get_ylim())
                if (all(math.isfinite(v) for v in cx + cy)
                        and cx[1] > cx[0] and cy[1] > cy[0]):
                    preserve = True
                    xlim, ylim = cx, cy
            except Exception:                       # pragma: no cover
                preserve = False

        ax.clear()
        # 部分 matplotlib 版本里 ax.clear() 不会释放旧 legend 对象；
        # 不显式移除的话「关闭图例」后旧图例还留在画布上。
        if ax.get_legend() is not None:
            ax.get_legend().remove()
        ax.set_axis_on()
        if not preserve:
            # 新断面 / 首次绘制：恢复自动拟合，让坐标范围包住整条断面
            ax.set_autoscale_on(True)

        s = np.asarray(sec.s, dtype=float)
        z = np.asarray(sec.z, dtype=float)

        # 地面线
        ax.plot(s, z, color=COLOR_BED, lw=1.8, zorder=4, label="断面地面线")

        # 桥断面（投影）：与地面线同为折线；**虚线、无填充**、图例名「桥名（投影）」。
        # 同一断面挂多座桥时轮换虚线型区分。默认不投影（_bridge_projs 为空）。
        for k, (bname, bs, bz) in enumerate(self._bridge_projs or []):
            if len(bs) >= 2 and len(bs) == len(bz):
                ax.plot(bs, bz, color=COLOR_BRIDGE, lw=2.0,
                        ls=BRIDGE_DASHES[k % len(BRIDGE_DASHES)],
                        zorder=4.5, label=f"{bname}（投影）")

        # 手动点画的桥涵轮廓：下缘红、上缘绿，均为实线。
        self._draw_bridge_outlines(ax)
        # 手动点画的坝：仅一条紫色坝顶线，坝体加灰色半透明阴影。
        self._draw_dam_outlines(ax)

        # 水面填充：用真正的插值交点围出过水区域。
        # 曾用 fill_between(s, minimum(z,H), H, where=z<=H)——minimum 会把岸上地形
        # 截断成水位高度，下边界随之变成"截断后的地形"，水面就越过真实交点一路
        # 漫到最外侧采样点，看起来两岸都被淹了。
        polys = wetted_polygons(sec.s, sec.z, H)
        for k, poly in enumerate(polys):
            ax.fill([p[0] for p in poly], [p[1] for p in poly],
                    color=COLOR_WATER, alpha=0.32, zorder=2,
                    label="过水断面" if k == 0 else None)
            for pt in (poly[0], poly[-1]):
                ax.plot(pt[0], H, marker="o", ms=4.5, color=COLOR_WATER,
                        mec="white", mew=0.8, zorder=5)
        ax.axhline(H, color=COLOR_WATER, lw=1.2, ls="-", alpha=0.85, zorder=3,
                   label=f"预览水位 {H:.2f} m")

        if res is not None:
            self._draw_levels(ax, sec, res, info)

        if self.chk_marks.isChecked() or self._pick_mode is not None:
            self._draw_marks(ax, sec, info)

        if self._pick_mode is not None:
            self._draw_pick_layer(ax, sec)

        # 信息框只保留"当前水位下的断面几何量"四项（用户要求）。
        # 分区糙率、手动设定一览等都不在这里显示——那些信息在「分区调节」面板
        # 与状态表里，且断面图本身已用不同记号标出了边界与转折点。
        #
        # ⚠ 信息框是 matplotlib 的 ax.text 画的，**不解析 HTML**：
        #   里面放 <span style=...> / <b> 会原样显示成标签文字（踩过）。
        A, P, B = section_geom(sec.s, sec.z, H)
        txt = (f"当前水位 {H:.2f} m\n"
               f"过水面积 A={A:.2f} m²\n"
               f"湿周 P={P:.2f} m\n"
               f"顶宽 B={B:.2f} m")
        bridge_lines = self._bridge_info_lines() + self._dam_info_lines()
        if bridge_lines:
            txt += "\n" + "\n".join(bridge_lines)

        ax.text(0.015, 0.97, txt, transform=ax.transAxes, va="top", ha="left",
                fontsize=10, color="#2C2C2A",
                bbox=dict(boxstyle="round,pad=0.5", fc="#F1EFE8", ec="#B4B2A9", lw=0.6))

        # 无单调告警标记
        if res is not None and res.warnings:
            ax.text(0.985, 0.03, "\n".join(res.warnings), transform=ax.transAxes,
                    va="bottom", ha="right", fontsize=9, color=COLOR_WARN,
                    bbox=dict(boxstyle="round,pad=0.4", fc="#FCEBEB", ec=COLOR_WARN, lw=0.6))

        ax.set_xlabel("起点距 (m)")
        ax.set_ylabel("高程 (m)")
        chainage = getattr(self, "_chainage", None)
        title = f"断面 {sec.name}"
        if chainage is not None and chainage == chainage:
            title += f"　桩号 {chainage:.1f} m"
        title += f"　[{ '复式断面' if len(info.zones) > 1 else '单断面' }]"
        # 标题里保留"含手动设定"标记：信息框虽然只显示当前水位下的四项几何量，
        # 但"这个断面有人工干预"是影响结果解读的关键信息，标在标题上不占地方。
        if sec.has_manual:
            title += "　（含手动设定）"
        ax.set_title(title)
        ax.grid(True, alpha=0.25, ls=":")
        # 图例：由「计算设置 → 显示 → 显示图例」控制（默认开）；只影响显示。
        cfg = getattr(self, "cfg", None)
        show_legend = (True if cfg is None
                       else bool(getattr(cfg, "show_legend", True)))
        if show_legend:
            ax.legend(fontsize=9, loc="best", framealpha=0.9)
        if preserve:
            ax.set_xlim(*xlim)
            ax.set_ylim(*ylim)
            ax.set_autoscale_on(False)
            self._view_limits = (xlim, ylim)
        else:
            ax.set_autoscale_on(True)
        self._view_sec = sec
        # 记录本次生效范围，供下一次刷新恢复（含用户缩放/平移后的新范围）
        self._view_limits = (tuple(float(v) for v in ax.get_xlim()),
                             tuple(float(v) for v in ax.get_ylim()))
        self.lbl_level.setText(f"预览水位: {H:.2f} m")
        self.plot.redraw()

    # ---------------- 绘制：水位线 ----------------
    def _draw_levels(self, ax, sec, res, info):
        """设计水位 / 加高水位 / 成灾水位。

        成灾水位用线型区分手动与自动：手动是实线并标注"（手动）"。
        两种都画成同一颜色，因为它们的物理含义相同，只是来源不同。

        加高水位线是否绘制由 cfg.raise_enabled 控制（默认开）；关闭后只隐藏
        这条线，不影响计算结果（Hs1 仍 = Hs + 加高幅度）。标签动态显示幅度。
        """
        cfg = getattr(self, "cfg", None)
        raise_on = (cfg is not None) and cfg.raise_enabled
        raise_lab = (f"加高水位 (Hs+{cfg.raise_level:g})"
                     if cfg is not None else "加高水位 Hs+1")

        manual_dis = sec.disaster_idx_manual is not None
        rows = [(res.design_level, COLOR_DESIGN, "设计水位 Hs", "--")]
        if raise_on:
            rows.append((res.design_level_plus, COLOR_PLUS, raise_lab, "-."))
        if info.disaster_level == info.disaster_level:
            if manual_dis:
                rows.append((info.disaster_level, COLOR_DISASTER, "成灾水位（手动）", "-"))
            else:
                rows.append((info.disaster_level, COLOR_DISASTER, "成灾水位", ":"))

        # 一维推算水面线（RASlite 推算结果，随断面切换由 set_data 传入）
        hy = getattr(self, "_hydro1d_level", None)
        if hy is not None and hy == hy:
            rows.append((hy, COLOR_HYDRO1D, "一维推算水面线", "--"))

        for y, c, lab, ls in rows:
            if y == y:
                ax.axhline(y, color=c, lw=1.3 if manual_dis and c == COLOR_DISASTER else 1.1,
                           ls=ls, alpha=0.9, zorder=1, label=lab)

    # ---------------- 绘制：关键点与分区 ----------------
    def _draw_marks(self, ax, sec, info):
        s = np.asarray(sec.s, dtype=float)
        z = np.asarray(sec.z, dtype=float)
        n = len(s)

        # —— 分区边界 ——
        # 决定分区（进而决定各分区糙率取值）。**默认与转折点重合**，
        # 所以自动情况下这里只画一条虚竖线，看起来与以前一样。
        # 人工指定后画实线 + 实心方块，与转折点区分开（Q15：两者可以不同）。
        #
        # 注意竖线画在**边界点**上，不能用分区起点索引（zones[k][0]）——
        # 分区为了共享边界点是 {1:i1, i1:i2, i2:n} 的写法，第二个分区的起点是
        # i1+1，直接拿来画线会比边界点偏出 0.7~8.5 m。
        left_manual = sec.zone_manual and sec.zone_left is not None
        right_manual = sec.zone_manual and sec.zone_right is not None
        for idx, is_manual, lab in ((info.zone_left_idx, left_manual, "左边界"),
                                    (info.zone_right_idx, right_manual, "右边界")):
            if idx is None or not (0 <= idx < n):
                continue
            if is_manual:
                ax.axvline(s[idx], color=COLOR_PICK, lw=1.7, ls="-",
                           alpha=0.9, zorder=1)
                ax.plot(s[idx], z[idx], marker="s", ms=8.5, color=COLOR_PICK,
                        mec="white", mew=1.0, zorder=7)
                ax.annotate(lab + "（手动）", (s[idx], z[idx]),
                            textcoords="offset points", xytext=(0, -18),
                            ha="center", fontsize=9, color="#185FA5")
            else:
                ax.axvline(s[idx], color="#85B7EB", lw=1.0, ls="--",
                           alpha=0.9, zorder=1)

        # —— 转折点：**永远自动、只读**，成灾水位由它决定 ——
        # 与分区边界是两个概念，所以两者可能落在不同位置，各自画各自的。
        for idx, lab in ((info.left_turn_idx, "左转折"),
                         (info.right_turn_idx, "右转折")):
            if idx is None or not (0 <= idx < n):
                continue
            ax.plot(s[idx], z[idx], marker="v", ms=9, color=COLOR_TURN,
                    mec="white", mew=1.0, zorder=6)
            ax.annotate(lab, (s[idx], z[idx]), textcoords="offset points",
                        xytext=(0, 12), ha="center", fontsize=9, color=COLOR_TURN)

        # —— 深泓点 ——
        di = info.dmin_idx
        th_manual = sec.thalweg_manual is not None
        if 0 <= di < n:
            if th_manual:
                ax.axvline(s[di], color=COLOR_THALWEG, lw=1.4, ls="-",
                           alpha=0.85, zorder=1)
            ax.plot(s[di], z[di], marker="s" if th_manual else "o", ms=8,
                    color=COLOR_THALWEG, mec="white", mew=1.0, zorder=6)
            ax.annotate("深泓点（手动）" if th_manual else "深泓点",
                        (s[di], z[di]), textcoords="offset points",
                        xytext=(0, -16), ha="center", fontsize=9, color=COLOR_THALWEG)

        # —— 断面真实最低测点（仅当深泓点被手动改到别处时才画，供对照）——
        ai = info.dmin_auto_idx
        if th_manual and 0 <= ai < n and ai != di:
            ax.plot(s[ai], z[ai], marker="o", ms=8, mfc="white",
                    mec=COLOR_AUTO_MARK, mew=1.6, zorder=6)
            ax.annotate("最低测点", (s[ai], z[ai]), textcoords="offset points",
                        xytext=(0, -16), ha="center", fontsize=9,
                        color=COLOR_AUTO_MARK)

        # —— 岸顶 ——
        for idx, lab in ((info.zmax_idx, "左岸顶"), (info.ymax_idx, "右岸顶")):
            if idx is not None and 0 <= idx < n:
                ax.plot(s[idx], z[idx], marker="^", ms=8, color=COLOR_PEAK,
                        mec="white", mew=1.0, zorder=6)
                ax.annotate(lab, (s[idx], z[idx]), textcoords="offset points",
                            xytext=(0, 12), ha="center", fontsize=9, color=COLOR_PEAK)

        # —— 成灾水位点 ——
        xi = info.disaster_idx
        if 0 <= xi < n:
            manual_dis = sec.disaster_idx_manual is not None
            ax.plot(s[xi], z[xi], marker="D" if manual_dis else "*",
                    ms=9 if manual_dis else 14, color=COLOR_DISASTER,
                    mec="white", mew=1.0, zorder=7)

    # ---------------- 绘制：拾取图层 ----------------
    def _draw_pick_layer(self, ax, sec):
        s = np.asarray(sec.s, dtype=float)
        z = np.asarray(sec.z, dtype=float)
        if s.size == 0:
            return

        # 全部实测测点画成可点的小圈
        ax.plot(s, z, ls="none", marker="o", ms=5.5, mfc="white",
                mec=COLOR_AUTO_MARK, mew=1.1, zorder=8)

        hi = self._hover_idx
        if hi is None or not (0 <= hi < len(s)):
            return
        ax.axvline(s[hi], color=COLOR_PICK, lw=1.0, ls=":", alpha=0.8, zorder=7)
        ax.plot([s[hi]], [z[hi]], marker="o", ms=8.5, color=COLOR_PICK,
                mec="white", mew=1.6, zorder=9)
        txt = (f"起点距 {s[hi]:.1f} m　高程 {z[hi]:.2f} m\n"
               f"点击设为{PICK_LABELS[self._pick_mode]}（第 {hi + 1} 个测点）")
        # 用共用定位函数：测点靠右时框会自动翻到左侧，避免溢出轴外
        # 把绘图区挤窄（见 canvas_base.place_hover_note 的说明）
        place_hover_note(ax, txt, s[hi], z[hi])
