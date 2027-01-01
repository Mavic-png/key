# -*- coding: utf-8 -*-
"""test_pipeline.py -- headless regression tests for the whole depth pipeline.

No keyboard and no browser needed: synthetic samples go in, exported files and
rendered frames come out.  Run with Python + Pillow (plus ffmpeg & node for media/JS checks):

    python test_pipeline.py
"""

import csv
import urllib.error
from unittest.mock import patch
import importlib.util
import io
import json
import os
import sys
import tempfile
import threading
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
PASS, FAIL = [], []


def check(name, fn):
    try:
        fn()
        PASS.append(name)
        print("  ok   %s" % name)
    except Exception as exc:
        FAIL.append((name, exc))
        print("  FAIL %s -> %r" % (name, exc))


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# tests must never read or write the real mapping file or toggle physical keyboard
_TEST_HOME = tempfile.mkdtemp(prefix="dl-test-")
os.environ["DEPTH_MONITOR_HOME"] = _TEST_HOME
os.environ["DEPTH_MONITOR_NO_WAKE"] = "1"

dl = load("dl", os.path.join(HERE, "depth-live.py"))

assert os.path.abspath(dl.ENGINE.map_path).startswith(os.path.abspath(_TEST_HOME)), (
    "tests would touch the real mapping file: %s" % dl.ENGINE.map_path)


def make_engine(mapped=5, unmapped=3, samples=120):
    """Engine with a realistic mix: mapped keys, unmapped keys, keys never sampled."""
    e = dl.Engine()
    base = 0x41
    for i in range(mapped):
        e.mapping[31 + i] = base + i          # A, B, C ...
    for i in range(unmapped):
        e.keys[200 + i] = {"vk": None, "mm": 0.0, "count": 0, "speeds": []}
    now = time.perf_counter()
    for k in range(samples):
        idx = 31 + (k % mapped)
        mm = round((k % 12) * 0.3, 2)
        e.on_depth(now + k * 0.01, idx, mm)
        if k % 7 == 0:
            e.on_depth(now + k * 0.01, 200 + (k % unmapped), round((k % 5) * 0.5, 2))
    return e


# ---------------------------------------------------------------- engine / csv

def t_recording_toggle():
    e = make_engine()
    assert len(e.rec) == 0, "should not record by default"
    e.start_recording()
    now = time.perf_counter()
    for k in range(10):
        e.on_depth(now + k * 0.01, 31, 1.0)
    assert len(e.rec) == 10, "recorded %d" % len(e.rec)
    e.stop_recording(save=False)
    assert not e.recording


def t_wide_export_mixed():
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(60):
        e.on_depth(now + k * 0.01, 31, (k % 6) * 0.5)
        if k % 5 == 0:
            e.on_depth(now + k * 0.01, 202, 1.5)     # unmapped index
    chunks = list(e.wide_lines())
    text = "".join(chunks)
    assert text.startswith("# tool=depth-live"), text[:40]
    rows = [r for r in csv.reader(io.StringIO(text)) if r and not r[0].startswith("#")]
    assert rows[0][0] == "t_s", rows[0]
    assert len(rows) > 10, "too few rows: %d" % len(rows)
    for r in rows[1:]:
        float(r[0])                              # timestamps parse


def t_wide_export_keys_without_samples():
    """The 01:37 crash: live keys with zero samples must not break the export."""
    e = dl.Engine()
    for idx in (120, 86, 25, 46):
        e.keys[idx] = {"vk": None, "mm": 0.0, "count": 0, "speeds": []}
    e.recording = True
    now = time.perf_counter()
    for k in range(30):
        e.on_depth(now + k * 0.01, 31, 2.0)
    text = "".join(e.wide_lines())
    rows = [r for r in csv.reader(io.StringIO(text)) if r and not r[0].startswith("#")]
    assert len(rows) > 5
    assert len(rows[0]) == 3, rows[0]            # t_s, wall, only recorded key


def t_hold_without_mapping():
    """Hold writer must use the learned key table, not the (possibly empty) mapping."""
    e = dl.Engine()
    e.mapping.clear()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "count": 0, "speeds": []}
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e.recording = True
    import threading, time as _t
    th = threading.Thread(target=e.run_hold)
    th.daemon = True
    th.start()
    e.vk_held[0x57] = True
    _t.sleep(0.25)
    e.vk_held[0x41] = True
    e.keys[31]["mm"] = 3.0
    _t.sleep(0.25)
    e.recording = False
    assert e.hold_n > 0, "hold writer emitted nothing"
    text = "".join(e.wide_lines())
    import csv as _csv
    rows = [r for r in _csv.reader(io.StringIO(text)) if r and not r[0].startswith("#")]
    hdr = rows[0]
    w, a = hdr.index("W"), hdr.index("A")
    multi = sum(1 for r in rows[1:] if float(r[w]) > 0.05 and float(r[a]) > 0.05)
    assert multi > 0, "held key not preserved: %d" % multi


def t_firmware_zero_while_held():
    """A zero report while the OS still sees the key down is a firmware switch."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e.vk_held[0x41] = True
    e.on_depth(1.0, 31, 2.5)
    e.on_depth(1.1, 31, 0.0)
    assert e.keys[31]["mm"] == 2.5, e.keys[31]["mm"]


def t_physical_release_zeroes():
    """Once the OS reports the key up, the zero is a real release."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e.vk_held[0x41] = True
    e.on_depth(1.0, 31, 2.5)
    e.vk_held.pop(0x41, None)
    e.on_depth(1.1, 31, 0.0)
    assert e.keys[31]["mm"] == 0.0, e.keys[31]["mm"]


def t_learning_key_keeps_state():
    """The press that triggers learning must not invalidate its own state."""
    e = dl.Engine()
    e.keys[31] = {"vk": None, "mm": 2.5, "count": 0, "speeds": []}
    e.mark_key(0x41, True, 1.0)
    # _key_transition learnt the key -> generation bumped
    e.mapping[31] = 0x41
    e.keys[31]["vk"] = 0x41
    e.bump_mapping()
    e.refresh_key_state(0x41, True, 1.0)      # the fix under test
    e.on_depth(1.05, 31, 0.0)                 # firmware switch-zero
    assert e.keys[31]["mm"] == 2.5, "learning press lost its held state"


def t_refresh_does_not_resurrect_others():
    """Re-stamping one key must not make a released key look pressed."""
    e = dl.Engine()
    for idx, vk in ((31, 0x41), (33, 0x44)):
        e.keys[idx] = {"vk": vk, "mm": 1.0, "count": 0, "speeds": []}
    e.mark_key(0x41, True, 1.0)            # A held
    e.mark_key(0x44, False, 1.0)           # D released
    e.bump_mapping()
    e.refresh_key_state(0x41, True, 1.0)
    assert e.os_key_down(0x41), "held key stays held"
    assert not e.os_key_down(0x44), "released key must not be resurrected"


def t_learning_keeps_held_state():
    """Learning a new key must not invalidate a key that is still held.

    This is the regression that silently disabled multi-key recording: every
    learn bumped the generation and wiped the held state, so run_hold emitted
    nothing for the key you were still holding.
    """
    e = dl.Engine()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "count": 0, "speeds": []}
    e.mark_key(0x57, True, 1.0)
    assert e.os_key_down(0x57)
    e.keys[31] = {"vk": None, "mm": 2.0, "count": 0, "speeds": []}
    e.mapping[31] = 0x41
    e.bump_mapping()                       # what learning/binding does
    assert e.os_key_down(0x57), "held key must survive a learn"


def t_reset_still_invalidates():
    """An explicit reset must still drop the physical state."""
    e = dl.Engine()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "count": 0, "speeds": []}
    e.mark_key(0x57, True, 1.0)
    e.reset_mapping()
    assert not e.os_key_down(0x57)


def t_hold_writer_survives_learning():
    """run_hold must keep emitting for a held key after another key is learnt."""
    import threading, time as _t
    e = dl.Engine()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "count": 0, "speeds": []}
    e.mark_key(0x57, True, 1.0)
    e.recording = True
    th = threading.Thread(target=e.run_hold)
    th.daemon = True
    th.start()
    _t.sleep(0.12)
    before = e.hold_n
    e.keys[31] = {"vk": None, "mm": 2.0, "count": 0, "speeds": []}
    e.mapping[31] = 0x41
    e.bump_mapping()                        # learn while W is still held
    _t.sleep(0.2)
    e.recording = False
    assert e.hold_n > before, "hold writer stopped emitting after a learn"


def t_stale_state_after_mapping_change():
    """Learning a key must not turn a held key into a released one (v1.10.2),
    while a genuinely released key stays released."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e.on_depth(1.0, 31, 2.5)
    e.vk_held[0x41] = True
    e.bump_mapping()                       # mapping change while still held
    assert e.os_key_down(0x41), "held key must survive a mapping change"
    e.vk_held.pop(0x41, None)              # real release
    e.bump_mapping()
    assert not e.os_key_down(0x41), "released key must stay released"


def t_suppressed_counter():
    """Switch-zero suppressed while held counts as a diagnostic, not a sample."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e.vk_held[0x41] = True
    e.key_state[0x41] = {"gen": e.mapping_gen, "ts": 1.0}
    e.on_depth(1.0, 31, 2.5)
    before = e.suppressed
    e.on_depth(1.05, 31, 0.0)
    assert e.suppressed == before + 1
    assert e.keys[31]["mm"] == 2.5


def t_reset_mapping_clears_state():
    import tempfile
    e = dl.Engine()
    e.map_path = os.path.join(tempfile.mkdtemp(), "map.json")
    e.mapping[31] = 0x41
    e.keys[31] = {"vk": 0x41, "mm": 2.0, "count": 3, "speeds": []}
    e.vk_held[0x41] = True
    e.press_state[31] = {"peak": 2.0}
    e.pending_bind = True
    e.reset_mapping()
    assert not e.mapping, e.mapping
    assert not e.vk_held, e.vk_held
    assert not e.press_state, e.press_state
    assert e.keys[31]["vk"] is None and e.keys[31]["mm"] == 0.0
    assert not e.pending_bind


def _render_cli(csv_path, out_dir, jobs):
    import subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    return subprocess.run([sys.executable, os.path.join(here, "kb-frames.py"), csv_path,
                           "--png-only", "--jobs", str(jobs), "--fps", "30",
                           "--size", "320x240", "--keys", "W", "A", "S", "D", "LAlt", "Space",
                           "-o", out_dir], capture_output=True, text=True, errors="replace")


def t_render_alpha_and_multiprocess_match():
    """Rendering must keep RGBA, and 1 worker must equal N workers byte for byte."""
    import filecmp, glob, shutil, tempfile
    here = os.path.dirname(os.path.abspath(__file__))
    tmp = tempfile.mkdtemp()
    csv_path = os.path.join(tmp, "t.csv")
    with io.open(csv_path, "w", encoding="utf-8") as f:
        f.write("# t_s,wall,W,A\n")
        f.write("t_s,wall,W,A\n")
        for i in range(30):
            t = i / 30.0
            f.write("%.3f,2026-01-01T00:00:00,%.2f,%.2f\n"
                    % (t, 3.5 if t > 0.3 else 0.0, 2.0 if t > 0.5 else 0.0))
    single = os.path.join(tmp, "single")
    multi = os.path.join(tmp, "multi")
    r1 = _render_cli(csv_path, single, 1)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    r2 = _render_cli(csv_path, multi, 4)
    assert r2.returncode == 0, r2.stdout + r2.stderr

    from PIL import Image
    frames = sorted(glob.glob(os.path.join(single, "*.png")))
    assert len(frames) == 31, len(frames)
    img = Image.open(frames[20])
    assert img.mode == "RGBA", img.mode
    alpha_min, alpha_max = img.getchannel("A").getextrema()
    assert alpha_min == 0 and alpha_max > 200, (alpha_min, alpha_max)

    for f in frames:
        mate = os.path.join(multi, os.path.basename(f))
        assert os.path.exists(mate), mate
        assert filecmp.cmp(f, mate, shallow=False), "frame mismatch: " + f
    shutil.rmtree(tmp, ignore_errors=True)


def t_learning_never_steals_bound():
    """Pressing a new key while another is held must not rebind the held index."""
    e = dl.Engine()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "t_last": 0.0, "count": 0, "speeds": []}
    e.keys[31] = {"vk": None, "mm": 0.0, "t_last": 0.0, "count": 0, "speeds": []}
    e.samples.append((1.0, 18, 3.5))
    cand = e.learn_candidate(1.0)
    assert cand != 18, "held key must not be a learning candidate"


def t_deferred_learning():
    """The OS edge arrives before the analog report: bind when the report lands."""
    e = dl.Engine()
    e.keys[18] = {"vk": 0x57, "mm": 3.5, "t_last": 0.0, "count": 0, "speeds": []}
    e.keys[31] = {"vk": None, "mm": 0.0, "t_last": 0.0, "count": 0, "speeds": []}
    e.apply_key_state(0x53, True, 1.0)          # S pressed, no report yet
    assert e.pending_learn is not None, "should wait for the analog report"
    e.on_depth(1.02, 31, 0.8)                   # report for index 31 arrives
    assert e.mapping.get(31) == 0x53, e.mapping
    assert e.keys[18]["vk"] == 0x57, "held key must keep its binding"
    assert e.pending_learn is None


