"""End-to-end smoke test: start EOS with a fresh data directory, plan, check EOSdash, stop.

Usage: python smoke.py [--python PYTHON]

PYTHON is the interpreter that has akkudoktoreos installed (default: this one).
Exit code 0 means every step passed. Uses only the standard library.
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

EOS_PORT = 18503
DASH_PORT = 18504
BASE = f"http://127.0.0.1:{EOS_PORT}"
DASH = f"http://127.0.0.1:{DASH_PORT}"

DEVICES = {
    "batteries": {
        "bat1": {
            "profile_adjustment": {"nominal_capacity_wh": 8000, "max_charge_power_w": 5000},
            "charge_rates": [0.0, 0.25, 0.5, 0.75, 1.0],
            "min_soc_percentage": 10,
        }
    },
    "electric_vehicles": {
        "ev1": {
            "profile_adjustment": {"nominal_capacity_wh": 60000, "max_charge_power_w": 7000},
            "charge_rates": [0.0, 0.375, 0.5, 0.75, 1.0],
            "min_soc_percentage": 80,
        }
    },
    "inverters": {"inv1": {"battery_id": "bat1", "profile_adjustment": {"nominal_power_w": 8000}}},
    "home_appliances": {"dishwasher": {"consumption_wh": 1500, "duration_h": 2}},
}
SOC = {"bat1": 55, "ev1": 10}

results: list[tuple[str, bool, str]] = []


def http(method: str, url: str, body: object = None, timeout: float = 120) -> tuple[int, str]:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def step(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail[:400]}", flush=True)
    return ok


def wait_for(url: str, seconds: float) -> tuple[bool, str]:
    end = time.monotonic() + seconds
    last = ""
    while time.monotonic() < end:
        try:
            status, text = http("GET", url, timeout=5)
            if status == 200:
                return True, text
            last = f"HTTP {status}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        time.sleep(2)
    return False, last


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    parser = argparse.ArgumentParser()
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()

    eos_dir = tempfile.mkdtemp(prefix="eos-smoke-")
    env = {
        **os.environ,
        "EOS_DIR": eos_dir,
        "EOS_CONFIG_DIR": eos_dir,
        "EOS_SERVER__HOST": "127.0.0.1",
        "EOS_SERVER__PORT": str(EOS_PORT),
        "EOS_SERVER__EOSDASH_HOST": "127.0.0.1",
        "EOS_SERVER__EOSDASH_PORT": str(DASH_PORT),
        "PYTHONUTF8": "1",
    }
    log_path = os.path.join(eos_dir, "server-stdout.log")
    log = open(log_path, "w", encoding="utf-8")
    flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
    started = time.monotonic()
    before_shutdown = 10**9
    proc = subprocess.Popen(
        [args.python, "-m", "akkudoktoreos.server.eos"],
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=flags,
    )
    try:
        ok, text = wait_for(f"{BASE}/v1/health", 240)
        step("EOS server answers /v1/health", ok, f"after {time.monotonic() - started:.0f}s {text[:200]}")
        if not ok:
            return 1

        status, text = http("GET", f"{BASE}/v1/config")
        step("GET /v1/config", status == 200, f"HTTP {status}")

        settings = {
            "general": {"latitude": 52.52, "longitude": 13.405},
            "prediction": {"hours": 48},
            "optimization": {
                "horizon_hours": 24,
                "tail_horizon_hours": 0,
                "terminal_value_mode": "FIXED",
                "interval_sec": 3600,
            },
            "devices": DEVICES,
        }
        status, text = http("PUT", f"{BASE}/v1/config", settings)
        step("PUT /v1/config with devices", status == 200, f"HTTP {status} {'' if status == 200 else text}")

        pv = [0.0] * 6 + [500.0, 1500.0, 3000.0, 4500.0, 5500.0, 6000.0] * 1
        pv = (pv + [5500.0, 4500.0, 3000.0, 1500.0, 500.0] + [0.0] * 7) * 2
        body = {
            "soc": SOC,
            "forecasts": {
                "pv_forecast_wh": pv[:48],
                "total_load": [600.0] * 48,
                "electricity_price_per_wh": [0.0003 if h % 24 in range(17, 21) else 0.00025 for h in range(48)],
                "feed_in_tariff_per_wh": [0.00008] * 48,
            },
        }
        t0 = time.monotonic()
        status, text = http("POST", f"{BASE}/v1/optimize", body, timeout=600)
        step("POST /v1/optimize", status == 200, f"HTTP {status} in {time.monotonic() - t0:.1f}s {'' if status == 200 else text}")

        status, text = http("GET", f"{BASE}/v1/energy-management/plan")
        n = 0
        if status == 200:
            try:
                n = len(json.loads(text).get("instructions", []))
            except ValueError:
                pass
        step("GET plan has instructions", status == 200 and n > 0, f"HTTP {status}, {n} instructions")

        status, text = http("GET", f"{BASE}/v1/energy-management/optimization/solution/OHMRAKEL42")
        step("GET OHMRAKEL42 solution", status == 200, f"HTTP {status}")

        ok, text = wait_for(f"{DASH}/eosdash/health", 120)
        step("EOSdash answers /eosdash/health", ok, text[:200])
        for page in ("/", "/eosdash/plan", "/eosdash/prediction", "/eosdash/admin", "/eosdash/configuration"):
            try:
                status, text = http("GET", f"{DASH}{page}", timeout=60)
            except Exception as e:  # noqa: BLE001
                status, text = 0, str(e)
            step(f"EOSdash page {page}", status == 200 and "Traceback" not in text, f"HTTP {status}")

        status, text = http("POST", f"{BASE}/v1/admin/cache/save")
        step("POST /v1/admin/cache/save", status == 200, f"HTTP {status}")
        status, text = http("POST", f"{BASE}/v1/admin/database/save")
        step("POST /v1/admin/database/save", status == 200, f"HTTP {status} {'' if status == 200 else text[:200]}")

        log.flush()
        with open(log_path, encoding="utf-8", errors="replace") as f:
            before_shutdown = len(f.read().splitlines())
        try:
            status, _ = http("POST", f"{BASE}/v1/admin/server/shutdown", timeout=30)
        except Exception as e:  # noqa: BLE001
            status = 0
        try:
            proc.wait(timeout=60)
            step("Server shuts down via API", True, f"exit {proc.returncode}")
        except subprocess.TimeoutExpired:
            step("Server shuts down via API", False, "still running after 60s")
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=30)
        log.close()
        with open(log_path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        def errors(part: list[str]) -> list[str]:
            return [l for l in part if "Traceback" in l or "| ERROR" in l or "CRITICAL" in l]

        bad = errors(lines[:before_shutdown])
        step("Server log has no ERROR/Traceback while running", not bad, "; ".join(bad[:5]))
        bad = errors(lines[before_shutdown:])
        step("Server log has no ERROR/Traceback on shutdown", not bad, "; ".join(bad[:5]))
        print("---- last 60 server log lines ----")
        print("\n".join(lines[-80:]))

    failed = [r for r in results if not r[1]]
    print(f"\nSUMMARY: {len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
