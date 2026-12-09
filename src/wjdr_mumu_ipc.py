"""Bounded frame capture from the MuMu renderer installed on this machine."""
from __future__ import annotations

import ctypes
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from decimal import Decimal
from multiprocessing.shared_memory import SharedMemory
from pathlib import Path
from threading import Lock, RLock
from weakref import finalize

from PIL import Image
from wjdr_recognition_debug import input_trace
from wjdr_maintenance import active_maintenance

WORKER_FLAG = "--wjdr-ipc-worker"
MAX_PIXELS = 12_000_000
FRAME_ATTEMPT_SECONDS = 2.5
# MuMu's SDK accepts Linux evdev key codes, not Android KeyEvent values.
ANDROID_KEYS = {3: 102, 4: 158, 29: 30, 66: 28, 67: 14, 113: 29, 123: 107}
TEXT_KEY_SETTLE_SECONDS = 0.15


def legacy_input(command):
    """Translate the Android input vocabulary still used by route callbacks."""
    if not command:
        return None
    if command[:2] == ["cmd", "input"]:
        command = command[1:]
    if command[0] == "input":
        action, *values = command[1:] or [""]
        if action == "tap" and len(values) == 2:
            return "taps", (*map(int, values), 1, 0)
        if action == "swipe" and len(values) in (4, 5):
            x, y, end_x, end_y, *duration = map(int, values)
            duration_ms = duration[0] if duration else 300
            if 1 <= duration_ms <= 5000:
                return "swipe", (x, y, end_x, end_y, duration_ms)
        if action in ("keyevent", "keycombination") and 1 <= len(values) <= 32:
            return action, tuple(map(int, values))
        if action == "text" and len(values) == 1:
            return action, values[0]
        raise ValueError("MuMu IPC 不支持请求的输入格式")
    if len(command) == 1 and command[0].startswith("input tap "):
        first, *rest = command[0].split("; ")
        repeat = re.fullmatch(r"input tap (-?\d+) (-?\d+)", first)
        if repeat and 0 < len(rest) <= 14 and len(rest) % 2 == 0:
            delay = re.fullmatch(r"sleep (0\.\d{1,3})", rest[0])
            if delay and all(part == rest[i % 2] for i, part in enumerate(rest)) and rest[1] == first:
                return "taps", (*map(int, repeat.groups()), 1 + len(rest) // 2, int(Decimal(delay[1]) * 1000))
        raise ValueError("MuMu IPC 连点格式无效")
    return None


def _renderer(root, version, index):
    folder = Path(root)
    libraries = [folder / "nx_main/sdk/external_renderer_ipc.dll"]
    if re.fullmatch(r"\d+\.\d+", version):
        libraries.append(folder / "nx_device" / version / "shell/sdk/external_renderer_ipc.dll")
    libraries.append(folder / "shell/sdk/external_renderer_ipc.dll")
    int_ref = ctypes.POINTER(ctypes.c_int)
    error = "找不到已安装的 MuMu 截图 SDK"
    for library in libraries:
        if not library.is_file():
            continue
        try:
            dll = ctypes.CDLL(str(library))
            dll.nemu_connect.argtypes = (ctypes.c_wchar_p, ctypes.c_int)
            dll.nemu_connect.restype = ctypes.c_int
            dll.nemu_disconnect.argtypes = (ctypes.c_int,)
            dll.nemu_disconnect.restype = None
            dll.nemu_capture_display.argtypes = (
                ctypes.c_int, ctypes.c_int, ctypes.c_int, int_ref, int_ref, ctypes.c_void_p,
            )
            dll.nemu_capture_display.restype = ctypes.c_int
            handle = dll.nemu_connect(root, index)
        except (AttributeError, OSError) as exc:
            error = str(exc)
            continue
        if handle > 0:
            return dll, handle
        error = "MuMu IPC 连接失败"
    raise ValueError(error)


def _send(connection, value):
    connection.sendall(json.dumps(value, ensure_ascii=False).encode("utf-8") + b"\n")


def _receive(stream):
    line = stream.readline(4096)
    if not line:
        raise EOFError("MuMu IPC 进程已退出")
    return json.loads(line)


def _input_worker(connection, dll, handle, display, current_display, expected_size):
    if display != 0:
        raise ValueError("MuMu IPC 触控需要 0 号 Android 显示")
    down, up = dll.nemu_input_event_touch_down, dll.nemu_input_event_touch_up
    down.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int)
    up.argtypes = (ctypes.c_int, ctypes.c_int)
    down.restype = up.restype = ctypes.c_int
    key_down, key_up = dll.nemu_input_event_key_down, dll.nemu_input_event_key_up
    key_down.argtypes = key_up.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int)
    key_down.restype = key_up.restype = ctypes.c_int
    text_input = dll.nemu_input_text
    text_input.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_char_p)
    text_input.restype = ctypes.c_int
    width, height = ctypes.c_int(), ctypes.c_int()

    def display_size():
        if dll.nemu_capture_display(handle, display, 0, ctypes.byref(width), ctypes.byref(height), None):
            raise ValueError("MuMu IPC 输入显示尺寸未确认")
        return width.value, height.value

    original_size = display_size()
    if original_size != expected_size:
        raise ValueError("MuMu IPC 输入尺寸与已绑定的 Android 画面不一致")

    def touch(start, end, duration_ms):
        if display_size() != original_size:
            raise ValueError("MuMu IPC 输入显示尺寸已改变")
        if not all(0 <= x < width.value and 0 <= y < height.value for x, y in (start, end)):
            raise ValueError("触控坐标超出已确认的游戏范围")
        duration = duration_ms / 1000
        steps = (duration_ms + 15) // 16
        started = time.monotonic()
        try:
            if down(handle, display, *start):
                raise ValueError("MuMu IPC 触控按下未确认")
            for step in range(1, steps + 1):
                progress = step / steps
                time.sleep(max(0, started + progress * duration - time.monotonic()))
                point = [round(a + (b - a) * progress) for a, b in zip(start, end)]
                if down(handle, display, *point):
                    raise ValueError("MuMu IPC 滑动未确认")
        finally:
            if up(handle, display):
                raise ValueError("MuMu IPC 触控释放未确认")

    def keyboard(codes, chord):
        if not codes or any(type(code) is not int or code not in ANDROID_KEYS for code in codes):
            raise ValueError("MuMu IPC 不支持请求的 Android 按键")
        held = []
        try:
            for code in codes:
                key = ANDROID_KEYS[code]
                held.append(key)
                if key_down(handle, display, key):
                    raise ValueError("MuMu IPC 按键按下未确认")
                if not chord and key_up(handle, display, held.pop()):
                    raise ValueError("MuMu IPC 按键释放未确认")
        finally:
            failures = [key_up(handle, display, key) for key in reversed(held)]
            if any(failures):
                raise ValueError("MuMu IPC 按键释放未确认")

    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with connection.makefile("rb") as requests:
        _send(connection, None)
        last_keyboard_dispatch = None
        while command := requests.read(1):
            if command != b"P" and current_display() != display:
                raise ValueError("MuMu IPC 的游戏显示已改变")
            if command == b"T":
                x, y = _receive(requests)
                if type(x) is not int or type(y) is not int:
                    raise ValueError("MuMu IPC 触控坐标无效")
                touch((x, y), (x, y), 0)
            elif command == b"I":
                action, values = _receive(requests)
                if action in ("keyevent", "keycombination", "text"):
                    # Android consumes SDK text and physical keys via separate queues.
                    if last_keyboard_dispatch and last_keyboard_dispatch[0] != (action == "text"):
                        time.sleep(max(0, last_keyboard_dispatch[1] + TEXT_KEY_SETTLE_SECONDS - time.monotonic()))
                if action == "taps":
                    x, y, count, pause_ms = values
                    for attempt in range(count):
                        if attempt:
                            time.sleep(pause_ms / 1000)
                        touch((x, y), (x, y), 0)
                elif action == "swipe":
                    x, y, end_x, end_y, duration = values
                    touch((x, y), (end_x, end_y), duration)
                elif action in ("keyevent", "keycombination"):
                    keyboard(values, action == "keycombination")
                elif action == "text":
                    payload = values.encode("utf-8")
                    if not payload or b"\0" in payload or text_input(handle, len(payload), payload):
                        raise ValueError("MuMu IPC 文本输入未确认")
                else:
                    raise ValueError("MuMu IPC 输入请求无效")
                if action in ("keyevent", "keycombination", "text"):
                    last_keyboard_dispatch = (action == "text", time.monotonic())
            elif command != b"P":
                raise ValueError("MuMu IPC 触控请求无效")
            _send(connection, None)


