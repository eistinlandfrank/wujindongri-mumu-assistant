"""MuMuManager operations shared by device discovery and Root settings."""
from __future__ import annotations

import json
import os
import re
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path


class ManagerError(RuntimeError):
    pass


def run_manager(manager, *arguments, timeout=6):
    if not manager:
        raise ManagerError("找不到 MuMu 管理器")
    env = {
        key: value for key, value in os.environ.items()
        if not key.upper().startswith("QT_QPA_")
        and key.upper() not in {"QT_PLUGIN_PATH", "QT_CONF_PATH"}
    }
    hidden = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        with subprocess.Popen(
            [str(manager), *arguments], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL, creationflags=hidden, env=env,
        ) as process:
            try:
                raw, _ = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                if os.name == "nt":
                    try:
                        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                                       capture_output=True, creationflags=hidden, timeout=1.5)
                    except (OSError, subprocess.TimeoutExpired):
                        pass
                if process.poll() is None:
                    process.kill()
                raise ManagerError("MuMu 管理器响应超时") from None
            output = raw.decode("utf-8-sig", "replace").strip()
            if process.returncode:
                raise ManagerError(output or f"MuMu 管理器退出码 {process.returncode}")
            return output
    except OSError as exc:
        raise ManagerError(f"无法运行 MuMu 管理器：{exc}") from exc


def _json_output(output):
    decoder = json.JSONDecoder()
    for match in re.finditer(r"[\[{]", output):
        try:
            return decoder.raw_decode(output, match.start())[0]
        except json.JSONDecodeError:
            continue
    raise ManagerError(output or "MuMu 管理器未返回状态")


def manager_players(manager, *, timeout=6):
    data = _json_output(run_manager(manager, "info", "-v", "all", timeout=timeout))
    if isinstance(data, dict):
        if "index" in data:
            data = [data]
        else:
            data = list(data.values())
    if not isinstance(data, list) or any(
        not isinstance(player, dict) or not re.fullmatch(r"[0-9]+", str(player.get("index", "")))
        for player in data
    ):
        raise ManagerError("MuMu 管理器返回的实例列表无效")
    return data


def launch_app(manager, index, package):
    result = _json_output(run_manager(manager, "control", "-v", index, "app", "launch", "-pkg", package))
    if not isinstance(result, dict) or result.get("errcode") != 0:
        raise ManagerError(str(result.get("errmsg") or result) if isinstance(result, dict) else str(result))


@dataclass(frozen=True)
class RootInstance:
    manager: Path
    index: str
    name: str
    creation: object
    running: bool
    enabled: bool | None
    message: str = ""

    @property
    def edition(self):
        return self.manager.parent.parent.name


def _root_values(manager):
    result = _json_output(run_manager(manager, "setting", "-v", "all", "-k", "root_permission"))
    if not isinstance(result, dict):
        raise ManagerError("MuMu 管理器返回的 Root 设置无效")
    return result


def _root_value(row):
    value = row.get("root_permission") if isinstance(row, dict) else None
    if value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    return None


def _scan_install(manager):
    players = manager_players(manager)
    try:
        settings = _root_values(manager)
        # Some manager versions flatten the response when only one VM exists.
        if len(players) == 1 and "root_permission" in settings:
            settings = {str(players[0]["index"]): settings}
        error = "Root 设置未读回"
    except ManagerError as exc:
        settings, error = {}, str(exc)
    instances = []
    for player in sorted(players, key=lambda row: int(row["index"])):
        index = str(player["index"])
        enabled = _root_value(settings.get(index))
        instances.append(RootInstance(
            manager, index, str(player.get("name") or f"MuMu #{index}"),
            player.get("created_timestamp", (player.get("name"), player.get("android_version"))),
            bool(player.get("is_process_started") or player.get("is_android_started")),
            enabled, error if enabled is None else "",
        ))
    return instances


def scan_roots(managers):
    def scan(manager):
        try:
            return _scan_install(manager), ""
        except ManagerError as exc:
            return [], f"{manager.parent.parent.name}：{exc}"

    if not managers:
        return [], ["找不到已安装的 MuMu 管理器"]
    with ThreadPoolExecutor(max_workers=min(len(managers), 8)) as workers:
        results = list(workers.map(scan, managers))
    return [row for rows, _ in results for row in rows], [error for _, error in results if error]


def _switch_install(manager, selected, enabled):
    try:
        current = {row.index: row for row in _scan_install(manager)}
    except ManagerError as exc:
        return [replace(row, enabled=None, message=str(exc)) for row in selected]

    results, changes = {}, []
    for row in selected:
        fresh = current.get(row.index)
        if fresh is None or fresh.creation != row.creation:
            results[row.index] = replace(row, enabled=None, message="实例已删除或替换，请刷新")
        elif fresh.enabled is None:
            results[row.index] = fresh
        elif fresh.enabled == enabled:
            results[row.index] = replace(fresh, message="已经是目标状态")
        else:
            changes.append(fresh)
    if changes:
        indices = ",".join(row.index for row in changes)
        failure = ""
        try:
            run_manager(manager, "setting", "-v", indices, "-k", "root_permission",
                        "-val", "true" if enabled else "false")
        except ManagerError as exc:
            failure = str(exc)
        try:
            readback = {row.index: row for row in _scan_install(manager)}
        except ManagerError as exc:
            readback, failure = {}, str(exc)
        for row in changes:
            verified = readback.get(row.index)
            if verified is None or verified.creation != row.creation:
                outcome = replace(row, enabled=None, message=failure or "无法确认原实例的 Root 设置")
            elif verified.enabled == enabled:
                outcome = replace(verified, message="已保存 · 重启实例后生效" if verified.running else "已保存")
            else:
                outcome = replace(verified, message=failure or "写入后回读未达到目标状态")
            results[row.index] = outcome
    return [results[row.index] for row in selected]


def switch_roots(instances, enabled):
    by_install = {}
    for row in instances:
        by_install.setdefault(row.manager, {})[row.index] = row
    if not by_install:
        return []
    with ThreadPoolExecutor(max_workers=min(len(by_install), 8)) as workers:
        jobs = [workers.submit(_switch_install, manager, list(rows.values()), enabled)
                for manager, rows in by_install.items()]
        return [row for job in jobs for row in job.result()]
