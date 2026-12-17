"""桥断面投影面板：为当前分组的每个横断面选择要投影的桥断面。

交互约定（用户确认）
--------------------
- **默认不投影**（`bridge_links` 没有该断面的键）；
- 每个断面的下拉里只列**当前分组（纵断面线）**的桥断面，
  按「桥断面中点 → 本断面深泓点」的距离**升序**排列，选项文字带距离；
- 下拉前两项：`不投影`、`自动（≤ 最大距离）`（取范围内的最近桥）；
- 超过最大距离的桥灰显但**仍可手动选择**；
- 选中即生效（不必点应用）——与「局部损失系数」不同，这里只是显示投影；
- 自动匹配最大距离默认 20 m，可在面板顶部修改（存 `Config.bridge_max_dist`）。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDoubleSpinBox, QHBoxLayout,
    QLabel, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core.bridge_match import line_bridge_distances, missing_links

COL_NAME, COL_NEAR, COL_CHOICE, COL_STATE = range(4)
_HEADERS = ["断面名", "最近桥断面 · 距离", "投影选择", "状态"]
_GRAY = "#9AA0A6"
_WARN = "#A32D2D"
_BLUE = "#185FA5"


def _fmt_dist(d: float) -> str:
    if d != d:
        return "—"
    return f"{d:.1f} m"


class BridgeDialog(QDialog):
    """桥断面投影面板：跟随当前分组；选中即写回。"""

    #: (线索引, 新的 bridge_links, 新的最大距离)
    applied = Signal(int, dict, float)
    #: 面板里换组 -> 主界面左侧跟着切
    groupChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("桥断面投影")
        self.setModal(False)
        self.resize(860, 560)

        self.project = None
        self.infos: dict = {}
        self.cfg = None
        self.line_index = 0
        self._building = False
        self._group_busy = False
        self._row_secs: list = []
        self._combos: list[QComboBox] = []

        layout = QVBoxLayout(self)

        # -------- 当前组 --------
        grp_row = QHBoxLayout()
        grp_row.addWidget(QLabel("当前组"))
        self.cmb_group = QComboBox()
        self.cmb_group.setMinimumWidth(260)
        self.cmb_group.currentIndexChanged.connect(self._on_group_combo)
        grp_row.addWidget(self.cmb_group, 1)
        layout.addLayout(grp_row)

        # -------- 最大距离 --------
        dist_row = QHBoxLayout()
        dist_row.addWidget(QLabel("自动匹配最大距离："))
        self.spin_dist = QDoubleSpinBox()
        self.spin_dist.setRange(0.0, 100000.0)
        self.spin_dist.setDecimals(1)
        self.spin_dist.setSingleStep(5.0)
        self.spin_dist.setSuffix(" m")
        self.spin_dist.setValue(20.0)
        self.spin_dist.setToolTip(
            "选择「自动」的断面：桥断面中点 → 该断面深泓点距离 ≤ 此值才算匹配。\n"
            "默认 20 m。手动在下拉里指定某座桥不受此限制。")
        self.spin_dist.valueChanged.connect(self._on_dist_changed)
        dist_row.addWidget(self.spin_dist)
        dist_row.addStretch(1)
        layout.addLayout(dist_row)

        hint = QLabel(
            "默认不投影。每行下拉只列<b>当前分组</b>的桥断面，按到本断面的距离升序；"
            "距离 = 桥断面弧长中点 → 本断面深泓点的平面直线距离。<br>"
            "灰色项为超出最大距离的桥，仍可手动选中。")
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.RichText)
        hint.setStyleSheet("color:#5F5E5A;")
        layout.addWidget(hint)

        # -------- 表格 --------
        self.table = QTableWidget(0, len(_HEADERS))
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        for c in range(len(_HEADERS)):
            hdr.setSectionResizeMode(c, hdr.ResizeMode.Stretch)
        self.table.setColumnWidth(COL_NAME, 150)
        self.table.setColumnWidth(COL_CHOICE, 260)
        layout.addWidget(self.table, 1)

        self.lbl_note = QLabel("")
        self.lbl_note.setWordWrap(True)
        self.lbl_note.setStyleSheet(f"color:{_WARN};")
        layout.addWidget(self.lbl_note)

        foot = QHBoxLayout()
        btn_none = QPushButton("本组全部不投影")
        btn_none.clicked.connect(self._clear_all)
        btn_auto = QPushButton("本组全部自动投影")
        btn_auto.setToolTip(
            "把本组所有断面设为「自动」：各取 ≤ 最大距离的最近桥断面；\n"
            "范围内没有桥的断面保持不投影（状态列会标「自动（无匹配）」）。")
        btn_auto.clicked.connect(self._all_auto)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.hide)
        btn_close.setDefault(True)
        foot.addWidget(btn_none)
        foot.addWidget(btn_auto)
        foot.addStretch(1)
        foot.addWidget(btn_close)
        layout.addLayout(foot)

    # ---------------- 上下文 ----------------

    def set_context(self, project, infos: dict, cfg, line_index: int):
        same = (project is self.project and line_index == self.line_index)
        self.project = project
        self.infos = infos or {}
        self.cfg = cfg
        self.line_index = max(line_index, 0)
        self._sync_group_combo()
        if same and self.table.rowCount() == len((self._current_line().sections
                                                  if self._current_line() else [])):
            # 同一组重复推送（主界面刷新频繁）：只同步最大距离与状态，
            # 不重建控件——否则会销毁正在发信号的 combo。
            self._building = True
            try:
                self.spin_dist.setValue(
                    float(getattr(cfg, "bridge_max_dist", 20.0)))
            finally:
                self._building = False
            self._refresh_states()
        else:
            self._reload()

    def popup(self):
        """菜单打开：每次按当前数据重算距离后显示。"""
        self._reload()
        self.show()
        self.raise_()
        self.activateWindow()

    def _current_line(self):
        if self.project is None:
            return None
        try:
            return self.project.profile_lines[self.line_index]
        except IndexError:
            return None

    def _sync_group_combo(self):
        self._group_busy = True
        try:
            self.cmb_group.clear()
            if self.project is not None:
                for ln in self.project.profile_lines:
                    self.cmb_group.addItem(
                        f"{ln.name}（{len(ln.sections)} 个断面，"
                        f"{len(ln.bridges or [])} 座桥）")
                if 0 <= self.line_index < self.cmb_group.count():
                    self.cmb_group.setCurrentIndex(self.line_index)
        finally:
            self._group_busy = False

    def _on_group_combo(self, idx: int):
        if self._group_busy or idx < 0:
            return
        self.line_index = idx
        self._reload()
        self.groupChanged.emit(idx)

    # ---------------- 数据 <-> 表格 ----------------

    def _max_dist(self) -> float:
        return float(self.spin_dist.value())

    def _reload(self):
        self._building = True
        try:
            self.spin_dist.setValue(
                float(getattr(self.cfg, "bridge_max_dist", 20.0)))
            ln = self._current_line()
            self.table.setRowCount(0)
            self._row_secs = []
            self._combos = []
            self.lbl_note.setText("")
            if ln is None:
                return

            self._row_secs = list(ln.sections)
            self.table.setRowCount(len(ln.sections))
            for r, sec in enumerate(ln.sections):
                name_item = QTableWidgetItem(sec.name)
                name_item.setFlags(Qt.ItemIsEnabled)
                self.table.setItem(r, COL_NAME, name_item)

                dists = line_bridge_distances(ln, sec, self.infos)
                near_txt = (f"{dists[0][0].name} · {_fmt_dist(dists[0][1])}"
                            if dists else "（本组无桥断面）")
                near_item = QTableWidgetItem(near_txt)
                near_item.setTextAlignment(Qt.AlignCenter)
                near_item.setFlags(Qt.ItemIsEnabled)
                self.table.setItem(r, COL_NEAR, near_item)

                combo = QComboBox()
                maxd = self._max_dist()
                combo.addItem("不投影", "")
                combo.addItem(f"自动（≤{maxd:g} m）", "auto")
                for b, d in dists:
                    exceed = d == d and d > maxd
                    combo.addItem(
                        f"{b.name} · {_fmt_dist(d)}{'（超限）' if exceed else ''}",
                        b.name)
                    if exceed:
                        idx = combo.count() - 1
                        combo.setItemData(idx, QColor(_GRAY), Qt.ForegroundRole)

                link = (ln.bridge_links or {}).get(sec.name, "") or ""
                idx = combo.findData(link)
                if idx < 0:
                    if link:
                        combo.addItem(f"{link}（已不存在）", link)
                        idx = combo.count() - 1
                        combo.setItemData(idx, QColor(_WARN),
                                          Qt.ForegroundRole)
                    else:
                        idx = 0
                combo.setCurrentIndex(idx)
                combo.currentIndexChanged.connect(
                    lambda _i, row=r: self._on_combo_changed(row))
                self.table.setCellWidget(r, COL_CHOICE, combo)
                self._combos.append(combo)

                state_item = QTableWidgetItem("")
                state_item.setFlags(Qt.ItemIsEnabled)
                state_item.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(r, COL_STATE, state_item)
        finally:
            self._building = False
        self._refresh_states()

    def _refresh_states(self):
        ln = self._current_line()
        if ln is None:
            return
        maxd = self._max_dist()
        for r, sec in enumerate(self._row_secs):
            combo = self._combos[r] if r < len(self._combos) else None
            item = self.table.item(r, COL_STATE)
            if combo is None or item is None:
                continue
            # 同步「自动（≤x m）」文字（最大距离改了要跟着变）
            auto_i = combo.findData("auto")
            if auto_i >= 0:
                combo.setItemText(auto_i, f"自动（≤{maxd:g} m）")
            link = combo.currentData() or ""
            if link == "":
                item.setText("不投影")
                item.setForeground(QColor("#5F5E5A"))
            elif link == "auto":
                dists = line_bridge_distances(ln, sec, self.infos)
                if dists and dists[0][1] == dists[0][1] and dists[0][1] <= maxd:
                    item.setText(f"自动 → {dists[0][0].name}")
                    item.setForeground(QColor(_BLUE))
                else:
                    item.setText("自动（无匹配）")
                    item.setForeground(QColor(_GRAY))
            else:
                exists = any(b.name == link for b in (ln.bridges or []))
                item.setText(f"手动 → {link}" if exists else "桥断面已不存在")
                item.setForeground(QColor(_GRAY if exists else _WARN))

        missing = missing_links(ln)
        if missing:
            detail = "、".join(f"{s}（{b}）" for s, b in missing[:5])
            self.lbl_note.setText(
                f"⚠ 以下手动指定的桥断面已不存在，将不会投影：{detail}")
        elif not (ln.bridges or []):
            self.lbl_note.setText("本组没有桥断面数据（xlsx 里未找到名字含「桥」的块）。")
        elif self._max_dist() <= 0:
            self.lbl_note.setText("最大匹配距离为 0：仅手动指定时才会投影。")
        else:
            self.lbl_note.setText("")

    def _collect_links(self) -> dict:
        ln = self._current_line()
        if ln is None:
            return {}
        links = {}
        for r, sec in enumerate(self._row_secs):
            if r >= len(self._combos):
                continue
            v = self._combos[r].currentData() or ""
            if v:
                links[sec.name] = v
        return links

    # ---------------- 交互 ----------------

    def _on_combo_changed(self, row: int):
        if self._building:
            return
        self._refresh_states()
        self.applied.emit(self.line_index, self._collect_links(), self._max_dist())

    def _on_dist_changed(self, value: float):
        if self._building:
            return
        links = self._collect_links()
        self.applied.emit(self.line_index, links, float(value))
        # 阈值变了：刷新超限灰显与自动状态（保留当前选择）
        self._building = True
        try:
            for r, sec in enumerate(self._row_secs):
                combo = self._combos[r]
                ln = self._current_line()
                dists = line_bridge_distances(ln, sec, self.infos)
                maxd = float(value)
                for k, (b, d) in enumerate(dists):
                    i = combo.findData(b.name)
                    if i >= 0:
                        exceed = d == d and d > maxd
                        combo.setItemText(
                            i, f"{b.name} · {_fmt_dist(d)}"
                               f"{'（超限）' if exceed else ''}")
                        combo.setItemData(
                            i, QColor(_GRAY if exceed else "#000000"),
                            Qt.ForegroundRole)
        finally:
            self._building = False
        self._refresh_states()

    def _clear_all(self):
        if self._building:
            return
        self._building = True
        try:
            for c in self._combos:
                i = c.findData("")
                if i >= 0:
                    c.setCurrentIndex(i)
        finally:
            self._building = False
        self._refresh_states()
        self.applied.emit(self.line_index, {}, self._max_dist())

    def _all_auto(self):
        """本组所有断面设为「自动」（取 ≤ 最大距离的最近桥；无匹配则不画）。"""
        if self._building:
            return
        self._building = True
        try:
            for c in self._combos:
                i = c.findData("auto")
                if i >= 0:
                    c.setCurrentIndex(i)
        finally:
            self._building = False
        self._refresh_states()
        ln = self._current_line()
        links = {sec.name: "auto" for sec in (self._row_secs or [])} if ln else {}
        self.applied.emit(self.line_index, links, self._max_dist())