def worker_main(args):
    port, token, name, root, version, index, game_package, *options = args
    with socket.create_connection(("127.0.0.1", int(port)), timeout=3) as connection:
        _send(connection, token)
        connection.settimeout(None)
        try:
            dll, handle = _renderer(root, version, int(index))
            try:
                display = 0
                if game_package:
                    display_for = dll.nemu_get_display_id
                    display_for.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
                    display_for.restype = ctypes.c_int
                    package = game_package.encode("ascii")
                    display = display_for(handle, package, 0)
                    if display < 0:
                        raise ValueError("MuMu IPC 未确认当前游戏显示")
                if options[:1] == ["touch"]:
                    current_display = (lambda: display_for(handle, package, 0)) if game_package else (lambda: display)
                    _input_worker(connection, dll, handle, display, current_display, tuple(map(int, options[1:])))
                    return
                shared = SharedMemory(name=name)
                try:
                    buffer = (ctypes.c_ubyte * shared.size).from_buffer(shared.buf)
                    try:
                        _send(connection, None)
                        while connection.recv(1) == b"C":
                            if game_package and display_for(handle, package, 0) != display:
                                raise ValueError("MuMu IPC 的游戏显示已改变")
                            width, height = ctypes.c_int(), ctypes.c_int()
                            cap = dll.nemu_capture_display
                            result = cap(handle, display, 0, ctypes.byref(width), ctypes.byref(height), None)
                            expected = (width.value, height.value)
                            if result or min(expected) <= 0 or 4 * width.value * height.value > shared.size:
                                raise ValueError("MuMu IPC 截图尺寸异常或分辨率已改变")
                            result = cap(handle, display, shared.size, ctypes.byref(width), ctypes.byref(height), buffer)
                            if result or (width.value, height.value) != expected:
                                raise ValueError("MuMu IPC 抓帧未确认")
                            _send(connection, expected)
                    finally:
                        del buffer
                finally:
                    shared.close()
            finally:
                dll.nemu_disconnect(handle)
        except (AttributeError, OSError, TypeError, ValueError) as exc:
            try:
                _send(connection, str(exc))
            except OSError:
                pass


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("MuMu IPC 响应超时")
    return left


