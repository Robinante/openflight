# Stationary capture benchmark (issue #408)

Start with **smoke** to check that this tool runs on your Pi. It takes two
captures with each of three retention plans, saves the results, and checks
their dimensions and receiver data. Its five-second startup check is not
the three-minute benchmark warmup. A reflector is optional for smoke mode;
keep the scene still. This mode cannot establish calibration quality.

This tool uses the existing IWR serial driver and current Hann/IQ16 profile.
It does not flash firmware, change calibration files, mute TX, or operate
the kiosk. The kiosk must be stopped before capture. Configurations are
applied to the running radar; the sensor is stopped and its port closed on
normal exit or handled failure. The normal kiosk reapplies its own profile
when restarted. Check the terminal for a cleanup failure before restarting.

## First Pi run

Run these from the OpenFlight repository root, on your existing
`feat/iwr-guided-calibration` branch, after transferring the new files.
Use the existing project environment; no additional dependencies are needed.

```bash
uv run --no-sync python scripts/iwr6843/benchmark.py plan
uv run --no-sync python scripts/iwr6843/benchmark.py smoke --out ~/iwr-bench-smoke-01
```

The `plan` command does not open the radar. Stop the kiosk before confirming
the smoke prompt. If you launched it in a terminal, stop that launch with
Ctrl+C; closing its browser window alone may leave the server running.
If your installation starts it as a service, stop that service through your
usual procedure. The benchmark does not guess the service name or kill processes.

Port detection is the existing driver's detection. If necessary, append
`--port /dev/ttyUSB0`, replacing the path with your radar's actual CLI port.
Do not use a Windows COM name on the Pi.

Expected smoke result: three blocks, each showing **2/2/2** for
complete/attempted/requested; returned frame counts A=24, B=11, C=9; session
status `complete`; exit code 0. Inspect `report.json` warnings as well.
Reflector evidence should say `unverified` because this run has no background.
These are transport checks, not a claim that the plans have equal performance.

The tool refuses an existing output directory. For another run, use a new
name such as `~/iwr-bench-smoke-02`. Ctrl+C preserves completed captures.
A failed read stops the run without retrying or silently replacing evidence.
Missing firmware identity, unsupported metadata, wrong dimensions, a zero
receiver, stagnant/reset frame counters or new RF/rearm/freeze faults also
stop the run. Return the session folder for diagnosis; do not flash firmware
just to clear an error without reviewing the reported incompatibility.

Rebuild the report without touching the radar:

```bash
uv run --no-sync python scripts/iwr6843/benchmark.py report ~/iwr-bench-smoke-01
```

When finished, restart OpenFlight using your normal launch command and
arguments (normally `scripts/start-kiosk.sh`).

## Full benchmark, when ready

```bash
uv run --no-sync python scripts/iwr6843/benchmark.py capture --out ~/iwr-bench-full-01
```

The tool checks advancing frames during a three-minute warmup, prompts for
an empty scene, takes five TX-on empty captures per plan, then prompts once
for a reflector at 8 ft center. Leave the enclosure, reflector and scene
unchanged while it captures A/B/C/C/B/A, 20 attempts per block. This is 135
attempts, including backgrounds. Twenty is a pilot choice, not a final default.
For a shorter diagnostic run, `--count 2` reduces the reflector blocks only;
the full warmup and five backgrounds per plan remain.

The first iteration stops there. Reviewing those results and choosing a
candidate precede the separate 6/10 ft coverage checks. `--distance-ft` records
an approximate enclosure-front placement for peak search; it is not a measured
radar-origin slant range and is never used to fit calibration.

| Plan | Pre / impact / ball frames | Window starts | IQ sample bytes |
| --- | --- | --- | --- |
| A | 9 / 7 / 8 | 20 / 32 / 47 | 732,672 |
| B | 9 / 1 / 1 | 20 / 32 / 47 | 335,808 |
| C | 7 / 1 / 1 | 20 / 20 / 20 | 274,752 |

All retain 53 bins per frame and use the same RF profile, three TX in order
1/2/4, four RX, 36 chirps, 2 ms period, IQ16 precision, Hann FFT window and
0.5-second settle. Only the phase retention command changes. The static
estimator uses nine frames in all three plans. The firmware requires nonzero
pre, impact and ball phases. Returned layouts are checked, not inferred
from filenames. A future change to the default RF profile requires review
before extending this benchmark's profile guard.

## Evidence and interpretation

- `configs/A.cfg`, `B.cfg`, `C.cfg`: exact immutable applied configurations.
- `session.json`: mode, status, firmware identity, host/software identity,
  configuration and software SHA-256 hashes, counts and approximate placement.
- `events.jsonl`: configuration replies, warmup progress, block/attempt start
  and end times, actual dump metadata, hashes, errors and health counters.
- `dumps/`: validated successful transfers. A later health failure can mark
  an attempt failed even though its complete raw file was saved here.
- `rejected/`: returned short or invalid transfers. If the underlying driver
  raises before returning bytes, only its error is available; the benchmark
  cannot recover a partial buffer hidden inside that driver.
- `report.txt` / `report.json`: rebuildable summaries, with saved-file hashes
  verified on replay. A partial final event-log line is explicitly reported.

Read time covers the whole existing `read_dump()` call, including freeze and
restart handling. Block time includes settling, saving, validation and health
queries; configuration is logged separately. Event timestamps bound host
operations and capture gaps. They do not isolate exact chirp-on/off edges.
Warmup credit is bounded by host elapsed time and advancing frame counts at
the configured cadence. Dump frame offsets are also nominal cadence, not
independently measured acquisition timestamps. Counter resets abort the run.

The offline report selects excess-power peaks relative to the TX-on empty
scene and reports peak spread, per-channel mean squared magnitude, coherent
power fraction, relative-phase spread and clipping. It keeps power separate
from coherent averaging. Phase is relative to tx0.rx0 at a fixed bin within
each plan; weak references or different selected bins need inspection.
Missing/ambiguous reflector returns and scene changes require review; no
automatic quality-equivalence threshold or winning plan is claimed.

Receive-only validity (#409), general session/runner work (#410/#411), guided
calibration (#412), fitting/validation (#413), trial/rollback (#414), capture
count selection (#415), and same-shot accuracy comparison (#416) remain separate.
