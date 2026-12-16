"""
Order Server - Bazar.com (Lab 2: replicated)
============================================

Handles purchases and keeps a persistent log of every order in a CSV file.
Two copies (replicas) of this server run, each with its own orders.csv.

Endpoints
---------
POST /purchase/<item_id>   buy one copy of a book
GET  /orders               list every order (all replicas have the same list)
POST /replicate_order      internal: another order replica sends a new order

Purchase flow
-------------
1. Ask a catalog replica to decrement the stock by one
   (PUT /update/<id> {"quantity_delta": -1}). The catalog primary does the
   stock check and the decrement atomically and answers 409 if the book is
   sold out, so a separate "GET /info" round trip is not needed any more.
2. Append the order to data/orders.csv.
3. Send the order to the other order replica(s) so their logs stay identical.

Catalog replicas are used in round-robin order; if one does not answer, the
next one is tried.

Every purchase has a unique "request_id", made by the front-end. A retry uses
the same id, so the catalog decrements the stock only once, and the order log
holds only one order per id.

Environment
-----------
REPLICA_ID     name used in logs and order ids (default "order1")
CATALOG_URLS   comma-separated catalog replica addresses
PEER_URLS      comma-separated addresses of the other order replicas
DATA_DIR, PORT as in Lab 1
"""

import csv
import itertools
import logging
import os
import threading
import time
import uuid
from datetime import datetime, timezone

import requests
from flask import Flask, jsonify, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
ORDERS_FILE = os.path.join(DATA_DIR, "orders.csv")
FIELDS = ["order_id", "item_id", "title", "price", "replica", "timestamp", "request_id"]

REPLICA_ID = os.environ.get("REPLICA_ID", "order1")
CATALOG_URLS = [u.strip().rstrip("/") for u in os.environ.get(
    "CATALOG_URLS", "http://127.0.0.1:5001,http://127.0.0.1:5003").split(",") if u.strip()]
PEER_URLS = [u.strip().rstrip("/") for u in os.environ.get("PEER_URLS", "").split(",") if u.strip()]
# The catalog may start a write at most START_WITHIN seconds after we send it and
# its own calls take up to 2 s more, so a write that is applied is always answered
# within TIMEOUT. (Machines need roughly synchronised clocks.)
START_WITHIN = 2
TIMEOUT = 4.5
PUSH_TIMEOUT = 1  # copying an order to the other replica

