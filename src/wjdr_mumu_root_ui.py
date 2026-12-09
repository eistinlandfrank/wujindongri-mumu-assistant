"""Per-installation, per-instance Root settings dialog."""
from threading import Thread

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout,
)

from wjdr_mumu_manager import scan_roots, switch_roots
from wjdr_ui_components import LightSettingsDialog


class MuMuRootDialog(LightSettingsDialog):
    finished_work = Signal(object, object, bool)

    def __init__(self, parent, managers):
        super().__init__(parent)
        self.managers = managers
        self.rows = []
        self.busy = False
        self.setWindowTitle("MuMu Root 管理")
        self.resize(820, 490)
        layout = QVBoxLayout(self)
        hint = QLabel("查看已安装 MuMu 的所有实例。运行中的实例保存 Root 设置后，需重启才能生效。")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["安装版本", "编号", "实例", "运行状态", "Root 设置", "结果"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        for column in (0, 1, 3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        self.refresh = QPushButton("刷新状态")
        self.select_all = QPushButton("全选")
        self.enable = QPushButton("开启所选 Root")
        self.disable = QPushButton("关闭所选 Root")
        self.close_button = QPushButton("关闭")
        for button in (self.refresh, self.select_all, self.enable, self.disable):
            actions.addWidget(button)
        actions.addStretch()
        actions.addWidget(self.close_button)
        layout.addLayout(actions)
        self.refresh.clicked.connect(self._scan)
        self.select_all.clicked.connect(self.table.selectAll)
        self.enable.clicked.connect(lambda: self._switch(True))
        self.disable.clicked.connect(lambda: self._switch(False))
        self.close_button.clicked.connect(self.reject)
        self.table.itemSelectionChanged.connect(self._update_actions)
        self.finished_work.connect(self._show_result)
        self._scan()

    def reject(self):
        if not self.busy:
            super().reject()

    def _selected(self):
        return [self.rows[item.row()] for item in self.table.selectionModel().selectedRows()]

    def _update_actions(self):
        self.refresh.setEnabled(not self.busy)
        self.close_button.setEnabled(not self.busy)
        self.select_all.setEnabled(not self.busy and bool(self.rows))
        selected = [] if self.busy else self._selected()
        self.enable.setEnabled(any(row.enabled is False for row in selected))
        self.disable.setEnabled(any(row.enabled is True for row in selected))

    def _start(self, operation, *, write=False):
        self.busy = True
        self.status.setText("正在保存并复查 Root 设置…" if write else "正在检查所有 MuMu 实例…")
        self._update_actions()

        def job():
            try:
                rows, errors = operation()
            except (OSError, RuntimeError, ValueError) as exc:
                rows, errors = [], [str(exc)]
            self.finished_work.emit(rows, errors, write)

        Thread(target=job, daemon=True).start()

    def _scan(self):
        self._start(lambda: scan_roots(self.managers))

    def _switch(self, enabled):
        selected = self._selected()
        if selected:
            self._start(lambda: (switch_roots(selected, enabled), []), write=True)

    def _show_result(self, rows, errors, write):
        if write:
            updated = {(row.manager, row.index): row for row in rows}
            self.rows = [updated.get((row.manager, row.index), row) for row in self.rows]
        else:
            self.rows = rows
        self.table.blockSignals(True)
        self.table.clearSelection()
        self.table.setRowCount(len(self.rows))
        for index, row in enumerate(self.rows):
            values = (
                row.edition, row.index, row.name, "运行中" if row.running else "已停止",
                {True: "开启", False: "关闭", None: "未知"}[row.enabled], row.message,
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(index, column, item)
        self.table.blockSignals(False)
        self.busy = False
        self._update_actions()
        opened = sum(row.enabled is True for row in self.rows)
        unknown = sum(row.enabled is None for row in self.rows)
        summary = f"{len(self.rows)} 个实例 · 开启 {opened} · 关闭 {len(self.rows) - opened - unknown} · 未知 {unknown}"
        self.status.setText("\n".join([summary, *errors]))
