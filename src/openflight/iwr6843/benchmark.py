"""Bounded stationary-capture benchmark; never writes calibration or firmware."""

from __future__ import annotations

import hashlib
import json
import platform
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .driver import BAUD, IWR6843Radar
from .dump import parse_dump, parse_header, payload_nbytes
from .firmware_version import parse_version_reply

ROOT = Path(__file__).resolve().parents[3]
CONFIG = ROOT / "config/iwr6843_l3dump_wide_24f2ms_53bin_iq16_window_hann.cfg"
PHASES = {
    "A": "20 53 9 32 53 7 47 53 47 8 1",
    "B": "20 53 9 32 53 1 47 53 47 1 1",
    "C": "20 53 7 20 53 1 20 53 20 1 1",
}
FAULTS = ("rf_faults", "hwa_rearm_err", "freeze_to")


def sha256(raw: bytes) -> str:
    """Digest of the exact saved bytes."""
    return hashlib.sha256(raw).hexdigest()


def write_json(path: Path, value: dict) -> None:
    """Replace a report atomically within its session directory."""
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    temporary.replace(path)


@dataclass(frozen=True)
class Plan:
    """One explicit retention plan, sharing all other commands with A."""

    name: str
    config: str
    starts: tuple[int, ...]

    @property
    def iq_bytes(self) -> int:
        """IQ samples only; excludes wire headers and frame descriptors."""
        return len(self.starts) * 53 * 36 * 4 * 4


def make_plans(source: str) -> dict[str, Plan]:
    """Derive B/C only from the supported current profile; refuse profile drift."""
    lines = [
        line.strip()
        for line in source.splitlines()
        if line.strip() and not line.lstrip().startswith("%")
    ]
    required = {
        "dfeDataOutputMode": "dfeDataOutputMode 1",
        "channelCfg": "channelCfg 15 7 0",
        "adcCfg": "adcCfg 2 1",
        "profileCfg": "profileCfg 0 60.0 7 3 38 0 0 100 1 128 4000 0 0 30",
        "frameCfg": "frameCfg 0 2 12 0 2 1 0",
        "captureFormat": "captureFormat iq16",
        "captureCfg": "captureCfg window hann",
        "phaseCaptureCfg": "phaseCaptureCfg " + PHASES["A"],
        "lowPower": "lowPower 0 0",
        "sensorStart": "sensorStart",
    }
    for command, expected in required.items():
        if [line for line in lines if line.split()[0] == command] != [expected]:
            raise ValueError(f"benchmark requires the current profile: {expected}")
    chirps = [line for line in lines if line.startswith("chirpCfg ")]
    if chirps != [f"chirpCfg {i} {i} 0 0 0 0 0 {1 << i}" for i in range(3)]:
        raise ValueError("benchmark requires TX order 1, 2, 4")
    allowed = set(required) | {"chirpCfg"}
    if any(line.split()[0] not in allowed for line in lines) or lines[-1] != "sensorStart":
        raise ValueError("unexpected command in benchmark profile")
    plans = {}
    for name, phase in PHASES.items():
        values = list(map(int, phase.split()))
        starts = (values[0],) * values[2] + (values[3],) * values[5] + (values[6],) * values[9]
        text = source.replace("phaseCaptureCfg " + PHASES["A"], "phaseCaptureCfg " + phase)
        plans[name] = Plan(name, text.rstrip() + "\n", starts)
    return plans


def inspect_dump(raw: bytes, plan: Plan) -> dict:
    """Check transport length AND planned geometry; return actual metadata."""
    meta = parse_header(raw)
    expected_bytes = meta["header_nbytes"] + payload_nbytes(meta, raw)
    if len(raw) != expected_bytes:
        raise ValueError(f"incomplete transfer: {len(raw)} bytes, expected {expected_bytes}")
    meta, cube = parse_dump(raw)
    expected = {
        "n_frames": len(plan.starts),
        "chirps_per_frame": 36,
        "n_tx": 3,
        "n_rx": 4,
        "n_samples": 53,
        "sample_fmt": 4,
        "frame_period_us": 2000,
        "range_bin_starts": plan.starts,
        "range_bin_counts": (53,) * len(plan.starts),
        "frame_time_offsets_us": tuple(range(0, len(plan.starts) * 2000, 2000)),
    }
    for key, value in expected.items():
        if meta.get(key) != value:
            raise ValueError(
                f"plan {plan.name}: returned {key}={meta.get(key)!r}, expected {value!r}"
            )
    if meta.get("range_window") not in (None, "hann"):
        raise ValueError(f"returned FFT window is {meta['range_window']}, expected hann")
    if any(not cube[:, :, rx, :].any() for rx in range(4)):
        raise ValueError("returned an entirely zero-filled receiver channel")
    return {key: value for key, value in meta.items() if key != "clutter_map"}


