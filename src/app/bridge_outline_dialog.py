"""桥涵信息窗口：集中展示本组（当前纵断面线）所有手动点画的桥涵。

约定（与用户确认）
------------------
- **新建入口只在本窗口**：点「新建桥涵…」→ 填名称 + 选所在断面 → 回「断面形态」
  画线（先下缘红线、再上缘绿线）；
- 名称**同组唯一**、非空，重名直接禁止并提示；
- 每个桥涵展示：名称、所在断面、孔数、S_上、S_下、S_结构、状态；
  选中行在下方列出各孔明细（左右交点坐标、净宽、孔面积、最大净高）；
- 操作为信号回主窗口执行：新建 / 编辑顶点（回断面图拖顶点）/ 重命名 / 删除 / 定位。
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDoubleSpinBox,
    QFormLayout, QHBoxLayout, QInputDialog, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core.bridge_outline import (RATIO_MAX, RATIO_MIN,
                                 analyze_outline_for_section, suggest_name,
                                 validate_name)

(COL_NAME, COL_SEC, COL_SPANS, COL_WIDTH, COL_DEPTH, COL_BLOCK,
 COL_STORAGE, COL_SUP, COL_SLOW, COL_STRUCT, COL_STATE) = range(11)
_HEADERS = ["名称", "所在断面", "孔数", "沟宽 (m)", "沟深 (m)", "阻水面积比",
            "库容 (万m³)", "S_上 (m²)", "S_下 (m²)", "S_结构 (m²)", "状态"]
_GRAY = "#5F5E5A"
_WARN = "#A32D2D"
_BLUE = "#185FA5"
_GREEN = "#1E8E3E"


def _fmt_pt(p) -> str:
    try:
        return f"({p[0]:.2f}, {p[1]:.2f})"
    except Exception:                       # pragma: no cover
        return "(—)"


def _num(v, nd: int = 2) -> str:
    """数值显示：NaN/None 显示 —，否则按指定小数位（nd=0 即整数）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    if x != x or x in (float("inf"), float("-inf")):
        return "—"
    return f"{x:.{nd}f}"


