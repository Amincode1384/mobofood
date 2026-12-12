# -*- coding: utf-8 -*-
"""
شبیه‌ساز ربات گارسون (ESP32) برای آزمون بدون سخت‌افزار.

این اسکریپت همان کاری را می‌کند که یک ربات واقعی باید بکند:

  1. به  ws://<host>/ws/robots/<robot_id>/?token=<ROBOT_API_TOKEN>  وصل می‌شود.
  2. فرمان  {"event": "command", "command": {..., "command_type": "MOVE_TO_TABLE"}}
     را می‌گیرد و ساختار آن را اعتبارسنجی می‌کند.
  3. ack «accepted» می‌فرستد، بعد «in_progress» و در پایان «completed».
  4. فرمان تکراری (همان command_id) را دوباره اجرا نمی‌کند؛ فقط آخرین
     وضعیت شناخته‌شده را دوباره می‌فرستد.
  5. حالت‌های خطا را شبیه‌سازی می‌کند: رد فرمان، Timeout (سکوت)، قطع اتصال.

این شبیه‌ساز جای آزمون سخت‌افزار واقعی را نمی‌گیرد. «حرکت واقعی ربات» فقط با
ربات واقعی تأیید می‌شود.

نمونه‌ها:

    python scripts/robot_simulator.py --token "$ROBOT_API_TOKEN"
    python scripts/robot_simulator.py --robot-id RBOT-01 --travel-seconds 4
    python scripts/robot_simulator.py --fail-mode reject --reject-destination TABLE_02
    python scripts/robot_simulator.py --fail-mode timeout
    python scripts/robot_simulator.py --fail-mode disconnect --once
"""

from __future__ import annotations

import argparse
import asyncio
import json
import signal
import sys
from datetime import datetime, timezone

try:
    from websockets.asyncio.client import connect
except ImportError:  # websockets < 14
    from websockets.client import connect  # type: ignore


PROTOCOL_VERSION = "1.0"
MOVE = "MOVE_TO_TABLE"
CANCEL = "CANCEL"


def log(message, **fields):
    record = {"at": datetime.now(timezone.utc).isoformat(timespec="milliseconds")}
    record["msg"] = message
    record.update(fields)
    print(json.dumps(record, ensure_ascii=False), flush=True)


