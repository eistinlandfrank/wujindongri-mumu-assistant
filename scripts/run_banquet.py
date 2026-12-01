"""Watch 盛宴殿堂 on one MuMu instance from the command line."""

from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src" if (ROOT / "src" / "wjdr_backend.py").is_file() else ROOT
sys.path.insert(0, str(SOURCE))

from wjdr_backend import AdbError, DeviceLease, MuMuADB
from wjdr_banquet import pending_path, run_bound_banquet
from wjdr_beast_supervision import verify_bound_identity


def main(argv=None):
    parser = argparse.ArgumentParser(description="盛宴殿堂红点 → 用餐 → 确认特殊行军")
    parser.add_argument("--index", type=int, required=True, help="MuMu 多开器编号")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="确认一条赴宴行军后退出")
    modes.add_argument("--observe", action="store_true", help="只查看当前红点状态")
    args = parser.parse_args(argv)

    adb = None
    lease = None
    pending = None
    try:
        adb = MuMuADB()
        adb.players = adb._manager_players()
        players = [player for player in adb.players if str(player.get("index")) == str(args.index)
                   and player.get("is_android_started") and player.get("adb_port")]
        if len(players) != 1:
            raise ValueError(f"未找到已启动的 MuMu {args.index} 号")
        player = players[0]
        device = f"{player.get('adb_host_ip') or '127.0.0.1'}:{int(player['adb_port'])}"
        adb.set_device(device)
        try:
            adb._run(["-s", device, "get-state"], timeout=3)
        except AdbError:
            adb._run(["connect", device], timeout=4)
        identity = adb.device_identity()
        boot_id = adb._device_boot_id(device)
        if not re.fullmatch(rf"mumu:{args.index}:android:[0-9a-f]+", identity) or not boot_id:
            raise ValueError(f"未确认 MuMu {args.index} 号的当前账号与启动状态")
        lock = DeviceLease(identity)
        if not lock.acquire():
            raise RuntimeError(f"MuMu {args.index} 号账号有其他任务运行")
        lease = lock
        if verify_bound_identity(adb, device, identity) is not True:
            raise RuntimeError("MuMu 账号绑定已变化")
        pending = pending_path(identity)
        print(f"MuMu {args.index} 号 · {device}", flush=True)
        run_bound_banquet(adb, identity, observe=args.observe, once=args.once)
        return 0
    except KeyboardInterrupt:
        print("已停止监看。", flush=True)
        return 130
    except (AdbError, OSError, RuntimeError, ValueError) as error:
        print(f"宴席脚本停止 · {error}", file=sys.stderr, flush=True)
        return 1
    finally:
        if pending is not None and not args.observe and pending.exists():
            print(f"待核实用餐记录 · {pending}", file=sys.stderr, flush=True)
        try:
            if adb is not None:
                adb._ipc_screenshots.close()
        finally:
            if lease is not None:
                lease.release()


if __name__ == "__main__":
    raise SystemExit(main())
