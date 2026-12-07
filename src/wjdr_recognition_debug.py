"""Opt-in operation and recognition traces for a task's bound ADB device."""

from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
import json
from threading import Event, Lock
import time
from wjdr_maintenance import active_maintenance


_scope = ContextVar("recognition_debug", default=None)


class RecognitionDebug:
    def __init__(self) -> None:
        self.enabled = Event()
        self._lock = Lock()
        self._pending = deque()
        self._second = -1
        self._seen = set()
        self._skipped = Counter()
        self._used = 0

    def add(self, device: str, message: str, *, operation: bool = False) -> None:
        now = int(time.monotonic())
        with self._lock:
            if operation:
                self._pending.append((device, message))
                return
            if now != self._second:
                self._second = now
                self._seen.clear()
                self._used = 0
            key = (device, message)
            if key in self._seen:
                return
            if self._used >= 40 or len(self._pending) >= 160:
                self._skipped[device] += 1
                return
            self._seen.add(key)
            self._used += 1
            self._pending.append(key)

    def drain(self) -> list[tuple[str, str]]:
        with self._lock:
            items = list(self._pending)
            self._pending.clear()
            items.extend((device, f"识别调试 · 已省略 {count} 条高频记录") for device, count in self._skipped.items())
            self._skipped.clear()
        return items


@contextmanager
def recognition_scope(debug: RecognitionDebug, device: str, task: str):
    token = _scope.set((debug, device, task))
    try:
        yield
    finally:
        _scope.reset(token)


def recognition_debug_enabled() -> bool:
    current = _scope.get()
    return active_maintenance() is not None or (current is not None and current[0].enabled.is_set())


def _trace(kind: str, name: str, details, *, operation: bool = False, archive=True) -> None:
    run = active_maintenance() if archive else None
    if run is not None:
        run.event(kind, name, details)
    current = _scope.get()
    if current is None or not current[0].enabled.is_set():
        return
    debug, device, task = current
    # JSON escapes OCR line breaks so every result is still one searchable log row.
    data = json.dumps(details, ensure_ascii=False, separators=(",", ":"), default=str)
    debug.add(device, f"{kind} · {task} · {name} {data}", operation=operation)


def recognition_trace(kind: str, name: str, **details) -> None:
    _trace(kind, name, details)


def operation_trace(name: str, **details) -> None:
    _trace("操作", name, details, operation=True)


@contextmanager
def input_trace(name: str, **details):
    if not recognition_debug_enabled():
        yield
        return
    started = time.monotonic()
    operation_trace(name, phase="发送输入", **details)
    try:
        yield
    except Exception as exc:
        operation_trace(name, phase="输入未确认", error=type(exc).__name__,
                        elapsed_ms=round((time.monotonic() - started) * 1000), **details)
        raise
    else:
        operation_trace(name, phase="输入通道已返回", elapsed_ms=round((time.monotonic() - started) * 1000),
                        **details)


def ocr_trace(name: str, texts, *, size, **details) -> None:
    if recognition_debug_enabled():
        run = active_maintenance()
        if run is not None:
            run.event("OCR", name, {"text": texts, "lines": len(texts), "size": size, **details})
        rows = [str(text)[:160] for text in texts[:12]]
        _trace("OCR", name, {"text": rows, "lines": len(texts), "size": size, **details}, archive=False)
