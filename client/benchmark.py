"""
Experiments for Lab 2: response time with/without cache, and cache consistency.

Run it while all services are up (Docker Compose or `python run_local.py serve`):

    python client/benchmark.py              # 200 requests per measurement
    python client/benchmark.py --n 500

or start everything, run it and stop with:

    python run_local.py bench

What it does
------------
1. Query latency: info and search requests with the cache OFF, then with the
   cache ON (cold first request = miss, then warm = hits).
2. Buy latency: purchases with the cache OFF and ON, plus the time the catalog
   primary spends on each step of a write (invalidate / write / replicate).
3. Cache consistency tests that print PASS/FAIL, and the latency of the first
   read after an invalidation (a cache miss) compared with a cache hit.

Results are printed and also written to docs/lab2/perf_results.md, docs/lab2/perf_results.json
and two plots (latency_cache.png, consistency_overhead.png) when
matplotlib is installed.
"""

import argparse
import json
import os
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ITEMS = list(range(1, 8))  # the 7 books
TOPICS = ["distributed systems", "undergraduate school"]

s = requests.Session()  # keep-alive, so we measure the servers and not TCP set-up


def timed(method, url, **kw):
    """Send one request; return (milliseconds, response)."""
    t0 = time.perf_counter()
    r = s.request(method, url, timeout=10, **kw)
    return (time.perf_counter() - t0) * 1000, r


def summary(ms):
    ms = sorted(ms)
    return {"n": len(ms), "avg": round(statistics.mean(ms), 2),
            "median": round(statistics.median(ms), 2),
            "p95": round(ms[max(0, int(len(ms) * 0.95) - 1)], 2),
            "min": round(ms[0], 2), "max": round(ms[-1], 2)}


# --------------------------------------------------------------------------- #
# Experiment 1 and 2: response time
# --------------------------------------------------------------------------- #
def set_cache(fe, enabled):
    s.put(f"{fe}/cache", json={"enabled": enabled})
    s.delete(f"{fe}/cache")


