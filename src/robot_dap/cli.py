"""JSON command line. This is the same API the MCP server invokes."""

import argparse
import json
import sys
import time

from .service import Robot


def startup(parser):
    parser.add_argument("--config", help="Host TOML file")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--live",
        action="store_const",
        dest="mode",
        const="live",
        help="Permit observations and the explicit consume-rtt operation",
    )
    group.add_argument(
        "--demo",
        action="store_const",
        dest="mode",
        const="demo",
        help="Offline replay using your local ELF",
    )
    parser.set_defaults(mode="offline")
    return parser


def _record(robot, board, profile, **kw):
    first = robot.call("start_recording", board, profile, **kw)
    print(json.dumps(first, ensure_ascii=False, allow_nan=False), flush=True)
    try:
        while robot.call("get_latest")["active"]:
            time.sleep(0.1)
    except KeyboardInterrupt:
        pass
    result = robot.call("stop_recording")
    print(json.dumps(result, ensure_ascii=False, allow_nan=False), flush=True)
    if result["error"]:
        sys.exit(2)


def main():
    parser = startup(argparse.ArgumentParser(description=__doc__))
    parser.add_argument("--board", help="Board name from inventory", default="auto")
    parser.add_argument("--profile", choices=["auto", "debug", "release"], default="auto")
    sub = parser.add_subparsers(required=True, dest="operation")
    for op in ("inventory", "route", "probes", "identify"):
        sub.add_parser(op)
    search = sub.add_parser("search")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=24)
    search.add_argument("--offset", type=int, default=0)
    sub.add_parser("describe").add_argument("path", nargs="?", default="")
    read = sub.add_parser("read")
    read.add_argument("paths", nargs="+")
    read.add_argument("--elf-sha256")
    can = sub.add_parser("can")
    can.add_argument("--bus", type=int, default=3)
    can.add_argument("--rounds", type=int, default=1)
    rtt = sub.add_parser("rtt")
    rtt.add_argument("--duration", type=float, default=1.0)
    rtt.add_argument("--limit", type=int, default=25)
    consume = sub.add_parser(
        "consume-rtt", help="Consume frames and advance only the RTT read cursor"
    )
    consume.set_defaults(operation="consume")
    consume.add_argument("--elf-sha256", required=True, help="Full local hash from identify")
    consume.add_argument("--duration", type=float, default=1.0)
    consume.add_argument(
        "--limit", type=int, default=25, help="Output limit, not a consumption limit"
    )
    cap = sub.add_parser("capture")
    cap.add_argument("paths", nargs="+")
    cap.add_argument("--elf-sha256")
    cap.add_argument("--samples", type=int, default=5)
    cap.add_argument("--interval-ms", type=int, default=200)
    record = sub.add_parser(
        "record", help="Record directly to local JSONL until duration or Ctrl+C"
    )
    record.add_argument("paths", nargs="*")
    record.add_argument("--preset")
    record.add_argument("--elf-sha256")
    record.add_argument("--duration-s", type=float, default=60)
    record.add_argument("--interval-ms", type=int, default=33)
    args = vars(parser.parse_args())
    try:
        robot = Robot(args.pop("config"), args.pop("mode"))
        try:
            if args["operation"] == "record":
                args.pop("operation")
                args["paths"] = args["paths"] or None
                _record(robot, **args)
            else:
                print(json.dumps(robot.call(**args), ensure_ascii=False, allow_nan=False, indent=2))
        finally:
            robot.close()
    except Exception as err:  # noqa: BLE001 - the CLI returns vendor errors as JSON
        print(
            json.dumps({"ok": False, "error": str(err) or type(err).__name__}, ensure_ascii=False)
        )
        sys.exit(2)
