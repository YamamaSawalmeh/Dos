"""
Run all five services locally (without Docker), then run the client.

    python run_local.py            # start everything, run the client demo, stop
    python run_local.py bench      # start everything, run the experiments, stop
    python run_local.py serve      # start everything and keep it running (Ctrl+C to stop)

Services and ports:
    front-end 5000 | catalog1 (primary) 5001 | catalog2 (backup) 5003
    order1 5002    | order2 5004

Data is written to a fresh temporary folder, so every run starts from the seed
catalog. Each service's log is printed at the end.
"""

import os
import subprocess
import sys
import tempfile
import time

import requests

ROOT = os.path.dirname(os.path.abspath(__file__))
C1, C2 = "http://127.0.0.1:5001", "http://127.0.0.1:5003"
O1, O2 = "http://127.0.0.1:5002", "http://127.0.0.1:5004"
FE = "http://127.0.0.1:5000"

# name -> (code folder, environment, health-check URL)
SERVICES = {
    "catalog1": ("catalog", {"REPLICA_ID": "catalog1", "PORT": "5001", "PEER_URLS": C2,
                             "FRONTEND_URL": FE}, C1 + "/catalog"),
    "catalog2": ("catalog", {"REPLICA_ID": "catalog2", "PORT": "5003", "PRIMARY_URL": C1,
                             "PEER_URLS": C1, "FRONTEND_URL": FE}, C2 + "/catalog"),
    "order1": ("order", {"REPLICA_ID": "order1", "PORT": "5002", "PEER_URLS": O2,
                         "CATALOG_URLS": f"{C1},{C2}"}, O1 + "/orders"),
    "order2": ("order", {"REPLICA_ID": "order2", "PORT": "5004", "PEER_URLS": O1,
                         "CATALOG_URLS": f"{C1},{C2}"}, O2 + "/orders"),
    "frontend": ("frontend", {"PORT": "5000", "CATALOG_URLS": f"{C1},{C2}",
                              "ORDER_URLS": f"{O1},{O2}"}, FE + "/cache"),
}


def wait_until_up(url, seconds=15):
    end = time.time() + seconds
    while time.time() < end:
        try:
            requests.get(url, timeout=1)
            return True
        except requests.RequestException:
            time.sleep(0.3)
    return False


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "demo"
    tmp = tempfile.mkdtemp(prefix="bazar-")
    procs, logs = {}, {}
    try:
        for name, (folder, extra_env, health_url) in SERVICES.items():
            env = {**os.environ, **extra_env, "PYTHONUNBUFFERED": "1",
                   "DATA_DIR": os.path.join(tmp, name)}
            logs[name] = open(os.path.join(tmp, f"{name}.log"), "w+", encoding="utf-8")
            procs[name] = subprocess.Popen(
                [sys.executable, os.path.join(ROOT, folder, "app.py")],
                env=env, stdout=logs[name], stderr=subprocess.STDOUT)
            if not wait_until_up(health_url):
                print(f"{name} did not start; see {logs[name].name}")
                return 1

        client = os.path.join(ROOT, "client")
        if mode == "demo":
            subprocess.run([sys.executable, os.path.join(client, "client.py"), "demo"])
        elif mode == "bench":
            subprocess.run([sys.executable, os.path.join(client, "benchmark.py")] + sys.argv[2:])
        else:
            print("All services are up. Press Ctrl+C to stop.")
            while True:
                time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs.values():
            p.terminate()
            p.wait()

    if mode == "demo":
        for name, f in logs.items():
            f.seek(0)
            lines = [l for l in f.read().splitlines() if f"[{name.upper()}]" in l]
            print(f"\n===== {name} log =====")
            print("\n".join(lines))
    for f in logs.values():
        f.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