def health(reply: str) -> dict[str, int]:
    """Require acknowledged, active, untriggered capture; retain numeric counters."""
    if "Done" not in reply or "Error" in reply:
        raise RuntimeError(f"stats failed: {reply.strip()}")
    fields = {
        key: int(value, 0) for key, value in re.findall(r"\b(\w+)=(0x[0-9a-fA-F]+|\d+)\b", reply)
    }
    if fields.get("active") != 1 or fields.get("enabled") != 0 or fields.get("latched") != 0:
        raise RuntimeError("radar must report active=1, enabled=0 and latched=0")
    if any(key not in fields for key in ("frames", *FAULTS)):
        raise RuntimeError("firmware stats are missing required liveness/error counters")
    return fields


def check_progress(before: dict, after: dict) -> None:
    """Fail closed on stale/reset counters or a new capture fault."""
    if after["frames"] <= before["frames"]:
        raise RuntimeError("frame counter did not advance or reset; stop and inspect the session")
    for key in FAULTS:
        if after[key] != before[key]:
            raise RuntimeError(f"{key} changed from {before[key]} to {after[key]}")


class LoggedRadar(IWR6843Radar):
    """Keep the existing transport and record its configuration acknowledgements."""

    def __init__(self, port, record):
        self.record = record
        super().__init__(port=port)

    def cmd(self, line: str, window: float = 1.5) -> str:
        started = time.monotonic()
        try:
            reply = super().cmd(line, window)
        except Exception as exc:
            self.record(
                "command", command=line, error=str(exc), elapsed_s=time.monotonic() - started
            )
            raise
        self.record("command", command=line, reply=reply, elapsed_s=time.monotonic() - started)
        return reply


