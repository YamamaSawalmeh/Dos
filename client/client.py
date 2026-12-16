"""
Command-line client for Bazar.com
=================================

Runs on the host machine and talks to the front-end server over HTTP REST.

Usage
-----
    python client/client.py search "distributed systems"
    python client/client.py info 2
    python client/client.py purchase 2
    python client/client.py restock 2 10        # new stock arrives (catalog update)
    python client/client.py price 2 55          # change a price (catalog update)
    python client/client.py orders              # show the order log
    python client/client.py demo                # run a full scripted scenario
    python client/client.py concurrent 2 8      # 8 parallel purchases of item 2
    python client/client.py cache               # front-end cache statistics
    python client/client.py replicas 2          # item 2 on every catalog replica

All requests go to the front-end. Only the "replicas" command talks to the
replicas directly, to show that they hold the same data.

Addresses can be changed with --frontend / --catalogs / --orders or the
FRONTEND_URL / CATALOG_URLS / ORDER_URLS environment variables.
"""

import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

import requests

FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://127.0.0.1:5000")
CATALOG_URLS = os.environ.get("CATALOG_URLS", "http://127.0.0.1:5001,http://127.0.0.1:5003")
ORDER_URLS = os.environ.get("ORDER_URLS", "http://127.0.0.1:5002,http://127.0.0.1:5004")
LINE = "-" * 60


# --------------------------------------------------------------------------- #
# Calls to the servers. Each returns (status_code, json_body).
# --------------------------------------------------------------------------- #
last_cache = ""  # X-Cache header of the last reply (HIT / MISS / OFF)


def call(method, url, **kwargs):
    global last_cache
    try:
        r = requests.request(method, url, timeout=10, **kwargs)
        last_cache = r.headers.get("X-Cache", "")
        return r.status_code, r.json()
    except requests.RequestException as e:
        return None, {"error": f"cannot reach {url}: {e}"}


def do_search(topic):
    status, body = call("GET", f"{FRONTEND_URL}/search/{quote(topic)}")
    print(f"\n> search({topic!r})   [cache {last_cache}]")
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    if not body:
        print("  No books found for this topic.")
        return
    print(f"  {'ID':<4} TITLE")
    for book in body:
        print(f"  {book['id']:<4} {book['title']}")


def do_info(item_id):
    status, body = call("GET", f"{FRONTEND_URL}/info/{item_id}")
    print(f"\n> info({item_id})   [cache {last_cache}]")
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    print(f"  Title    : {body['title']}")
    print(f"  Topic    : {body['topic']}")
    print(f"  In stock : {body['quantity']}")
    print(f"  Price    : ${body['price']:.2f}")


def do_purchase(item_id, quiet=False):
    status, body = call("POST", f"{FRONTEND_URL}/purchase/{item_id}")
    if status == 200:
        msg = body["message"]
    else:
        msg = f"purchase failed: {body.get('error')}"
        if body.get("title"):
            msg += f" ({body['title']})"
    if not quiet:
        print(f"\n> purchase({item_id})")
        print(f"  {msg}")
    return status, msg


def do_restock(item_id, amount):
    print(f"\n> restock({item_id}, +{amount})")
    status, body = call("PUT", f"{FRONTEND_URL}/update/{item_id}",
                        json={"quantity_delta": amount})
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    print(f"  {body['title']} now has {body['quantity']} in stock")


def do_price(item_id, price):
    print(f"\n> set price({item_id}, {price})")
    status, body = call("PUT", f"{FRONTEND_URL}/update/{item_id}", json={"price": price})
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    print(f"  {body['title']} now costs ${body['price']:.2f}")


def do_orders():
    print("\n> orders")
    status, body = call("GET", f"{FRONTEND_URL}/orders")
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    if not body:
        print("  No orders yet.")
        return
    print(f"  {'ORDER':<11} {'ITEM':<5} {'PRICE':<8} TITLE")
    for o in body:
        print(f"  {o['order_id']:<11} {o['item_id']:<5} ${float(o['price']):<7.2f} {o['title']}")


def do_cache():
    print("\n> cache")
    status, body = call("GET", f"{FRONTEND_URL}/cache")
    if status != 200:
        print(f"  ERROR: {body.get('error')}")
        return
    print(f"  enabled={body['enabled']} size={body['size']}/{body['capacity']} "
          f"hits={body['hits']} misses={body['misses']} "
          f"invalidations={body['invalidations']} evictions={body['evictions']}")
    print(f"  cached: {', '.join(body['keys']) or '(empty)'}")


