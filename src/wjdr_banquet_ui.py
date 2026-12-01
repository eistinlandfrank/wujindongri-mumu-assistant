"""盛宴殿堂 page for the selected account in the main Qt assistant."""

from collections import deque
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
import json
import math
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import time

from PySide6.QtCore import QCoreApplication, QTimer
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget

from wjdr_backend import CONFIG_DIR
from wjdr_banquet import BanquetVision, format_seconds, read_live_countdown, run_bound_banquet
from wjdr_daily_timer import parse_countdown_text
from wjdr_ui_components import Card


def _read_log(path):
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


class FollowedBanquet:
    """Read-only attachment for a CLI worker already holding the account lease."""

    @classmethod
    def from_environment(cls):
        raw = os.environ.pop("WJDR_BANQUET_FOLLOW", None)
        if not raw or os.name != "nt":
            return None
        try:
            values = json.loads(raw)
            path = Path(values["log"]).resolve()
            if path.parent != CONFIG_DIR.resolve() or not re.fullmatch(r"banquet-watch-\d{8}-\d{6}\.log", path.name):
                return None
            return cls(values["identity"], int(values["pid"]), float(values["started"]), path)
        except (OSError, ValueError, TypeError, KeyError):
            return None

    def __init__(self, identity, pid, started, path):
        self.identity = identity
        self.started = started
        self.path = path
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self.kernel.OpenProcess.restype = wintypes.HANDLE
        self.kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        self.kernel.WaitForSingleObject.restype = wintypes.DWORD
        self.kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        self.handle = self.kernel.OpenProcess(0x00100000, False, pid)
        QCoreApplication.instance().aboutToQuit.connect(self.close)

    def close(self):
        if self.handle:
            self.kernel.CloseHandle(self.handle)
            self.handle = None

    def read(self):
        messages = _read_log(self.path)
        errors = _read_log(self.path.with_suffix(".err.log"))
        count = messages.count("已确认赴宴出征。")
        running = bool(self.handle and self.kernel.WaitForSingleObject(self.handle, 0) == 258)
        status = errors[-1] if errors else messages[-1] if messages else "正在读取后台任务"
        if not running and "倒计时结束" not in status and not errors:
            status = "后台任务已停止"
        if running:
            status = f"后台任务 · {status}"
        first_timer = next((line for line in messages if line.startswith("已确认宴会剩余 ")), "")
        seconds = parse_countdown_text(first_timer)
        initial_due = (time.monotonic() + self.started + seconds - time.time()) if seconds is not None else None
        return status, count, (messages + errors)[-100:], running, initial_due


