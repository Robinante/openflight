#!/usr/bin/env python3
"""Smoke-test or benchmark A/B/C stationary captures; replay reports without hardware."""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

from openflight.iwr6843.benchmark import CONFIG, Session, make_plans
from openflight.iwr6843.benchmark_report import save_report


def main(argv=None) -> int:
    """Keep hardware access confined to the explicit smoke/capture commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("plan", help="show the three plans without opening the radar")
    report = sub.add_parser("report", help="rebuild a saved session's offline report")
    report.add_argument("directory", type=Path)
    for mode in ("smoke", "capture"):
        command = sub.add_parser(
            mode,
            help="short Pi transport check" if mode == "smoke" else "warmed-up reflector benchmark",
        )
        command.add_argument(
            "--out",
            required=True,
            type=Path,
            help="new session directory; existing paths are refused",
        )
        command.add_argument("--port", help="Pi device path; omit to detect the radar")
        command.add_argument(
            "--count", type=int, help="captures per scene block (smoke: 2; capture: 20)"
        )
        command.add_argument(
            "--distance-ft",
            type=float,
            default=8.0,
            help="approximate reflector distance from enclosure front (default: 8)",
        )
    args = parser.parse_args(argv)
    if args.command == "report":
        try:
            save_report(args.directory)
            print((args.directory / "report.txt").read_text(encoding="utf-8"))
        except (OSError, ValueError, KeyError) as exc:
            parser.exit(1, f"Cannot build report: {exc}\n")
        return 0
    plans = make_plans(CONFIG.read_text(encoding="utf-8"))
    if args.command == "plan":
        for name, plan in plans.items():
            print(
                f"{name}: {len(plan.starts)} frames, {plan.iq_bytes:,} IQ bytes; "
                f"{plan.iq_bytes * 10 / 1041667:.2f} s payload wire time (calculated)"
            )
        return 0
    if args.count is not None and not 1 <= args.count <= 100:
        parser.error("--count must be between 1 and 100")
    if not math.isfinite(args.distance_ft) or not 4 <= args.distance_ft <= 10:
        parser.error("--distance-ft must be between 4 and 10")
    if args.port and sys.platform != "win32" and args.port.upper().startswith("COM"):
        parser.error("Use the Pi's /dev/ttyUSB device path, or omit --port")
    try:
        session = Session(args.out, plans)
    except FileExistsError:
        parser.error("--out already exists; choose a new directory to preserve the previous run")
    code = session.run(
        mode=args.command, port=args.port, count=args.count, distance_ft=args.distance_ft
    )
    try:
        save_report(args.out)
        print((args.out / "report.txt").read_text(encoding="utf-8"))
    except (OSError, ValueError, KeyError) as exc:
        print(f"Raw evidence is in {args.out}; report failed: {exc}", file=sys.stderr)
        code = code or 1
    print(f"Saved session: {args.out.resolve()}")
    print("Radar stopped on exit if cleanup succeeded. Restart your usual kiosk when ready.")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
