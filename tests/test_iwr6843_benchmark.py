"""Bench tool contracts and failure recovery, using timed synthetic dumps only."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

from openflight.iwr6843 import benchmark as bench, benchmark_report as report
from openflight.iwr6843.dump import TEMP_REPORT_KEYS, pack_dump, parse_dump


@pytest.fixture
def plans():
    return bench.make_plans(bench.CONFIG.read_text(encoding="utf-8"))


def raw_dump(plan, *, signal=100, version=10, window="hann", phase=0.0):
    cube = np.ones((len(plan.starts), 36, 4, 53), dtype=complex)
    for frame, first in enumerate(plan.starts):
        for chirp in range(36):
            for rx in range(4):
                cube[frame, chirp, rx, 52 - first] = signal * np.exp(
                    1j * (phase + (chirp % 3) * 0.2 + rx * 0.1)
                )
    options = {}
    if version == 10:
        options = {
            "range_window": window,
            "clutter_map": {
                "count": 0,
                "first_bin": 20,
                "updates": 0,
                "avg": [],
                "dev": [],
                "seen": [],
            },
        }
    if version >= 7:
        options["temperature_report"] = dict.fromkeys(TEMP_REPORT_KEYS, 30)
    return pack_dump(
        cube,
        n_tx=3,
        version=version,
        sample_fmt=4,
        frame_period_us=2000,
        range_bin_starts=plan.starts,
        range_bin_counts=(53,) * len(plan.starts),
        frame_time_offsets_us=tuple(range(0, len(plan.starts) * 2000, 2000)),
        **options,
    )


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class Radar:
    def __init__(self, plans, clock, *, fail_at=0, failure="short"):
        self.plans, self.clock = plans, clock
        self.fail_at, self.failure = fail_at, failure
        self.port = "fake"
        self.reads = 0
        self.stopped = self.closed = False
        self.configs = []

    def cmd(self, _line, _window):
        return "version=1.0.4 git=abc123 variant=test built=2026-12-05\nDone\n"

    def send_config(self, path):
        self.plan = self.plans[Path(path).stem]
        assert Path(path).read_text(encoding="utf-8") == self.plan.config
        self.configs.append(self.plan.name)
        self.clock.sleep(1)

    def stats(self):
        return f"frames={int(self.clock() * 500)} active=1 enabled=0 latched=0 rf_faults=0 hwa_rearm_err=0 freeze_to=0\nDone\n"

    def read_dump(self):
        self.reads += 1
        self.clock.sleep(0.2)
        if self.reads == self.fail_at:
            if self.failure == "interrupt":
                raise KeyboardInterrupt
            if self.failure == "restart":
                raise RuntimeError("RF restart failed")
            if self.failure == "geometry":
                return raw_dump(self.plans["C"])
            return raw_dump(self.plan)[:200]
        return raw_dump(self.plan, phase=self.reads * 0.01)

    def stop_sensor(self):
        self.stopped = True

    def close(self):
        self.closed = True


def run_session(tmp_path, plans, **radar_args):
    clock = Clock()
    radar = Radar(plans, clock, **radar_args)
    session = bench.Session(
        tmp_path / "run", plans, clock=clock, pause=clock.sleep, emit=lambda *_args, **_kwargs: None
    )
    code = session.run(mode="smoke", prompt=lambda _: "", factory=lambda *_args: radar)
    return session, radar, code


def test_only_retention_changes_and_nine_useful_frames(plans):
    def other_commands(plan):
        return [line for line in plan.config.splitlines() if not line.startswith("phaseCaptureCfg")]

    assert other_commands(plans["A"]) == other_commands(plans["B"]) == other_commands(plans["C"])
    for name, frames, size in (("A", 24, 732672), ("B", 11, 335808), ("C", 9, 274752)):
        plan = plans[name]
        assert len(plan.starts) == frames
        assert plan.iq_bytes == size
        metadata = bench.inspect_dump(raw_dump(plan), plan)
        assert metadata["n_frames"] == frames
        assert report.channel_evidence(raw_dump(plan))["used_frames"] == 9


@pytest.mark.parametrize(
    "old,new",
    [
        ("frameCfg 0 2 12 0 2", "frameCfg 0 2 12 0 3"),
        ("captureFormat iq16", "captureFormat iq8"),
        ("chirpCfg 1 1 0 0 0 0 0 2", "chirpCfg 1 1 0 0 0 0 0 4"),
    ],
)
def test_changed_rf_or_precision_is_refused(old, new):
    with pytest.raises(ValueError):
        bench.make_plans(bench.CONFIG.read_text(encoding="utf-8").replace(old, new))


def test_transport_complete_but_wrong_plan_is_rejected(plans):
    with pytest.raises(ValueError, match="n_frames"):
        bench.inspect_dump(raw_dump(plans["C"]), plans["A"])
    with pytest.raises(ValueError, match="FFT window"):
        bench.inspect_dump(raw_dump(plans["A"], window="none"), plans["A"])
    with pytest.raises(ValueError, match="incomplete transfer"):
        bench.inspect_dump(raw_dump(plans["A"]) + b"extra", plans["A"])


def test_smoke_completes_all_plans_and_report_without_compiling_firmware(
    tmp_path, plans, monkeypatch
):
    monkeypatch.setattr(
        "openflight.iwr6843.firmware_replay._default_library",
        lambda: pytest.fail("no compiler needed"),
    )
    session, radar, code = run_session(tmp_path, plans)
    result = report.save_report(session.directory)
    assert code == 0 and radar.closed and radar.stopped
    assert radar.reads == 6
    assert radar.configs == ["A", "A", "B", "C"]
    assert result["session"]["status"] == "complete"
    assert [block["complete"] for block in result["blocks"]] == [2, 2, 2]
    assert all(item["status"] == "unverified" for item in result["stability"].values())
    assert len(list((session.directory / "dumps").glob("*.l3dump"))) == 6
    assert not list((session.directory / "rejected").iterdir())


@pytest.mark.parametrize(
    "failure,code", [("short", 1), ("geometry", 1), ("restart", 1), ("interrupt", 130)]
)
def test_failure_stops_without_retry_preserves_prior_file_and_closes(
    tmp_path, plans, failure, code
):
    session, radar, actual = run_session(tmp_path, plans, fail_at=2, failure=failure)
    result = report.save_report(session.directory)
    assert actual == code and radar.closed and radar.stopped
    assert radar.reads == 2
    assert len(list((session.directory / "dumps").glob("*.l3dump"))) == 1
    assert len(list((session.directory / "rejected").iterdir())) == (
        1 if failure in ("short", "geometry") else 0
    )
    assert result["blocks"][0]["complete"] == 1
    assert result["blocks"][0]["failed_or_unfinished"] == 1
    if failure == "geometry":
        events, _ = report.read_events(session.directory / "events.jsonl")
        failed = [event for event in events if event["type"] == "attempt_end"][-1]
        assert failed["metadata"]["n_frames"] == 9


@pytest.mark.parametrize("operation", ["stop_sensor", "close"])
def test_cleanup_failure_is_saved_and_never_reported_as_complete(tmp_path, plans, operation):
    clock = Clock()
    radar = Radar(plans, clock)

    def fail():
        raise OSError("cleanup unavailable")

    setattr(radar, operation, fail)
    session = bench.Session(
        tmp_path / "run", plans, clock=clock, pause=clock.sleep, emit=lambda *_, **__: None
    )
    code = session.run(mode="smoke", prompt=lambda _: "", factory=lambda *_: radar)
    result = report.save_report(session.directory)
    assert code == 1
    assert result["session"]["status"] == "cleanup_failed"
    assert result["session"]["exit_code"] == 1


def test_zero_receiver_is_rejected(plans):
    meta, cube = parse_dump(raw_dump(plans["C"]))
    cube[:, :, 2, :] = 0
    raw = pack_dump(
        cube,
        n_tx=3,
        version=6,
        sample_fmt=4,
        frame_period_us=2000,
        range_bin_starts=meta["range_bin_starts"],
        range_bin_counts=meta["range_bin_counts"],
        frame_time_offsets_us=meta["frame_time_offsets_us"],
    )
    with pytest.raises(ValueError, match="zero-filled receiver"):
        bench.inspect_dump(raw, plans["C"])


def test_existing_session_is_never_overwritten(tmp_path, plans):
    directory = tmp_path / "run"
    directory.mkdir()
    (directory / "keep.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(FileExistsError):
        bench.Session(directory, plans)
    assert (directory / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_warmup_does_not_credit_prompt_or_stopped_time(tmp_path, plans):
    clock = Clock()
    radar = Radar(plans, clock)
    session = bench.Session(
        tmp_path / "run", plans, clock=clock, pause=clock.sleep, emit=lambda *_, **__: None
    )
    clock.sleep(100)
    radar.stats = lambda: (
        "frames=1 active=1 enabled=0 latched=0 rf_faults=0 hwa_rearm_err=0 freeze_to=0 Done"
    )
    with pytest.raises(RuntimeError, match="counter did not advance"):
        session.warmup(radar, 5)
    records, _ = report.read_events(session.directory / "events.jsonl")
    assert not any(record["type"] == "warmup_end" for record in records)


def test_new_fault_is_not_hidden_by_complete_payload():
    before = {"frames": 10, "rf_faults": 0, "hwa_rearm_err": 0, "freeze_to": 0}
    with pytest.raises(RuntimeError, match="freeze_to"):
        bench.check_progress(before, {**before, "frames": 20, "freeze_to": 1})


def test_power_and_coherence_do_not_confuse_phase_cancellation(plans):
    raw = raw_dump(plans["C"])
    meta, cube = parse_dump(raw)
    cube[:, ::6] *= -1
    modified = pack_dump(
        cube,
        n_tx=3,
        version=6,
        sample_fmt=4,
        frame_period_us=2000,
        range_bin_starts=meta["range_bin_starts"],
        range_bin_counts=meta["range_bin_counts"],
        frame_time_offsets_us=meta["frame_time_offsets_us"],
    )
    evidence = report.channel_evidence(modified)
    original = report.channel_evidence(raw)
    np.testing.assert_allclose(evidence["power"], original["power"])
    assert np.abs(evidence["coherent"][0, 0, 32]) < 1
    assert evidence["power"][0, 0, 32] > 9000


def test_phase_spread_ignores_common_phase_rotation(plans):
    evidence = [
        report.channel_evidence(raw_dump(plans["C"], signal=1000, phase=p)) for p in (0, 0.5, 1)
    ]
    empty = [report.channel_evidence(raw_dump(plans["C"], signal=1))]
    result = report.stability(evidence, empty, 8)
    assert result["analysis_bin"] == 52
    assert result["positive_peak_captures"] == 3
    assert max(result["relative_phase_circular_std_deg"]) < 0.1


def test_offline_report_detects_tampered_capture_and_config(tmp_path, plans):
    session, _, _ = run_session(tmp_path, plans)
    path = next((session.directory / "dumps").glob("*.l3dump"))
    path.write_bytes(path.read_bytes()[:-1])
    result = report.build_report(session.directory)
    assert "SHA-256" in result["warnings"][0]
    assert sum(block["complete"] for block in result["blocks"]) == 5
    (session.directory / "configs/B.cfg").write_text("changed", encoding="utf-8")
    with pytest.raises(ValueError, match="configuration B"):
        report.build_report(session.directory)


def test_partial_event_tail_is_reported_not_silently_ignored(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text('{"type":"example"}\n{"type":', encoding="utf-8")
    records, warnings = report.read_events(path)
    assert len(records) == 1 and warnings


def test_capture_runs_empty_then_reversed_scene_blocks(tmp_path, plans):
    clock = Clock()
    radar = Radar(plans, clock)
    session = bench.Session(
        tmp_path / "run", plans, clock=clock, pause=clock.sleep, emit=lambda *_, **__: None
    )
    prompts = []
    code = session.run(
        mode="capture", count=1, prompt=lambda text: prompts.append(text), factory=lambda *_: radar
    )
    result = report.save_report(session.directory)
    assert code == 0 and len(prompts) == 3
    assert [block["plan"] for block in result["blocks"]] == list("ABCABCCBA")
    assert [block["requested"] for block in result["blocks"]] == [5, 5, 5, 1, 1, 1, 1, 1, 1]
    assert all("stability" in block for block in result["blocks"][3:])
    records, _ = report.read_events(session.directory / "events.jsonl")
    assert next(record for record in records if record["type"] == "warmup_end")["credited_s"] >= 180


def test_cli_plan_and_report_never_open_a_port(tmp_path, plans, monkeypatch, capsys):
    spec = importlib.util.spec_from_file_location(
        "benchmark_cli", bench.ROOT / "scripts/iwr6843/benchmark.py"
    )
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    session, _, _ = run_session(tmp_path, plans)
    monkeypatch.setattr(cli.Session, "run", lambda *_, **__: pytest.fail("hardware opened"))
    assert cli.main(["plan"]) == 0
    assert cli.main(["report", str(session.directory)]) == 0
    assert "transport" in capsys.readouterr().out
    for args in (["--count", "0"], ["--distance-ft", "nan"]):
        with pytest.raises(SystemExit) as error:
            cli.main(["smoke", "--out", str(tmp_path / "invalid"), *args])
        assert error.value.code == 2
    assert not (tmp_path / "invalid").exists()
