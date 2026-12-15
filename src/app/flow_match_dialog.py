"""「根据地理位置匹配流量」预览窗口。

流程
----
菜单「编辑 → 根据地理位置匹配流量…」→ 选一张流量点位 CSV → 本窗口：

- 上方可改**最大匹配距离**（默认 200 m），改了立刻重算、重排表格；
- 表格逐断面列出：深泓点坐标、最近点位、距离、当前流量、匹配到的流量、是否匹配；
- 每行一个勾选框，**默认全部勾上**（只对"匹配上"的行可勾）；
- 点「确定写入」才把勾选行的流量写回断面的设计流量。

为什么不做"只填空值"
--------------------
载入数据时 `_fill_missing_params` 会把缺失的设计流量填成常量 50 并物化，
之后分不清 50 是占位值还是用户真填的——"只填空"会误判。所以这里不猜，
交给用户在预览表里逐行确认。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QDoubleSpinBox, QFileDialog,
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

import statistics

from core import flow_match
from core.flow_match import DEFAULT_MAX_DIST, MatchRow, read_flow_points

#: 表格列
COL_CHECK, COL_NAME, COL_LINE, COL_X, COL_Y, COL_PT, COL_DIST, \
    COL_QNOW, COL_QNEW, COL_STATE = range(10)

_HEADERS = ["", "断面名", "纵断面线", "深泓点 X", "深泓点 Y",
            "匹配点位", "距离 (m)", "当前流量", "匹配流量", "状态"]


def _fmt_opt(v: float, nd: int = 1) -> str:
    """NaN 写成「—」。"""
    if v != v:
        return "—"
    return f"{v:.{nd}f}"


class FlowMatchDialog(QDialog):
    def __init__(self, project, infos, points, path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("根据地理位置匹配流量")
        self.resize(1000, 620)

        self.project = project
        self.infos = infos or {}
        self.points = list(points)
        self.path = path
        self.rows: list[MatchRow] = []
        self._building = False

        lay = QVBoxLayout(self)

        # ---- 流量点位文件 ----
        file_row = QHBoxLayout()
        file_row.addWidget(QLabel("流量点位表："))
        self.lbl_path = QLabel(path)
        self.lbl_path.setStyleSheet("color:#5F5E5A;")
        file_row.addWidget(self.lbl_path, 1)
        btn_pick = QPushButton("更换…")
        btn_pick.setToolTip("重新选择一张流量点位表（CSV）")
        btn_pick.clicked.connect(self._on_pick_file)
        file_row.addWidget(btn_pick)
        lay.addLayout(file_row)

        # ---- 最大距离 ----
        dist_row = QHBoxLayout()
        dist_row.addWidget(QLabel("最大匹配距离："))
        self.spin_dist = QDoubleSpinBox()
        self.spin_dist.setRange(0.0, 100000.0)
        self.spin_dist.setDecimals(0)
        self.spin_dist.setSingleStep(10)
        self.spin_dist.setSuffix(" m")
        self.spin_dist.setValue(DEFAULT_MAX_DIST)
        self.spin_dist.setToolTip(
            "断面的深泓点与点位之间的平面直线距离 ≤ 此值才算匹配上。\n"
            "超过此值的断面标「未匹配」，不会改动其设计流量。")
        self.spin_dist.valueChanged.connect(self._on_dist_changed)
        dist_row.addWidget(self.spin_dist)
        dist_row.addWidget(QLabel("（深泓点与点位的平面直线距离 ≤ 此值才算匹配上）"))
        dist_row.addStretch(1)
        lay.addLayout(dist_row)

        # ---- 坐标轴序 ----
        # 工程断面按测量坐标系存「x=北、y=东」；点位表若是「X=东、Y=北」，
        # 直接把两轴相减会得到百万米级的假距离。默认自动判定，也可手动改。
        swap_row = QHBoxLayout()
        self.chk_swap = QCheckBox("交换点位表 X/Y（点位表为「东/北」顺序时勾选）")
        self.chk_swap.setToolTip(
            "工程断面按测量坐标系存：x=北坐标、y=东坐标。\n"
            "若点位表的「平面坐标X」其实是东坐标、「Y」是北坐标，勾选本项后\n"
            "按 (Y, X) 匹配。打开时会按两边的坐标量级自动判定，一般不用手动改。")
        self.chk_swap.setChecked(
            flow_match.detect_swap(self.project, self.points, self.infos))
        self.chk_swap.toggled.connect(self._on_swap_toggled)
        swap_row.addWidget(self.chk_swap)
        swap_row.addStretch(1)
        lay.addLayout(swap_row)

        # ---- 汇总 ----
        self.lbl_summary = QLabel("")
        self.lbl_summary.setStyleSheet("color:#185FA5; font-weight:600;")
        lay.addWidget(self.lbl_summary)

        # 坐标可能不一致时的醒目提示（默认隐藏）
        self.lbl_warn = QLabel("")
        self.lbl_warn.setStyleSheet("color:#A32D2D; font-weight:600;")
        self.lbl_warn.setWordWrap(True)
        self.lbl_warn.hide()
        lay.addWidget(self.lbl_warn)

        # ---- 预览表 ----
        self.table = QTableWidget(0, len(_HEADERS))
        self.table.setHorizontalHeaderLabels(_HEADERS)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        hdr = self.table.horizontalHeader()
        for c in range(len(_HEADERS)):
            hdr.setSectionResizeMode(c, hdr.ResizeMode.Stretch)
        hdr.setSectionResizeMode(COL_CHECK, hdr.ResizeMode.ResizeToContents)
        lay.addWidget(self.table, 1)

        # ---- 底部按钮 ----
        btn_all = QPushButton("全选")
        btn_all.clicked.connect(lambda: self._check_all(True))
        btn_none = QPushButton("全不选")
        btn_none.clicked.connect(lambda: self._check_all(False))
        btn_ok = QPushButton("确定写入")
        btn_ok.setDefault(True)
        btn_ok.clicked.connect(self._on_accept)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)

        foot = QHBoxLayout()
        foot.addWidget(btn_all)
        foot.addWidget(btn_none)
        foot.addStretch(1)
        foot.addWidget(btn_cancel)
        foot.addWidget(btn_ok)
        lay.addLayout(foot)

        self._rebuild()

    # ---------------- 数据 ----------------

    def _rebuild(self):
        """按当前最大距离重算匹配并重建表格（勾选状态重置为"全选"）。"""
        self._building = True
        try:
            self.rows = flow_match.match_project(
                self.project, self.infos, self.points,
                self.spin_dist.value(), swap_xy=self.chk_swap.isChecked())
            self.table.setRowCount(len(self.rows))
            for r, row in enumerate(self.rows):
                self._fill_row(r, row)
        finally:
            self._building = False
        self._update_summary()

    def _fill_row(self, r: int, row: MatchRow):
        sec = row.section

        chk = QTableWidgetItem()
        if row.ok:
            chk.setFlags(Qt.ItemIsUserCheckable | Qt.ItemIsEnabled)
            chk.setCheckState(Qt.Checked)          # 默认全部勾选
        else:
            chk.setFlags(Qt.ItemIsEnabled)         # 未匹配：不可勾
        self.table.setItem(r, COL_CHECK, chk)

        def put(col, text, align=Qt.AlignCenter, color=None):
            it = QTableWidgetItem(text)
            it.setTextAlignment(align | Qt.AlignVCenter)
            if color is not None:
                it.setForeground(QColor(color))
            self.table.setItem(r, col, it)
            return it

        put(COL_NAME, sec.name, Qt.AlignLeft)
        put(COL_LINE, row.line_name, Qt.AlignLeft)
        put(COL_X, _fmt_opt(row.px, 3) if row.px == row.px else "—", color="#5F5E5A")
        put(COL_Y, _fmt_opt(row.py, 3) if row.py == row.py else "—", color="#5F5E5A")
        put(COL_PT, row.point.name if row.point is not None else "—")
        put(COL_DIST, _fmt_opt(row.dist, 1))
        put(COL_QNOW, _fmt_opt(row.current_q, 1), color="#5F5E5A")
        if row.point is not None:
            put(COL_QNEW, f"{row.point.q:g}",
                color="#185FA5" if row.ok else "#9AA0A6")
        else:
            put(COL_QNEW, "—", color="#9AA0A6")
        if row.ok:
            put(COL_STATE, "可匹配", color="#185FA5")
        else:
            put(COL_STATE, "未匹配", color="#A32D2D")

    def _update_summary(self):
        n_sec = len(self.rows)
        n_ok = sum(1 for r in self.rows if r.ok)
        n_ck = len(self.selected_rows())
        swapped = "　｜　点位 X/Y 已对调" if self.chk_swap.isChecked() else ""
        self.lbl_summary.setText(
            f"点位 {len(self.points)} 个　｜　断面 {n_sec} 个　｜　"
            f"匹配到 {n_ok} 个　｜　已勾选 {n_ck} 个{swapped}")

        # 距离整体偏大 → 两份数据多半不在同一坐标系/投影带（或忘了勾交换）
        dists = [r.dist for r in self.rows if r.dist == r.dist]
        med = statistics.median(dists) if dists else float("nan")
        if med == med and med > 1000.0:
            swapped_now = self.chk_swap.isChecked()
            hint = ("当前已是交换后结果，请确认两份数据在同一投影带/基准面。"
                    if swapped_now else
                    "若点位表是「东/北」顺序，请勾选上方「交换点位表 X/Y」。")
            self.lbl_warn.setText(
                f"⚠ 最近点距离中位数 {med / 1000.0:.1f} km，明显偏大——"
                f"两份数据可能不在同一坐标系/投影带。{hint}")
            self.lbl_warn.show()
        else:
            self.lbl_warn.hide()

    # ---------------- 交互 ----------------

    def _on_dist_changed(self, _v=None):
        if self._building:
            return
        self._rebuild()

    def _on_swap_toggled(self, _on=False):
        if self._building:
            return
        self._rebuild()

    def _on_pick_file(self):
        start = ""
        if self.path:
            import os
            start = os.path.dirname(self.path)
        p, _ = QFileDialog.getOpenFileName(self, "选择流量点位表", start,
                                           "CSV 文件 (*.csv)")
        if not p:
            return
        try:
            points = read_flow_points(p)
        except Exception as e:                     # noqa: BLE001
            QMessageBox.critical(self, "读取失败", str(e))
            return
        self.path = p
        self.points = points
        self.lbl_path.setText(p)
        # 换表后重新按新点位自动判定一次轴序
        self._building = True
        try:
            self.chk_swap.setChecked(
                flow_match.detect_swap(self.project, self.points, self.infos))
        finally:
            self._building = False
        self._rebuild()

    def _check_all(self, on: bool):
        state = Qt.Checked if on else Qt.Unchecked
        self._building = True
        try:
            for r, row in enumerate(self.rows):
                it = self.table.item(r, COL_CHECK)
                if it is not None and (it.flags() & Qt.ItemIsUserCheckable):
                    it.setCheckState(state)
        finally:
            self._building = False
        self._update_summary()

    def selected_rows(self) -> list[MatchRow]:
        out: list[MatchRow] = []
        for r, row in enumerate(self.rows):
            it = self.table.item(r, COL_CHECK)
            if it is None or not (it.flags() & Qt.ItemIsUserCheckable):
                continue
            if it.checkState() == Qt.Checked:
                out.append(row)
        return out

    def _on_accept(self):
        if not self.selected_rows():
            QMessageBox.information(
                self, "提示",
                "没有勾选任何断面。请先勾选要写入流量的行"
                "（未匹配的行需要先调大「最大匹配距离」）。")
            return
        self.accept()
