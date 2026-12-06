"""Replace the original portable launcher only after its Qt window exits."""

from __future__ import annotations

import ctypes
from ctypes import wintypes
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

from wjdr_portable_delta import file_sha256

WORKER_FLAG = "--wjdr-portable-update"
NO_WINDOW = 0x08000000
STAGE_PREFIX = ".wjdr-update-"


def portable_launcher() -> Path | None:
    source = Path(os.environ.get("WJDR_PORTABLE_LAUNCHER", ""))
    if (os.name == "nt" and getattr(sys, "frozen", False) and source.is_absolute()
            and source.suffix.lower() == ".exe" and source.is_file()):
        return source.resolve()
    return None


def verify_launcher(candidate: Path) -> None:
    subprocess.run([str(candidate), "--verify-only"], cwd=candidate.parent, timeout=27,
                   check=True, creationflags=NO_WINDOW)


def stage_worker(stage: Path, launcher: Path, base_hash: str, new_hash: str, device: str) -> subprocess.Popen:
    plan = {"launcher": str(launcher), "base_hash": base_hash, "new_hash": new_hash,
            "parent": os.getpid(), "device": device}
    (stage / "handoff.json").write_text(json.dumps(plan), encoding="utf-8")
    return subprocess.Popen([sys.executable, WORKER_FLAG, str(stage)], cwd=launcher.parent,
                            creationflags=NO_WINDOW)


def _kernel():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = (wintypes.HANDLE,)
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    return kernel


def _launch(path: Path, device: str, failure: str = "") -> subprocess.Popen:
    command = [str(path)]
    if device:
        command.extend(("--device", device))
    env = {key: value for key, value in os.environ.items() if not key.startswith(("WJDR_QA_", "_PYI_"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if failure:
        env["WJDR_UPDATE_FAILURE"] = failure
    return subprocess.Popen(command, cwd=path.parent, env=env, creationflags=NO_WINDOW)


def run_worker(stage: Path) -> int:
    stage = stage.resolve(strict=True)
    plan = json.loads((stage / "handoff.json").read_text(encoding="utf-8"))
    launcher = Path(plan["launcher"]).resolve(strict=True)
    device = plan["device"]
    if (stage.parent != launcher.parent or not stage.name.startswith(STAGE_PREFIX)
            or launcher != portable_launcher() or not re.fullmatch(r"[A-Za-z0-9.:-]*", device)):
        raise ValueError("Invalid portable update handoff")

    candidate = stage / "candidate.exe"
    backup = stage / "previous.exe"
    kernel = _kernel()
    lock_name = hashlib.sha256(os.path.normcase(str(launcher)).encode()).hexdigest()
    mutex = kernel.CreateMutexW(None, False, "Local\\WJDR-Update-" + lock_name)
    if not mutex:
        raise ctypes.WinError(ctypes.get_last_error())
    acquired = False
    parent = None
    committed = False
    replaced = False
    try:
        acquired = kernel.WaitForSingleObject(mutex, 0) in (0, 0x80)
        if not acquired:
            raise OSError("另一个助手窗口正在更新。")
        parent = kernel.OpenProcess(0x00100000, False, plan["parent"])
        if not parent or file_sha256(launcher) != plan["base_hash"] or file_sha256(candidate) != plan["new_hash"]:
            raise OSError("原便携包已变化或更新文件校验失败。")
        shutil.copy2(launcher, backup)
        (stage / "ready").touch()
        if kernel.WaitForSingleObject(parent, 16000) != 0:
            return 1
        if not (stage / "apply").is_file():
            shutil.rmtree(stage, ignore_errors=True)
            return 1
        committed = True
        if file_sha256(launcher) != plan["base_hash"]:
            raise OSError("原便携包在更新期间已变化。")
        os.replace(candidate, launcher)
        replaced = True
        process = _launch(launcher, device)
        try:
            code = process.wait(timeout=12)
        except subprocess.TimeoutExpired:
            # The launched window can still be preparing. Keep the backup for recovery.
            return 0
        if code:
            raise OSError("新版启动器报告启动失败。")
    except (OSError, ValueError) as exc:
        if not committed:
            (stage / "error.txt").write_text(str(exc), encoding="utf-8")
            return 1
        try:
            if replaced:
                os.replace(backup, launcher)
            _launch(launcher, device, "更新失败，已重新打开原版本。")
        except OSError:
            pass
        (stage / "error.txt").write_text(str(exc), encoding="utf-8")
        return 1
    finally:
        if parent:
            kernel.CloseHandle(parent)
        if acquired:
            kernel.ReleaseMutex(mutex)
        kernel.CloseHandle(mutex)
    shutil.rmtree(stage, ignore_errors=True)
    return 0