class Session:
    """One non-resumable run; all completed records survive a failed attempt."""

    def __init__(self, directory, plans, *, clock=time.monotonic, pause=time.sleep, emit=print):
        self.directory = Path(directory)
        self.plans = plans
        self.clock, self.pause, self.emit = clock, pause, emit
        self.started = clock()
        self.directory.mkdir(parents=True, exist_ok=False)
        for folder in ("configs", "dumps", "rejected"):
            (self.directory / folder).mkdir()
        for plan in plans.values():
            (self.directory / "configs" / f"{plan.name}.cfg").write_bytes(
                plan.config.encode("utf-8")
            )
        self.info = {
            "schema": 1,
            "status": "created",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "baud": BAUD,
            "configs": {p.name: sha256(p.config.encode("utf-8")) for p in plans.values()},
        }
        try:
            self.info["source_commit"] = subprocess.check_output(
                ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=5,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            self.info["source_commit"] = None
        self.info["software_sha256"] = {
            relative: sha256((ROOT / relative).read_bytes())
            for relative in (
                "src/openflight/iwr6843/benchmark.py",
                "src/openflight/iwr6843/benchmark_report.py",
                "scripts/iwr6843/benchmark.py",
            )
        }
        self.save_info()

    def save_info(self):
        """Persist session state independently of the append-only event log."""
        write_json(self.directory / "session.json", self.info)

    def record(self, kind, **fields):
        """Close each appended record immediately, including before hardware I/O."""
        entry = {
            "type": kind,
            "utc": datetime.now(timezone.utc).isoformat(),
            "elapsed_s": self.clock() - self.started,
            **fields,
        }
        with (self.directory / "events.jsonl").open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, allow_nan=False) + "\n")

    def configure(self, radar, name):
        """Apply an immutable profile and record the resulting capture counters."""
        self.record("configure_start", plan=name)
        radar.send_config(str(self.directory / "configs" / f"{name}.cfg"))
        counters = health(radar.stats())
        self.record("configure_ready", plan=name, counters=counters)
        return counters

    def warmup(self, radar, seconds):
        """Credit only elapsed intervals backed by advancing 2 ms frame counters."""
        self.record("warmup_start", requested_s=seconds)
        before = health(radar.stats())
        credited = 0.0
        started = self.clock()
        while credited < seconds:
            self.emit(f"Sensor warmup: {max(0, seconds - credited):.0f} s remaining", flush=True)
            tick = self.clock()
            self.pause(min(5.0, seconds - credited))
            after = health(radar.stats())
            check_progress(before, after)
            credited += min(self.clock() - tick, (after["frames"] - before["frames"]) * 0.002)
            self.record("warmup_progress", credited_s=credited, counters=after)
            before = after
            if self.clock() - started > seconds * 2 + 10:
                raise RuntimeError("sensor warmup could not establish sustained frame progress")
        self.record("warmup_end", credited_s=credited)

    def acquire(self, radar, plan, block, sequence, before):
        """Save returned bytes before validation; never silently retry failures."""
        identity = f"{block}_{plan.name}_{sequence:03d}"
        self.record("attempt_start", block=block, plan=plan.name, sequence=sequence)
        self.pause(0.5)
        tick = self.clock()
        record = {"block": block, "plan": plan.name, "sequence": sequence, "status": "failed"}
        try:
            raw = radar.read_dump()
            record["read_elapsed_s"] = self.clock() - tick
            save_start = self.clock()
            path = self.directory / "rejected" / f"{identity}.partial"
            path.write_bytes(raw)
            record.update(
                file=path.relative_to(self.directory).as_posix(), bytes=len(raw), sha256=sha256(raw)
            )
            try:
                record["metadata"] = parse_header(raw)
                payload_nbytes(record["metadata"], raw)
            except ValueError as exc:
                record["metadata_error"] = str(exc)
            if "metadata" in record:
                record["metadata"].pop("clutter_map", None)
            record["metadata"] = inspect_dump(raw, plan)
            destination = self.directory / "dumps" / f"{identity}.l3dump"
            path.replace(destination)
            record.update(
                file=destination.relative_to(self.directory).as_posix(), status="complete"
            )
            record["save_validate_elapsed_s"] = self.clock() - save_start
            after = health(radar.stats())
            record["counters"] = after
            check_progress(before, after)
            return after
        except BaseException as exc:
            record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            record["attempt_after_settle_s"] = self.clock() - tick
            self.record("attempt_end", **record)

    def block(self, radar, name, block, scene, count):
        """Time one fixed attempt budget, with configuration measured separately."""
        self.emit(f"{scene}: plan {name}, {count} captures", flush=True)
        counters = self.configure(radar, name)
        start = self.clock()
        completed = 0
        self.record("block_start", block=block, plan=name, scene=scene, requested=count)
        try:
            for sequence in range(1, count + 1):
                self.emit(f"  Capture {sequence} of {count}", flush=True)
                counters = self.acquire(radar, self.plans[name], block, sequence, counters)
                completed += 1
        finally:
            self.record(
                "block_end",
                block=block,
                plan=name,
                scene=scene,
                completed=completed,
                requested=count,
                elapsed_block_s=self.clock() - start,
            )

    def run(  # pylint: disable=too-many-arguments
        self, *, mode, port=None, count=None, distance_ft=8.0, prompt=input, factory=LoggedRadar
    ):
        """Smoke checks transport; capture adds empty-scene and reversed-order blocks."""
        count = count if count is not None else (2 if mode == "smoke" else 20)
        self.info.update(
            mode=mode,
            count=count,
            distance_ft=distance_ft,
            status="running",
            warmup_requested_s=5 if mode == "smoke" else 180,
        )
        self.save_info()
        radar = None
        exit_code = 0
        try:
            prompt("Stop the kiosk. Keep the area still. Press Enter when the radar is available: ")
            radar = factory(port, self.record)
            self.info["port"] = radar.port
            reply = radar.cmd("stats version", 2.0)
            self.record("firmware", reply=reply)
            if "Done" not in reply or "Error" in reply:
                raise RuntimeError("firmware identity command was not acknowledged")
            self.info["firmware"] = vars(parse_version_reply(reply))
            self.save_info()
            self.configure(radar, "A")
            self.warmup(radar, self.info["warmup_requested_s"])
            if mode == "capture":
                prompt("Leave the scene empty, step clear, then press Enter: ")
                for name in self.plans:
                    self.block(radar, name, f"empty_{name}", "empty", 5)
                prompt(
                    f"Place the reflector at {distance_ft:g} ft center, "
                    "step clear, then press Enter: "
                )
            else:
                self.emit(
                    "Smoke check only: short warmup, no background or calibration validation.",
                    flush=True,
                )
            order = "ABC" if mode == "smoke" else "ABCCBA"
            for index, name in enumerate(order, 1):
                self.block(
                    radar,
                    name,
                    f"scene_{index}",
                    "smoke" if mode == "smoke" else "reflector",
                    count,
                )
            self.info["status"] = "complete"
        except (KeyboardInterrupt, EOFError) as exc:
            self.info.update(status="interrupted", error=type(exc).__name__)
            exit_code = 130
        except Exception as exc:
            self.info.update(status="failed", error=f"{type(exc).__name__}: {exc}")
            self.emit(f"Stopped: {exc}", flush=True)
            exit_code = 1
        finally:
            if radar is not None:
                try:
                    radar.stop_sensor()
                    self.record("sensor_stopped")
                except Exception as exc:
                    self.info["cleanup_error"] = str(exc)
                    self.emit(f"Sensor stop was not confirmed: {exc}", flush=True)
                    exit_code = exit_code or 1
                finally:
                    try:
                        radar.close()
                    except Exception as exc:
                        self.info["close_error"] = str(exc)
                        exit_code = exit_code or 1
            if exit_code and self.info["status"] == "complete":
                self.info["status"] = "cleanup_failed"
            self.info["exit_code"] = exit_code
            self.info["elapsed_s"] = self.clock() - self.started
            self.save_info()
            self.record("session_end", status=self.info["status"], exit_code=exit_code)
        return exit_code