@dataclass
class BanquetProgress:
    events: SimpleQueue = field(default_factory=SimpleQueue)
    notes: deque = field(default_factory=lambda: deque(maxlen=100))
    seconds: int | None = None
    due: float | None = None
    confirmed: int = 0
    worker: object = None

    def refresh(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                return
            if kind == "time":
                self.seconds = value
                if value is not None:
                    self.due = time.monotonic() + value
            else:
                self.notes.append(value)
                self.confirmed += value == "已确认赴宴出征。"


class BanquetUI:
    def _build_banquet_page(self):
        page = QWidget()
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        card = Card()
        layout = QVBoxLayout(card)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        self.banquet_account = QLabel("请选择目标手机")
        self.banquet_account.setObjectName("cardTitle")
        layout.addWidget(self.banquet_account)
        self.banquet_state = QLabel("待启动")
        self.banquet_state.setObjectName("muted")
        layout.addWidget(self.banquet_state)

        controls = QHBoxLayout()
        self.banquet_remaining = QLabel("宴会倒计时 —")
        self.banquet_count = QLabel("已确认出征 0 次")
        controls.addWidget(self.banquet_remaining)
        controls.addWidget(self.banquet_count)
        controls.addStretch()
        self.banquet_start = QPushButton("开始赴宴")
        self.banquet_start.setObjectName("primaryButton")
        self.banquet_start.clicked.connect(self._start_banquet_flow)
        controls.addWidget(self.banquet_start)
        self.banquet_stop = QPushButton("停止赴宴")
        self.banquet_stop.clicked.connect(self._stop_banquet_flow)
        controls.addWidget(self.banquet_stop)
        layout.addLayout(controls)
        layout.addWidget(QLabel("运行记录"))
        self.banquet_log = QPlainTextEdit()
        self.banquet_log.setReadOnly(True)
        self.banquet_log.setPlaceholderText("切到能看到宴席图标的野外画面，再点击开始赴宴。")
        layout.addWidget(self.banquet_log, 1)
        outer.addWidget(card, 1)

        self._banquet_runs = {}
        self._banquet_follow = FollowedBanquet.from_environment()
        self._banquet_probe_results = SimpleQueue()
        self._banquet_probe_pending = False
        self._banquet_probe_latest = None
        self._banquet_probe_due = None
        self._banquet_probe_at = 0.0
        self._banquet_timer = QTimer(self)
        self._banquet_timer.timeout.connect(self._refresh_banquet_page)
        self._banquet_timer.start(500)
        self._refresh_banquet_page()
        return page

    def _banquet_binding(self):
        item = self.device_combo.currentData()
        if not self.adb or not isinstance(item, dict) or item.get("device") != self.adb.device:
            return None, ""
        identity = str(item.get("identity", ""))
        if not re.fullmatch(r"mumu:\d+:android:[0-9a-f]+", identity):
            return None, ""
        return item, identity

    def _followed_countdown(self, item, identity):
        now = time.monotonic()
        try:
            self._banquet_probe_latest = self._banquet_probe_results.get_nowait()
            self._banquet_probe_pending = False
            read_identity, observed_at, seconds = self._banquet_probe_latest
            if seconds is not None:
                self._banquet_probe_due = read_identity, observed_at + seconds
        except Empty:
            pass
        if not self._banquet_probe_pending and now >= self._banquet_probe_at:
            self._banquet_probe_pending = True
            self._banquet_probe_at = now + 1
            target = self.adb.clone_for_device(item["device"])
            results = self._banquet_probe_results

            def probe():
                seconds = None
                try:
                    seconds = read_live_countdown(lambda: target.screenshot(timeout=3), BanquetVision())
                except (OSError, RuntimeError):
                    pass
                finally:
                    try:
                        target._ipc_screenshots.close()
                    finally:
                        results.put((identity, time.monotonic(), seconds))

            self._run_async(probe)
        latest = self._banquet_probe_latest
        if latest and latest[0] == identity and now - latest[1] < 2:
            current = latest[2]
        else:
            current = None
        due = self._banquet_probe_due
        return current, due[1] if due and due[0] == identity else None

    def _refresh_banquet_page(self):
        item, identity = self._banquet_binding()
        run = self._banquet_runs.get(identity)
        follow = self._banquet_follow
        external = None
        own = False
        count = 0
        seconds = None
        estimated_due = None
        notes = []
        status = "待启动" if item else "请选择并连接目标手机"
        if run:
            run.refresh()
            own = bool(run.worker and run.worker.is_alive())
            notes = list(run.notes)
            count = run.confirmed
            status = notes[-1] if notes else "正在核验账号" if own else "未能启动，请查看运行日志"
            if own or "倒计时结束" in status:
                seconds = run.seconds
                estimated_due = run.due
        elif follow and identity == follow.identity:
            status, count, notes, external, initial_due = follow.read()
            if external:
                seconds, estimated_due = self._followed_countdown(item, identity)
                if estimated_due is None:
                    estimated_due = initial_due

        account = f"MuMu {identity.split(':')[1]} 号 · {item['device']}" if item else "盛宴殿堂"
        self.banquet_account.setText(account)
        self.banquet_state.setText(status)
        self.banquet_count.setText(f"已确认出征 {count} 次")
        if seconds is not None:
            time_text = f"{format_seconds(seconds)} · 实时 OCR"
        elif estimated_due is not None:
            estimated = max(0, math.ceil(estimated_due - time.monotonic()))
            time_text = f"{format_seconds(estimated)} · 估算"
        else:
            time_text = "—"
        self.banquet_remaining.setText(f"宴会倒计时 {time_text}")
        self.banquet_start.setEnabled(bool(item) and not external and not (self.worker and self.worker.is_alive()))
        self.banquet_stop.setEnabled(own)
        log = "\n".join(notes)
        if log != self.banquet_log.toPlainText():
            self.banquet_log.setPlainText(log)
            scrollbar = self.banquet_log.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def _start_banquet_flow(self):
        item, identity = self._banquet_binding()
        if item is None or not self.banquet_start.isEnabled():
            return
        target = self.adb.clone_for_device(item["device"])
        run = BanquetProgress()
        self._banquet_runs[identity] = run

        def report(message):
            run.events.put(("log", message))
            self._log_for_device(target.device, f"盛宴殿堂 · {message}")

        def task():
            try:
                run_bound_banquet(target, identity, report=report, wait=self.stop_event.wait,
                                  on_countdown=lambda seconds: run.events.put(("time", seconds)))
            except InterruptedError:
                report("宴席任务已停止。")
            except Exception as error:
                report(f"宴席任务异常 · {error}")
                raise
            finally:
                target._ipc_screenshots.close()

        self._start_worker(target.device, task, expected_identity=identity)
        run.worker = self.worker
        self._refresh_banquet_page()

    def _stop_banquet_flow(self):
        _, identity = self._banquet_binding()
        run = self._banquet_runs.get(identity)
        if run and run.worker is self.worker and run.worker and run.worker.is_alive():
            self.stop_event.set()