def _close_worker(process, shared, connection=None, stream=None):
    if connection is not None:
        connection.close()
    if stream is not None:
        stream.close()
    try:
        if process is not None:
            try:
                process.wait(timeout=0.15)
            except subprocess.TimeoutExpired:
                # The renderer worker has no child processes.
                process.kill()
                process.wait(timeout=0.6)
    finally:
        shared.close()
        shared.unlink()


class _IpcCapture:
    def __init__(self, target, index, size, *, game_display=True, timeout=5, touch=False):
        if not target.manager_path:
            raise ValueError("找不到 MuMu 管理器")
        if min(size) <= 0 or not 0 < size[0] * size[1] <= MAX_PIXELS:
            raise ValueError("截图尺寸超出 IPC 缓冲区范围")
        deadline = time.monotonic() + timeout
        player = next((row for row in target.players if str(row.get("index")) == str(index)), {})
        version = str(player.get("android_version", ""))
        root = str(Path(target.manager_path).resolve().parent.parent)
        game_package = ""
        if game_display:
            from wjdr_backend import GAME_PACKAGE

            game_package = GAME_PACKAGE

        shared = SharedMemory(create=True, size=1 if touch else size[0] * size[1] * 4)
        process = connection = stream = None
        try:
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                listener.listen(1)
                port = listener.getsockname()[1]
                token = secrets.token_hex(16)
                if getattr(sys, "frozen", False):
                    command = [sys.executable, WORKER_FLAG]
                else:
                    command = [sys.executable, "-B", str(Path(__file__).resolve()), WORKER_FLAG]
                env = os.environ.copy()
                # The one-file bootloader can reuse its extraction for this worker.
                env.pop("PYINSTALLER_RESET_ENVIRONMENT", None)
                process = subprocess.Popen(
                    [*command, str(port), token, shared.name, root, version, str(index), game_package,
                     *(["touch", *map(str, size)] if touch else [])],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), env=env,
                )
                listener.settimeout(_remaining(deadline))
                connection, _ = listener.accept()
                if touch:
                    connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                stream = connection.makefile("rb")
                connection.settimeout(_remaining(deadline))
                if _receive(stream) != token:
                    raise ValueError("MuMu IPC 进程验证失败")
                connection.settimeout(_remaining(deadline))
                ready = _receive(stream)
                if ready is not None:
                    raise ValueError(str(ready))
        except BaseException:
            _close_worker(process, shared, connection, stream)
            raise
        self._shared = shared
        self._connection = connection
        self._stream = stream
        self._cleanup = finalize(self, _close_worker, process, shared, connection, stream)

    def screenshot(self, timeout):
        self._connection.settimeout(timeout)
        self._connection.sendall(b"C")
        size = _receive(self._stream)
        if isinstance(size, str):
            raise ValueError(size)
        if (
            not isinstance(size, list) or len(size) != 2
            or any(type(dimension) is not int or dimension <= 0 for dimension in size)
            or size[0] * size[1] * 4 > self._shared.size
        ):
            raise ValueError("MuMu IPC 截图尺寸无效")
        image = Image.frombuffer("RGBA", tuple(size), self._shared.buf, "raw", "RGBA", 0, -1)
        return image.convert("RGB")

    def close(self):
        self._cleanup()

    def touch_request(self, point=None):
        trace = nullcontext() if point is None else input_trace("MuMu IPC", action="点击", point=point)
        with trace:
            try:
                self._connection.settimeout(0.18)
                request = b"P" if point is None else b"T" + json.dumps(point).encode("ascii") + b"\n"
                self._connection.sendall(request)
                reply = _receive(self._stream)
                if reply is not None:
                    raise ValueError(str(reply))
            except (OSError, EOFError, ValueError) as exc:
                raise RuntimeError(f"MuMu IPC 触控结果未确认 · {exc}") from exc

    def input_request(self, action, values, timeout):
        fields = {"length": len(values)} if action == "text" else {"args": values}
        with input_trace("MuMu IPC", action=action, **fields):
            self._connection.settimeout(timeout)
            request = json.dumps((action, values), ensure_ascii=False).encode("utf-8") + b"\n"
            if len(request) > 4096:
                raise ValueError("MuMu IPC 输入请求太长")
            self._connection.sendall(b"I" + request)
            if (reply := _receive(self._stream)) is not None:
                raise ValueError(str(reply))


