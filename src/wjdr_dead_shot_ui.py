"""The 正中靶心 page and its account-bound worker."""

from collections import deque
from dataclasses import dataclass, field
from queue import Empty, SimpleQueue

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QVBoxLayout, QWidget

from wjdr_dead_shot import run_bound_dead_shot
from wjdr_ui_components import Card


@dataclass
class ShotProgress:
    total: int
    cost: int
    messages: SimpleQueue = field(default_factory=SimpleQueue)
    notes: deque = field(default_factory=lambda: deque(maxlen=100))
    completed: int = 0
    worker: object = None

    def refresh(self):
        while True:
            try:
                value = self.messages.get_nowait()
            except Empty:
                return
            if isinstance(value, int):
                self.completed = value
            else:
                self.notes.append(value)


class DeadShotUI:
    def _build_dead_shot_page(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        self.dead_shot_account = QLabel("请选择目标手机")
        self.dead_shot_account.setObjectName("cardTitle")
        layout.addWidget(self.dead_shot_account)
        instructions = QLabel("在所选账号的游戏里打开「正中靶心」。轮数设为 0 可持续射击，待续局计入轮数。")
        instructions.setObjectName("muted")
        layout.addWidget(instructions)

        controls = QHBoxLayout()
        rounds_label = QLabel("总轮数")
        controls.addWidget(rounds_label)
        self.dead_shot_rounds = QSpinBox()
        self.dead_shot_rounds.setRange(0, 2_147_483_647)
        self.dead_shot_rounds.setValue(1)
        self.dead_shot_rounds.setSpecialValueText("持续射击")
        rounds_label.setBuddy(self.dead_shot_rounds)
        controls.addWidget(self.dead_shot_rounds)
        multiplier_label = QLabel("开局倍率")
        controls.addWidget(multiplier_label)
        self.dead_shot_multiplier = QComboBox()
        self.dead_shot_multiplier.addItem("×1 · 1 张/轮", 1)
        self.dead_shot_multiplier.addItem("×5 · 5 张/轮", 5)
        multiplier_label.setBuddy(self.dead_shot_multiplier)
        controls.addWidget(self.dead_shot_multiplier)
        controls.addStretch()
        self.dead_shot_start = QPushButton("开始射击")
        self.dead_shot_start.setObjectName("primaryButton")
        self.dead_shot_start.clicked.connect(self._start_dead_shot)
        controls.addWidget(self.dead_shot_start)
        self.dead_shot_stop = QPushButton("停止射击")
        self.dead_shot_stop.clicked.connect(self._stop_dead_shot)
        controls.addWidget(self.dead_shot_stop)
        layout.addLayout(controls)

        self.dead_shot_progress = QProgressBar()
        self.dead_shot_progress.setAccessibleName("已结算轮数")
        self.dead_shot_progress.setFormat("已结算 %v / %m 轮")
        layout.addWidget(self.dead_shot_progress)
        layout.addWidget(QLabel("运行记录"))
        self.dead_shot_log = QPlainTextEdit()
        self.dead_shot_log.setReadOnly(True)
        layout.addWidget(self.dead_shot_log, 1)
        outer.addWidget(card, 1)

        self._dead_shot_runs = {}
        self._dead_shot_timer = QTimer(self)
        self._dead_shot_timer.setInterval(400)
        self._dead_shot_timer.timeout.connect(self._refresh_dead_shot)
        self._dead_shot_timer.start()
        self._refresh_dead_shot()
        return page

    def _refresh_dead_shot(self):
        item, identity = self._selected_mumu_account()
        run = self._dead_shot_runs.get(identity)
        worker = getattr(self, "worker", None)
        running = bool(worker and worker.is_alive())
        if run:
            run.refresh()
        account = (f"{item.get('name') or 'MuMu'} · {identity.split(':')[1]} 号 · {item['device']}"
                   if item else "请选择并连接目标手机")
        self.dead_shot_account.setText(account)
        self.dead_shot_start.setEnabled(bool(item) and not running)
        self.dead_shot_rounds.setEnabled(not running)
        self.dead_shot_multiplier.setEnabled(not running)
        self.dead_shot_stop.setEnabled(bool(running and run and run.worker is worker))
        rounds = run.total if run else self.dead_shot_rounds.value()
        completed = run.completed if run else 0
        self.dead_shot_progress.setRange(0, rounds or 1)
        self.dead_shot_progress.setFormat("已结算 %v / %m 轮" if rounds else f"已结算 {completed} 轮")
        self.dead_shot_progress.setValue(completed if rounds else int(completed > 0))
        log = "\n".join(run.notes) if run else ""
        if log != self.dead_shot_log.toPlainText():
            self.dead_shot_log.setPlainText(log)
            scroll = self.dead_shot_log.verticalScrollBar()
            scroll.setValue(scroll.maximum())

    def _start_dead_shot(self):
        item, identity = self._selected_mumu_account()
        if not item or (self.worker and self.worker.is_alive()):
            return
        target = self.adb.clone_for_device(item["device"])
        run = ShotProgress(self.dead_shot_rounds.value(), self.dead_shot_multiplier.currentData())
        self._dead_shot_runs[identity] = run

        def report(message):
            run.messages.put(message)
            self._log_for_device(target.device, f"正中靶心 · {message}")

        def task():
            try:
                run_bound_dead_shot(target, identity, run.total, self.stop_event, report,
                                    lambda completed, _: run.messages.put(completed), cost=run.cost)
            except InterruptedError:
                report("射击已停止。")
            except Exception as exc:
                report(f"射击已停止 · {exc}")

        self._start_worker(target.device, task, expected_identity=identity, running_text="正中靶心运行中")
        run.worker = self.worker
        self._refresh_dead_shot()

    def _stop_dead_shot(self):
        _, identity = self._selected_mumu_account()
        run = self._dead_shot_runs.get(identity)
        if run and run.worker is self.worker and self.worker and self.worker.is_alive():
            self._request_runtime_stop("停止射击")
