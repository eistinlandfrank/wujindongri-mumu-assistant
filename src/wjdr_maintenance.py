"""Per-task, local maintenance archives for explicitly opted-in desktop runs."""

from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Lock, Thread
import time
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile


_current = ContextVar("maintenance_run", default=None)


def _json(data) -> str:
    return json.dumps(data, ensure_ascii=False, default=str, separators=(",", ":"))


class MaintenanceRun:
    def __init__(self, directory: Path, *, version: str, device: str, task: str, emulator=None):
        directory.mkdir(parents=True, exist_ok=True)
        self.id = uuid4().hex[:12]
        name = f"WJDR-检修-{datetime.now():%Y%m%d-%H%M%S}-{self.id}"
        self.path = directory / f"{name}.zip"
        self._part = directory / f".{name}.zip.part"
        self._timeline = directory / f".{name}-events.jsonl"
        self._index = directory / f".{name}-images.jsonl"
        self.device = device
        self._start = time.monotonic()
        self._info = {"format": 1, "app_version": version, "device": device, "task": task,
                      "emulator": emulator or {}, "started_utc": datetime.now(timezone.utc).isoformat()}
        self._lock = Lock()
        self._capture_lock = Lock()
        self._events = self._timeline.open("x", encoding="utf-8", newline="\n")
        self._sequence = 0
        self._references = {}
        self._queue = Queue(maxsize=8)
        self._ended = Event()
        self._limit_report = ""
        self._gaps = 0
        self._image_count = 0
        self._writer = Thread(target=self._write_archive, name="WJDR maintenance archive", daemon=True)
        self._writer.start()

    def event(self, kind: str, name: str, details) -> int | None:
        with self._lock:
            if self._ended.is_set():
                return None
            self._sequence += 1
            item = {"seq": self._sequence, "ms": round((time.monotonic() - self._start) * 1000, 1),
                    "kind": kind, "name": name, "data": details}
            try:
                self._events.write(_json(item) + "\n")
            except OSError as error:
                self._limit_report = f"写入时序记录失败：{error}"
                return None
            return self._sequence

    def image(self, image, source: str, *, key=None, **details) -> None:
        with self._capture_lock:
            self._enqueue_image(image, source, key, details)

    def _enqueue_image(self, image, source, key, details):
        if self._ended.is_set() or not self._writer.is_alive():
            return
        previous = getattr(image, "_wjdr_maintenance_ref", None)
        if previous and previous[0] == self.id:
            self.event("图片引用", source, {"image": previous[1], **details})
            return
        if key is not None:
            with self._lock:
                cached = self._references.get(key)
            if cached is not None:
                self.event("图片引用", source, {"image": cached, **details})
                return
        number = self.event("图片", source, {"width": image.width, "height": image.height, **details})
        if number is None:
            return
        try:
            self._queue.put((number, image.copy()), timeout=.08)
        except (Full, OSError, MemoryError):
            with self._lock:
                self._gaps += 1
            self.event("记录异常", "图片未入队", {"image": number})
            return
        image._wjdr_maintenance_ref = self.id, number
        if key is not None:
            with self._lock:
                self._references[key] = number

    def _save_image(self, archive, index, recent, number, image):
        # Retain lossless pixels. Duplicate image bytes keep a separate timeline row.
        digest = hashlib.sha256(image.tobytes()).digest()
        fingerprint = (image.mode, image.size, digest)
        member = recent.get(fingerprint)
        if member is None:
            data = BytesIO()
            image.save(data, format="PNG", compress_level=1)
            member = f"images/{number:08d}.png"
            archive.writestr(member, data.getbuffer(), compress_type=ZIP_STORED)
            recent[fingerprint] = member
            if len(recent) > 256:
                recent.popitem(last=False)
        index.write(_json({"image": number, "file": member, "pixels_sha256": digest.hex()}) + "\n")
        self._image_count += 1

    def _write_archive(self):
        try:
            with ZipFile(self._part, "x", allowZip64=True) as archive:
                with self._index.open("x", encoding="utf-8", newline="\n") as index:
                    recent = OrderedDict()
                    while True:
                        try:
                            number, image = self._queue.get(timeout=.10)
                        except Empty:
                            if self._ended.is_set():
                                break
                            continue
                        try:
                            self._save_image(archive, index, recent, number, image)
                        except (OSError, ValueError, MemoryError) as error:
                            with self._lock:
                                self._gaps += 1
                            index.write(_json({"image": number, "error": str(error)}) + "\n")
                archive.write(self._timeline, "events.jsonl", compress_type=ZIP_DEFLATED, compresslevel=3)
                archive.write(self._index, "images.jsonl", compress_type=ZIP_DEFLATED, compresslevel=3)
                archive.writestr("manifest.json", _json({
                    **self._info, "complete": not self._gaps and not self._limit_report,
                    "images_recorded": self._image_count, "missing_images": self._gaps,
                    "note": self._limit_report,
                }))
                archive.writestr("说明.txt", "events.jsonl 是任务时序。图片记录的 seq 或引用号可在 images.jsonl 查到对应 PNG。\n"
                                 "PNG 保留实际读取的画面与裁图。日志与画面可能含游戏昵称及聊天，请检查后分享。\n")
            self._part.replace(self.path)
        except (OSError, ValueError, RuntimeError) as error:
            self._limit_report = f"检修包写入失败：{error}"
        if self.path.is_file():
            for temporary in (self._timeline, self._index):
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def finish(self, outcome: str) -> tuple[Path | None, str] | None:
        with self._capture_lock:
            self.event("任务", "结束", {"result": outcome})
            with self._lock:
                self._info["finished_utc"] = datetime.now(timezone.utc).isoformat()
                self._info["outcome"] = outcome
                try:
                    self._events.close()
                except OSError as error:
                    self._limit_report = f"关闭时序记录失败：{error}"
                self._ended.set()
        self._writer.join(timeout=18)
        return self.archive_result()

    def archive_result(self) -> tuple[Path | None, str] | None:
        if self._writer.is_alive():
            return None
        warning = self._limit_report or (f"有 {self._gaps} 张图片未能保存，详见包内记录。" if self._gaps else "")
        return (self.path if self.path.is_file() else None), warning


@contextmanager
def maintenance_scope(run):
    token = _current.set(run)
    try:
        yield
    finally:
        _current.reset(token)


def active_maintenance() -> MaintenanceRun | None:
    return _current.get()


def maintenance_image(image, source: str, **details) -> None:
    run = _current.get()
    if run is not None:
        run.image(image, source, **details)