def _ratio_pct(v) -> str:
    """阻水面积比按整数百分比显示（原始比例值保留在结果对象里供导出）。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "—"
    if x != x:
        return "—"
    return f"{x * 100.0:.0f}%"


class NewBridgeDialog(QDialog):
    """新建桥涵：输入名称 + 选择所在断面（名称非空、同组唯一）。"""

    def __init__(self, line, default_section: str | None = None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建桥涵")
        self.setModal(True)
        self.resize(420, 240)
        self.line = line

        lay = QVBoxLayout(self)
        form = QFormLayout()

        self.ed_name = QLineEdit(suggest_name(line))
        self.ed_name.setPlaceholderText("必填；本组内不能重名")
        self.ed_name.selectAll()
        form.addRow("桥涵名称：", self.ed_name)

        self.cmb_sec = QComboBox()
        names = [s.name for s in (getattr(line, "sections", None) or [])]
        self.cmb_sec.addItems(names)
        if default_section in names:
            self.cmb_sec.setCurrentIndex(names.index(default_section))
        form.addRow("所在断面：", self.cmb_sec)
        lay.addLayout(form)

        hint = QLabel(
            "确定后回到「断面形态」界面画线：<b>先画下缘线（红色）</b>，"
            "再画上缘线（绿色）。左键逐点添加，右键 / Enter 完成当前线，"
            "Ctrl+Z 撤销上一点，Esc 取消整个桥涵。")
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.RichText)
        hint.setStyleSheet("color:#5F5E5A;")
        lay.addWidget(hint)

        foot = QHBoxLayout()
        foot.addStretch(1)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("确定并开始绘制")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_ok)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_ok)
        lay.addLayout(foot)

    def _on_ok(self):
        name = self.ed_name.text().strip()
        sec_name = self.cmb_sec.currentText().strip()
        if not sec_name:
            QMessageBox.warning(self, "无法新建", "本组没有横断面，无法为新桥涵选择所在断面。")
            return
        err = validate_name(self.line, name)
        if err:
            QMessageBox.warning(self, "名称不可用", err)
            self.ed_name.setFocus()
            self.ed_name.selectAll()
            return
        self._name = name
        self._sec_name = sec_name
        self.accept()

    def values(self) -> tuple[str, str]:
        return getattr(self, "_name", ""), getattr(self, "_sec_name", "")


class BridgeOutlineDialog(QDialog):
    """桥涵信息窗口：跟随当前分组，列出本组所有桥涵及计算结果。"""

    #: 新建：线索引、所在断面名、桥涵名（主窗口切到该断面并进入画线模式）
    createRequested = Signal(int, str, str)
    #: 编辑顶点：线索引、所在断面名、桥涵名
    editRequested = Signal(int, str, str)
    #: 重命名：线索引、所在断面名、旧名、新名
    renameRequested = Signal(int, str, str, str)
    #: 删除：线索引、所在断面名、桥涵名
    deleteRequested = Signal(int, str, str)
    #: 定位：线索引、所在断面名、桥涵名
    locateRequested = Signal(int, str, str)
    #: 修改雍水比降系数 k：线索引、所在断面名、桥涵名、新 k（已夹取到 [1/3,1/2]）
    ratioChanged = Signal(int, str, str, float)
    #: 显示开关：True=显示桥涵，False=隐藏（断面形态图不显示、不可绘制/编辑）
    visibilityChanged = Signal(bool)
    #: 窗口内换组 -> 主界面左侧跟着切
    groupChanged = Signal(int)
    #: 导出「桥坝信息表.csv」（桥涵与坝汇总为一张表）
    exportRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("桥涵信息")
        self.setModal(False)
        self.resize(1260, 680)

        self.project = None
        self.line_index = 0
        self.current_section_name: str | None = None
        self.show_bridge = True
        self._building = False
        self._group_busy = False
        self._rows: list[tuple[str, str, object]] = []

        layout = QVBoxLayout(self)

        grp_row = QHBoxLayout()
        grp_row.addWidget(QLabel("当前组"))
        self.cmb_group = QComboBox()
        self.cmb_group.setMinimumWidth(300)
        self.cmb_group.currentIndexChanged.connect(self._on_group_combo)
        grp_row.addWidget(self.cmb_group, 1)
        self.chk_hide = QCheckBox("隐藏桥涵")
        self.chk_hide.setToolTip(
            "勾选后：断面形态图不再显示桥涵上下缘线与面积信息，也不能新建/编辑顶点；"
            "桥涵数据不会删除，本窗口的表格与明细照常查看，重命名/删除/定位仍可用。")
        self.chk_hide.toggled.connect(self._on_hide_toggled)
        grp_row.addWidget(self.chk_hide)
        btn_close = QPushButton("关闭")
        btn_close.clicked.connect(self.hide)
        grp_row.addWidget(btn_close)
        layout.addLayout(grp_row)

        self.lbl_hidden = QLabel(
            "已隐藏桥涵：断面形态图不显示桥涵轮廓与面积，也不能绘制/编辑顶点；"
            "取消勾选「隐藏桥涵」即可恢复显示。")
        self.lbl_hidden.setWordWrap(True)
        self.lbl_hidden.setStyleSheet(
            "background:#F1EFE8; color:#5F5E5A; padding:4px 8px; border-radius:4px;")
        self.lbl_hidden.setVisible(False)
        layout.addWidget(self.lbl_hidden)

        hint = QLabel(
            "本窗口列出<b>当前分组</b>所有横断面上手动点画的桥涵。"
            "绿色实线 = 上缘线，红色实线 = 下缘线；"
            "<b>S_结构 = S_上 − S_下</b>（含桥墩、桥台露出地面的部分）。"
            "双击某行可定位到对应断面。")
        hint.setWordWrap(True)
        hint.setTextFormat(Qt.RichText)
        hint.setStyleSheet("color:#5F5E5A;")
        layout.addWidget(hint)

        self.table = QTableWidget(0, len(_HEADERS))
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        for c in range(len(_HEADERS)):
            hdr.setSectionResizeMode(c, hdr.ResizeMode.Interactive)
        hdr.setStretchLastSection(True)
        widths = {COL_NAME: 80, COL_SEC: 100, COL_SPANS: 42, COL_WIDTH: 76,
                  COL_DEPTH: 72, COL_BLOCK: 84, COL_STORAGE: 88,
                  COL_SUP: 84, COL_SLOW: 84, COL_STRUCT: 90}
        for c, w in widths.items():
            self.table.setColumnWidth(c, w)
        self.table.itemSelectionChanged.connect(self._update_detail)
        self.table.cellDoubleClicked.connect(lambda _r, _c: self._on_locate())
        layout.addWidget(self.table, 1)

        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(180)
        self.detail.setPlaceholderText("选中一行查看各项指标、各孔明细与告警。")
        self.detail.setStyleSheet(
            "background:#FAF9F5; color:#2C2C2A; border:1px solid #D3D1C7;")
        layout.addWidget(self.detail)

        ratio_row = QHBoxLayout()
        ratio_row.addWidget(QLabel("选中桥涵的雍水比降系数 k（1/3 ~ 1/2）："))
        self.spin_ratio = QDoubleSpinBox()
        self.spin_ratio.setDecimals(4)
        self.spin_ratio.setRange(RATIO_MIN, RATIO_MAX)
        self.spin_ratio.setSingleStep(0.01)
        self.spin_ratio.setValue(RATIO_MAX)
        self.spin_ratio.setEnabled(False)
        self.spin_ratio.setToolTip(
            "雍水水面比降 Jb = k × 断面比降 J；默认 k=1/2，可手动改，"
            "超出 1/3~1/2 会自动夹取。每个桥涵单独保存。")
        self.spin_ratio.valueChanged.connect(self._on_ratio_changed)
        ratio_row.addWidget(self.spin_ratio)
        self.lbl_ratio_info = QLabel(
            "默认 1/2；越界自动夹取到 1/3~1/2；Jb = k × 断面比降 J")
        self.lbl_ratio_info.setStyleSheet("color:#5F5E5A;")
        ratio_row.addWidget(self.lbl_ratio_info)
        ratio_row.addStretch(1)
        layout.addLayout(ratio_row)

        self.lbl_note = QLabel("")
        self.lbl_note.setWordWrap(True)
        self.lbl_note.setStyleSheet(f"color:{_WARN};")
        layout.addWidget(self.lbl_note)

        foot = QHBoxLayout()
        self.btn_new = QPushButton("新建桥涵…")
        self.btn_new.setToolTip(
            "填名称并选择所在断面 → 回到「断面形态」界面画下缘（红）与上缘（绿）")
        self.btn_new.clicked.connect(self._on_new)
        self.btn_edit = QPushButton("编辑顶点")
        self.btn_edit.setToolTip(
            "回到该桥涵所在断面，在断面图上拖动上下缘线的顶点微调；Ctrl+Z 撤销")
        self.btn_edit.clicked.connect(self._on_edit)
        self.btn_rename = QPushButton("重命名…")
        self.btn_rename.clicked.connect(self._on_rename)
        self.btn_delete = QPushButton("删除")
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_locate = QPushButton("定位")
        self.btn_locate.setToolTip("切换到该桥涵所在断面并高亮显示")
        self.btn_locate.clicked.connect(self._on_locate)
        self.btn_export = QPushButton("导出桥坝信息表…")
        self.btn_export.setToolTip(
            "把本工程全部桥涵（A）与坝（B）汇总导出为同一张 CSV 表「桥坝信息表.csv」")
        self.btn_export.clicked.connect(lambda: self.exportRequested.emit())
        foot.addWidget(self.btn_new)
        foot.addWidget(self.btn_edit)
        foot.addWidget(self.btn_rename)
        foot.addWidget(self.btn_delete)
        foot.addWidget(self.btn_export)
        foot.addStretch(1)
        foot.addWidget(self.btn_locate)
        layout.addLayout(foot)

    # ---------------- 上下文 ----------------
    def set_context(self, project, line_index: int,
                    current_section_name: str | None = None,
                    show_bridge: bool = True):
        self.project = project
        self.line_index = max(int(line_index), 0) if project is not None else 0
        self.current_section_name = current_section_name
        self._building = True
        try:
            self.show_bridge = bool(show_bridge)
            self.chk_hide.setChecked(not self.show_bridge)
        finally:
            self._building = False
        self._apply_visibility()
        self._sync_group_combo()
        self._reload()

    def _on_hide_toggled(self, checked: bool):
        if self._building:
            return
        self.show_bridge = not bool(checked)
        self._apply_visibility()
        self.visibilityChanged.emit(self.show_bridge)

    def _apply_visibility(self):
        """隐藏时：显示提示条，并禁用「新建桥涵…」「编辑顶点」入口。"""
        self.lbl_hidden.setVisible(not self.show_bridge)
        self.btn_new.setEnabled(self.show_bridge)
        self.btn_edit.setEnabled(self.show_bridge and self._selected_key() is not None)
        if self.show_bridge:
            self.btn_new.setToolTip(
                "填名称并选择所在断面 → 回到「断面形态」界面画下缘（红）与上缘（绿）")
            self.btn_edit.setToolTip(
                "回到该桥涵所在断面，在断面图上拖动上下缘线的顶点微调；Ctrl+Z 撤销")
        else:
            self.btn_new.setToolTip("已隐藏桥涵：取消勾选「隐藏桥涵」后可新建")
            self.btn_edit.setToolTip("已隐藏桥涵：取消勾选「隐藏桥涵」后可编辑顶点")

    def popup(self):
        self._sync_group_combo()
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
                    n = sum(len(getattr(s, "bridge_outlines", None) or [])
                            for s in ln.sections)
                    self.cmb_group.addItem(
                        f"{ln.name}（{len(ln.sections)} 个断面，{n} 个桥涵）")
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
    def _selected_key(self) -> tuple[str, str] | None:
        row = self.table.currentRow()
        if row < 0:
            return None
        item = self.table.item(row, COL_NAME)
        if item is None:
            return None
        key = item.data(Qt.UserRole)
        return tuple(key) if key else None

    def _reload(self):
        self._building = True
        try:
            prev_key = self._selected_key()
            self.table.setRowCount(0)
            self._rows = []
            self.lbl_note.setText("")
            ln = self._current_line()
            if ln is None:
                self._update_detail()
                return
            rows = []
            for sec in ln.sections:
                for b in (getattr(sec, "bridge_outlines", None) or []):
                    res = analyze_outline_for_section(sec, b)
                    rows.append((sec.name, b.name, res))
            self._rows = rows
            self.table.setRowCount(len(rows))
            for r, (sec_name, bname, res) in enumerate(rows):
                name_item = QTableWidgetItem(bname)
                name_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                name_item.setData(Qt.UserRole, (sec_name, bname))
                self.table.setItem(r, COL_NAME, name_item)

                sec_item = QTableWidgetItem(sec_name)
                sec_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.table.setItem(r, COL_SEC, sec_item)

                spans_item = QTableWidgetItem(str(res.span_count))
                spans_item.setTextAlignment(Qt.AlignCenter)
                spans_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.table.setItem(r, COL_SPANS, spans_item)

                metric_cols = (
                    (COL_WIDTH, _num(res.trench_width, 2)),
                    (COL_DEPTH, _num(res.trench_depth, 2)),
                    (COL_BLOCK, _ratio_pct(res.blockage_ratio)),
                    (COL_STORAGE, _num(res.storage, 0)),
                    (COL_SUP, _num(res.s_upper, 2)),
                    (COL_SLOW, _num(res.s_lower, 2)),
                    (COL_STRUCT, _num(res.s_structure, 2)),
                )
                for c, text in metric_cols:
                    it = QTableWidgetItem(text)
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                    it.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                    self.table.setItem(r, c, it)

                if res.warnings:
                    state_item = QTableWidgetItem(f"⚠ {len(res.warnings)} 条告警")
                    state_item.setForeground(QColor(_WARN))
                    state_item.setToolTip("\n".join(res.warnings))
                else:
                    state_item = QTableWidgetItem("正常")
                    state_item.setForeground(QColor(_GREEN))
                state_item.setFlags(Qt.ItemIsEnabled | Qt.ItemIsSelectable)
                self.table.setItem(r, COL_STATE, state_item)

            # 恢复选中行
            if rows:
                target = 0
                if prev_key is not None:
                    for r, (sec_name, bname, _res) in enumerate(rows):
                        if (sec_name, bname) == prev_key:
                            target = r
                            break
                self.table.setCurrentCell(target, COL_NAME)
                self.table.selectRow(target)
        finally:
            self._building = False
        self._update_detail()

    def select_bridge(self, sec_name: str, name: str) -> bool:
        """按 (断面名, 桥涵名) 选中对应行（新建 / 重命名后调用）。"""
        for r, (sn, bn, _res) in enumerate(self._rows):
            if sn == sec_name and bn == name:
                self.table.setCurrentCell(r, COL_NAME)
                self.table.selectRow(r)
                return True
        return False

    def _update_detail(self):
        key = self._selected_key()
        row = self.table.currentRow()
        has_sel = key is not None and 0 <= row < len(self._rows)
        self.btn_new.setEnabled(self.show_bridge)
        self.btn_edit.setEnabled(self.show_bridge and bool(has_sel))
        for b in (self.btn_rename, self.btn_delete, self.btn_locate):
            b.setEnabled(bool(has_sel))
        self.spin_ratio.setEnabled(bool(has_sel))
        prev_building = self._building
        if not has_sel:
            self._building = True
            try:
                self.spin_ratio.setValue(RATIO_MAX)
            finally:
                self._building = prev_building
            self.detail.setPlainText("")
            self.detail.setPlaceholderText("选中一行查看各项指标、各孔明细与告警。")
            ln = self._current_line()
            if ln is not None and not self._rows:
                self.lbl_note.setStyleSheet(f"color:{_GRAY};")
                if self.show_bridge:
                    self.lbl_note.setText(
                        "本组还没有手动绘制的桥涵。点「新建桥涵…」输入名称并选择断面后开始画线。")
                else:
                    self.lbl_note.setText(
                        "本组还没有手动绘制的桥涵（当前已隐藏桥涵；取消勾选「隐藏桥涵」后可新建）。")
            elif ln is None:
                self.lbl_note.setText("")
            return

        sec_name, bname, res = self._rows[row]
        self.lbl_note.setStyleSheet(f"color:{_WARN};")
        if res.warnings:
            self.lbl_note.setText(
                f"桥涵「{bname}」有 {len(res.warnings)} 条告警，详见下方明细。")
        else:
            self.lbl_note.setText("")

        # 同步雍水比降系数输入框（不触发回写信号）
        prev_building = self._building
        self._building = True
        try:
            self.spin_ratio.setValue(float(res.backwater_ratio))
        finally:
            self._building = prev_building

        lines = [
            f"桥涵「{bname}」　断面 {sec_name}　孔数 {res.span_count}",
            f"沟宽 = {_num(res.trench_width, 2)} m　"
            f"沟深 = {_num(res.trench_depth, 2)} m　"
            f"断面面积 S_上 = {_num(res.s_upper, 2)} m²",
            f"断面比降 J = {_num(res.slope_j, 4)}　"
            f"雍水比降系数 k = {_num(res.backwater_ratio, 4)}　"
            f"雍水水面比降 Jb = {_num(res.backwater_slope, 5)}",
            f"雍水深泓线长度 = {_num(res.backwater_length, 2)} m　"
            f"阻水面积比 = {_ratio_pct(res.blockage_ratio)}"
            f"（{_num(res.blockage_ratio, 4)}）　"
            f"库容 = {_num(res.storage, 0)} 万m³",
            f"S_下 = {_num(res.s_lower, 2)} m²　"
            f"S_结构 = {_num(res.s_structure, 2)} m²",
        ]

        def _join_pts(pts):
            if not pts:
                return "（无）"
            shown = "　".join(_fmt_pt(p) for p in pts[:8])
            if len(pts) > 8:
                shown += f" …共 {len(pts)} 个"
            return shown

        lines.append("上缘与地面线交点：" + _join_pts(res.upper.intersections))
        lines.append("下缘与地面线交点：" + _join_pts(res.lower.intersections))
        if res.lower.regions:
            lines.append("各孔明细（下缘高于地面的连续区间）：")
            for k, reg in enumerate(res.lower.regions, start=1):
                extra = ""
                if reg.closed_left or reg.closed_right:
                    extra = "（含竖直闭合端）"
                lines.append(
                    f"  孔{k}：左 {_fmt_pt(reg.left)} → 右 {_fmt_pt(reg.right)}　"
                    f"净宽 {reg.width:.2f} m　面积 {reg.area:.2f} m²　"
                    f"最大净高 {reg.max_clearance:.2f} m{extra}")
        else:
            lines.append("各孔明细：（未识别到桥孔）")
        if res.warnings:
            lines.append("告警：")
            for w in res.warnings:
                lines.append(f"  ⚠ {w}")
        self.detail.setPlainText("\n".join(lines))

    def _on_ratio_changed(self, value: float):
        if self._building:
            return
        key = self._selected_key()
        if key is None:
            return
        sec_name, bname = key
        self.ratioChanged.emit(self.line_index, sec_name, bname, float(value))

    # ---------------- 按钮 ----------------
    def _on_new(self):
        if not self.show_bridge:
            return
        ln = self._current_line()
        if ln is None:
            QMessageBox.information(self, "提示", "当前没有分组数据。")
            return
        if not ln.sections:
            QMessageBox.information(self, "提示", "本组没有横断面，无法新建桥涵。")
            return
        dlg = NewBridgeDialog(ln, self.current_section_name, self)
        if dlg.exec() != QDialog.Accepted:
            return
        name, sec_name = dlg.values()
        self.createRequested.emit(self.line_index, sec_name, name)

    def _on_edit(self):
        if not self.show_bridge:
            return
        key = self._selected_key()
        if key is None:
            return
        sec_name, bname = key
        self.editRequested.emit(self.line_index, sec_name, bname)

    def _on_rename(self):
        key = self._selected_key()
        ln = self._current_line()
        if key is None or ln is None:
            return
        sec_name, old = key
        new = old
        while True:
            text, ok = QInputDialog.getText(
                self, "重命名桥涵",
                f"把断面「{sec_name}」上的桥涵「{old}」改名为：",
                QLineEdit.Normal, new)
            if not ok:
                return
            err = validate_name(ln, text, exclude=old)
            if err:
                QMessageBox.warning(self, "名称不可用", err)
                new = text
                continue
            new = text.strip()
            break
        if new == old:
            return
        self.renameRequested.emit(self.line_index, sec_name, old, new)

    def _on_delete(self):
        key = self._selected_key()
        if key is None:
            return
        sec_name, bname = key
        ans = QMessageBox.question(
            self, "删除桥涵",
            f"确认删除断面「{sec_name}」上的桥涵「{bname}」？\n\n"
            f"它的上缘线、下缘线及面积结果都会一并删除。",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        self.deleteRequested.emit(self.line_index, sec_name, bname)

    def _on_locate(self):
        key = self._selected_key()
        if key is None:
            return
        sec_name, bname = key
        self.locateRequested.emit(self.line_index, sec_name, bname)
