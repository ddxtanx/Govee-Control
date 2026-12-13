#!/usr/bin/env python3
"""Wake-ramp AFTERGLOW: completed ramp -> hold cold -> drift to warm.

Self-contained: spawns its own fake device + server, runs the
assertions, tears everything down.

  1. happy path: phase reaches "afterglow", kelvin drifts to the warm
     target, fake ends at that kelvin, no brightness packets sent
     during afterglow, state reports it.
  2. user turns the lamp OFF during the hold -> afterglow is skipped
     (never re-ignites via color packets) and the wake ends.
  3. manual DELETE during the hold -> instant stop, no warm drift.
"""
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY = sys.executable
fails = []


def api(path, method="GET", body=None):
    req = urllib.request.Request(
        "http://localhost:9091" + path, method=method,
        data=json.dumps(body or {}).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read())


def send_device(cmd, data):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.sendto(json.dumps({"msg": {"cmd": cmd, "data": data}}).encode(),
             ("127.0.0.1", 4003))
    s.close()


def check(label, cond, detail=""):
    print(f"  {'OK' if cond else 'FAIL'}  {label}  {detail}")
    if not cond:
        fails.append(label)


def wait(cond_fn, timeout, msg=""):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond_fn():
            return True
        time.sleep(0.3)
    return False


def kelvin_sends(log_path, mark=0):
    return [int(m.group(1)) for m in
            (re.search(r"colorTemInKelvin': (\d+)", l)
             for l in open(log_path).read().splitlines()[mark:]) if m]


tmp = tempfile.mkdtemp(prefix="ag_")
fake_log = os.path.join(tmp, "fake.log")
fake = open(fake_log, "w")
rig = [subprocess.Popen(
    [PY, os.path.join(ROOT, "tests", "fake_ip.py"), "127.0.0.1", "HAG"],
    stdout=subprocess.DEVNULL, stderr=fake),
    subprocess.Popen(
        [PY, os.path.join(ROOT, "govee_server.py")],
        env=dict(os.environ, GOVEE_CONFIG=os.path.join(ROOT, "test_config.json"),
                 GOVEE_PORT="9091"),
        stderr=subprocess.DEVNULL)]
try:
    for _ in range(60):
        try:
            urllib.request.urlopen("http://localhost:9091/healthz", timeout=1)
            break
        except Exception:
            time.sleep(0.25)

    # ---------- test 1: happy path ----------
    print("TEST 1: completed ramp -> hold -> warm drift")
    api("/wake_up", "POST", {"room": "bedroom", "minutes": 0.1,
                             "brightness": 80, "kelvin_start": 2700,
                             "kelvin": 6500, "warm_after": 0.05,
                             "warm_kelvin": 2700, "warm_minutes": 0.15})
    ok_phase = wait(lambda: api("/wake_up").get("phase") == "afterglow", 30, "")
    check("phase reaches afterglow", ok_phase)
    mark = len(open(fake_log).read().splitlines())
    ok_done = wait(lambda: not api("/wake_up")["running"], 40)
    check("wake ends after drift", ok_done, str(api("/wake_up").get("ends_at")))
    st = api("/wake_up")
    ks = kelvin_sends(fake_log, mark)
    check("warm drift sent descending kelvin to 2700",
          len(ks) >= 15 and ks[0] < 6500 and ks[-1] == 2700,
          f"first={ks[:2]} last={ks[-2:] if ks else None}")
    api("/refresh", "POST")
    dev = api("/devices/127.0.0.1")
    check("fake lamp left at warm kelvin, still on",
          dev["kelvin"] == 2700 and dev["on"] and dev["brightness"] > 0,
          str({k: dev[k] for k in ("kelvin", "on", "brightness")}))
    check("no brightness packets during afterglow",
          not any("RX brightness" in l for l in
                  open(fake_log).read().splitlines()[mark:]))
    check("stop_reason stays None", st.get("stop_reason") is None, str(st))

    # ---------- test 2: user turns off during hold -> skip ----------
    print("TEST 2: lamp turned off during the hold -> afterglow skipped")
    api("/wake_up", "POST", {"room": "bedroom", "minutes": 0.05,
                             "kelvin_start": 2700, "kelvin": 6500,
                             "warm_after": 1.0, "warm_kelvin": 2700,
                             "warm_minutes": 0.2})
    ok_phase = wait(lambda: api("/wake_up").get("phase") == "afterglow", 30, "")
    check("reached afterglow hold", ok_phase)
    mark2 = len(open(fake_log).read().splitlines())
    send_device("turn", {"value": 0})
    ok_done = wait(lambda: not api("/wake_up")["running"], 15)
    check("wake ends promptly (skipped, not forced)", ok_done)
    api("/refresh", "POST")
    dev = api("/devices/127.0.0.1")
    check("lamp stays OFF (never re-ignited)", dev["on"] is False, str(dev))
    ks2 = kelvin_sends(fake_log, mark2)
    check("no warm-drift color packets after the off",
          all(k >= 6300 for k in ks2), f"sends={ks2[:4]}")

    # ---------- test 3: manual cancel during hold ----------
    print("TEST 3: DELETE during hold -> instant stop, no drift")
    send_device("turn", {"value": 1})
    api("/wake_up", "POST", {"room": "bedroom", "minutes": 0.05,
                             "kelvin_start": 2700, "kelvin": 6500,
                             "warm_after": 1.0, "warm_kelvin": 2700,
                             "warm_minutes": 0.2})
    ok_phase = wait(lambda: api("/wake_up").get("phase") == "afterglow", 30, "")
    check("reached afterglow hold", ok_phase)
    mark3 = len(open(fake_log).read().splitlines())
    api("/wake_up", "DELETE")
    ok_done = wait(lambda: not api("/wake_up")["running"], 10)
    st = api("/wake_up")
    check("wake stops", ok_done)
    check("no lights_off reason for manual cancel",
          st.get("stop_reason") is None, str(st))
    ks3 = kelvin_sends(fake_log, mark3)
    check("no warm-drift color packets after cancel",
          all(k >= 6300 for k in ks3), f"sends={ks3[:4]}")
finally:
    for p in rig:
        p.terminate()
    fake.close()

print()
print("RESULT:", "ALL PASS" if not fails else f"FAILURES: {fails}")
sys.exit(1 if fails else 0)
