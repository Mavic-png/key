# Hall-effect key travel monitor (ROG Falchion ACE 75 HE)

Read the **real per-key travel depth** of a magnetic (Hall effect) keyboard —
0.00 to 3.50 mm in 0.01 mm steps at ~100 Hz — and turn it into measurements,
a live overlay, a transparent video for video editing, or a virtual Rapid
Trigger comparison of your own recordings.

![overlay preview](docs/preview.png)

Windows · Python 3.8+ · no driver, no injection, no keyboard hook.

## What it does

| script | purpose |
|---|---|
| `hid-probe.py` | explore the vendor HID collection, dump descriptors, capture raw reports |
| `depth-probe.py` | CLI measurement: identify keys, actuation / reset point, rapid trigger, export CSV |
| `depth-live.py` | live monitor (local web UI + SSE), workbench with RT simulator, global hotkeys, auto-save, single-file exe |
| `depth-gui.py` | legacy Tk window (superseded by `depth-live.py`) |
| `kb-viz.py` | depth CSV -> interactive keyboard animation (HTML) |
| `kb-frames.py` | depth CSV -> transparent video (ProRes 4444 + alpha) or PNG sequence |
| `compose.py` | composite the overlay onto a gameplay recording |
| `test_pipeline.py` | headless regression tests (no keyboard needed) |

## Quick start

```bash
pip install pillow

# 1. see what the keyboard reports
python hid-probe.py listen

# 2. measure a key and export a CSV
python depth-probe.py measure --key W

# 3. live monitor (opens http://127.0.0.1:8765)
python depth-live.py

# 4. video for Premiere: PNG sequence (fastest) or ProRes 4444
python kb-frames.py recording.csv --alias Alt=LAlt --fps 60 --png-only
python kb-frames.py recording.csv --alias Alt=LAlt --fps 60

# 5. put it on the gameplay footage
python compose.py game.mp4 kb-frames-out.mov -o final.mp4 --offset 0
```

The process exits on its own when nobody is looking: close the page and after
90 seconds idle (no page, not recording) it shuts down. `--idle-exit 0` keeps it
alive forever, `--idle-exit 30` makes it quicker. There is also a
「退出程序」 button in the page and a `POST /quit` endpoint.

`depth-live.py` hotkeys (work while a game has focus, no window switching):

| hotkey | action |
|---|---|
| `Ctrl+Alt+R` | start / stop recording (saves on stop) |
| `Ctrl+Alt+S` | save the current recording |