def t_missed_keyup_edge():
    """A missed key-up edge must not leave the key stuck in the held set."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 2.0, "count": 0, "speeds": []}
    e.mark_key(0x41, True, 1.0)
    assert 0x41 in e.vk_held
    e.apply_key_state(0x41, False, 1.1)      # what the watchdog calls
    assert 0x41 not in e.vk_held, "key stuck as held"
    assert e.keys[31]["mm"] == 0.0, e.keys[31]["mm"]


def t_refresh_blocked_after_reset():
    """A late refresh must not resurrect a key the reset has just forgotten."""
    e = dl.Engine()
    e.keys[31] = {"vk": 0x41, "mm": 2.0, "count": 0, "speeds": []}
    e.mapping[31] = 0x41
    assert e.key_known(0x41)
    e.mark_key(0x41, True, 1.0)
    e.bump_mapping()
    e.reset_mapping()
    assert not e.key_known(0x41), "reset must drop the mapping"
    assert not e.os_key_down(0x41)


def t_save_mapping_failure_keeps_memory():
    """When the file cannot be written the in-memory table must stay usable."""
    e = dl.Engine()
    e.mapping[31] = 0x41
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    e._map_paths = lambda: [os.path.join("Z:\\definitely\\not\\here", "map.json")]
    saved = e._save_mapping()
    assert saved is False, saved
    assert e.mapping == {31: 0x41}
    assert e.keys[31]["vk"] == 0x41


def t_ffmpeg_start_failure():
    """encode_segments must clean up and return 5 when ffmpeg cannot start."""
    import shutil, tempfile
    kf = load("kf", os.path.join(os.path.dirname(os.path.abspath(__file__)), "kb-frames.py"))
    tmp = tempfile.mkdtemp()
    frames = os.path.join(tmp, "frames")
    os.makedirs(frames)
    with open(os.path.join(frames, "frame_00000.png"), "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n")
    old_ff = kf.FFMPEG
    kf.FFMPEG = os.path.join(tmp, "no-such-ffmpeg.exe")
    try:
        rc = kf.encode_segments(frames, os.path.join(tmp, "out.mov"), 30, 1, 2)
    finally:
        kf.FFMPEG = old_ff
    assert rc == 5, rc
    assert not os.path.exists(os.path.join(tmp, "out.mov"))
    assert not os.path.exists(frames + "-seg")
    shutil.rmtree(tmp, ignore_errors=True)


def t_long_export():
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(40):
        e.on_depth(now + k * 0.01, 31, (k % 4) * 0.8)
    text = "".join(e.long_lines())
    rows = [r for r in csv.reader(io.StringIO(text)) if r and not r[0].startswith("#")]
    assert rows[0][:2] == ["t_s", "wall"], rows[0]
    assert len(rows) == 41, len(rows)


def t_empty_exports():
    e = dl.Engine()
    wide = "".join(e.wide_lines())
    long = "".join(e.long_lines())
    assert "nothing recorded" in wide or "t_s" in wide
    assert "t_s" in long


def t_sample_quality():
    """Gap statistics must reflect real inter-arrival times and anomalies."""
    e = dl.Engine()
    t = 0.0
    for k in range(100):
        t += 0.06 if k in (30, 70) else 0.01
        e.on_depth(t, 31, 1.0)
    q = e.sample_quality()
    assert q["n"] == 99, q["n"]
    assert 10.0 <= q["mean_ms"] <= 12.0, q["mean_ms"]
    assert q["max_ms"] >= 55, q["max_ms"]
    assert q["anomalies"] == 2, q["anomalies"]
    assert q["dropouts"] == 0, q["dropouts"]


def t_manifest_integrity():
    """The manifest must record line counts and a validity flag."""
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(50):
        e.on_depth(now + k * 0.01, 31, (k % 5) * 0.6)
    path = e.save_recording()
    assert path
    base = dl.recordings_dir()
    with io.open(os.path.join(base, "latest.json"), encoding="utf-8") as f:
        manifest = json.load(f)
    integ = manifest.get("integrity")
    assert integ and integ["ok"] is True, integ
    assert integ["long"]["lines"] > 5 and integ["wide"]["lines"] > 5, integ


def t_save_is_isolated_and_manifested():
    """Saved recordings go under the temp home and are committed by a manifest."""
    base = dl.recordings_dir()
    assert base.startswith(dl.data_home()), (base, dl.data_home())
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(40):
        e.on_depth(now + k * 0.01, 31, (k % 5) * 0.6)
    path = e.save_recording()
    assert path and path.startswith(base), path
    manifest_path = os.path.join(base, "latest.json")
    assert os.path.exists(manifest_path), manifest_path
    with io.open(manifest_path, encoding="utf-8") as f:
        manifest = json.load(f)
    for key in ("long", "wide"):
        full = os.path.join(base, manifest[key])
        assert os.path.exists(full), full
        assert os.path.getsize(full) > 0


def t_save_recording():
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(50):
        e.on_depth(now + k * 0.01, 31, (k % 5) * 0.7)
    e.recording = False
    path = e.save_recording()
    assert path and os.path.exists(path), path
    rows = list(csv.reader(open(path, encoding="utf-8-sig")))
    rows = [r for r in rows if r and not r[0].startswith("#")]
    assert len(rows) > 5
    assert e.notice, "notice not set"
    os.remove(path)
    long_path = path.replace("-wide", "-long")
    if os.path.exists(long_path):
        os.remove(long_path)


# ---------------------------------------------------------------- http layer

def start_server():
    from http.server import ThreadingHTTPServer
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dl.Handler)
    t = threading.Thread(target=srv.serve_forever)
    t.daemon = True
    t.start()
    return srv, srv.server_address[1]


def fetch(port, path, method="GET", token=None, origin=None):
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), method=method)
    if token:
        req.add_header("X-Depth-Token", token)
    if origin:
        req.add_header("Origin", origin)
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, r.read()


def api(port, path):
    """What the page does for every state change."""
    return fetch(port, path, method="POST", token=dl.ENGINE.token,
                 origin="http://127.0.0.1:%d" % port)


def t_http_endpoints():
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        status, body = fetch(port, "/")
        assert status == 200 and b"<html" in body.lower()
        status, body = fetch(port, "/snapshot")
        snap = json.loads(body.decode("utf-8"))
        assert "rec_n" in snap and "rate" in snap
        status, body = api(port, "/rec/start")
        e = dl.ENGINE
        now = time.perf_counter()
        for k in range(60):
            e.on_depth(now + k * 0.01, 31, (k % 6) * 0.5)
        status, body = api(port, "/rec/stop")
        assert status == 200
        for ep in ("/export/wide", "/export/long"):
            status, body = fetch(port, ep)
            assert status == 200, (ep, status)
            text = body.decode("utf-8-sig")
            assert "t_s" in text, "%s has no header: %r" % (ep, text[:60])
            assert text.count("\ufeff") <= 1, "%s has repeated BOM" % ep
            assert len(text.splitlines()) > 3, "%s too short" % ep
        status, body = api(port, "/bind?key=W")
        assert status == 200
        status, body = api(port, "/resetmap")
        assert status == 200
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- render layer

def t_quit_requires_token():
    """A random page must not be able to stop the monitor with GET /quit."""
    import urllib.error
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        token = dl.ENGINE.token
        code = None
        try:
            fetch(port, "/quit", method="POST")
        except urllib.error.HTTPError as exc:
            code = exc.code
        assert code == 403, "expected 403 without token, got %r" % (code,)
        assert srv.fileno() >= 0, "server must still be up after a rejected quit"
        status, body = fetch(port, "/quit", method="POST", token=token)
        assert status == 200, status
    finally:
        srv.shutdown()


def t_quit_blocked_when_save_fails():
    """A failed save must keep the process alive instead of dropping data."""
    e = dl.Engine()
    e.recording = True
    e.rec.append((0.0, 31, 1.0))
    e.save_recording = lambda: None          # simulate a disk error
    assert e.request_quit(None) is False
    assert "\u5931\u8d25" in e.notice, e.notice     # "failed"
    assert not e.stop_io.is_set(), "must not stop the HID reader"


def t_sse_keeps_idle_alive():
    """An open /events stream must keep the server alive past the idle timeout."""
    import threading, time, urllib.request
    dl.ENGINE = make_engine()
    srv, port = start_server()
    idle = threading.Thread(target=dl.ENGINE.run_idle_exit, args=(2, srv), daemon=True)
    idle.start()
    resp = urllib.request.urlopen("http://127.0.0.1:%d/events" % port, timeout=10)
    try:
        got = 0
        deadline = time.time() + 6
        while got < 4 and time.time() < deadline:
            if resp.readline().startswith(b"data:"):
                got += 1
        assert got >= 3, "expected SSE frames, got %d" % got
        time.sleep(3.2)                      # longer than the idle timeout
        stamp = dl.ENGINE.last_client
        assert time.time() - stamp < 1.5, "last_client not refreshed by SSE"
        # the server must still answer while the stream is open
        fetch(port, "/snapshot")
    finally:
        resp.close()
        srv.shutdown()


def t_manual_bind_refreshes_state():
    """The press that performs a manual bind must stay valid afterwards."""
    e = dl.Engine()
    e.keys[31] = {"vk": None, "mm": 2.5, "t_last": 1.0, "count": 0, "speeds": []}
    e.samples.append((1.0, 31, 2.5))
    e.pending_label = "A"
    e.mark_key(0x41, True, 1.0)             # what apply_key_state does first
    bumped = e._key_transition(0x41, True, 1.0)
    assert bumped is True, "manual bind must report that it bumped the mapping"
    if e.key_known(0x41):
        e.refresh_key_state(0x41, True, 1.0)
    assert e.os_key_down(0x41), "the binding press must not be treated as stale"


def t_deferred_bind_refreshes_state():
    """bind_index() bumps the mapping too, so it must refresh its own key."""
    e = dl.Engine()
    e.keys[31] = {"vk": None, "mm": 0.0, "t_last": 0.0, "count": 0, "speeds": []}
    e.pending_learn = (0x53, 2.0)
    e.on_depth(1.0, 31, 0.9)                # report arrives -> deferred bind
    assert e.mapping.get(31) == 0x53
    assert e.os_key_down(0x53), "deferred binding must leave the key held"


def t_idle_exit_uses_full_shutdown():
    """The idle timer must run the same ordered shutdown as /quit."""
    import threading, time
    dl.ENGINE = make_engine()
    srv, port = start_server()
    dl.ENGINE.last_client = time.time() - 10
    dl.ENGINE.run_idle_exit(1, srv)
    assert dl.ENGINE.stop_io.is_set(), "idle exit must stop the HID reader"
    try:
        srv.fileno()
        raise AssertionError("server should be closed")
    except Exception:
        pass


def t_quit_http_409_when_save_fails():
    """A real /quit request must return 409 and keep the server alive."""
    dl.ENGINE = make_engine()
    dl.ENGINE.recording = True
    dl.ENGINE.rec.append((0.0, 31, 1.0))
    dl.ENGINE.save_recording = lambda: None
    srv, port = start_server()
    try:
        code = None
        try:
            fetch(port, "/quit", method="POST", token=dl.ENGINE.token)
        except urllib.error.HTTPError as exc:
            code = exc.code
        assert code == 409, "expected 409 on save failure, got %r" % (code,)
        fetch(port, "/snapshot")            # still serving
        assert not dl.ENGINE.stop_io.is_set(), "must not stop I/O when save failed"
    finally:
        srv.shutdown()


def t_rejects_foreign_host():
    """DNS-rebinding style requests with a foreign Host must be refused."""
    import http.client
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/snapshot", headers={"Host": "evil.example.com"})
        resp = conn.getresponse()
        assert resp.status == 403, resp.status
        conn.close()
    finally:
        srv.shutdown()


def t_ipv6_host_allowed():
    """Host: [::1] must parse correctly (rsplit broke it before)."""
    import http.client
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("GET", "/snapshot", headers={"Host": "[::1]:%d" % port})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 200, "IPv6 loopback host rejected: %d" % resp.status
        conn.close()
    finally:
        srv.shutdown()


def t_cross_origin_state_change_rejected():
    """A page on another origin must not be able to reset the mapping."""
    import http.client
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/resetmap", headers={"Origin": "http://evil.example.com"},
                     body=b"")
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 403, resp.status
        conn.close()
        # a same-origin request still works
        api(port, "/resetmap")
    finally:
        srv.shutdown()


def t_foreign_origin_beats_token():
    """A foreign Origin is refused even if the request carries the token."""
    import urllib.error
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        code = None
        try:
            fetch(port, "/resetmap", method="POST", token=dl.ENGINE.token,
                  origin="http://evil.example.com")
        except urllib.error.HTTPError as exc:
            code = exc.code
        assert code == 403, "foreign origin must win over a token, got %r" % (code,)
    finally:
        srv.shutdown()


def t_state_rejects_get():
    """A cross-site <img>/<a> can only issue GET, so GET must not change state."""
    import urllib.error
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        code = None
        try:
            fetch(port, "/resetmap", token=dl.ENGINE.token)
        except urllib.error.HTTPError as exc:
            code = exc.code
        assert code == 405, "expected 405 for GET /resetmap, got %r" % (code,)
    finally:
        srv.shutdown()


def t_single_instance_guard():
    """Second instance on the same config dir must exit; another dir must start."""
    import subprocess, tempfile, time

    def up(port):
        import urllib.request
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/snapshot" % port, timeout=1).read()
            return True
        except Exception:
            return False

    here = os.path.dirname(os.path.abspath(__file__))
    script = os.path.join(here, "depth-live.py")
    home1, home2 = tempfile.mkdtemp(), tempfile.mkdtemp()

    def launch(home, port):
        env = dict(os.environ, DEPTH_MONITOR_HOME=home)
        return subprocess.Popen([sys.executable, script, "--no-browser",
                                 "--port", str(port), "--idle-exit", "0"],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                text=True)

    p1 = launch(home1, 8899)
    p3 = None
    try:
        deadline = time.time() + 20
        while time.time() < deadline and not up(8899):
            time.sleep(0.2)
        assert up(8899), "first instance did not come up"

        p2 = launch(home1, 8898)
        try:
            out, err = p2.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            p2.kill()
            raise AssertionError("second instance kept running: the guard is dead")
        assert p2.returncode == 0, (p2.returncode, out, err)
        assert "another monitor is already running" in (out or ""), out

        p3 = launch(home2, 8897)
        deadline = time.time() + 20
        while time.time() < deadline and not up(8897):
            time.sleep(0.2)
        assert up(8897), "a different config dir must be allowed to run"
    finally:
        for proc in (p1, p3):
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(5)
                except Exception:
                    proc.kill()


class FakeHidApi(object):
    """Minimal kernel32 stand-in: ReadFile blocks until a cancel arrives."""

    def __init__(self):
        self.read_calls = 0
        self.cancels = 0
        self.closed = 0
        self.blocked = threading.Event()
        self.release = threading.Event()

    def CreateFileW(self, *a):
        return 1234

    def ReadFile(self, h, buf, n, byref_n, overlapped):
        self.read_calls += 1
        self.blocked.set()
        self.release.wait(2.0)          # stands in for a blocking kernel call
        return False                    # -> caller reads the error code

    def CancelIoEx(self, h, ov):
        self.cancels += 1
        self.release.set()

    def CloseHandle(self, h):
        self.closed += 1

    def get_last_error(self):
        return 995                       # ERROR_OPERATION_ABORTED


def t_reader_cancel_window():
    """stop() must also cover 'cancel arrived before ReadFile was issued'."""
    hp = load("hp", os.path.join(HERE, "hid-probe.py"))
    api = FakeHidApi()
    sink = []
    r = hp.Reader(0, "fake", 21, sink, api=api)
    r.start()
    assert api.blocked.wait(3.0), "reader never reached ReadFile"
    stopped = r.stop(wait=2.0)
    r.join(3.0)
    assert stopped or not r.is_alive(), "reader did not stop"
    assert api.closed == 1, "handle must be closed exactly once"
    assert not r.is_alive()


def t_reader_stop_before_io():
    """A stop that lands before the loop starts must not call ReadFile."""
    hp = load("hp", os.path.join(HERE, "hid-probe.py"))
    api = FakeHidApi()
    r = hp.Reader(0, "fake", 21, [], api=api)
    r.stop_event.set()                  # stop() before start()
    r.start()
    r.join(3.0)
    assert api.read_calls == 0, "no read should be issued after an early stop"
    assert api.closed == 1


def t_wb_info_and_series():
    """The workbench reads the latest manifest and returns per-key tracks."""
    base = dl.recordings_dir()
    stamp = "20260101-000000"
    vdir = os.path.join(base, stamp)
    os.makedirs(vdir, exist_ok=True)
    wide = os.path.join(vdir, "wide.csv")
    with io.open(wide, "w", encoding="utf-8") as f:
        f.write("# test\nt_s,wall,W,A\n")
        for i in range(50):
            f.write("%.2f,2026-01-01T00:00:00,%.2f,%.2f\n"
                    % (i * 0.01, 3.5 if 10 <= i < 30 else 0.0, 2.0 if 20 <= i < 40 else 0.0))
    with io.open(os.path.join(base, "latest.json"), "w", encoding="utf-8") as f:
        json.dump({"stamp": stamp, "wide": stamp + "/wide.csv",
                   "long": stamp + "/long.csv", "samples": 50}, f)
    e = dl.Engine()
    info = e.wb_info()
    assert info["ok"] and info["keys"] == ["W", "A"], info
    assert abs(info["duration"] - 0.49) < 0.02, info["duration"]
    ser = e.wb_series()
    assert ser["ok"] and ser["keys"] == ["W", "A"], ser
    assert len(ser["t"]) == len(ser["v"]["W"])
    peak = max(ser["v"]["W"])
    assert 3.0 <= peak <= 3.5, peak


def t_frames_from_wide():
    try:
        kf = load("kf", os.path.join(HERE, "kb-frames.py"))
    except Exception as exc:
        raise AssertionError("kb-frames import failed: %r" % (exc,))
    e = make_engine()
    e.recording = True
    now = time.perf_counter()
    for k in range(80):
        e.on_depth(now + k * 0.01, 31, (k % 9) * 0.4)
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "wide.csv")
    with io.open(path, "w", encoding="utf-8") as f:
        for chunk in e.wide_lines():
            f.write(chunk)
    series, dur = kf.load_csv(path)
    assert series and dur > 0, (series, dur)
    kf_slots = [s for s in kf.LAYOUTS["wasd"] if s[0] in ("A", "B", "C", "D", "W")]
    assert kf_slots


def t_sync_mouse_record_and_wb_replay():
    """Synced keyboard + mouse recording persists mouse.csv and aligns in /wb/series."""
    e = make_engine()
    e.mouse_span = 10000
    e.start_recording()
    t0 = time.perf_counter()
    for i in range(40):
        ti = t0 + i * 0.02
        e.on_depth(ti, 31, 3.0 if 10 <= i < 25 else 0.0)
        btns = {"l": True} if 15 <= i < 22 else {"l": False}
        dx = 180 if i < 20 else -90
        dy = 40 if i < 20 else -30
        e.on_mouse(dx, dy, btns=btns, wheel=(1 if i == 12 else 0), t=ti)
    out = e.save_recording()
    assert out and os.path.isfile(out), out
    vdir = os.path.dirname(out)
    stamp = os.path.basename(vdir)
    mouse_csv = os.path.join(vdir, "mouse.csv")
    assert os.path.isfile(mouse_csv), mouse_csv
    with io.open(os.path.join(dl.recordings_dir(), "latest.json"), "r", encoding="utf-8") as f:
        man = json.load(f)
    assert man.get("mouse") == stamp + "/mouse.csv", man

    info = e.wb_info(stamp)
    assert info["ok"] and info.get("has_mouse") is True, info
    ser = e.wb_series(step=0.02, stamp=stamp)
    assert ser["ok"] and ser.get("mouse"), ser
    m = ser["mouse"]
    assert len(m["x"]) == len(ser["t"]) and len(m["b"]) == len(ser["t"])
    assert max(abs(v) for v in m["x"]) > 0.05, "mouse motion not integrated"
    assert any((b & 1) for b in m["b"]), "LMB clicks not preserved"
    assert any(w > 0 for w in m["w"]), "wheel event not preserved"

    # Legacy recording without mouse.csv stays backwards-compatible
    os.remove(mouse_csv)
    info2 = e.wb_info(stamp)
    assert info2["ok"] and info2.get("has_mouse") is False, info2
    ser2 = e.wb_series(step=0.02, stamp=stamp)
    assert ser2["ok"] and ser2.get("mouse") is None, ser2


def t_autosave_preserves_inflight_events():
    """New keyboard/mouse events arriving during autosave must never be wiped."""
    e = make_engine()
    e.start_recording()
    t0 = time.perf_counter()
    for i in range(25):
        e.on_depth(t0 + i * 0.01, 31, 2.0)
        e.on_mouse(10, 0, t=t0 + i * 0.01)
    orig_save = e.save_recording

    def hooked_save(rec_rows=None, mouse_rows=None):
        # Simulate live input arriving while disk I/O is in progress
        e.on_depth(t0 + 1.0, 31, 3.3)
        e.on_mouse(77, -33, btns={"l": True}, t=t0 + 1.0)
        return orig_save(rec_rows=rec_rows, mouse_rows=mouse_rows)

    e.save_recording = hooked_save
    saved = e.autosave_step(min_samples=20)
    assert saved and os.path.isfile(saved), saved
    assert len(e.rec) == 1 and e.rec[0][2] == 3.3, e.rec
    assert len(e.rec_mouse) == 1 and e.rec_mouse[0][1] == 77, e.rec_mouse


def t_autosave_failure_restores_buffers():
    """If autosave fails on disk error, segment + new events must all be preserved."""
    e = make_engine()
    e.start_recording()
    t0 = time.perf_counter()
    for i in range(25):
        e.on_depth(t0 + i * 0.01, 31, 1.5)
        e.on_mouse(5, 0, t=t0 + i * 0.01)

    def failing_save(rec_rows=None, mouse_rows=None):
        e.on_depth(t0 + 2.0, 31, 3.1)
        e.on_mouse(99, 0, t=t0 + 2.0)
        return None

    e.save_recording = failing_save
    assert e.autosave_step(min_samples=20) is None
    assert len(e.rec) == 26 and e.rec[0][2] == 1.5 and e.rec[-1][2] == 3.1
    assert len(e.rec_mouse) == 26 and e.rec_mouse[0][1] == 5 and e.rec_mouse[-1][1] == 99


def t_rapid_click_and_wheel_preserved():
    """Sub-10ms clicks and multiple wheel ticks inside one sampling bucket must survive."""
    e = make_engine()
    e.start_recording()
    t0 = time.perf_counter()
    for i in range(10):
        e.on_depth(t0 + i * 0.02, 31, 2.0 if i == 2 else 0.0)
    # 5ms rapid LMB click entirely between 0.020s and 0.040s samples
    e.on_mouse(0, 0, btns={"l": True}, t=t0 + 0.024)
    e.on_mouse(0, 0, btns={"l": False}, t=t0 + 0.029)
    # 3 rapid wheel-up ticks inside one 10ms wide.csv bucket (0.060s..0.070s)
    e.on_mouse(0, 0, wheel=1, t=t0 + 0.062)
    e.on_mouse(0, 0, wheel=1, t=t0 + 0.065)
    e.on_mouse(0, 0, wheel=1, t=t0 + 0.068)
    out = e.save_recording()
    assert out
    stamp = os.path.basename(os.path.dirname(out))
    ser = e.wb_series(step=0.02, stamp=stamp)
    m = ser["mouse"]
    assert m and m["clicks"], m
    c0 = m["clicks"][0]
    assert abs(c0[0] - 0.024) < 0.002 and c0[1] == 1 and abs(c0[2] - 5.0) < 1.0, c0
    assert any((b & 1) for b in m["b"]), "rapid click missing from bucket mask"
    assert sum(m["w"]) == 3 and max(m["w"]) == 3, m["w"]
    assert len(m["wheels"]) == 3, m["wheels"]


def t_mouse_memory_cap_and_mouse_only_and_integrity():
    """Memory cap bounds rec_mouse, mouse-only recordings replay, and bad mouse.csv fails."""
    e = make_engine()
    e.max_rec_mouse = 200
    e.start_recording()
    t0 = time.perf_counter()
    for i in range(600):
        e.on_mouse(4, 1, btns={"l": (i == 550)}, t=t0 + i * 0.002)
    assert len(e.rec_mouse) <= 200 and e.mouse_rec_dropped > 0, (len(e.rec_mouse), e.mouse_rec_dropped)
    assert "\u4e0a\u9650" in e.notice, e.notice

    # Mouse-only recording (zero keyboard events) saves and replays cleanly
    out = e.save_recording()
    assert out and os.path.isfile(out), out
    stamp = os.path.basename(os.path.dirname(out))
    info = e.wb_info(stamp)
    assert info["ok"] and info["has_mouse"] is True and info["keys"] == [], info
    assert info["mouse_dropped"] == e.mouse_rec_dropped > 0
    ser = e.wb_series(step=0.02, stamp=stamp)
    assert ser["ok"] and ser["keys"] == [] and ser["mouse"] and len(ser["t"]) > 5, ser

    # Corrupt mouse.csv write must fail integrity and NOT commit latest.json
    latest_p = os.path.join(dl.recordings_dir(), "latest.json")
    before = open(latest_p, encoding="utf-8").read()
    e.mouse_lines = lambda t0=None, rows=None: iter(["# truncated only\n"])
    assert e.save_recording() is None
    assert open(latest_p, encoding="utf-8").read() == before


def t_rt_release_preserves_true_travel():
    """RT OS Key-Up while magnet is still at 3.25mm must NOT inject an artificial 0.0."""
    e = make_engine()
    e.start_recording()
    e.on_depth(1.000, 31, 3.50)
    e.apply_key_state(0x41, True, 1.000)
    e.on_depth(1.010, 31, 3.50)
    # RT fires OS Key-Up at 1.015s while physical magnet is only slightly lifted
    e.apply_key_state(0x41, False, 1.015)
    assert e.keys[31]["mm"] == 3.50, "RT key-up wrongly slammed mm to %r" % e.keys[31]["mm"]
    assert all(r[2] > 0.0 for r in e.rec), "artificial 0.0 injected into recording: %r" % e.rec
    assert e.press_state[31] and e.press_state[31]["up"] == 3.50, e.press_state[31]
    # Hardware continues streaming real rebound travel every 10ms
    for i, mm in enumerate((3.25, 2.80, 2.41, 1.49, 0.35), start=1):
        t = 1.015 + i * 0.010
        e.on_depth(t, 31, mm)
        e.sweep_silent_released(t + 0.004)
        assert e.keys[31]["mm"] == mm, (mm, e.keys[31]["mm"])
    # Hardware finally sends physical 0.00 mm
    e.on_depth(1.080, 31, 0.0)
    assert e.keys[31]["mm"] == 0.0
    assert e.last_press and e.last_press["peak"] == 3.50


def t_socd_hold_and_silent_fallback():
    """SOCD OS Key-Up keeps true depth while HID streams, and zeroes after 120ms silence."""
    e = make_engine()
    e.on_depth(2.000, 31, 3.50)
    e.apply_key_state(0x41, True, 2.000)
    # SOCD triggers A Key-Up while finger keeps holding A at 3.50mm
    e.apply_key_state(0x41, False, 2.010)
    for i in range(1, 20):
        t = 2.010 + i * 0.010
        e.on_depth(t, 31, 3.50)
        e.sweep_silent_released(t + 0.005)
        assert e.keys[31]["mm"] == 3.50
    # Once HID stream goes silent for >120ms while OS-up, fallback zeroes cleanly
    e.sweep_silent_released(2.010 + 0.20 + 0.15)
    assert e.keys[31]["mm"] == 0.0, e.keys[31]["mm"]


def t_wb_fps_analysis():
    """/wb/analysis detects bad overlaps, clean gaps, moving shots, key std & mouse heatmap."""
    base = dl.recordings_dir()
    stamp = "20261128-075900"
    vdir = os.path.join(base, stamp)
    os.makedirs(vdir, exist_ok=True)
    wide = os.path.join(vdir, "wide.csv")
    mouse_p = os.path.join(vdir, "mouse.csv")
    # 2.00s at 100Hz:
    # - 0.10..0.46 A=3.5; 0.40..0.75 D=3.2 => 60ms bad overlap A->D at 0.40..0.46
    # - 0.78..1.10 A=3.0 => 20ms clean gap D->A at 0.76..0.78
    with io.open(wide, "w", encoding="utf-8") as f:
        f.write("# test\nt_s,wall,A,D\n")
        for i in range(201):
            t = i * 0.01
            a = 3.5 if 0.10 <= t <= 0.46 else (3.0 if 0.78 <= t <= 1.10 else 0.0)
            d = 3.2 if 0.40 <= t <= 0.75 else 0.0
            f.write("%.3f,2026-11-28T07:59:00,%.2f,%.2f\n" % (t, a, d))
    with io.open(mouse_p, "w", encoding="utf-8") as f:
        f.write("# tool=depth-live  mouse_span=10000\nt_s,dx,dy,btn,wheel\n")
        # Shot 1 at 0.55s while D=3.2 (moving shot)
        f.write("0.500,300,50,0,0\n0.550,20,0,1,0\n0.600,0,0,0,0\n")
        # Shot 2 at 1.40s while A=D=0.0 (still shot)
        f.write("1.350,-250,-40,0,0\n1.400,0,0,1,0\n1.450,0,0,0,0\n")
    e = dl.Engine()
    an = e.wb_analysis(stamp=stamp, pair=("A", "D"))
    assert an["ok"], an
    st = an["strafes"]
    assert st["total"] == 2 and st["overlap_count"] == 1 and st["clean_count"] == 1, st
    assert abs(st["clean_pct"] - 50.0) < 0.2 and st["worst"][0]["ms"] >= 55.0, st
    sh = an["shots"]
    assert sh["total"] == 2 and sh["still_count"] == 1 and abs(sh["still_pct"] - 50.0) < 0.2, sh
    assert sh["moving"][0]["key"] == "D" and sh["moving"][0]["mm"] >= 3.0, sh
    ks = {k["key"]: k for k in an["key_stats"]}
    assert ks["A"]["presses"] == 2 and ks["A"]["peak_std"] > 0.1, ks
    assert an["mouse_heat"]["max"] > 0 and len(an["mouse_heat"]["lmb"]) == 2, an["mouse_heat"]
    # Legacy recording without mouse.csv
    os.remove(mouse_p)
    an2 = e.wb_analysis(stamp=stamp, pair=("A", "D"))
    assert an2["ok"] and an2["shots"] is None and an2["mouse_heat"] is None and an2["strafes"]["total"] == 2


def t_kb_frames_mouse_overlay_and_webm():
    """kb-frames.py renders synced keyboard+mouse RGBA frames (side/stack) and VP9 alpha WebM."""
    import glob, shutil, subprocess, tempfile
    from PIL import Image
    here = os.path.dirname(os.path.abspath(__file__))
    kb = os.path.join(here, "kb-frames.py")
    tmp = tempfile.mkdtemp()
    try:
        wide = os.path.join(tmp, "wide.csv")
        mouse = os.path.join(tmp, "mouse.csv")
        with io.open(wide, "w", encoding="utf-8") as f:
            f.write("# test\nt_s,wall,W,A,S,D\n")
            for i in range(25):
                t = i * 0.02
                f.write("%.3f,2026-11-28T08:00:00,%.2f,%.2f,0.00,%.2f\n"
                        % (t, 3.4 if i < 10 else 0.0, 3.2 if 8 <= i < 16 else 0.0, 3.5 if i >= 14 else 0.0))
        with io.open(mouse, "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=10000\nt_s,dx,dy,btn,wheel\n")
            for i in range(25):
                f.write("%.3f,%d,%d,%d,0\n" % (i * 0.02, 160 if i < 12 else -120, 40, 1 if 10 <= i <= 16 else 0))

        # Test side-by-side & stack PNG alpha frames
        for mlay in ("side", "stack"):
            out_dir = os.path.join(tmp, "f_" + mlay)
            r = subprocess.run([sys.executable, kb, wide, "--mouse", mouse, "--mouse-layout", mlay,
                                "--layout", "hud", "--fps", "20", "--size", "640x360",
                                "--jobs", "1", "--png-only", "-o", out_dir],
                               capture_output=True, text=True, errors="replace")
            assert r.returncode == 0, r.stdout + r.stderr
            frames = sorted(glob.glob(os.path.join(out_dir, "*.png")))
            assert len(frames) >= 8, len(frames)
            img = Image.open(frames[len(frames) // 2])
            assert img.mode == "RGBA" and img.size == (640, 360)
            a_min, a_max = img.getchannel("A").getextrema()
            assert a_min == 0 and a_max > 200, (mlay, a_min, a_max)

        # Test WebM VP9 transparent export if ffmpeg is installed
        if shutil.which("ffmpeg"):
            out_base = os.path.join(tmp, "out_vp9")
            r = subprocess.run([sys.executable, kb, wide, "--mouse", mouse, "--mouse-layout", "side",
                                "--layout", "hud", "--fps", "20", "--size", "640x360",
                                "--jobs", "1", "--format", "webm", "-o", out_base],
                               capture_output=True, text=True, errors="replace")
            assert r.returncode == 0, r.stdout + r.stderr
            webm_path = out_base + ".webm"
            assert os.path.isfile(webm_path) and os.path.getsize(webm_path) > 1000, webm_path
            ff = subprocess.run(["ffmpeg", "-c:v", "libvpx-vp9", "-i", webm_path], capture_output=True, text=True, errors="replace")
            info_s = (ff.stderr or "").lower()
            assert "vp9" in info_s and ("alpha_mode" in info_s or "yuva420p" in info_s), ff.stderr

        # Standalone kb-viz.py HTML export
        viz_out = os.path.join(tmp, "viz.html")
        rv = subprocess.run([sys.executable, os.path.join(here, "kb-viz.py"),
                             os.path.join(here, "sample", "sample-wide.csv"), "-o", viz_out],
                            capture_output=True, text=True, errors="replace")
        assert rv.returncode == 0 and os.path.isfile(viz_out) and os.path.getsize(viz_out) > 2000, rv.stderr
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------- daily user journeys

def t_user_settings_and_bind_unbind_flow():
    """User tweaks full_mm/theme/mouse_span, restarts, binds & right-click unbinds a key."""
    dl.ENGINE = make_engine()
    srv, port = start_server()
    try:
        mh_in = {
            "pad": "wide", "theme": "violet", "scale": 1.45,
            "opacity": 0.30, "mopacity": 0.65, "sens": 2.25,
            "recenter": "fast", "align": "br", "trail": False,
        }
        kh_in = {
            "cluster": "wasd", "keys": "Tab,W,A,S,D,Space", "theme": "amber",
            "full": 3.20, "scale": 1.35, "opacity": 0.45,
            "mm": "always", "align": "tl",
        }
        body = json.dumps({"full_mm": 3.80, "theme": "mint", "mouse_span": 11200,
                           "mouse_hud": mh_in, "kb_hud": kh_in}).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:%d/settings" % port, data=body, method="POST")
        req.add_header("X-Depth-Token", dl.ENGINE.token)
        with urllib.request.urlopen(req, timeout=5) as r:
            res = json.loads(r.read().decode("utf-8"))
        assert res["ok"] and abs(res["full_mm"] - 3.80) < 0.01 and res["theme"] == "mint" and res["mouse_span"] == 11200
        assert res["mouse_hud"] == mh_in and res["mouse_hud_rev"] >= 1, res
        assert res["kb_hud"] == kh_in and res["kb_hud_rev"] >= 1, res
        snap_mh = dl.ENGINE.snapshot(0, 0)
        assert snap_mh["mouse_hud"] == mh_in and snap_mh["mouse_hud_rev"] == res["mouse_hud_rev"]
        assert snap_mh["kb_hud"] == kh_in and snap_mh["kb_hud_rev"] == res["kb_hud_rev"]
        m_html = dl.mouse_overlay_html()
        assert '"pad": "wide"' in m_html and '"theme": "violet"' in m_html and '"sens": 2.25' in m_html
        o_html = dl.overlay_html()
        assert '"cluster": "wasd"' in o_html and '"theme": "amber"' in o_html and '"opacity": 0.45' in o_html
        # Restarted Engine must reload persisted settings including mouse_hud & kb_hud
        e2 = dl.Engine()
        assert abs(e2.full_mm - 3.80) < 0.01 and e2.theme == "mint" and e2.mouse_span == 11200
        assert e2.mouse_hud == mh_in and e2.mouse_hud_rev >= 1, (e2.mouse_hud, e2.mouse_hud_rev)
        assert e2.kb_hud == kh_in and e2.kb_hud_rev >= 1, (e2.kb_hud, e2.kb_hud_rev)

        # Left-click bind + right-click unbind flow (simulate key moving 0 -> 2.2mm)
        api(port, "/bind?key=W")
        assert dl.ENGINE.pending_label == "W", dl.ENGINE.pending_label
        now_t = time.perf_counter()
        dl.ENGINE.on_depth(now_t - 0.02, 88, 0.0)
        dl.ENGINE.on_depth(now_t, 88, 2.2)
        dl.ENGINE.apply_key_state(0x57, True, now_t)
        assert dl.ENGINE.mapping.get(88) == 0x57, (dl.ENGINE.mapping, dl.ENGINE.bind_msg)
        _, raw_un = api(port, "/unbind?key=W")
        assert json.loads(raw_un.decode("utf-8"))["ok"] is True
        assert 88 not in dl.ENGINE.mapping, dl.ENGINE.mapping
    finally:
        srv.shutdown()


def t_user_close_page_auto_exits():
    """Closing the browser tab (SSE disconnect) triggers clean idle auto-exit."""
    dl.ENGINE = make_engine()
    srv, port = start_server()
    idle = threading.Thread(target=dl.ENGINE.run_idle_exit, args=(2, srv), daemon=True)
    idle.start()
    resp = urllib.request.urlopen("http://127.0.0.1:%d/events" % port, timeout=10)
    try:
        # While tab is open, SSE keeps backend alive past idle window
        got = 0
        deadline = time.time() + 5
        while got < 3 and time.time() < deadline:
            if resp.readline().startswith(b"data:"):
                got += 1
        assert got >= 3
        time.sleep(2.4)
        fetch(port, "/snapshot")
    finally:
        resp.close()
    # After user closes browser tab, backend auto-exits promptly
    idle.join(timeout=6.0)
    assert not idle.is_alive() and dl.ENGINE.stop_io.is_set(), "backend did not auto-exit after tab closed"


def t_user_overlay_custom_keys_and_preset_switch():
    """All 4 web pages pass JS syntax; /overlay parses Tab/Shift/Alt aliases & clears keys on preset switch."""
    import re, shutil, subprocess, tempfile
    pages = {
        "main": dl.page_html(),
        "overlay": dl.overlay_html(),
        "mouse": dl.mouse_overlay_html(),
        "wb": dl.workbench_html(),
    }
    ov_html = pages["overlay"]
    assert "pQuickKeys" in ov_html and "pCap" in ov_html, "custom key chips/capture missing"
    assert "cfg.keys = ''" in ov_html and "createDocumentFragment" in ov_html, "preset switch fix missing"
    assert "finally" in ov_html and "#kb.many .k" in ov_html, "rAF keepalive / GPU lag guard missing"
    # Verify mouse overlay uses Home reset (not game reload R) and supports independent mopacity
    m_html = pages["mouse"]
    assert "mopacity" in m_html and "Home" in m_html and "e.code === 'KeyR'" not in m_html

    if shutil.which("node"):
        tmp = tempfile.mkdtemp()
        try:
            for k, html in pages.items():
                js = re.findall(r"<script>(.*?)</script>", html, re.S)[0]
                p = os.path.join(tmp, k + ".js")
                with io.open(p, "w", encoding="utf-8") as f:
                    f.write(js)
                subprocess.check_call(["node", "--check", p])
            # Actually execute parseCustomKeys from overlay JS with Chinese/typo aliases
            ov_js = re.findall(r"<script>(.*?)</script>", ov_html, re.S)[0]
            head = ov_js.split("function clamp(", 1)[0]
            test_js = head + "\nconsole.log(JSON.stringify(parseCustomKeys('tap\uff0c\u4e0a\u6863\uff0calt\uff0cW A S D \u7a7a\u683c')));"
            tp = os.path.join(tmp, "test_keys.js")
            with io.open(tp, "w", encoding="utf-8") as f:
                f.write(test_js)
            out = subprocess.check_output(["node", tp], text=True).strip()
            parsed = json.loads(out)
            assert parsed == ["Tab", "LShift", "LAlt", "W", "A", "S", "D", "Space"], parsed
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def t_user_workbench_history_switch_and_delete():
    """User records 2 sessions (synced + legacy), switches between them in /wb, then deletes one."""
    dl.ENGINE = make_engine()
    t0 = time.perf_counter()
    # Session 1: synced keyboard + mouse
    dl.ENGINE.start_recording()
    for i in range(25):
        dl.ENGINE.on_depth(t0 + i * 0.02, 31, 3.2 if i < 12 else 0.0)
        dl.ENGINE.on_mouse(80, 20, btns={"l": (i == 10)}, t=t0 + i * 0.02)
    p1 = dl.ENGINE.stop_recording(save=True)
    s1 = os.path.basename(os.path.dirname(p1))
    # Session 2: keyboard-only
    dl.ENGINE.start_recording()
    for i in range(25):
        dl.ENGINE.on_depth(t0 + 2.0 + i * 0.02, 33, 3.0 if i < 10 else 0.0)
    p2 = dl.ENGINE.stop_recording(save=True)
    s2 = os.path.basename(os.path.dirname(p2))

    srv, port = start_server()
    try:
        lst = json.loads(fetch(port, "/wb/list")[1].decode("utf-8"))
        stamps = {it["stamp"]: it for it in lst["items"]}
        assert s1 in stamps and stamps[s1]["has_mouse"] is True
        assert s2 in stamps and stamps[s2]["has_mouse"] is False
        # Switch to session 1 and verify series + FPS analysis work over HTTP
        ser1 = json.loads(fetch(port, "/wb/series?stamp=" + s1)[1].decode("utf-8"))
        an1 = json.loads(fetch(port, "/wb/analysis?pair=A,D&stamp=" + s1)[1].decode("utf-8"))
        assert ser1["ok"] and ser1["mouse"] is not None
        assert an1["ok"] and an1["shots"] is not None
        # Delete session 2 via POST /wb/delete
        req = urllib.request.Request("http://127.0.0.1:%d/wb/delete" % port,
                                     data=json.dumps({"stamp": s2}).encode("utf-8"), method="POST")
        req.add_header("X-Depth-Token", dl.ENGINE.token)
        with urllib.request.urlopen(req, timeout=5) as r:
            dres = json.loads(r.read().decode("utf-8"))
        assert dres["ok"] is True
        lst2 = json.loads(fetch(port, "/wb/list")[1].decode("utf-8"))
        assert all(it["stamp"] != s2 for it in lst2["items"])
    finally:
        srv.shutdown()


def t_mouse_overlay_cef_compat_and_uipi_fallback():
    """Mouse overlay uses Date.now/rAF keepalive/SSE reconnect, and UIPI desktop fallback works."""
    ov_html = dl.overlay_html()
    m_html = dl.mouse_overlay_html()
    assert "connectSSE" in ov_html and "es.onerror" in ov_html, "overlay SSE reconnect missing"
    assert "connectSSE" in m_html and "es.onerror" in m_html, "mouse overlay SSE reconnect missing"
    assert "performance.now" not in m_html, "mouse overlay still mixes performance.now with rAF"
    assert "Math.max(0.001, Math.min(0.05" in m_html, "dt lower clamp missing"
    assert "finally {" in m_html and "requestAnimationFrame(loop)" in m_html, "rAF keepalive missing"
    assert "xlink:href=\"#viperOutline\"" in m_html and "top: 0; right: 0; bottom: 0; left: 0;" in m_html

    # Test UIPI desktop cursor + button fallback on Engine._poll_mouse_fallback
    assert abs(dl.win_mouse_speed_factor(4) - 0.25) < 1e-9
    assert abs(dl.win_mouse_speed_factor(10) - 1.0) < 1e-9
    assert abs(dl.win_mouse_speed_factor(20) - 3.5) < 1e-9

    e = dl.Engine()
    e._cursor_raw_ratio = 4.0
    pts = [(100, 200), (145, 180), (160, 185), (161, 185), (162, 185)]
    idx = [0]
    elev = [True]
    lbtn = [False]
    orig_elev = dl.is_foreground_elevated
    orig_gcp = dl.user32.GetCursorPos
    orig_gaks = dl.user32.GetAsyncKeyState

    def fake_gcp(pt_ptr):
        pt = dl.ctypes.cast(pt_ptr, dl.ctypes.POINTER(dl.wt.POINT)).contents
        x, y = pts[min(idx[0], len(pts) - 1)]
        pt.x, pt.y = x, y
        return 1

    def fake_gaks(vk):
        return -32768 if (vk == 0x01 and lbtn[0]) else 0

    dl.is_foreground_elevated = lambda: elev[0]
    dl.user32.GetCursorPos = fake_gcp
    dl.user32.GetAsyncKeyState = fake_gaks
    try:
        st = {"pt": None, "elev": False, "chk_t": 0.0, "self_elev": False}
        # 1. While WM_INPUT is fresh, fallback must NOT engage
        e._last_raw_mouse_t = 10.0
        e._poll_mouse_fallback(st, now=10.01)
        assert e.mouse_uipi_fallback is False and e._mouse_abs == 0
        # 2. Once WM_INPUT goes silent under an elevated window, fallback scales cursor + tracks clicks
        e._poll_mouse_fallback(st, now=10.30)
        assert e.mouse_uipi_fallback is True and e._mouse_abs == 0
        idx[0] = 1
        lbtn[0] = True
        e._poll_mouse_fallback(st, now=10.31)
        assert e._mouse_abs == 1 and e.mouse_events[-1] == (180, -80, 0), e.mouse_events
        snap0 = e.snapshot(0, 0)
        assert e.mouse_btns["l"] is True and snap0["mouse_uipi"] is True and snap0["mouse_ratio"] == 4.0
        # 3. Fractional carry accumulates accurately across consecutive sub-integer moves
        idx[0] = 2
        e._poll_mouse_fallback(st, now=10.32)
        e._cursor_raw_ratio = 1.5
        st["rx"] = 0.0
        st["ry"] = 0.0
        before_n = len(e.mouse_events)
        idx[0] = 3
        e._poll_mouse_fallback(st, now=10.33)
        idx[0] = 4
        e._poll_mouse_fallback(st, now=10.34)
        total_dx = sum(ev[0] for ev in e.mouse_events[before_n:])
        assert total_dx == 3, (total_dx, e.mouse_events[before_n:])
        # 4. Switching back to a normal window clears fallback cleanly
        elev[0] = False
        e._poll_mouse_fallback(st, now=10.60)
        assert e.mouse_uipi_fallback is False and st["pt"] is None
    finally:
        dl.is_foreground_elevated = orig_elev
        dl.user32.GetCursorPos = orig_gcp
        dl.user32.GetAsyncKeyState = orig_gaks


def t_hid_auto_wake_protocol():
    """setKeyTravelNotify packet format, control interface selection, and disable guard."""
    on = dl.build_key_travel_notify_report(True, 65)
    off = dl.build_key_travel_notify_report(False, 65)
    assert len(on) == 65 and len(off) == 65
    assert on[:4] == b"\x00\x51\x61\x01" and on[4:] == b"\x00" * 61
    assert off[:4] == b"\x00\x51\x61\x00" and off[4:] == b"\x00" * 61

    orig_if = dl.interface_paths
    orig_pr = dl.probe
    orig_fc = dl.find_control_collection
    orig_nw = os.environ.get("DEPTH_MONITOR_NO_WAKE")
    try:
        fake = {
            r"\\?\hid#vid_0b05&pid_1c7d&mi_02&col03#1": {
                "path": r"\\?\hid#vid_0b05&pid_1c7d&mi_02&col03#1",
                "vid": 0x0B05, "pid": 0x1C7D,
                "in_len": 21, "out_len": 0, "usage_page": 0xFFC0, "usage": 0x0001,
            },
            r"\\?\hid#vid_0b05&pid_1c7d&mi_00&col01#2": {
                "path": r"\\?\hid#vid_0b05&pid_1c7d&mi_00&col01#2",
                "vid": 0x0B05, "pid": 0x1C7D,
                "in_len": 9, "out_len": 2, "usage_page": 0x0001, "usage": 0x0006,
            },
            r"\\?\hid#vid_0b05&pid_1c7d&mi_01#3": {
                "path": r"\\?\hid#vid_0b05&pid_1c7d&mi_01#3",
                "vid": 0x0B05, "pid": 0x1C7D,
                "in_len": 65, "out_len": 65, "usage_page": 0xFF00, "usage": 0x0001,
            },
        }
        dl.interface_paths = lambda: list(fake.keys())
        dl.probe = lambda p: fake.get(p)
        chosen = dl.find_control_collection()
        assert chosen and chosen["usage_page"] == 0xFF00 and chosen["out_len"] == 65, chosen

        os.environ["DEPTH_MONITOR_NO_WAKE"] = "1"
        assert dl.set_key_travel_notify(True) == (False, "disabled")
        os.environ.pop("DEPTH_MONITOR_NO_WAKE", None)
        dl.find_control_collection = lambda vid=0x0B05, pid=0x1C7D: None
        assert dl.set_key_travel_notify(True) == (False, "no-control-hid")
    finally:
        dl.interface_paths = orig_if
        dl.probe = orig_pr
        dl.find_control_collection = orig_fc
        if orig_nw is None:
            os.environ.pop("DEPTH_MONITOR_NO_WAKE", None)
        else:
            os.environ["DEPTH_MONITOR_NO_WAKE"] = orig_nw


def t_wb_long_file_lod_and_fast_meta():
    """Fast tail-seek metadata, peak-preserving overview, viewport LOD, & offscreen canvas cache."""
    import re, shutil, subprocess, tempfile
    dl.ENGINE = dl.Engine()
    base = dl.recordings_dir()
    stamp = "20261129-000001-lod"
    rdir = os.path.join(base, stamp)
    os.makedirs(rdir)
    wide_p = os.path.join(rdir, "wide.csv")
    mouse_p = os.path.join(rdir, "mouse.csv")
    # Write >600KB wide.csv (4001 rows, 40s at 100Hz, 26 keys) with one brief 30ms 3.5mm spike at t=20.00s
    keys = ["1", "2", "3", "4", "Tab", "Q", "W", "E", "R", "T", "A", "S", "D", "F", "G",
            "Shift", "Z", "X", "B", "LWin", "Alt", "Space", "RAlt", "Esc", "F2", "k120"]
    w_idx = keys.index("W")
    zero_tail = ["0.00"] * len(keys)
    with io.open(wide_p, "w", encoding="utf-8") as f:
        f.write("# tool=depth-live  wide matrix 100 Hz  depth in mm\n")
        f.write("t_s,wall," + ",".join(keys) + "\n")
        for i in range(4001):
            t = i * 0.01
            vals = list(zero_tail)
            if 2000 <= i <= 2002:
                vals[w_idx] = "3.50"
            f.write("%.3f,2026-11-29T00:00:00,%s\n" % (t, ",".join(vals)))
    assert os.path.getsize(wide_p) > 512 * 1024
    with io.open(mouse_p, "w", encoding="utf-8") as f:
        f.write("# tool=depth-live  mouse_span=14800  btn_mask=1:L,2:R,4:M,8:X1,16:X2\n")
        f.write("t_s,dx,dy,btn,wheel\n")
        f.write("20.000000,40,-10,1,0\n20.040000,0,0,0,0\n")

    k_meta, dur_meta, n_meta = dl.ENGINE._read_wide_meta(wide_p)
    assert k_meta == keys and abs(dur_meta - 40.0) < 0.02 and n_meta == 4001, (dur_meta, n_meta)

    srv, port = start_server()
    try:
        ov = json.loads(fetch(port, "/wb/series?limit=300&stamp=" + stamp)[1].decode("utf-8"))
        assert ov["ok"] and ov["lod"] is False and abs(ov["duration"] - 40.0) < 0.02
        assert max(ov["v"]["W"]) == 3.5, "brief 30ms peak dropped in overview: %r" % max(ov["v"]["W"])

        hd = json.loads(fetch(port, "/wb/series?limit=1600&start=19.5&end=21.5&stamp=" + stamp)[1].decode("utf-8"))
        assert hd["ok"] and hd["lod"] is True and hd["step"] <= 0.015
        assert len(hd["t"]) >= 180 and abs(hd["duration"] - 40.0) < 0.02
        assert max(hd["v"]["W"]) == 3.5, "binary-seek slice missed 3.5mm peak"
        assert hd["mouse"] and len(hd["mouse"]["clicks"]) == 1

        tail_hd = json.loads(fetch(port, "/wb/series?limit=1600&start=38.5&end=40.0&stamp=" + stamp)[1].decode("utf-8"))
        assert tail_hd["ok"] and tail_hd["t"][0] >= 38.49 and tail_hd["t"][-1] >= 39.98, tail_hd["t"][:3]

        wb_html = fetch(port, "/wb")[1].decode("utf-8")
        assert "renderWaveCache" in wb_html and "lowerBound" in wb_html
        assert "scheduleLodFetch" in wb_html and "ensurePlaybackHd" in wb_html
        k_css = wb_html.split(".k {", 1)[1].split("}", 1)[0]
        assert "backdrop-filter" not in k_css, "workbench .k still has expensive blur"
        xof_body = wb_html.split("function xOf(", 1)[1].split("function sampleAt(", 1)[0]
        assert "getBoundingClientRect" not in xof_body, "xOf/tOf still triggers reflow"
        js = re.findall(r"<script>(.*?)</script>", wb_html, re.S)[0]
        tmp = tempfile.mkdtemp(prefix="wb-js-")
        try:
            jp = os.path.join(tmp, "wb.js")
            with io.open(jp, "w", encoding="utf-8") as f:
                f.write(js)
            subprocess.check_call(["node", "--check", jp])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    finally:
        srv.shutdown()
        shutil.rmtree(rdir, ignore_errors=True)


def t_wb_video_align_and_range_stream():
    """Video timestamp parser, Range 206 stream, audio-click fine align, & draggable HUD layout."""
    import re, shutil, subprocess, tempfile, urllib.error
    sp_ep = dl.parse_filename_wall_epoch("Valorant 2026.11.28 - 23.19.31.04.mp4")
    obs_ep = dl.parse_filename_wall_epoch("2026-11-28 23-19-31.mkv")
    assert sp_ep and obs_ep and abs(sp_ep - obs_ep) < 1e-6, (sp_ep, obs_ep)

    dl.ENGINE = dl.Engine()
    ff = dl.find_ffmpeg_bin("ffmpeg")
    assert ff, "ffmpeg not found for video gate test"
    tmp = tempfile.mkdtemp(prefix="wb-vid-")
    stamp = "20261129-040020"
    rdir = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(rdir)
    try:
        import math, struct, wave
        vid_path = os.path.join(tmp, "test_2026.11.29 - 04.00.00.mp4")
        wav_path = os.path.join(tmp, "impulses.wav")
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(8000)
            pcm = bytearray()
            for si in range(8000 * 25 // 10):
                t = si / 8000.0
                amp = 24000.0 if (0.60 <= t <= 0.68 or 1.40 <= t <= 1.48) else 0.0
                pcm += struct.pack("<h", int(amp * math.sin(2.0 * math.pi * 1000.0 * t)))
            wf.writeframes(pcm)
        subprocess.check_call([
            ff, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=320x180:r=30:d=2.5",
            "-i", wav_path,
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", "-y", vid_path,
        ])
        with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live\nt_s,wall,W\n")
            for i in range(1501):
                f.write("%.3f,2026-11-29T04:00:00,%.2f\n" % (i * 0.01, 3.5 if 1000 <= i <= 1250 else 0.0))
        with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=14800\nt_s,dx,dy,btn,wheel\n")
            f.write("10.900000,0,0,1,0\n10.980000,0,0,0,0\n11.700000,0,0,1,0\n11.780000,0,0,0,0\n")

        srv, port = start_server()
        try:
            code = None
            try:
                fetch(port, "/wb/video/load", method="POST")
            except urllib.error.HTTPError as exc:
                code = exc.code
            assert code == 403, "expected 403 without token"

            req = urllib.request.Request(
                "http://127.0.0.1:%d/wb/video/load" % port,
                data=json.dumps({"path": vid_path, "stamp": stamp}).encode("utf-8"), method="POST",
            )
            req.add_header("X-Depth-Token", dl.ENGINE.token)
            res = json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))
            assert res["ok"] and res["matched_stamp"] == stamp and res["video"]["has_audio"], res

            sreq = urllib.request.Request("http://127.0.0.1:%d/wb/video/stream" % port)
            sreq.add_header("Range", "bytes=0-1023")
            with urllib.request.urlopen(sreq, timeout=5) as sr:
                assert sr.status == 206 and sr.headers.get("Accept-Ranges") == "bytes"
                chunk = sr.read()
                with open(vid_path, "rb") as vf:
                    assert chunk == vf.read(1024)

            areq = urllib.request.Request(
                "http://127.0.0.1:%d/wb/video/align" % port,
                data=json.dumps({"stamp": stamp, "video_t": 1.0, "offset": 9.8, "search_s": 1.5}).encode("utf-8"),
                method="POST",
            )
            areq.add_header("X-Depth-Token", dl.ENGINE.token)
            ares = json.loads(urllib.request.urlopen(areq, timeout=15).read().decode("utf-8"))
            assert ares["ok"] and abs(ares["offset"] - 10.30) <= 0.08, ares

            lreq = urllib.request.Request(
                "http://127.0.0.1:%d/wb/video/layout" % port,
                data=json.dumps({"kb": {"x": 0.12, "y": 0.72, "scale": 1.1}}).encode("utf-8"),
                method="POST",
            )
            lreq.add_header("X-Depth-Token", dl.ENGINE.token)
            lres = json.loads(urllib.request.urlopen(lreq, timeout=5).read().decode("utf-8"))
            assert lres["ok"] and abs(lres["stage"]["kb"]["x"] - 0.12) < 1e-4

            wb_html = fetch(port, "/wb")[1].decode("utf-8")
            assert "initHudDrag" in wb_html and "fineAlignVideo" in wb_html
            assert "selValidForVideo" in wb_html and "loopSelection" in wb_html
            js = re.findall(r"<script>(.*?)</script>", wb_html, re.S)[0]
            jp = os.path.join(tmp, "wb.js")
            with io.open(jp, "w", encoding="utf-8") as f:
                f.write(js)
            subprocess.check_call(["node", "--check", jp])
        finally:
            srv.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(rdir, ignore_errors=True)


def t_wb_phase2_video_composite_and_tracks_export():
    """WYSIWYG composite MP4 and synced 3-track (clip + kb + mouse) export end-to-end."""
    import re, shutil, subprocess, tempfile
    dl.ENGINE = dl.Engine()
    ff = dl.find_ffmpeg_bin("ffmpeg")
    fp = dl.find_ffmpeg_bin("ffprobe")
    assert ff and fp, "ffmpeg/ffprobe required"
    tmp = tempfile.mkdtemp(prefix="wb-p2-")
    stamp = "20261129-043000"
    rdir = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(rdir)
    try:
        vid_path = os.path.join(tmp, "game_2026.11.29 - 04.29.50.mp4")
        subprocess.check_call([
            ff, "-v", "error", "-f", "lavfi", "-i", "color=c=#182030:s=320x180:r=30:d=1.8",
            "-f", "lavfi", "-i", "anullsrc=r=16000:cl=mono:d=1.8",
            "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", "-y", vid_path,
        ])
        with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live\nt_s,wall,W,A,D,Shift,Space\n")
            for i in range(401):
                t = i * 0.01
                w = 3.5 if 2.0 <= t <= 3.5 else 0.0
                a = 2.8 if 2.2 <= t <= 2.9 else 0.0
                f.write("%.3f,2026-11-29T04:29:50,%.2f,%.2f,0.00,0.00,0.00\n" % (t, w, a))
        with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=14800\nt_s,dx,dy,btn,wheel\n")
            for i in range(20):
                f.write("%.6f,25,-10,%d,0\n" % (2.0 + i * 0.05, 1 if i % 4 == 0 else 0))

        srv, port = start_server()
        try:
            def _post(path, payload):
                req = urllib.request.Request(
                    "http://127.0.0.1:%d%s" % (port, path),
                    data=json.dumps(payload).encode("utf-8"), method="POST",
                )
                req.add_header("X-Depth-Token", dl.ENGINE.token)
                return json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8"))

            def _wait_export():
                for _ in range(180):
                    st = json.loads(fetch(port, "/wb/status")[1].decode("utf-8"))
                    if not st["running"]:
                        return st
                    time.sleep(0.25)
                raise AssertionError("export timed out")

            vres = _post("/wb/video/load", {"path": vid_path, "stamp": stamp})
            assert vres["ok"], vres

            # 1. One-click composite MP4 export with custom stage boxes
            cres = _post("/wb/export", {
                "mode": "composite", "offset": 2.0, "stamp": stamp,
                "start": 2.2, "end": 3.0, "fps": 30, "size": "640x360",
                "layout": "hud", "theme": "ramp", "mouse": True, "mm": "press",
                "kb_box": [0.04, 0.62, 0.34, 0.28], "mouse_box": [0.74, 0.62, 0.22, 0.28],
                "kb_alpha": 0.72, "mouse_alpha": 0.55, "mopacity": 0.85,
                "keys": ["W", "A", "D", "LShift", "Space"], "out": "p2comp",
            })
            assert cres["ok"], cres
            st1 = _wait_export()
            assert st1["pct"] == 100 and os.path.isfile(st1["out"]), st1
            p1 = subprocess.check_output([fp, "-v", "error", "-show_entries", "stream=codec_type,width,height",
                                          "-of", "json", st1["out"]]).decode("utf-8")
            s1 = json.loads(p1)["streams"]
            assert any(x.get("codec_type") == "video" and x.get("width") == 640 for x in s1), s1
            assert any(x.get("codec_type") == "audio" for x in s1), s1

            # 2. 3-track synchronized export (clip.mp4 + kb.webm + mouse.webm)
            tres = _post("/wb/export", {
                "mode": "tracks", "offset": 2.0, "stamp": stamp,
                "start": 2.2, "end": 3.0, "fps": 30, "size": "640x360",
                "layout": "hud", "theme": "ramp", "fmt": "webm", "mouse": True, "mm": "press",
                "kb_box": [0.04, 0.62, 0.34, 0.28], "mouse_box": [0.74, 0.62, 0.22, 0.28],
                "kb_alpha": 0.72, "mouse_alpha": 0.55, "mopacity": 0.85,
                "keys": ["W", "A", "D", "LShift", "Space"], "out": "p2trk",
            })
            assert tres["ok"], tres
            st2 = _wait_export()
            assert st2["pct"] == 100 and os.path.isdir(st2["out"]), st2
            for fn in ("clip.mp4", "kb.webm", "mouse.webm"):
                fp_out = os.path.join(st2["out"], fn)
                assert os.path.isfile(fp_out) and os.path.getsize(fp_out) > 1000, fp_out
                if fn.endswith(".webm"):
                    pr = json.loads(subprocess.check_output(
                        [fp, "-v", "error", "-show_entries", "stream_tags=alpha_mode", "-of", "json", fp_out]
                    ).decode("utf-8"))
                    assert pr["streams"][0].get("tags", {}).get("alpha_mode") == "1", (fn, pr)

            wb_html = fetch(port, "/wb")[1].decode("utf-8")
            assert "getStageBoxes" in wb_html and "expMode" in wb_html
            js = re.findall(r"<script>(.*?)</script>", wb_html, re.S)[0]
            jp = os.path.join(tmp, "wb.js")
            with io.open(jp, "w", encoding="utf-8") as f:
                f.write(js)
            subprocess.check_call(["node", "--check", jp])
        finally:
            srv.shutdown()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(rdir, ignore_errors=True)


def t_p0_press_metrics_and_frozen_recording_contract():
    """P0 fixes: 3-phase rise/hold/fall, frozen rec_names, per-row wall, src provenance, 500Hz meta."""
    import shutil, tempfile
    e = dl.Engine()
    e.mapping[31] = 0x41
    e.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
    t = 100.0
    for k in range(10):
        e.on_depth(t, 31, 3.5 * (k + 1) / 10.0, src="hid")
        t += 0.01
    for k in range(200):
        e.on_depth(t, 31, 3.49 if k % 2 else 3.50, src="hold")
        t += 0.01
    for k in range(10):
        e.on_depth(t, 31, 3.5 * (1.0 - (k + 1) / 10.0), src="hid")
        t += 0.01
    lp = e.last_press
    assert lp is not None
    assert 70.0 <= lp["rise_ms"] <= 130.0, "rise_ms drifted: %r" % lp["rise_ms"]
    assert lp["hold_ms"] >= 1800.0, "hold_ms missing: %r" % lp["hold_ms"]
    assert 50.0 <= lp["fall_ms"] <= 150.0, "fall_ms wrong: %r" % lp["fall_ms"]
    assert lp["speed"] >= 20.0, "speed drifted: %r" % lp["speed"]

    # Frozen mapping snapshot + per-row wall + src column
    e.start_recording()
    base_t = 200.0
    e.on_depth(base_t, 31, 1.2, src="hid")
    e.on_depth(base_t + 0.05, 31, 2.5, src="hold")
    e.on_depth(base_t + 1.25, 31, 0.0, src="release")
    e.mapping[31] = 0x42
    e.keys[31]["vk"] = 0x42
    wide_p = e.stop_recording(save=True)
    assert wide_p and os.path.isfile(wide_p)
    rdir = os.path.dirname(wide_p)
    try:
        with io.open(wide_p, encoding="utf-8") as f:
            wlines = [ln.strip() for ln in f if ln.strip()]
        assert any("schema_version=2" in ln for ln in wlines[:3])
        whdr = [ln for ln in wlines if not ln.startswith("#")][0]
        assert whdr == "t_s,wall,A", "frozen header mutated after rebind: %r" % whdr
        with io.open(os.path.join(rdir, "long.csv"), encoding="utf-8") as f:
            llines = [ln.strip() for ln in f if ln.strip() and not ln.startswith("#")]
        assert llines[0] == "t_s,wall,key,index,mm,src", llines[0]
        walls = [ln.split(",")[1] for ln in llines[1:]]
        srcs = [ln.split(",")[5] for ln in llines[1:]]
        assert len(set(walls)) >= 2 and srcs == ["hid", "hold", "release"], (walls, srcs)
    finally:
        shutil.rmtree(rdir, ignore_errors=True)

    # Large 500 Hz file sample count should not be underestimated at 100 Hz
    tmp = tempfile.mkdtemp(prefix="p0-500hz-")
    try:
        w500 = os.path.join(tmp, "wide.csv")
        pad = ",".join(["0.00"] * 24)
        with io.open(w500, "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  wide matrix 500 Hz  depth in mm\n")
            f.write("t_s,wall," + ",".join("K%d" % i for i in range(24)) + "\n")
            for i in range(4501):
                f.write("%.3f,2026-11-29T00:00:00.000,%s\n" % (i * 0.002, pad))
        assert os.path.getsize(w500) > 512 * 1024
        _, dur500, n500 = e._read_wide_meta(w500)
        assert abs(dur500 - 9.0) < 0.02 and n500 == 4501, (dur500, n500)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def t_game_auto_record_lifecycle():
    """A2: Foreground game whitelist auto-starts, delays stop, saves cleanly, & persists."""
    import shutil
    dl.ENGINE = dl.Engine()
    srv, port = start_server()
    saved_dir = None
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/settings" % port,
            data=json.dumps({
                "game_auto": {
                    "enabled": True,
                    "games": ["VALORANT-Win64-Shipping.exe"],
                    "start_delay": 2,
                    "stop_delay": 5,
                }
            }).encode("utf-8"),
            method="POST",
        )
        req.add_header("X-Depth-Token", dl.ENGINE.token)
        res = json.loads(urllib.request.urlopen(req, timeout=5).read().decode("utf-8"))
        assert res["ok"] and res["game_auto"]["enabled"] is True

        e2 = dl.Engine()
        assert e2.game_auto["enabled"] is True and "VALORANT-Win64-Shipping.exe" in e2.game_auto["games"]

        assert dl.ENGINE.game_auto_step("explorer.exe", now=10.0) == "idle"
        assert dl.ENGINE.game_auto_step("VALORANT-Win64-Shipping.exe", now=11.0) == "watching"
        assert not dl.ENGINE.recording
        assert dl.ENGINE.game_auto_step("VALORANT-Win64-Shipping.exe", now=13.5) == "started"
        assert dl.ENGINE.recording and dl.ENGINE.game_auto_active == "VALORANT-Win64-Shipping.exe"

        dl.ENGINE.mapping[31] = 0x41
        dl.ENGINE.keys[31] = {"vk": 0x41, "mm": 0.0, "count": 0, "speeds": []}
        dl.ENGINE.on_depth(20.0, 31, 2.5, src="hid")
        dl.ENGINE.on_depth(20.2, 31, 0.0, src="hid")

        assert dl.ENGINE.game_auto_step("explorer.exe", now=20.5) == "leaving"
        assert dl.ENGINE.recording
        assert dl.ENGINE.game_auto_step("explorer.exe", now=26.0) == "stopped"
        assert not dl.ENGINE.recording and dl.ENGINE.game_auto_active == ""
        lat = dl.ENGINE.wb_manifest()[0]
        assert lat and lat.get("stamp")
        saved_dir = os.path.join(dl.recordings_dir(), lat["stamp"])
        snap = json.loads(fetch(port, "/snapshot")[1].decode("utf-8"))
        assert snap["game_auto"]["enabled"] is True
        idx_html = fetch(port, "/")[1].decode("utf-8")
        assert "applyGameAuto" in idx_html and "gaEnable" in idx_html
    finally:
        dl.ENGINE.update_settings(game_auto={"enabled": False}, save=True)
        srv.shutdown()
        if saved_dir:
            shutil.rmtree(saved_dir, ignore_errors=True)


def t_wb_highlight_detection():
    """A3: Detect combat highlight bursts in /wb/analysis and wire click-to-select UI."""
    import re, shutil, subprocess, tempfile
    dl.ENGINE = dl.Engine()
    stamp = "20261129-050000-hl"
    rdir = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(rdir)
    try:
        with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  schema_version=2  wide matrix 100 Hz\n")
            f.write("t_s,wall,A,D,W\n")
            for i in range(2501):
                t = i * 0.01
                a = d = 0.0
                if 6.0 <= t <= 6.4 or 7.2 <= t <= 7.6 or 8.4 <= t <= 8.8:
                    a = 3.2
                elif 6.42 <= t <= 6.9 or 7.62 <= t <= 8.1 or 8.82 <= t <= 9.3:
                    d = 3.2
                elif 19.0 <= t <= 19.5 or 20.5 <= t <= 21.0:
                    a = 3.1
                f.write("%.3f,2026-11-29T05:00:00.000,%.2f,%.2f,0.00\n" % (t, a, d))
        with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=14800\n")
            f.write("t_s,dx,dy,btn,wheel\n")
            for st_t in (6.41, 7.05, 7.61, 8.25, 19.8, 20.1, 21.2):
                f.write("%.6f,120,-20,1,0\n" % st_t)
                f.write("%.6f,0,0,0,0\n" % (st_t + 0.04))

        srv, port = start_server()
        try:
            an = json.loads(fetch(port, "/wb/analysis?stamp=" + stamp)[1].decode("utf-8"))
            assert an["ok"] and an.get("highlights"), an
            hls = an["highlights"]
            assert len(hls) >= 2, hls
            assert hls[0]["t0"] <= 7.5 and hls[0]["t1"] >= 6.5 and hls[0]["shots"] >= 3, hls[0]
            assert abs(hls[0]["peak_t"] - hls[1]["peak_t"]) >= 8.0, hls[:2]

            wb_html = fetch(port, "/wb")[1].decode("utf-8")
            assert "selectHighlight" in wb_html and "highlightList" in wb_html
            js = re.findall(r"<script>(.*?)</script>", wb_html, re.S)[0]
            tmp = tempfile.mkdtemp(prefix="hl-js-")
            try:
                jp = os.path.join(tmp, "wb.js")
                with io.open(jp, "w", encoding="utf-8") as f:
                    f.write(js)
                subprocess.check_call(["node", "--check", jp])
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        finally:
            srv.shutdown()
    finally:
        shutil.rmtree(rdir, ignore_errors=True)


def t_m1_p0_stability_and_security():
    """M1: overlapped cancel wait, ffprobe DEPTH_FFMPEG, export path guard, export race & tree kill."""
    import shutil, tempfile, urllib.error
    # T1.1: mock kernel32 overlapped write-timeout & read-timeout sequences
    calls = []
    class _FakeK32:
        def __init__(self, mode):
            self.mode = mode; self.ev = 100
        def CreateEventW(self, *a):
            self.ev += 1; return self.ev
        def WriteFile(self, h, buf, n, ptr, ov):
            if self.mode == "w_to":
                ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = 0
                return 0
            ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = n
            return 1
        def ReadFile(self, h, buf, n, ptr, ov):
            return 0
        def WaitForSingleObject(self, ev, ms):
            return 258  # WAIT_TIMEOUT
        def CancelIoEx(self, h, ov):
            calls.append(("CancelIoEx", self.mode)); return 1
        def GetOverlappedResult(self, h, ov, ptr, wait):
            calls.append(("GetOverlappedResult", self.mode, bool(wait)))
            ctypes.cast(ptr, ctypes.POINTER(ctypes.c_ulong)).contents.value = 0
            return 0
        def CloseHandle(self, h):
            calls.append(("CloseHandle", h)); return 1

    import ctypes
    orig_k32, orig_gle = dl.kernel32, ctypes.get_last_error
    try:
        ctypes.get_last_error = lambda: dl.ERROR_IO_PENDING
        dl.kernel32 = _FakeK32("w_to")
        ok, _ = dl._hid_xfer_overlapped(1, b"abc", 65, 50)
        assert not ok
        assert ("CancelIoEx", "w_to") in calls and ("GetOverlappedResult", "w_to", True) in calls
        assert calls.index(("CancelIoEx", "w_to")) < calls.index(("GetOverlappedResult", "w_to", True))
        calls.clear()
        dl.kernel32 = _FakeK32("r_to")
        ok, _ = dl._hid_xfer_overlapped(1, b"abc", 65, 50)
        assert ok
        assert ("CancelIoEx", "r_to") in calls and ("GetOverlappedResult", "r_to", True) in calls
    finally:
        dl.kernel32, ctypes.get_last_error = orig_k32, orig_gle

    # T1.2: find_ffmpeg_bin with DEPTH_FFMPEG pointing to ffmpeg.exe
    tmp = tempfile.mkdtemp(prefix="m1-ff-")
    orig_df = os.environ.get("DEPTH_FFMPEG")
    orig_which = dl.shutil.which
    try:
        ff_p = os.path.join(tmp, "ffmpeg.exe")
        fp_p = os.path.join(tmp, "ffprobe.exe")
        open(ff_p, "wb").close()
        open(fp_p, "wb").close()
        os.environ["DEPTH_FFMPEG"] = ff_p
        dl.shutil.which = lambda *a: None
        assert dl.find_ffmpeg_bin("ffmpeg") == ff_p
        assert dl.find_ffmpeg_bin("ffprobe") == fp_p
        os.remove(fp_p)
        res_fp = dl.find_ffmpeg_bin("ffprobe")
        assert res_fp is None or os.path.basename(res_fp).lower() != "ffmpeg.exe", res_fp
    finally:
        dl.shutil.which = orig_which
        if orig_df is None: os.environ.pop("DEPTH_FFMPEG", None)
        else: os.environ["DEPTH_FFMPEG"] = orig_df
        shutil.rmtree(tmp, ignore_errors=True)

    # T1.3 + T1.4: export path traversal guard + concurrent start_export lock + _terminate_process_tree
    dl.ENGINE = dl.Engine()
    for bad in ("../escape.mov", "..\\escape", r"C:\temp\a.mov", "/etc/passwd"):
        try:
            dl._sanitize_export_name(bad, "def")
            raise AssertionError("expected ValueError for %r" % bad)
        except ValueError:
            pass
    assert dl._sanitize_export_name("合法输出-01", "def") == "合法输出-01"

    srv, port = start_server()
    try:
        req = urllib.request.Request(
            "http://127.0.0.1:%d/wb/export" % port,
            data=json.dumps({"out": "../escape"}).encode("utf-8"), method="POST",
        )
        req.add_header("X-Depth-Token", dl.ENGINE.token)
        try:
            urllib.request.urlopen(req, timeout=5)
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
    finally:
        srv.shutdown()

    orig_fp = dl.find_python
    entered = []
    def slow_fp(kb=None):
        entered.append(1); time.sleep(0.25); return None
    dl.find_python = slow_fp
    results = []
    try:
        ts = [threading.Thread(target=lambda: results.append(dl.ENGINE.start_export({}))) for _ in range(3)]
        for t in ts: t.start()
        for t in ts: t.join()
        assert len(entered) == 1 and len(results) == 3
        assert sum(1 for ok, m in results if "已有导出任务" in m) == 2
        assert not dl.ENGINE.export_starting
    finally:
        dl.find_python = orig_fp

    killed = []
    orig_tp = dl._terminate_process_tree
    dl._terminate_process_tree = lambda p: killed.append(p)
    try:
        class _FakeP:
            def poll(self): return None
        dl.ENGINE.export = {"running": True, "proc": _FakeP(), "pct": 10, "msg": "x", "out": "", "t0": 0, "eta": 0, "error": ""}
        assert dl.ENGINE.cancel_export() and len(killed) == 1 and not dl.ENGINE.export["running"]
    finally:
        dl._terminate_process_tree = orig_tp


def t_m2_p1_http_sse_and_audio_hardening():
    """M2: POST limits (400/413), Range 416, query/CD checks, /reset rec_names, SSE cache/stop, audio bandpass."""
    import math, shutil, socket, struct, subprocess, tempfile, urllib.error, wave
    dl.ENGINE = dl.Engine()
    with open(os.path.join(HERE, "depth-live.py"), "r", encoding="utf-8") as f:
        src_txt = f.read()
    assert r"F:\录屏" not in src_txt, "hardcoded F:\\录屏 still present"

    # SSE cache reuse & stop_evt wakeup
    dl.ENGINE.rec_names = {31: "A"}
    sig1, b1, nc1, nm1 = dl.ENGINE.get_sse_payload(0, 0)
    sig2, b2, nc2, nm2 = dl.ENGINE.get_sse_payload(0, 0)
    assert b1 is b2 and sig1 == sig2

    srv, port = start_server()
    try:
        # 400 / 413 Content-Length tests via raw socket
        for hdr_val, expect in (("abc", b"400"), ("-5", b"400"), ("2000000", b"413")):
            sk = socket.create_connection(("127.0.0.1", port), timeout=3)
            sk.sendall(("POST /settings HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nContent-Length: %s\r\nConnection: close\r\n\r\n" % (port, hdr_val)).encode("ascii"))
            resp = sk.recv(256)
            sk.close()
            assert expect in resp.splitlines()[0], (hdr_val, resp[:80])

        for bad_url, expect in (("/wb/series?step=bad", 400), ("/wb/viz?start=bad", 400),
                                ("/export/evil", 400), ("/wb/viz?stamp=a%0db", 400)):
            try:
                fetch(port, bad_url)
                raise AssertionError("expected HTTP %d for %s" % (expect, bad_url))
            except urllib.error.HTTPError as exc:
                assert exc.code == expect, (bad_url, exc.code)

        # /reset clears rec_names
        rreq = urllib.request.Request("http://127.0.0.1:%d/reset" % port, data=b"", method="POST")
        rreq.add_header("X-Depth-Token", dl.ENGINE.token)
        urllib.request.urlopen(rreq, timeout=3).read()
        assert dl.ENGINE.rec_names == {}

        # Invalid Range -> 416
        tmp = tempfile.mkdtemp(prefix="m2-aud-")
        stamp = "20261129-060000-m2"
        rdir = os.path.join(dl.recordings_dir(), stamp)
        os.makedirs(rdir)
        try:
            ff = dl.find_ffmpeg_bin("ffmpeg")
            vid_p = os.path.join(tmp, "g_2026.11.29 - 06.00.00.mp4")
            wav_p = os.path.join(tmp, "a.wav")
            with wave.open(wav_p, "wb") as wf:
                wf.setnchannels(1); wf.setsampwidth(2); wf.setframerate(8000)
                pcm = bytearray()
                for si in range(8000 * 3):
                    t = si / 8000.0
                    hum = 5000.0 * math.sin(2.0 * math.pi * 60.0 * t)
                    shot = 22000.0 * math.sin(2.0 * math.pi * 1500.0 * t) if (0.70 <= t <= 0.78 or 1.60 <= t <= 1.68) else 0.0
                    pcm += struct.pack("<h", max(-32767, min(32767, int(hum + shot))))
                wf.writeframes(pcm)
            subprocess.check_call([
                ff, "-v", "error", "-f", "lavfi", "-i", "color=c=black:s=160x90:r=30:d=3.0",
                "-i", wav_p, "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", "-y", vid_p
            ])
            with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
                f.write("# tool=depth-live\nt_s,wall,W\n0.000,2026-11-29T06:00:00,0.00\n5.000,2026-11-29T06:00:05,0.00\n")
            with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
                f.write("# tool=depth-live  mouse_span=14800\nt_s,dx,dy,btn,wheel\n2.900000,0,0,1,0\n2.960000,0,0,0,0\n3.800000,0,0,1,0\n3.860000,0,0,0,0\n")
            dl.ENGINE.wb_video_load(vid_p, stamp)
            sreq = urllib.request.Request("http://127.0.0.1:%d/wb/video/stream" % port)
            sreq.add_header("Range", "bytes=abc-def")
            try:
                urllib.request.urlopen(sreq, timeout=3)
                raise AssertionError("expected 416")
            except urllib.error.HTTPError as exc:
                assert exc.code == 416
            ar = dl.ENGINE.wb_video_fine_align(stamp=stamp, video_t=1.2, coarse_offset=2.0, search_s=1.0, bandpass=True)
            assert ar["ok"] and abs(ar["offset"] - 2.20) <= 0.10, ar
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            shutil.rmtree(rdir, ignore_errors=True)

        # SSE exits quickly when stop_evt is set
        st_resp = urllib.request.urlopen("http://127.0.0.1:%d/events" % port, timeout=3)
        st_resp.readline()
        t_set = time.perf_counter()
        dl.ENGINE.stop_evt.set()
        rem = st_resp.read(4096)
        st_resp.close()
        assert time.perf_counter() - t_set < 1.0, rem
    finally:
        dl.ENGINE.stop_evt.clear()
        srv.shutdown()


def t_m3_rt_sim_kernel_and_recommend():
    """M3: RT state machine, sub-frame edges, continuous vs non-continuous, hold-drop, chatter, profile, 30-grid <150ms."""
    import shutil, tempfile
    # 1. Fixed (1.2mm) vs RT (0.4/0.2) slow release + sub-frame interpolation accuracy < 1ms
    ts = [i * 0.01 for i in range(100)]
    depths = [0.0] * 100
    for i in range(10, 20):
        depths[i] = 3.5 * (i - 9) / 10.0
    for i in range(20, 40):
        depths[i] = 3.5
    for i in range(40, 75):
        depths[i] = max(0.0, 3.5 * (1.0 - (i - 39) / 35.0))
    sim_base = dl._rt_simulate_key(ts, depths, dl.DEFAULT_BASELINE_CFG)
    sim_rt = dl._rt_simulate_key(ts, depths, dl.DEFAULT_RT_CFG)
    b_t1 = sim_base["segments"][0]["t1"]
    r_t1 = sim_rt["segments"][0]["t1"]
    assert r_t1 < b_t1 - 0.10, (r_t1, b_t1)
    # Exact threshold crossing verification: slope = -3.5 / 0.35 = -10.0 mm/s from t=0.39 (3.5mm)
    # Fixed release at 1.20mm -> t = 0.39 + (3.5 - 1.20) / 10.0 = 0.6200s
    assert abs(b_t1 - 0.6200) <= 0.001, "subframe interp off: %r" % b_t1

    # 2. Continuous RT vs Non-continuous RT when re-pressing above act_mm without hitting top_dz
    ts2 = [i * 0.01 for i in range(40)]
    d2 = [0.0]*3 + [1.5, 2.0, 2.5, 2.5, 2.1, 1.8, 1.8, 2.2, 2.5, 2.5] + [0.0]*27
    s_cont = dl._rt_simulate_key(ts2, d2, {"act_mm": 1.2, "rt_up": 0.25, "rt_down": 0.25, "top_dz": 0.1, "bottom_dz": 0.0, "continuous": True})
    s_nonc = dl._rt_simulate_key(ts2, d2, {"act_mm": 1.2, "rt_up": 0.25, "rt_down": 0.25, "top_dz": 0.1, "bottom_dz": 0.0, "continuous": False})
    assert len(s_cont["segments"]) == 2 and len(s_nonc["segments"]) == 2
    # Also test dip below act_mm (1.2 -> 0.8 -> 1.1 -> 0.0): continuous retriggers at 0.8+0.25=1.05, non-continuous stays off!
    d2b = [0.0]*2 + [1.8, 1.8, 1.4, 0.8, 0.8, 1.10, 1.10, 0.0] + [0.0]*30
    sc2 = dl._rt_simulate_key(ts2, d2b, {"act_mm": 1.2, "rt_up": 0.25, "rt_down": 0.25, "top_dz": 0.1, "bottom_dz": 0.0, "continuous": True})
    sn2 = dl._rt_simulate_key(ts2, d2b, {"act_mm": 1.2, "rt_up": 0.25, "rt_down": 0.25, "top_dz": 0.1, "bottom_dz": 0.0, "continuous": False})
    assert len(sc2["segments"]) == 2 and len(sn2["segments"]) == 1, (len(sc2["segments"]), len(sn2["segments"]))

    # 3. Bottom deadzone & Hold Drop (3.50 -> 3.32 -> 3.50 jitter for 30ms)
    ts3 = [i * 0.01 for i in range(40)]
    d3 = [0.0, 2.0] + [3.50]*12 + [3.32, 3.32, 3.32] + [3.50]*12 + [0.0]*11
    sh_drop = dl._rt_simulate_key(ts3, d3, {"act_mm": 0.4, "rt_up": 0.10, "rt_down": 0.10, "top_dz": 0.1, "bottom_dz": 0.0})
    sh_safe1 = dl._rt_simulate_key(ts3, d3, {"act_mm": 0.4, "rt_up": 0.25, "rt_down": 0.25, "top_dz": 0.1, "bottom_dz": 0.0})
    sh_safe2 = dl._rt_simulate_key(ts3, d3, {"act_mm": 0.4, "rt_up": 0.10, "rt_down": 0.10, "top_dz": 0.1, "bottom_dz": 0.20})
    assert len(sh_drop["hold_drops"]) == 1, sh_drop
    assert len(sh_safe1["hold_drops"]) == 0 and len(sh_safe2["hold_drops"]) == 0

    # 4. Resting chatter (0.0 -> 0.25 -> 0.0 for 20ms)
    d4 = [0.0]*5 + [0.25, 0.25] + [0.0]*10
    ts4 = [i * 0.01 for i in range(len(d4))]
    sc_bad = dl._rt_simulate_key(ts4, d4, {"act_mm": 0.20, "rt_up": 0.15, "top_dz": 0.05})
    sc_ok = dl._rt_simulate_key(ts4, d4, {"act_mm": 0.40, "rt_up": 0.15, "top_dz": 0.05})
    assert len(sc_bad["chatter"]) == 1 and len(sc_ok["chatter"]) == 0

    # 5. Finger profile quantiles
    d5 = [0.16]*20 + [0.0]*5 + [3.40]*5 + [3.40, 3.22, 3.40]*6 + [0.0]*5
    ts5 = [i * 0.01 for i in range(len(d5))]
    prof = dl._rt_finger_profile(ts5, d5)
    assert abs(prof["resting_p95"] - 0.16) <= 0.02, prof
    assert abs(prof["hold_jitter_p95"] - 0.18) <= 0.02, prof
    assert prof["peak_p50"] >= 3.30, prof

    # 6. Recommend engine with jitter (0.18mm) + chatter (0.22mm) + 6,000-frame benchmark (<150ms)
    dl.ENGINE = dl.Engine()
    stamp = "20261129-061000-rt3"
    rdir = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(rdir)
    try:
        with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  schema_version=2  wide matrix 100 Hz\n")
            f.write("t_s,wall,A,D,W\n")
            for i in range(6000):
                t = i * 0.01
                cyc = i % 100
                a = 0.22 if cyc in (2, 3) else (3.40 if 10 <= cyc <= 40 else 0.0)
                if 20 <= cyc <= 25:
                    a = 3.22  # 0.18mm hold jitter
                d = 3.40 if 48 <= cyc <= 78 else 0.0
                if 58 <= cyc <= 63:
                    d = 3.22
                f.write("%.3f,2026-11-29T06:10:00.000,%.2f,%.2f,0.00\n" % (t, a, d))
        with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=14800\n")
            f.write("t_s,dx,dy,btn,wheel\n")
            for sec in range(0, 60, 2):
                f.write("%.6f,0,0,1,0\n%.6f,0,0,0,0\n" % (sec + 0.45, sec + 0.50))
        t0_b = time.perf_counter()
        rec, code = dl.ENGINE.wb_rt_recommend({"stamp": stamp})
        dt_ms = (time.perf_counter() - t0_b) * 1000.0
        assert code == 200 and rec["ok"], rec
        bal = rec["tiers"]["balanced"]["cfg"]
        saf = rec["tiers"]["safe"]["cfg"]
        assert bal["act_mm"] >= 0.40 and bal["rt_up"] >= 0.20, bal
        assert saf["act_mm"] >= bal["act_mm"] and saf["rt_up"] >= bal["rt_up"], (saf, bal)
        assert rec.get("caveats") and len(rec["caveats"]) >= 2
        assert dt_ms < 150.0, "6000-frame recommend too slow: %.1f ms" % dt_ms
    finally:
        shutil.rmtree(rdir, ignore_errors=True)


def t_m4_m5_rt_api_and_ui_contract():
    """M4+M5: /wb/rt_sim & /wb/rt_recommend endpoints, auth/405/400 guards, & /, /wb UI/JS checks."""
    import re, shutil, subprocess, tempfile, urllib.error
    from collections import Counter
    dl.ENGINE = dl.Engine()
    stamp = "20261129-063000-rtui"
    rdir = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(rdir)
    try:
        with io.open(os.path.join(rdir, "wide.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  schema_version=2  wide matrix 100 Hz\nt_s,wall,A,D,W,Shift\n")
            for i in range(600):
                t = i * 0.01
                a = 3.4 if (50 <= i <= 95 or 200 <= i <= 250) else 0.0
                d = 3.4 if (90 <= i <= 140 or 255 <= i <= 300) else 0.0
                f.write("%.3f,2026-11-29T06:30:00.000,%.2f,%.2f,0.00,0.00\n" % (t, a, d))
        with io.open(os.path.join(rdir, "mouse.csv"), "w", encoding="utf-8") as f:
            f.write("# tool=depth-live  mouse_span=14800\nt_s,dx,dy,btn,wheel\n0.970000,0,0,1,0\n1.020000,0,0,0,0\n2.520000,0,0,1,0\n2.570000,0,0,0,0\n")

        srv, port = start_server()
        try:
            # Security guards: GET -> 405, POST without token -> 403, invalid JSON -> 400
            for path in ("/wb/rt_sim", "/wb/rt_recommend"):
                try:
                    fetch(port, path)
                    raise AssertionError("expected 405 on GET %s" % path)
                except urllib.error.HTTPError as exc:
                    assert exc.code == 405, (path, exc.code)
                try:
                    fetch(port, path, method="POST")
                    raise AssertionError("expected 403 without token on %s" % path)
                except urllib.error.HTTPError as exc:
                    assert exc.code == 403, (path, exc.code)
                bad_req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=b"{not-json", method="POST")
                bad_req.add_header("X-Depth-Token", dl.ENGINE.token)
                try:
                    urllib.request.urlopen(bad_req, timeout=5)
                    raise AssertionError("expected 400 on bad json")
                except urllib.error.HTTPError as exc:
                    assert exc.code == 400

            def _post(path, payload):
                req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=json.dumps(payload).encode("utf-8"), method="POST")
                req.add_header("X-Depth-Token", dl.ENGINE.token)
                return json.loads(urllib.request.urlopen(req, timeout=10).read().decode("utf-8"))

            sim = _post("/wb/rt_sim", {"stamp": stamp, "keys": ["A", "D", "W"], "pair": ["A", "D"], "cfg": dl.DEFAULT_RT_CFG})
            assert sim["ok"] and "delta" in sim["summary"] and "A" in sim["tracks"] and sim.get("caveats"), sim
            rec = _post("/wb/rt_recommend", {"stamp": stamp})
            assert rec["ok"] and all(k in rec["tiers"] for k in ("safe", "balanced", "pro")), rec
            assert "ad" in rec["groups"] and rec.get("caveats")

            q = chr(34)
            tmp = tempfile.mkdtemp(prefix="rt-js-")
            try:
                for idx_u, path in enumerate(("/", "/wb")):
                    html_doc = fetch(port, path)[1].decode("utf-8")
                    ids = re.findall(r'\bid=' + q + r'([^' + q + r']+)' + q, html_doc)
                    dups = {k: v for k, v in Counter(ids).items() if v > 1}
                    assert not dups, (path, dups)
                    if path == "/":
                        assert "openRtCalModal" in html_doc and "startRtCal" in html_doc
                    else:
                        for tok in ("runRtRecommend", "applyRtCfg", "copyRtSummary", "openWbCalModal", "rtTierCards", "rtAnomList", "rtCaveats"):
                            assert tok in html_doc, tok
                    for ji, js in enumerate(re.findall(r"<script>(.*?)</script>", html_doc, re.S)):
                        jp = os.path.join(tmp, "p%d_%d.js" % (idx_u, ji))
                        with io.open(jp, "w", encoding="utf-8") as f:
                            f.write(js)
                        subprocess.check_call(["node", "--check", jp])
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
        finally:
            srv.shutdown()
    finally:
        shutil.rmtree(rdir, ignore_errors=True)


def t_export_guard():
    kf = load("frames", os.path.join(HERE, "kb-frames.py"))
    with tempfile.TemporaryDirectory() as tmp:
        target = os.path.join(tmp, "frames")
        os.mkdir(target)
        marker = os.path.join(target, "keep.txt")
        with open(marker, "wb") as f:
            f.write(b"preserve")
        argv = ["kb-frames.py", os.path.join(HERE, "sample", "sample-wide.csv"),
                "-o", target, "--jobs", "1", "--end", "0.01"]
        with patch.object(sys, "argv", argv + ["--png-only"]), patch.object(kf.shutil, "rmtree") as rm:
            assert kf.main() == 2
            rm.assert_not_called()
        with patch.object(sys, "argv", argv), patch.object(kf, "encode_segments", return_value=5):
            assert kf.main() != 0 and not os.path.exists(target + ".mov")
        with open(target + ".mov", "wb") as f:
            f.write(b"old")
        with patch.object(sys, "argv", argv):
            assert kf.main() == 2
        with open(marker, "rb") as f:
            assert f.read() == b"preserve"
        with open(target + ".mov", "rb") as f:
            assert f.read() == b"old"


def t_recording_retry_and_idle():
    e = dl.Engine()
    e.start_recording()
    e.on_mouse(1, 0)
    e.last_client = 0
    with patch.object(e, "save_recording", return_value=None) as save:
        assert not e.request_quit(None) and not e.request_quit(None)
        assert save.call_count == 2 and e.rec_pending
        assert not e.start_recording() and len(e.rec_mouse) == 1
        # Simulate two timer iterations without leaving an idle thread running.
        with patch.object(dl.time, "sleep", side_effect=[None, StopIteration]):
            try:
                e.run_idle_exit(1, None)
            except StopIteration:
                pass
        assert not e.stop_io.is_set()
    path = e.stop_recording()
    assert path and not e.rec_pending and e.stop_recording() == path
    assert e.request_quit(None)


def t_recording_calibration_session():
    dl.ENGINE = e = dl.Engine()
    srv, port = start_server()
    def post(path, status=200):
        try:
            code, body = api(port, path)
        except urllib.error.HTTPError as exc:
            code, body = exc.code, exc.read()
        assert code == status, (path, code, body)
        return json.loads(body)
    try:
        first = post("/rec/start")["session"]
        e.on_depth(time.perf_counter(), 31, 2.0)
        e.on_mouse(1, 0)
        assert post("/rec/start")["session"] == first
        post("/rec/start?cal=1", 409)
        assert len(e.rec) == len(e.rec_mouse) == 1
        with patch.object(e, "save_recording", return_value=None):
            post("/rec/stop", 409)
            post("/rec/start", 409)
        saved = post("/rec/stop")["stamp"]
        session = post("/rec/start?cal=1")["session"]
        post("/rec/stop?session=" + first, 409)
        assert e.recording
        post("/rec/stop?session=" + session, 422)
        session = post("/rec/start?cal=1")["session"]
        e.on_depth(time.perf_counter(), 31, 1.5)
        stamp = post("/rec/stop?session=" + session)["stamp"]
        assert stamp and stamp != saved and stamp == e.wb_manifest()[0]["stamp"]
    finally:
        srv.shutdown()
        srv.server_close()


def t_rt_interpolation_and_runs():
    for ts, depths in (([0, .01, .02], [0, 3.5, 0]), ([0, .01, .015, .02], [0, 3.5, 1.75, 0])):
        actual = dl._rt_simulate_key(ts, depths, dl.DEFAULT_RT_CFG)["segments"][0]["t1"]
        assert abs(actual - .010857) < .0001, actual
    import random
    rng = random.Random(42)
    depths = [x for _ in range(150) for x in [rng.choice([0, .05, .4, 1.2, 3.5])] * rng.randint(1, 20)]
    ts = [i * .01 for i in range(len(depths))]
    ix = dl._rt_run_indices(depths)
    assert ix is not None
    for cfg in (dl.DEFAULT_RT_CFG, dl.DEFAULT_BASELINE_CFG, {"continuous": False}, {"bottom_dz": .5}):
        assert dl._rt_simulate_key(ts, depths, cfg, False) == dl._rt_simulate_key(ts, depths, cfg, False, ix)


def t_rt_windows_and_cache():
    e = dl.Engine()
    stamp = "20261129-062000-test"
    root = os.path.join(dl.recordings_dir(), stamp)
    os.makedirs(root)
    with open(os.path.join(root, "wide.csv"), "w") as f:
        f.write("t_s,wall,A,D,W\n")
        for i in range(3000):
            f.write("%.3f,x,%d,0,%d\n" % (i / 100, 3 if 20 < i < 60 else 0, 3 if 2510 < i < 2590 else 0))
    params = dict(stamp=stamp, t0=25, t1=26)
    with patch.object(e, "_load_wide_table", wraps=e._load_wide_table) as read:
        rec, code = e.wb_rt_recommend(params)
        assert code == 200 and rec["groups"]["ad"]["recommended"] is None
        assert rec["tier_keys"] == ["W"] and rec["groups"]["ws"]["presses"] == 1
        assert e.wb_rt_sim(params)[0]["tracks"]["W"]["sim_segments"]
        assert len(e._rt_window["ts"]) == 101
        assert e.wb_rt_recommend(params)[0] == rec and read.call_count == 1
        assert e.wb_rt_recommend(dict(params, t0=5, t1=6))[1] == 422
        assert e.wb_rt_recommend({"stamp": stamp})[1] == 200
        with open(os.path.join(root, "mouse.csv"), "w") as f:
            f.write("t_s,dx,dy,btn,wheel\n25.3,0,0,1,0\n")
        updated = e.wb_rt_recommend({"stamp": stamp})[0]["tiers"]["balanced"]["summary"]
        assert updated["shots"] == 1 and updated["still_pct"] == 0 and read.call_count == 4


def t_csv_hold_schema():
    kf = load("frames", os.path.join(HERE, "kb-frames.py"))
    rows = "t_s,wall,A,D\n0,x,3.50,0.00\n0.01,x,0.00,3.50\n0.02,x,0.00,3.50\n"
    for head, val in [("# tool=depth-live  schema_version=2  hold_emitted=1\n", 0), ("", 3.5)]:
        with patch("builtins.open", return_value=io.StringIO(head + rows)):
            assert kf.load_csv("wide.csv")[0]["A"][1] == (.01, val)


def t_prores_pipe():
    import shutil, subprocess
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        return
    with tempfile.TemporaryDirectory() as tmp:
        prefix = os.path.join(tmp, "prores-test")
        os.mkdir(prefix + "-seg")
        for mode in ("pipe", "png"):
            target = prefix if mode == "pipe" else prefix + "-standard"
            cmd = [sys.executable, os.path.join(HERE, "kb-frames.py"),
                   os.path.join(HERE, "sample", "sample-wide.csv"), "--jobs", "2",
                   "--fps", "30", "--end", "1.5", "--size", "320x240", "-o", target]
            proc = subprocess.run(cmd + (["--pipe"] if mode == "pipe" else []),
                                  capture_output=True, text=True, errors="replace", timeout=60)
            assert proc.returncode == 0, (proc.stdout, proc.stderr)
            info = subprocess.check_output(["ffprobe", "-v", "error", "-select_streams", "v:0",
                                            "-show_entries", "stream=pix_fmt,nb_frames", "-of", "json",
                                            target + ".mov"])
            stream = json.loads(info)["streams"][0]
            assert stream["pix_fmt"].startswith("yuva") and int(stream["nb_frames"]) == 46, stream
            assert not os.path.exists(target)
        assert os.path.isdir(prefix + "-seg")


def t_mouse_segment_headroom():
    e = dl.Engine()
    e.max_rec_mouse = 100
    e.start_recording()
    for _ in range(80):
        e.on_mouse(1, 0)
    assert e._capacity_ready.is_set()
    worker = threading.Thread(target=e.run_capacity_save, daemon=True)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while not e._last_segment and time.monotonic() < deadline:
            time.sleep(.02)
        assert e._last_segment and e.recording and not e.rec_mouse
        m = e.wb_manifest()[0]
        assert m["mouse_samples"] == 80 and m["mouse_dropped"] == 0
        assert e.stop_recording() == e._last_segment
    finally:
        e.stop_io.set()
        e._capacity_ready.set()
        worker.join(2)


def main():
    print("depth monitor user-workflow gate tests")
    gates = [
        # 1. 主监测页 / 实时行程、RT/SOCD、改绑与设置持久化、关页自动退出
        ("HID auto-wake protocol + control interface select", t_hid_auto_wake_protocol),
        ("RT release preserves true travel", t_rt_release_preserves_true_travel),
        ("SOCD hold + silent fallback zero", t_socd_hold_and_silent_fallback),
        ("multi-key hold writer + firmware switch-zero", t_hold_without_mapping),
        ("settings persistence + bind/unbind flow", t_user_settings_and_bind_unbind_flow),
        ("foreground game auto-record lifecycle", t_game_auto_record_lifecycle),
        ("close browser tab auto-exits backend", t_user_close_page_auto_exits),
        # 2. 直播设备 /overlay & /overlay/mouse（自定义键、预设切换、鼠标配置、OBS/UIPI 兼容）
        ("overlay custom keys + preset switch + JS check", t_user_overlay_custom_keys_and_preset_switch),
        ("mouse overlay CEF compat + UIPI fallback", t_mouse_overlay_cef_compat_and_uipi_fallback),
        # 3. 键鼠同步录制、自动分段保存防丢、长录制内存上限与完整性
        ("P0 press metrics + frozen recording contract", t_p0_press_metrics_and_frozen_recording_contract),
        ("synced mouse record + wb replay + legacy", t_sync_mouse_record_and_wb_replay),
        ("autosave preserves inflight events", t_autosave_preserves_inflight_events),
        ("autosave failure restores buffers", t_autosave_failure_restores_buffers),
        ("rapid click and wheel preserved", t_rapid_click_and_wheel_preserved),
        ("mouse memory cap, mouse-only & integrity", t_mouse_memory_cap_and_mouse_only_and_integrity),
        # 4. 素材工作台 /wb（历史切换删除、FPS 急停/开火诊断、长文件 LOD 与离屏缓存）
        ("workbench history switch & delete flow", t_user_workbench_history_switch_and_delete),
        ("workbench FPS diagnosis analysis", t_wb_fps_analysis),
        ("workbench combat highlight detection", t_wb_highlight_detection),
        ("M3 RT simulator kernel + 30-grid recommend", t_m3_rt_sim_kernel_and_recommend),
        ("M4+M5 RT APIs + sandbox UI + 30s cal", t_m4_m5_rt_api_and_ui_contract),
        ("workbench long-file LOD + offscreen cache", t_wb_long_file_lod_and_fast_meta),
        ("workbench video align + Range 206 stream", t_wb_video_align_and_range_stream),
        ("workbench Phase 2 composite & 3-track export", t_wb_phase2_video_composite_and_tracks_export),
        # 5. 视频与网页导出（键鼠透明帧、WebM VP9 透明、多进程一致性、kb-viz）
        ("kb-frames mouse overlay + WebM VP9 + kb-viz", t_kb_frames_mouse_overlay_and_webm),
        ("render alpha + multiprocess match", t_render_alpha_and_multiprocess_match),
        # 6. 安全与单实例运行保护
        ("M1 P0 stability + security guard", t_m1_p0_stability_and_security),
        ("M2 P1 HTTP + SSE + audio hardening", t_m2_p1_http_sse_and_audio_hardening),
        ("single instance guard", t_single_instance_guard),
        ("quit protection (token + 409 on save fail)", t_quit_http_409_when_save_fails),
        ("local origin/host security guard", t_cross_origin_state_change_rejected),
        ("export preserves existing files", t_export_guard),
        ("repeated failed quit + retry + idle", t_recording_retry_and_idle),
        ("recording sessions + calibration HTTP", t_recording_calibration_session),
        ("RT multiple crossings + flat-run parity", t_rt_interpolation_and_runs),
        ("RT group activity, windows + cache", t_rt_windows_and_cache),
        ("CSV schema-aware hold", t_csv_hold_schema),
        ("mouse capacity auto-segment", t_mouse_segment_headroom),
        ("ProRes pipe and PNG parity", t_prores_pipe),
    ]
    for name, fn in gates:
        check(name, fn)
    if "--full" in sys.argv:
        registered = {fn for _, fn in gates}
        for name, fn in list(globals().items()):
            if name.startswith("t_") and callable(fn) and fn not in registered:
                with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, DEPTH_MONITOR_HOME=home):
                    dl.ENGINE = dl.Engine()
                    check(name, fn)
    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    if FAIL:
        for name, exc in FAIL:
            print("  - %s: %r" % (name, exc))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