def do_replicas(item_id):
    """Ask every replica directly, to show they hold the same data."""
    print(f"\n> replicas({item_id})")
    for url in CATALOG_URLS.split(","):
        status, body = call("GET", f"{url}/info/{item_id}")
        if status == 200:
            print(f"  catalog {url:<24} stock={body['quantity']:<3} "
                  f"price=${body['price']:.2f} version={body['version']}")
        else:
            print(f"  catalog {url:<24} ERROR: {body.get('error')}")
    for url in ORDER_URLS.split(","):
        status, body = call("GET", f"{url}/orders")
        print(f"  order   {url:<24} " +
              (f"{len(body)} orders" if status == 200 else f"ERROR: {body.get('error')}"))


def do_concurrent(item_id, n):
    """Fire n purchases at the same time to show the server handles concurrency
    and never sells more copies than it has."""
    print(f"\n> {n} concurrent purchase({item_id}) requests")
    with ThreadPoolExecutor(max_workers=n) as pool:
        results = list(pool.map(lambda _: do_purchase(item_id, quiet=True), range(n)))
    for i, (_, msg) in enumerate(results, 1):
        print(f"  [{i}] {msg}")
    ok = sum(1 for s, _ in results if s == 200)
    print(f"  {ok} succeeded, {n - ok} failed")


def do_demo():
    """A scripted scenario that exercises every operation, including failures."""
    print(LINE + "\nBazar.com demo (Lab 2: replication + caching)\n" + LINE)
    call("DELETE", f"{FRONTEND_URL}/cache")  # start with an empty cache
    do_search("distributed systems")
    do_search("undergraduate school")    # includes the three new books
    do_search("undergraduate school")    # same query again -> cache HIT
    do_search("cooking")                 # topic with no books
    do_info(1)                           # MISS: fetched from a catalog replica
    do_info(1)                           # HIT: answered by the front-end cache
    do_info(5)
    do_info(99)                          # unknown item
    do_purchase(1)                       # catalog invalidates item 1 before writing
    do_info(1)                           # MISS again, and stock went down by one
    do_info(1)                           # HIT with the new value
    do_purchase(3)
    do_price(4, 30)                      # price update also invalidates
    do_info(4)
    do_replicas(1)                       # both catalog replicas agree
    # Sell out book 2, then try once more
    status, body = call("GET", f"{FRONTEND_URL}/info/2")
    stock = body.get("quantity", 0) if status == 200 else 0
    for _ in range(stock):
        do_purchase(2)
    do_purchase(2)                       # should fail: out of stock
    do_restock(2, 3)                     # new stock arrives
    do_purchase(2)                       # works again
    do_concurrent(2, 5)                  # only 2 copies left -> 2 succeed, 3 fail
    do_info(2)
    do_orders()
    do_replicas(2)                       # replicas still agree after the burst
    do_cache()
    print("\n" + LINE)


def main():
    global FRONTEND_URL, CATALOG_URLS, ORDER_URLS
    p = argparse.ArgumentParser(description="Bazar.com command-line client")
    p.add_argument("--frontend", default=FRONTEND_URL)
    p.add_argument("--catalogs", default=CATALOG_URLS, help="comma-separated replica URLs")
    p.add_argument("--orders", default=ORDER_URLS, help="comma-separated replica URLs")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("search").add_argument("topic")
    sub.add_parser("info").add_argument("item_id", type=int)
    sub.add_parser("purchase").add_argument("item_id", type=int)
    r = sub.add_parser("restock")
    r.add_argument("item_id", type=int)
    r.add_argument("amount", type=int)
    pr = sub.add_parser("price")
    pr.add_argument("item_id", type=int)
    pr.add_argument("price", type=float)
    sub.add_parser("orders")
    sub.add_parser("demo")
    c = sub.add_parser("concurrent")
    c.add_argument("item_id", type=int)
    c.add_argument("n", type=int)
    sub.add_parser("cache")
    sub.add_parser("replicas").add_argument("item_id", type=int)
    args = p.parse_args()

    FRONTEND_URL, CATALOG_URLS, ORDER_URLS = args.frontend, args.catalogs, args.orders

    if args.cmd == "search":
        do_search(args.topic)
    elif args.cmd == "info":
        do_info(args.item_id)
    elif args.cmd == "purchase":
        do_purchase(args.item_id)
    elif args.cmd == "restock":
        do_restock(args.item_id, args.amount)
    elif args.cmd == "price":
        do_price(args.item_id, args.price)
    elif args.cmd == "orders":
        do_orders()
    elif args.cmd == "demo":
        do_demo()
    elif args.cmd == "concurrent":
        do_concurrent(args.item_id, args.n)
    elif args.cmd == "cache":
        do_cache()
    elif args.cmd == "replicas":
        do_replicas(args.item_id)


if __name__ == "__main__":
    sys.exit(main())