def query_latency(fe, n):
    res = {}
    # cache OFF: every read goes to a catalog replica
    set_cache(fe, False)
    res["info, no cache"] = summary([timed("GET", f"{fe}/info/{ITEMS[i % 7]}")[0] for i in range(n)])
    res["search, no cache"] = summary([timed("GET", f"{fe}/search/{TOPICS[i % 2]}")[0] for i in range(n)])

    # cache ON, cold: the first read of every item is a miss
    set_cache(fe, True)
    cold = []
    for _ in range(max(1, n // 7)):
        s.delete(f"{fe}/cache")
        cold += [timed("GET", f"{fe}/info/{i}")[0] for i in ITEMS]
    res["info, cache miss"] = summary(cold)

    # cache ON, warm: every read is a hit
    hits = [timed("GET", f"{fe}/info/{ITEMS[i % 7]}") for i in range(n)]
    assert all(r.headers["X-Cache"] == "HIT" for _, r in hits)
    res["info, cache hit"] = summary([ms for ms, _ in hits])
    [s.get(f"{fe}/search/{t}") for t in TOPICS]
    res["search, cache hit"] = summary([timed("GET", f"{fe}/search/{TOPICS[i % 2]}")[0] for i in range(n)])
    return res


def buy_latency(fe, n):
    res, steps = {}, {"invalidate_ms": [], "write_ms": [], "replicate_ms": []}
    s.put(f"{fe}/update/5", json={"quantity": 10 * n})  # enough stock for the test
    for enabled in (False, True):
        set_cache(fe, enabled)
        ms = []
        for _ in range(n):
            t, r = timed("POST", f"{fe}/purchase/5")
            assert r.status_code == 200, r.text
            ms.append(t)
            for k in steps:
                steps[k].append(r.json()["timing"][k])
        res["buy, cache " + ("on" if enabled else "off")] = summary(ms)
    return res, {k: summary(v) for k, v in steps.items()}


# --------------------------------------------------------------------------- #
# Experiment 3: cache consistency
# --------------------------------------------------------------------------- #
def consistency_tests(fe, catalogs, orders):
    results, hit_ms, miss_ms, inv_ms = [], [], [], []

    def check(name, ok, detail=""):
        results.append({"test": name, "pass": bool(ok), "detail": detail})
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))

    def info(i):
        t, r = timed("GET", f"{fe}/info/{i}")
        return t, r.headers.get("X-Cache"), r.json()

    def cached_keys():
        return s.get(f"{fe}/cache").json()["keys"]

    set_cache(fe, True)
    s.put(f"{fe}/update/1", json={"quantity": 20})

    # T1: a repeated read is served from the cache with the same data
    _, c1, b1 = info(1)
    t, c2, b2 = info(1)
    hit_ms.append(t)
    check("T1 second read of a book is a cache hit with the same data",
          c1 == "MISS" and c2 == "HIT" and b1 == b2, f"{c1} then {c2}")

    # T2: a purchase invalidates the book; the next read is a miss with the new stock
    s.post(f"{fe}/purchase/1")
    gone = "info:1" not in cached_keys()
    t, c, b = info(1)
    miss_ms.append(t)
    check("T2 purchase removes the book from the cache, next read sees new stock",
          gone and c == "MISS" and b["quantity"] == b2["quantity"] - 1,
          f"stock {b2['quantity']} -> {b['quantity']}, read was {c}")

    # T3: a restock (catalog update) invalidates too
    info(1)
    s.put(f"{fe}/update/1", json={"quantity_delta": 5})
    t, c, b3 = info(1)
    miss_ms.append(t)
    check("T3 restock invalidates the cached book", c == "MISS" and b3["quantity"] == b["quantity"] + 5,
          f"stock {b['quantity']} -> {b3['quantity']}")

    # T4: a price change invalidates too
    info(1)
    s.put(f"{fe}/update/1", json={"price": 42.5})
    t, c, b4 = info(1)
    miss_ms.append(t)
    check("T4 price update invalidates the cached book", c == "MISS" and b4["price"] == 42.5,
          f"price {b3['price']} -> {b4['price']}")

    # T5: fill the cache with every book, then buy each one: all are invalidated
    for i in ITEMS:
        s.put(f"{fe}/update/{i}", json={"quantity_delta": 1})  # make sure stock > 0
    before = {i: info(i)[2] for i in ITEMS}
    for i in ITEMS:
        hit_ms.append(info(i)[0])
    full = all(f"info:{i}" in cached_keys() for i in ITEMS)
    for i in ITEMS:
        s.post(f"{fe}/purchase/{i}")
    empty = not any(f"info:{i}" in cached_keys() for i in ITEMS)
    fresh = True
    for i in ITEMS:
        t, c, b = info(i)
        miss_ms.append(t)
        fresh &= c == "MISS" and b["quantity"] == before[i]["quantity"] - 1
    check("T5 cache filled with all 7 books, 7 purchases invalidate all of them",
          full and empty and fresh, f"filled={full}, emptied={empty}, fresh reads={fresh}")

    # T6: both catalog replicas and both order replicas hold the same data
    cats = [sorted(s.get(f"{u}/catalog").json(), key=lambda b: b["id"]) for u in catalogs]
    ords = [sorted(o["order_id"] for o in s.get(f"{u}/orders").json()) for u in orders]
    check("T6 catalog replicas are identical", all(c == cats[0] for c in cats),
          f"{len(cats)} replicas, {len(cats[0])} books")
    check("T6 order replicas are identical", all(o == ords[0] for o in ords),
          f"{len(ords)} replicas, {len(ords[0])} orders")

    # T7: concurrent purchases never oversell, and the replicas still agree
    s.put(f"{fe}/update/6", json={"quantity": 3})
    with ThreadPoolExecutor(max_workers=10) as pool:
        codes = list(pool.map(lambda _: requests.post(f"{fe}/purchase/6", timeout=10).status_code, range(10)))
    stocks = [s.get(f"{u}/info/6").json()["quantity"] for u in catalogs]
    _, c, b = info(6)
    check("T7 10 concurrent purchases of a book with 3 copies -> exactly 3 succeed",
          codes.count(200) == 3 and stocks == [0] * len(catalogs) and b["quantity"] == 0,
          f"{codes.count(200)} succeeded, replica stock={stocks}, front-end read={b['quantity']} ({c})")

    # T8: LRU replacement when the cache is full
    s.put(f"{fe}/cache", json={"capacity": 3})
    s.delete(f"{fe}/cache")
    for i in (1, 2, 3):
        info(i)
    info(1)          # 1 is now the most recently used, so 2 is the oldest
    info(4)          # cache is full -> evict the least recently used (2)
    keys = cached_keys()
    check("T8 LRU: with capacity 3, reading a 4th book evicts the least recently used",
          keys == ["info:3", "info:1", "info:4"], f"cache now {keys}")
    s.put(f"{fe}/cache", json={"capacity": 100})

    # Cost of one invalidate request, measured directly from the client
    for _ in range(50):
        inv_ms.append(timed("POST", f"{fe}/invalidate/7", json={"version": 0})[0])

    return results, {"hit after fill": summary(hit_ms), "miss after invalidation": summary(miss_ms),
                     "invalidate request": summary(inv_ms)}


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def table(title, rows):
    lines = [f"### {title}", "", "| Measurement | n | avg (ms) | median | p95 | min | max |",
             "|---|---|---|---|---|---|---|"]
    for name, r in rows.items():
        lines.append(f"| {name} | {r['n']} | {r['avg']} | {r['median']} | {r['p95']} | {r['min']} | {r['max']} |")
    return "\n".join(lines) + "\n"