logging.basicConfig(level=logging.INFO, format=f"%(asctime)s [{REPLICA_ID.upper()}] %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)
log = logging.getLogger("order")

app = Flask(__name__)
lock = threading.Lock()          # protects the orders file and the order counter
next_catalog = itertools.count()  # round-robin position over CATALOG_URLS
rr_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# CSV storage helpers
# --------------------------------------------------------------------------- #
def init_storage():
    """Create the orders file with a header row if it does not exist yet."""
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(ORDERS_FILE):
        with open(ORDERS_FILE, "w", newline="", encoding="utf-8") as f:
            csv.DictWriter(f, fieldnames=FIELDS).writeheader()
        return
    with open(ORDERS_FILE, newline="", encoding="utf-8") as f:
        old_format = csv.DictReader(f).fieldnames != FIELDS
    if old_format:  # file from before request_id was added
        save_orders(read_orders())


def save_orders(rows):
    """Rewrite the whole log (temp file + rename). Caller must hold the lock."""
    tmp = ORDERS_FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows({k: o.get(k) or "" for k in FIELDS} for o in rows)
    os.replace(tmp, ORDERS_FILE)


def read_orders():
    """Return every order in the log. Caller must hold the lock."""
    with open(ORDERS_FILE, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def write_order(order):
    """Append one order unless it is already in the log. Caller must hold the lock.

    If a purchase was retried, both replicas may have made an order for the same
    request_id. Both keep the one with the smaller order_id, so the logs agree.
    """
    rows = read_orders()
    if any(o["order_id"] == order["order_id"] for o in rows):
        return False
    for i, o in enumerate(rows):
        if order.get("request_id") and o["request_id"] == order["request_id"]:
            if order["order_id"] < o["order_id"]:
                rows[i] = order
                save_orders(rows)
            return False
    with open(ORDERS_FILE, "a", newline="", encoding="utf-8") as f:
        csv.DictWriter(f, fieldnames=FIELDS).writerow({k: order.get(k) or "" for k in FIELDS})
    return True


def new_order(item_id, title, price, request_id):
    """Create and store a new order. The id is "<replica>-<n>", so the two
    replicas never hand out the same id. If this request already has an order,
    that order is returned instead."""
    with lock:
        rows = read_orders()
        for o in rows:
            if o["request_id"] == request_id:
                log.info("request %s already has order %s", request_id, o["order_id"])
                return o
        mine = max((int(o["order_id"].rsplit("-", 1)[1]) for o in rows
                    if o["replica"] == REPLICA_ID), default=0)
        order = {
            "order_id": f"{REPLICA_ID}-{mine + 1}",
            "item_id": item_id,
            "title": title,
            "price": price,
            "replica": REPLICA_ID,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "request_id": request_id,
        }
        write_order(order)
    return order


def sync_from_peers():
    """At start-up, copy orders this replica missed while it was down."""
    added = 0
    for peer in PEER_URLS:
        try:
            remote = requests.get(f"{peer}/orders", timeout=2).json()
        except requests.RequestException:
            continue
        with lock:
            for o in remote:
                added += write_order(o)
    if added:
        log.info("start-up sync: copied %d order(s) from peers", added)


# --------------------------------------------------------------------------- #
# Calls to other components
# --------------------------------------------------------------------------- #
def catalog_update(item_id, body):
    """Send a write to a catalog replica (round-robin, with fail-over).

    Trying again after a timeout is safe because the body has a request_id.
    """
    timed_out = False
    with rr_lock:
        start = next(next_catalog)
    for i in range(len(CATALOG_URLS)):
        url = CATALOG_URLS[(start + i) % len(CATALOG_URLS)]
        try:
            r = requests.put(f"{url}/update/{item_id}", timeout=TIMEOUT,
                             json={**body, "expires": time.time() + START_WITHIN})
            if r.status_code != 503:
                return r, None
            log.warning("catalog %s could not do the write: %s", url, r.text.strip())
        except requests.RequestException as e:
            log.warning("catalog %s unreachable: %s", url, e)
            timed_out = timed_out or isinstance(e, requests.ReadTimeout)
    return None, 504 if timed_out else 503


def replicate_order(order):
    """Send a new order to the other order replica(s)."""
    for peer in PEER_URLS:
        try:
            requests.post(f"{peer}/replicate_order", json=order, timeout=PUSH_TIMEOUT)
        except requests.RequestException as e:
            log.warning("replicate order %s to %s failed: %s", order["order_id"], peer, e)


# --------------------------------------------------------------------------- #
# REST endpoints
# --------------------------------------------------------------------------- #
@app.route("/purchase/<int:item_id>", methods=["POST"])
def purchase(item_id):
    # Step 1: decrement the stock (atomic check-and-decrement in the catalog).
    request_id = (request.get_json(silent=True) or {}).get("request_id") or uuid.uuid4().hex
    r, error = catalog_update(item_id, {"quantity_delta": -1, "request_id": request_id})
    if r is None:
        return jsonify({"error": "catalog server unavailable"}), error
    if r.status_code == 404:
        log.info("purchase item=%d failed: no such item", item_id)
        return jsonify({"error": f"item {item_id} not found"}), 404
    if r.status_code == 409:
        log.info("purchase item=%d failed: out of stock", item_id)
        return jsonify({"error": "out of stock", "title": r.json().get("title")}), 409
    if not r.ok:
        return jsonify({"error": "catalog update failed"}), 502
    book = r.json()

    # Step 2 and 3: record the order and copy it to the other replica.
    order = new_order(item_id, book["title"], book["price"], request_id)
    replicate_order(order)
    log.info("bought book %s (order %s, %d left)", book["title"], order["order_id"], book["quantity"])
    return jsonify({"message": f"bought book {book['title']}", "order": order,
                    "timing": book.get("timing")})


@app.route("/replicate_order", methods=["POST"])
def replicate_in():
    """Internal: store an order that another replica created."""
    order = request.get_json(silent=True) or {}
    with lock:
        added = write_order(order)
    if added:
        log.info("replicated order %s from %s", order["order_id"], order["replica"])
    return jsonify({"ok": True})


@app.route("/orders", methods=["GET"])
def orders():
    with lock:
        return jsonify(read_orders())


if __name__ == "__main__":
    init_storage()
    sync_from_peers()
    port = int(os.environ.get("PORT", 5002))
    log.info("Order replica %s listening on port %d (catalogs=%s, peers=%s)",
             REPLICA_ID, port, CATALOG_URLS, PEER_URLS)
    app.run(host="0.0.0.0", port=port, threaded=True)