Files land in `Documents\depth-recordings\` as `-long.csv` (event stream) and
`-wide.csv` (fixed 100 Hz matrix, one column per key).

## Data format

Long (one row per change):

```
t_s,wall,key,index,mm
0.000000,2026-11-25T20:15:52.487+08:00,A,31,0.31
```

Wide (100 Hz, one column per key, ready for spreadsheets / video):

```
t_s,wall,W,A,S,D
0.000,2026-11-26T21:14:48.485+08:00,0.00,3.50,0.00,0.00
```

## How it works

The keyboard exposes a vendor HID collection (usage page `0xFFC0`) with 21-byte
input reports. Byte 2 is the key matrix index, bytes 4–5 are the depth as
uint16 little endian in 0.01 mm. See [docs/PROTOCOL.md](docs/PROTOCOL.md) for the
full description, observed matrix indexes and the firmware quirks.

**Important limitation:** the firmware streams only one key at a time and zeroes
the previous key when you press another. To keep simultaneously-held keys in the
data, the monitor compares the reports against the OS key state and re-emits the
held keys (`Engine.run_hold`). Without that, a recording shows one key at a time
even though the live view shows several.

## Rapid Trigger simulator (v1.21.0)

The workbench (`/wb`) has an **RT 仿真** tab: it replays a saved recording
through a virtual Rapid Trigger state machine, without touching the keyboard
firmware. It reports the measured release lead against a fixed 1.2 mm
baseline, first-shot stillness, hold-drop / resting-chatter risks, the finger
profile behind those numbers, and a dual-track logic-level rail under the
waveform (grey = baseline, coloured = simulated RT).

* six live controls — actuation, release, re-press, top/bottom dead zone and
  continuous RT — with a 120 ms debounce, mechanical / safe / balanced /
  aggressive presets, and an optional **仅当前选区** switch that scopes the
  simulation to the timeline marker range instead of the whole recording;
* `POST /wb/rt_sim` scores one config against the baseline and returns the
  per-key segments, anomalies, finger profile and hardware caveats;
* `POST /wb/rt_recommend` runs a 30-point grid per key group (A/D, W/S,
  Shift/Ctrl/Space) and returns safe / balanced / pro cards plus a
  copyable parameter summary;
* the **30 s RT calibration** wizard on `/` and `/wb` records three guided
  segments (resting noise → steady hold → strafe + fire) and opens the
  personal recommendation when the countdown ends.

Threshold crossings are linearly interpolated between 100 Hz samples, so edge
timing is sub-frame (<1 ms error). Double-key overlap stays a conservative
lower bound: the firmware streams one key at a time and `run_hold` keeps the
previous key pressed in the OS state.

## Performance notes

`kb-frames.py` caches the static key art per worker and splits the frame range
across processes: ~200-280 fps at 1080p60 on 8 cores, versus ~22 fps for a naive
single-threaded loop. Encoding is the remaining bottleneck and is CPU only —
NVENC cannot encode an alpha channel (it silently falls back to `bgra`), so
ProRes 4444 / PNG stay on the CPU. A PNG sequence renders ~4x faster than ProRes
and Premiere imports it as an image sequence with alpha intact.

## Tests

```bash
python test_pipeline.py
```

Thirty headless user-workflow gate checks, including the ones static reviews asked for:

* firmware switch-zero vs. real release (both orders)
* hold re-emission when the mapping table is empty
* mapping reset clearing `vk_held` / `press_state`
* rendered frames keep RGBA, and 1 worker produces byte-identical output to
  4 workers (spawn on Windows)
* a physical-key state captured under an old mapping cannot suppress a real
  release (mapping generation stamp)
* the press that teaches a new key keeps its own held state, while re-stamping
  one key does not resurrect the others
* a late refresh cannot resurrect a key that a reset already forgot
* a failing mapping save keeps the in-memory table usable
* ffmpeg refusing to start leaves no output file and no segment directory
* a missed key-up edge is repaired by the watchdog instead of leaving the key
  highlighted forever
* `/quit` rejects requests without the per-process token (a random web page
  cannot stop the monitor)
* a failed save keeps the process alive instead of dropping the recording
* the single-instance guard really blocks a second process on the same config
  dir (real processes, not a mock)
* a manual bind keeps its own press valid, and a deferred bind does too
* the idle timer runs the same ordered shutdown as `/quit`
* a failed save answers 409 over real HTTP and leaves the server running
* a foreign `Host` header is refused (DNS rebinding) and `[::1]` still parses
* cross-origin state changes are refused while same-origin keeps working
* the suite asserts its engine points at the temp config dir, and saved
  recordings/logs are isolated there too
* state changes are POST-only: GET answers 405, a foreign `Origin` is refused
  even with a token, and a local script must present the process token
* the HID reader survives `stop()` landing before `ReadFile` is issued
  (tested through an injected pseudo kernel32)
* sample-quality statistics (mean / P95 / P99 / max inter-arrival, anomalies)
  match a synthetic packet train
* the saved manifest records per-file line counts and an integrity flag
* long+wide are committed as one versioned directory plus an atomic
  `latest.json` manifest
* RT state machine: fixed 1.2 mm vs. 0.4/0.2 mm release lead, sub-frame edge
  interpolation (<1 ms), continuous vs. non-continuous re-press, bottom-dead-zone
  hold-drop, resting chatter and finger-profile quantiles all match synthetic
  100 Hz waveforms
* the 30-point grid recommendation runs on a 6,000-frame recording in under
  150 ms and `balanced`/`safe` never come out more aggressive than required
* `/wb/rt_sim` and `/wb/rt_recommend` are POST + origin/token guarded, reject a
  foreign `Host`, invalid JSON (400) and bodies over 1 MB (413), and still pass
  `node --check` for both pages
* the Win32 overlapped timeout path cancels I/O and waits for kernel
  completion, and export output names cannot escape the exports directory
* concurrent export starts collapse to one job, cancellation kills the whole
  child tree, POST bodies/Range/queries are validated, and SSE uses a shared
  snapshot with a stop-aware 4 Hz heartbeat

## Licence

MIT — see [LICENSE](LICENSE).

## Disclaimer

Read-only measurement of your own hardware. It is not a cheat: no memory
access, no driver, no input injection. It does poll `GetAsyncKeyState`, which
some anti-cheat systems look at, so avoid running it alongside a competitive
game.