def plots(query, buy, steps, cons, out):
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        print("matplotlib not installed: skipping plots")
        return
    grey, blue, green, orange = "#9AA5B1", "#1F4E79", "#2F7D4F", "#B5651D"

    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=150)
    names = ["info, no cache", "info, cache miss", "info, cache hit",
             "search, no cache", "search, cache hit", "buy, cache off", "buy, cache on"]
    data = {**query, **buy}
    vals = [data[n]["avg"] for n in names]
    colors = [grey, orange, green, grey, green, blue, blue]
    bars = ax.bar(range(len(names)), vals, color=colors)
    ax.bar_label(bars, fmt="%.1f", fontsize=8)
    ax.set_xticks(range(len(names)), [n.replace(", ", "\n") for n in names], fontsize=8)
    ax.set_ylabel("average response time (ms)")
    ax.set_title("Response time with and without the front-end cache")
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "latency_cache.png"))

    fig, ax = plt.subplots(figsize=(8, 3.8), dpi=150)
    names = ["hit after fill", "miss after invalidation", "invalidate request"]
    vals = [cons[n]["avg"] for n in names] + [steps[k]["avg"] for k in ("invalidate_ms", "write_ms", "replicate_ms")]
    labels = ["read: cache hit", "read: miss after\ninvalidation", "invalidate\n(client -> front-end)",
              "write: invalidate\nstep", "write: CSV\nwrite step", "write: replicate\nstep"]
    bars = ax.bar(range(len(vals)), vals, color=[green, orange, grey, orange, blue, blue])
    ax.bar_label(bars, fmt="%.1f", fontsize=8)
    ax.set_xticks(range(len(vals)), labels, fontsize=8)
    ax.set_ylabel("average time (ms)")
    ax.set_title("Cost of cache consistency")
    ax.spines[["top", "right"]].set_visible(False)
    fig.tight_layout()
    fig.savefig(os.path.join(out, "consistency_overhead.png"))
    print("wrote latency_cache.png and consistency_overhead.png")


def main():
    p = argparse.ArgumentParser(description="Bazar.com Lab 2 experiments")
    p.add_argument("--n", type=int, default=200, help="requests per measurement")
    p.add_argument("--frontend", default=os.environ.get("FRONTEND_URL", "http://127.0.0.1:5000"))
    p.add_argument("--catalogs", default=os.environ.get("CATALOG_URLS", "http://127.0.0.1:5001,http://127.0.0.1:5003"))
    p.add_argument("--orders", default=os.environ.get("ORDER_URLS", "http://127.0.0.1:5002,http://127.0.0.1:5004"))
    p.add_argument("--out", default=os.path.join(ROOT, "docs", "lab2"))
    a = p.parse_args()
    fe, catalogs, orders = a.frontend, a.catalogs.split(","), a.orders.split(",")
    os.makedirs(a.out, exist_ok=True)

    print(f"== Experiment 1: query response time ({a.n} requests each)")
    query = query_latency(fe, a.n)
    print(table("Query (read) response time", query))

    print(f"== Experiment 2: buy response time ({a.n} purchases each)")
    buy, steps = buy_latency(fe, a.n)
    print(table("Buy (write) response time", buy))
    print(table("Time spent by the catalog primary in each step of a write", steps))

    print("== Experiment 3: cache consistency tests")
    tests, cons = consistency_tests(fe, catalogs, orders)
    print()
    print(table("Cache hit vs. read after invalidation", cons))

    gain = query["info, no cache"]["avg"] / query["info, cache hit"]["avg"]
    passed = sum(t["pass"] for t in tests)
    verdict = (f"Caching makes an info query {gain:.1f}x faster on average "
               f"({query['info, no cache']['avg']} ms -> {query['info, cache hit']['avg']} ms). "
               f"Consistency tests passed: {passed}/{len(tests)}.")
    print(verdict)

    with open(os.path.join(a.out, "perf_results.md"), "w", encoding="utf-8") as f:
        f.write("# Lab 2 performance results\n\n" + verdict + "\n\n")
        f.write(table("Query (read) response time", query) + "\n")
        f.write(table("Buy (write) response time", buy) + "\n")
        f.write(table("Time spent by the catalog primary in each step of a write", steps) + "\n")
        f.write(table("Cache hit vs. read after invalidation", cons) + "\n")
        f.write("### Cache consistency tests\n\n| Test | Result | Detail |\n|---|---|---|\n")
        for t in tests:
            f.write(f"| {t['test']} | {'PASS' if t['pass'] else 'FAIL'} | {t['detail']} |\n")
    with open(os.path.join(a.out, "perf_results.json"), "w", encoding="utf-8") as f:
        json.dump({"query": query, "buy": buy, "write_steps": steps,
                   "consistency": cons, "tests": tests}, f, indent=2)
    plots(query, buy, steps, cons, a.out)
    return 0 if passed == len(tests) else 1


if __name__ == "__main__":
    raise SystemExit(main())
