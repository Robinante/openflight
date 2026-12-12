"""Offline transport and stationary-return evidence, without fitting calibration."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .azimuth_check import static_channels
from .benchmark import inspect_dump, make_plans, sha256, write_json
from .dump import parse_dump


def distribution(values) -> dict:
    """Descriptive spread; a small pilot does not establish equivalence."""
    array = np.asarray(values, dtype=float)
    if not array.size:
        return {"count": 0}
    return {
        "count": int(array.size),
        "median": float(np.median(array)),
        "p95": float(np.percentile(array, 95)),
        "min": float(array.min()),
        "max": float(array.max()),
        "std": float(array.std()),
    }


def channel_evidence(raw: bytes) -> dict:
    """Power is mean |z|²; coherent amplitude and relative phase stay separate."""
    meta, cube = parse_dump(raw)
    channels = static_channels(meta, cube)
    use = [
        (start, count) == (meta["range_bin_starts"][0], meta["range_bin_counts"][0])
        for start, count in zip(meta["range_bin_starts"], meta["range_bin_counts"])
    ]
    samples = cube[use].reshape(-1, 12, 3, 4, 53)
    power = np.mean(np.abs(samples) ** 2, axis=(0, 1))
    clipped = (
        (samples.real >= 32767)
        | (samples.real <= -32768)
        | (samples.imag >= 32767)
        | (samples.imag <= -32768)
    )
    return {
        "power": power,
        "coherent": channels.values,
        "first_bin": channels.first_bin,
        "used_frames": int(sum(use)),
        "clipped_fraction": float(clipped.mean()),
    }


def read_events(path: Path) -> tuple[list[dict], list[str]]:
    """Recover a log whose last write was interrupted; reject interior corruption."""
    if not path.exists():
        return [], ["No event log was saved."]
    lines = path.read_text(encoding="utf-8").splitlines()
    records, warnings = [], []
    for index, line in enumerate(lines):
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            if index != len(lines) - 1:
                raise ValueError(f"invalid event log at line {index + 1}") from None
            warnings.append("Ignored an incomplete final event-log line.")
    return records, warnings


def session_file(directory: Path, relative: str) -> Path:
    """Resolve only evidence inside this session."""
    path = (directory / relative).resolve()
    if not path.is_relative_to(directory.resolve()):
        raise ValueError("evidence path leaves the session directory")
    return path


def stability(evidence: list[dict], background: list[dict], distance_ft: float) -> dict:
    """Track a power peak in the approximate placement gate, without claiming accuracy."""
    if not evidence or not background:
        return {
            "status": "unverified",
            "reason": "requires reflector and TX-on empty-scene captures",
        }
    noise = np.mean([item["power"] for item in background], axis=0)
    bins = evidence[0]["first_bin"] + np.arange(53)
    allowed = np.abs(bins * (6.0 / 128) - distance_ft * 0.3048) <= 0.5
    if not allowed.any():
        return {"status": "unverified", "reason": "placement gate is outside the retained bins"}
    excess = np.asarray([(item["power"] - noise).sum(axis=(0, 1)) for item in evidence])
    peak_indices = np.argmax(np.where(allowed, excess, -np.inf), axis=1)
    valid = excess[np.arange(len(evidence)), peak_indices] > 0
    if not valid.any():
        return {"status": "unverified", "reason": "no positive excess-power peak over empty scene"}
    common = int(np.argmax(np.where(allowed, np.mean(excess, axis=0), -np.inf)))
    coherent = np.asarray([item["coherent"][:, :, common].reshape(12) for item in evidence])
    power = np.asarray([item["power"][:, :, common].reshape(12) for item in evidence])
    ratio = np.divide(np.abs(coherent) ** 2, power, out=np.zeros_like(power), where=power > 0)
    relative = coherent * coherent[:, :1].conjugate()
    spreads = []
    for channel in range(12):
        good = (np.abs(coherent[:, channel]) > 0) & (np.abs(coherent[:, 0]) > 0)
        if good.sum() < 2:
            spreads.append(None)
            continue
        resultant = float(np.abs(np.mean(np.exp(1j * np.angle(relative[good, channel])))))
        spreads.append(float(np.degrees(np.sqrt(-2 * np.log(np.clip(resultant, 1e-15, 1))))))
    return {
        "status": "descriptive_only",
        "captures": len(evidence),
        "positive_peak_captures": int(valid.sum()),
        "peak_bin": distribution(bins[peak_indices[valid]]),
        "analysis_bin": int(bins[common]),
        "peak_at_gate_or_window_edge": int(
            sum(
                index in (np.flatnonzero(allowed)[0], np.flatnonzero(allowed)[-1])
                for index in peak_indices
            )
        ),
        "channel_order": [f"tx{tx}.rx{rx}" for tx in range(3) for rx in range(4)],
        "channel_power_mean": power.mean(axis=0).tolist(),
        "channel_power_std": power.std(axis=0).tolist(),
        "channel_coherent_power_fraction_mean": ratio.mean(axis=0).tolist(),
        "relative_phase_circular_std_deg": spreads,
        "phase_reference": "tx0.rx0; weak reference channels make phase estimates unreliable",
        "clipped_fraction": distribution([item["clipped_fraction"] for item in evidence]),
    }


def build_report(directory: Path) -> dict:
    """Re-verify saved bytes and summarize every attempted block, including failures."""
    directory = Path(directory)
    info = json.loads((directory / "session.json").read_text(encoding="utf-8"))
    events, warnings = read_events(directory / "events.jsonl")
    plans = make_plans((directory / "configs/A.cfg").read_text(encoding="utf-8"))
    for name, digest in info["configs"].items():
        raw = (directory / "configs" / f"{name}.cfg").read_bytes()
        if sha256(raw) != digest or raw != plans[name].config.encode("utf-8"):
            raise ValueError(f"configuration {name} does not match the recorded plan/hash")
    blocks, data = [], {name: {"empty": [], "reflector": []} for name in plans}
    block_evidence = {}
    for start in (event for event in events if event["type"] == "block_start"):
        block = start["block"]
        attempts = [
            event for event in events if event["type"] == "attempt_end" and event["block"] == block
        ]
        started = sum(
            event["type"] == "attempt_start" and event["block"] == block for event in events
        )
        ends = [
            event for event in events if event["type"] == "block_end" and event["block"] == block
        ]
        accepted = []
        block_evidence[block] = []
        for record in attempts:
            if record["status"] != "complete":
                continue
            try:
                raw = session_file(directory, record["file"]).read_bytes()
                if sha256(raw) != record["sha256"]:
                    raise ValueError("capture SHA-256 mismatch")
                inspect_dump(raw, plans[start["plan"]])
                item = channel_evidence(raw)
                block_evidence[block].append(item)
                if start["scene"] in ("empty", "reflector"):
                    data[start["plan"]][start["scene"]].append(item)
                accepted.append(record)
                if record["metadata"].get("range_window") is None:
                    warnings.append(f"{record['file']}: FFT window not present in dump metadata.")
            except (OSError, ValueError, KeyError) as exc:
                warnings.append(f"{record.get('file')}: {exc}")
        blocks.append(
            {
                "block": block,
                "plan": start["plan"],
                "scene": start["scene"],
                "requested": start["requested"],
                "attempted": started,
                "complete": len(accepted),
                "failed_or_unfinished": started - len(accepted),
                "not_attempted": start["requested"] - started,
                "block_elapsed_s": ends[-1]["elapsed_block_s"] if ends else None,
                "read_elapsed_s": distribution([r["read_elapsed_s"] for r in accepted]),
                "returned_bytes": sorted({r["bytes"] for r in accepted}),
                "returned_frames": sorted({r["metadata"]["n_frames"] for r in accepted}),
            }
        )
    for block in blocks:
        if block["scene"] == "reflector":
            block["stability"] = stability(
                block_evidence[block["block"]], data[block["plan"]]["empty"], info["distance_ft"]
            )
    return {
        "schema": 1,
        "session": info,
        "blocks": blocks,
        "warnings": warnings,
        "stability": {
            name: stability(items["reflector"], items["empty"], info["distance_ft"])
            for name, items in data.items()
        },
        "limits": [
            "Smoke mode verifies transport only; its short warmup is not the benchmark soak.",
            "Read duration includes freeze, transfer and driver restart handling; "
            "it is not UART-only time.",
            "Block duration includes settling, saving, validation and stats queries; "
            "configuration is separate.",
            "Frame offsets and credited warmup use configured cadence, "
            "not individual hardware timestamps.",
            "Peak search uses approximate enclosure-front distance; "
            "reported spread is not range accuracy.",
            "Power subtraction selects a peak; "
            "phase/coherence use raw channels at one fixed bin per group.",
            "Different plans can select different analysis bins; inspect these before comparing phase.",
            "No receive-only validity, calibration equivalence or shot accuracy is established.",
        ],
    }


def save_report(directory: Path) -> dict:
    """Write a machine-readable report and a short terminal/shareable summary."""
    report = build_report(directory)
    write_json(Path(directory) / "report.json", report)
    info = report["session"]
    lines = [
        f"IWR benchmark: {info['mode']} / {info['status']}",
        "",
        "Block              Plan  Complete/attempted/requested  Seconds  Read median/p95 (s)",
    ]
    for block in report["blocks"]:
        reads = block["read_elapsed_s"]
        timing = f"{reads['median']:.3f}/{reads['p95']:.3f}" if reads["count"] else "unavailable"
        duration = (
            f"{block['block_elapsed_s']:.3f}"
            if block["block_elapsed_s"] is not None
            else "unfinished"
        )
        lines.append(
            f"{block['block']:<18} {block['plan']}     "
            f"{block['complete']}/{block['attempted']}/{block['requested']}"
            f"                         {duration}  {timing}"
        )
    lines += ["", "Reflector evidence:"]
    for name, item in report["stability"].items():
        lines.append(
            f"  {name}: {item['status']}"
            + (
                f"; analysis bin {item['analysis_bin']}; peak-bin std {item['peak_bin']['std']:.3f}"
                if "analysis_bin" in item
                else f"; {item['reason']}"
            )
        )
    for key in ("error", "cleanup_error", "close_error"):
        if info.get(key):
            lines += ["", f"{key}: {info[key]}"]
    lines += ["", *report["warnings"], "", *report["limits"]]
    (Path(directory) / "report.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return report