class RobotSimulator:
    def __init__(self, args):
        self.args = args
        self.url = args.url.rstrip("/") + "/"
        if "token=" not in self.url:
            self.url = self.url + "?token=" + args.token
        self.handled = {}   # command_id -> last reported status
        self.stops = 0

    # ------------------------- validation -------------------------
    def validate(self, command):
        """برگرداند (ok, reason). مقصد نامعتبر هرگز اجرا نمی‌شود."""
        if not isinstance(command, dict):
            return False, "command is not an object"
        if command.get("protocol_version") != PROTOCOL_VERSION:
            return False, "unsupported protocol_version"
        if command.get("command_type") not in (MOVE, CANCEL):
            return False, "unsupported command_type"
        if str(command.get("robot_id") or "") != self.args.robot_id:
            return False, "command is addressed to another robot_id"
        if not command.get("command_id") or not command.get("mission_id"):
            return False, "missing command_id/mission_id"
        if command["command_type"] == MOVE:
            destination = str(command.get("destination_id") or "")
            if not destination.startswith("TABLE_"):
                return False, "bad destination_id"
            number = destination[len("TABLE_"):]
            if not number.isdigit() or not (1 <= int(number) <= self.args.tables):
                return False, f"destination {destination} is outside 1..{self.args.tables}"
        return True, ""

    # ------------------------- reporting -------------------------
    async def report(self, ws, command, status, **extra):
        payload = {
            "event": "ack",
            "command_id": command["command_id"],
            "mission_id": command["mission_id"],
            "status": status,
        }
        payload.update(extra)
        await ws.send(json.dumps(payload))
        self.handled[str(command["command_id"])] = status
        log("reported", status=status, command_id=command["command_id"],
            mission_id=command["mission_id"])

    # ------------------------- one command -------------------------
    async def run_command(self, ws, command):
        command_id = str(command.get("command_id") or "")
        last = self.handled.get(command_id)
        if last is not None:
            # فرمان تکراری: اجرای دوباره ممنوع، فقط وضعیت فعلی تکرار می‌شود.
            await self.report(ws, command, last, duplicate=True)
            return

        ok, reason = self.validate(command)
        if not ok:
            log("rejected", reason=reason, command=command)
            await self.report(ws, command, "rejected", error_code="invalid_command",
                              error_message=reason)
            return

        if command["command_type"] == CANCEL:
            self.stops += 1
            await ws.send(json.dumps({
                "event": "cancel_ack",
                "command_id": command["command_id"],
                "mission_id": command["mission_id"],
                "status": "accepted",
            }))
            log("cancel accepted", mission_id=command["mission_id"])
            return

        destination = command["destination_id"]
        log("move accepted", destination=destination, mission_id=command["mission_id"])

        if self.args.fail_mode == "timeout":
            log("silent mode: no ack will be sent", command_id=command["command_id"])
            return

        if destination in self.args.reject_destination:
            await self.report(ws, command, "rejected", error_code="path_blocked",
                              error_message=f"no route to {destination}")
            return

        if self.args.fail_mode == "reject":
            await self.report(ws, command, "rejected", error_code="simulated_reject",
                              error_message="simulated rejection")
            return

        if self.args.fail_mode == "disconnect":
            log("closing socket before moving (simulated link loss)")
            await ws.close()
            return

        await self.report(ws, command, "accepted", destination_id=destination)
        await asyncio.sleep(self.args.start_delay)
        await self.report(ws, command, "in_progress", destination_id=destination)
        await asyncio.sleep(self.args.travel_seconds)

        if self.args.fail_mode == "fail":
            await self.report(ws, command, "failed", error_code="simulated_failure",
                              error_message="robot stopped before arrival")
            return

        await self.report(ws, command, "completed", destination_id=destination)
        log("arrived", destination=destination)

    # ------------------------- connection -------------------------
    async def run(self):
        log("connecting", url=self.url, robot_id=self.args.robot_id)
        async with connect(self.url, ping_interval=20, ping_timeout=20) as ws:
            log("connected")
            first = json.loads(await ws.recv())
            log("server hello", frame=first)
            while True:
                message = json.loads(await ws.recv())
                if message.get("event") != "command":
                    log("ignored frame", frame=message)
                    continue
                if self.args.once:
                    await self.run_command(ws, message["command"])
                    log("--once: exiting after one command")
                    return
                asyncio.create_task(self.run_command(ws, message["command"]))


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Robot (ESP32) simulator for the restaurant mission flow")
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/robots/RBOT-01/",
                        help="Robot WebSocket URL (default: %(default)s)")
    parser.add_argument("--robot-id", default="RBOT-01", help="Robot id (must match the URL)")
    parser.add_argument("--token", default="", help="ROBOT_API_TOKEN of the server")
    parser.add_argument("--tables", type=int, default=4,
                        help="Number of valid tables (must match FLOOR_TOTAL_TABLES)")
    parser.add_argument("--travel-seconds", type=float, default=5.0,
                        help="Simulated travel time to the table")
    parser.add_argument("--start-delay", type=float, default=0.5,
                        help="Delay before reporting in_progress")
    parser.add_argument("--fail-mode", default="none",
                        choices=["none", "reject", "timeout", "disconnect", "fail"],
                        help="Simulated robot failure")
    parser.add_argument("--reject-destination", action="append", default=[],
                        help="Reject this destination (repeatable), e.g. TABLE_02")
    parser.add_argument("--once", action="store_true",
                        help="Handle one command and exit")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if not args.token:
        print("error: --token is required (set ROBOT_API_TOKEN on the server)", file=sys.stderr)
        return 2
    if args.robot_id not in args.url:
        args.url = args.url.replace("/ws/robots/", f"/ws/robots/{args.robot_id}/")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(RobotSimulator(args).run())
    except KeyboardInterrupt:
        log("stopped by user")
    except Exception as exc:  # اتصال قطع/رد شده
        log("connection ended", error=f"{type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    raise SystemExit(main())