class IpcScreenshots:
    """Own live renderer sessions for the ADB serials bound to one transport."""

    def __init__(self, error_type, *, game_display=False, expected_index=None):
        self._error_type = error_type
        self._game_display = game_display
        self._expected_index = expected_index
        self._lock = Lock()
        self._sessions = {}
        self._bindings = {}
        self._input_lock = RLock()
        self._inputs = {}

    def _binding(self, target, serial, deadline):
        output = str(target._run(
            ["-s", serial, "shell", "settings get secure android_id; cat /proc/sys/kernel/random/boot_id; wm size"],
            timeout=min(2, _remaining(deadline)),
        ))
        lines = output.splitlines()
        sizes = re.findall(r"(\d+)x(\d+)", output)
        android_id, boot_id = (line.strip().lower() for line in lines[:2]) if len(lines) >= 2 else ("", "")
        if (
            not sizes or not re.fullmatch(r"[0-9a-f]{1,16}", android_id) or int(android_id, 16) == 0
            or not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", boot_id)
        ):
            raise ValueError("此 ADB 的实例身份或分辨率未复核")

        players = {}
        for player in target.players:
            index = str(player.get("index", ""))
            port = str(player.get("adb_port", ""))
            if index.isdecimal() and port.isdecimal():
                host = player.get("adb_host_ip") or "127.0.0.1"
                players[f"{host}:{port}"] = index
        known_identity = target.device_identities.get(serial, "")
        index = players.get(serial)
        if index is None:
            candidates = players.items()
            if known_identity.startswith("mumu:"):
                known_index = known_identity.split(":", 2)[1]
                candidates = [(address, number) for address, number in candidates if number == known_index]
            matches = []
            for address, number in candidates:
                try:
                    other_boot = str(target._run(
                        ["-s", address, "shell", "cat", "/proc/sys/kernel/random/boot_id"],
                        timeout=min(0.5, _remaining(deadline)),
                    )).strip().lower()
                except RuntimeError:
                    continue
                if other_boot == boot_id:
                    matches.append(number)
            if len(matches) != 1:
                raise ValueError("ADB 别名与 MuMu 管理器实例不一致")
            index = matches[0]
        if self._expected_index is not None and int(index) != self._expected_index:
            raise ValueError("当前 ADB 与指定的 MuMu 实例不一致")
        identity = f"mumu:{index}:android:{android_id}"
        if known_identity.startswith("mumu:") and known_identity != identity:
            raise ValueError("当前 ADB 与已绑定的 MuMu 实例身份不一致")
        binding = (identity, boot_id)
        if self._bindings.setdefault(serial, binding) != binding:
            raise ValueError("MuMu 实例已重启或改变，请重新绑定后再开始")
        return int(index), tuple(map(int, sizes[-1]))

    def manager_index(self, target, serial, timeout):
        if not serial:
            raise self._error_type("尚未选择模拟器设备。")
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            raise self._error_type("MuMu 实例绑定排队超时")
        try:
            index, _ = self._binding(target, serial, deadline)
            return index
        except (OSError, ValueError, RuntimeError) as exc:
            raise self._error_type(f"MuMu 实例绑定失败 · {exc}") from exc
        finally:
            self._lock.release()

    def _open(self, target, serial, deadline, *, touch=False):
        index, size = self._binding(target, serial, deadline)
        options = {"touch": True} if touch else {}
        return _IpcCapture(target, index, size, game_display=self._game_display,
                           timeout=_remaining(deadline), **options)

    @contextmanager
    def touch_session(self, target, serial):
        with self._input_lock:
            with self._lock:
                session = self._open(target, serial, time.monotonic() + 5, touch=True)
            try:
                yield session
            finally:
                session.close()

    def _input_session(self, target, serial, deadline):
        session = self._inputs.get(serial)
        if session is None:
            if not self._lock.acquire(timeout=_remaining(deadline)):
                raise TimeoutError("MuMu IPC 实例绑定超时")
            try:
                session = self._open(target, serial, deadline, touch=True)
            finally:
                self._lock.release()
            self._inputs[serial] = session
        return session

    def input(self, target, serial, action, values, timeout, *, response_timeout):
        deadline = time.monotonic() + timeout
        if not self._input_lock.acquire(timeout=timeout):
            raise self._error_type("MuMu IPC 输入排队超时")
        try:
            session = self._input_session(target, serial, deadline)
            session.input_request(action, values, min(response_timeout, _remaining(deadline)))
        except (EOFError, OSError, ValueError, RuntimeError) as exc:
            # A lost acknowledgement may follow a successful input. Never replay it.
            if session := self._inputs.pop(serial, None):
                session.close()
            raise self._error_type(f"MuMu IPC 输入失败 · {exc}") from exc
        finally:
            self._input_lock.release()

    def screenshot(self, target, serial, timeout):
        if not serial:
            raise self._error_type("尚未选择模拟器设备。")
        record = active_maintenance()
        if record is not None and record.device != serial:
            record = None
        timeout = min(20, max(0.1, timeout))
        deadline = time.monotonic() + timeout
        if not self._lock.acquire(timeout=timeout):
            if record is not None:
                record.event("抓帧", "MuMu IPC 排队超时", {"timeout_s": timeout})
            raise self._error_type("MuMu IPC 截图排队超时")
        try:
            for attempt in range(2):
                session = self._sessions.get(serial)
                if session is None:
                    session = self._open(target, serial, deadline)
                    self._sessions[serial] = session
                try:
                    image = session.screenshot(min(FRAME_ATTEMPT_SECONDS, _remaining(deadline)))
                    break
                except (EOFError, OSError, ValueError) as exc:
                    if record is not None:
                        record.event("抓帧", "MuMu IPC 读取失败", {"attempt": attempt + 1, "error": type(exc).__name__})
                    self._sessions.pop(serial).close()
                    if attempt or time.monotonic() >= deadline:
                        raise
                    # Reopen once on the same boot and read a new frame.
                    # Identity and SDK startup failures never retry here.
        except (EOFError, OSError, ValueError, RuntimeError, KeyError) as exc:
            if record is not None:
                record.event("抓帧", "MuMu IPC", {"error": type(exc).__name__, "message": str(exc)})
            raise self._error_type(f"MuMu IPC 抓帧失败 · {exc}") from exc
        finally:
            self._lock.release()
        if record is not None:
            record.image(image, "MuMu IPC", game_display=self._game_display, retry=attempt)
        return image

    def close(self):
        with self._input_lock:
            while self._inputs:
                _, session = self._inputs.popitem()
                session.close()
        with self._lock:
            while self._sessions:
                _, session = self._sessions.popitem()
                session.close()


class RouteCapture:
    """Keep the Fortress CLI's game-display proof for its selected MuMu account."""

    def __init__(self, target, index: int) -> None:
        self.target = target
        self._captures = IpcScreenshots(RuntimeError, game_display=True, expected_index=index)

    def __getattr__(self, name):
        return getattr(self.target, name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._captures.close()

    def screenshot(self, *, timeout: float = 6) -> Image.Image:
        return self._captures.screenshot(self.target, self.target.device, timeout)

    def touch_session(self):
        return self._captures.touch_session(self.target, self.target.device)


if __name__ == "__main__" and sys.argv[1:2] == [WORKER_FLAG]:
    worker_main(sys.argv[2:])
