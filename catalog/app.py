"""
Catalog Server - Bazar.com (Lab 2: replicated)
==============================================

Keeps the book catalog (stock, price and topic of every book) in a CSV file
and exposes it over HTTP REST. Two copies (replicas) of this server run, each
with its own CSV file.

Replication protocol: primary-backup
------------------------------------
* Reads (search, info) are answered by whichever replica receives them.
* Every write goes through ONE replica, the primary. A backup that receives a
  write forwards it to the primary (PRIMARY_URL). This way all writes are
  ordered in one place and two replicas can never both sell the last copy.
* For each write the primary, while holding its lock:
    1. sends an invalidate request for the book to the front-end cache
       (server push, done BEFORE the write as the lab asks),
    2. applies the write to its own CSV file,
    3. sends the new state of the book to every backup (PUT /replicate/<id>),
    4. only then replies, so after a write returns all replicas agree.
* Every book carries a version number that grows with every write. The
  front-end uses it so a slow reply carrying an old version is never put back
  into the cache after the invalidation.

Idempotent writes
-----------------
A caller that gets no reply cannot know whether its write was applied, so it
sends the write again with the same "request_id". The primary stores the ids of
the last writes inside the row of the book (column "recent"), together with the
result. If an id arrives twice, the saved result is returned and the stock is
not changed again. Because the ids are part of the row, they are saved in the
same file write as the stock and are copied to the backup with it.

Endpoints
---------
GET  /search/<topic>        query-by-subject -> [{"id", "title"}, ...]
GET  /info/<item_id>        query-by-item    -> {"id", "title", "topic", "quantity", "price", "version"}
PUT  /update/<item_id>      write. JSON body, any of:
                              {"price": 45}             set a new price
                              {"quantity": 20}          set stock to an exact value
                              {"quantity_delta": -1}    add/remove stock (restock or sale)
                            optional, for safe retries:
                              "request_id"   the same id is applied only once
                              "expires"      time (seconds since the epoch) after
                                             which the write must not start
PUT  /replicate/<item_id>   internal: primary -> backup, the full new state of one book
GET  /catalog               the whole catalog (debugging, and state sync at start-up)

Environment
-----------
REPLICA_ID     name used in logs (default "catalog1")
PRIMARY_URL    address of the primary; empty means "I am the primary"
PEER_URLS      comma-separated addresses of the other catalog replicas
FRONTEND_URL   where to send cache invalidations (default http://127.0.0.1:5000)
DATA_DIR, PORT as in Lab 1
"""

import csv
import logging
import os
import re
import shutil
import threading
import time

import requests
from flask import Flask, jsonify, request

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("DATA_DIR", os.path.join(BASE_DIR, "data"))
CATALOG_FILE = os.path.join(DATA_DIR, "catalog.csv")
SEED_FILE = os.path.join(BASE_DIR, "seed_catalog.csv")
FIELDS = ["id", "title", "topic", "quantity", "price", "version", "recent"]
KEEP_REQUESTS = 100  # request ids remembered per book

REPLICA_ID = os.environ.get("REPLICA_ID", "catalog1")
PRIMARY_URL = os.environ.get("PRIMARY_URL", "").rstrip("/")
PEER_URLS = [u.strip().rstrip("/") for u in os.environ.get("PEER_URLS", "").split(",") if u.strip()]
FRONTEND_URL = os.environ.get("FRONTEND_URL", "http://127.0.0.1:5000").rstrip("/")
IS_PRIMARY = PRIMARY_URL == ""
TIMEOUT = 4.5
PUSH_TIMEOUT = 1  # calls made while holding the lock (invalidate, replicate)

logging.basicConfig(level=logging.INFO, format=f"%(asctime)s [{REPLICA_ID.upper()}] %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)  # hide per-request access lines
log = logging.getLogger("catalog")

app = Flask(__name__)

# Flask serves every request in its own thread, so all reads and writes of the
# CSV file go through this lock. On the primary the lock is held for the whole
# write (invalidate + write + replicate), so writes are applied one at a time
# in the same order on every replica.
lock = threading.Lock()


# --------------------------------------------------------------------------- #
# CSV storage helpers
# --------------------------------------------------------------------------- #
def init_storage():
    """Create the data file from the seed file if it does not exist yet."""
    os.makedirs(DATA_DIR, exist_ok=True)
    if not os.path.exists(CATALOG_FILE):
        shutil.copy(SEED_FILE, CATALOG_FILE)
        log.info("Created %s from seed file", CATALOG_FILE)


def load_catalog():
    """Read the CSV file and return {id: book_dict}. Caller must hold the lock."""
    books = {}
    with open(CATALOG_FILE, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            books[int(row["id"])] = {
                "id": int(row["id"]),
                "title": row["title"],
                "topic": row["topic"],
                "quantity": int(row["quantity"]),
                "price": float(row["price"]),
                "version": int(row.get("version") or 0),
                "recent": row.get("recent") or "",
            }
    return books


def save_catalog(books):
    """Write the catalog back to disk (temp file + rename). Caller must hold the lock."""
    tmp = CATALOG_FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        for book_id in sorted(books):
            writer.writerow(books[book_id])
    os.replace(tmp, CATALOG_FILE)


def public(book):
    """The book as clients see it, without the internal request ids."""
    return {k: v for k, v in book.items() if k != "recent"}


def find_request(book, request_id):
    """Return the result of a write that was already applied, or None.

    "recent" is a space-separated list of "<request_id>,<quantity>,<price>,<version>".
    """
    for entry in book["recent"].split():
        rid, quantity, price, version = entry.split(",")
        if rid == request_id:
            return {**public(book), "quantity": int(quantity),
                    "price": float(price), "version": int(version)}
    return None


def remember_request(book, request_id):
    """Add a request id and its result to the row of the book."""
    entry = f"{request_id},{book['quantity']},{book['price']},{book['version']}"
    book["recent"] = " ".join((book["recent"].split() + [entry])[-KEEP_REQUESTS:])


def sync_from_peers():
    """At start-up, copy any newer book versions from the other replicas.

    This lets a replica that was down catch up on the writes it missed.
    """
    with lock:
        books = load_catalog()
        changed = 0
        for peer in PEER_URLS:
            try:
                remote = requests.get(f"{peer}/catalog", timeout=2).json()
            except requests.RequestException:
                continue  # peer not up yet; nothing to copy
            for b in remote:
                mine = books.get(b["id"])
                if mine is None or b["version"] > mine["version"]:
                    books[b["id"]] = b
                    changed += 1
        if changed:
            save_catalog(books)
            log.info("start-up sync: copied %d newer book(s) from peers", changed)


# --------------------------------------------------------------------------- #
# Calls to other components
# --------------------------------------------------------------------------- #
def invalidate_cache(item_id, version):
    """Server push: tell the front-end to drop this book from its cache."""
    try:
        requests.post(f"{FRONTEND_URL}/invalidate/{item_id}",
                      json={"version": version}, timeout=PUSH_TIMEOUT)
    except requests.RequestException as e:
        log.warning("invalidate item=%d failed: %s", item_id, e)


def replicate(book):
    """Send the new state of one book to every backup replica."""
    for peer in PEER_URLS:
        try:
            requests.put(f"{peer}/replicate/{book['id']}", json=book, timeout=PUSH_TIMEOUT)
        except requests.RequestException as e:
            # The backup is down. It will catch up with sync_from_peers() when it restarts.
            log.warning("replicate item=%d to %s failed: %s", book["id"], peer, e)


# --------------------------------------------------------------------------- #
# REST endpoints
# --------------------------------------------------------------------------- #
@app.route("/search/<path:topic>", methods=["GET"])
def search(topic):
    """Query-by-subject: return id and title of every book in the topic."""
    with lock:
        books = load_catalog()
    result = [
        {"id": b["id"], "title": b["title"]}
        for b in books.values()
        if b["topic"].lower() == topic.strip().lower()
    ]
    log.info("search topic=%r -> %d result(s)", topic, len(result))
    return jsonify(result)


@app.route("/info/<int:item_id>", methods=["GET"])
def info(item_id):
    """Query-by-item: return all details of one book."""
    with lock:
        book = load_catalog().get(item_id)
    if book is None:
        log.info("info item=%d -> not found", item_id)
        return jsonify({"error": f"item {item_id} not found"}), 404
    log.info("info item=%d -> quantity=%d price=%s v%d",
             item_id, book["quantity"], book["price"], book["version"])
    return jsonify(public(book))


@app.route("/update/<int:item_id>", methods=["PUT"])
def update(item_id):
    """Write the price and/or stock of a book.

    A negative quantity_delta that would make stock go below zero is rejected
    with 409 Conflict; the order server uses this to fail a purchase of a book
    that is sold out.
    """
    body = request.get_json(silent=True) or {}
    request_id = body.get("request_id")
    if request_id is not None and not re.fullmatch(r"[\w-]{1,64}", str(request_id)):
        return jsonify({"error": "bad request_id"}), 400

    # A backup does not write on its own: it passes the write to the primary.
    if not IS_PRIMARY:
        log.info("update item=%d %s -> forwarded to primary", item_id, body)
        try:
            r = requests.put(f"{PRIMARY_URL}/update/{item_id}", json=body, timeout=TIMEOUT)
        except requests.RequestException as e:
            log.error("primary unreachable: %s", e)
            return jsonify({"error": "primary catalog unavailable"}), 503
        return jsonify(r.json()), r.status_code

    with lock:
        books = load_catalog()
        book = books.get(item_id)
        if book is None:
            return jsonify({"error": f"item {item_id} not found"}), 404

        # A retry of a write we already applied: give the same answer again.
        done = find_request(book, request_id) if request_id else None
        if done is not None:
            log.info("update item=%d request %s already applied, not repeated", item_id, request_id)
            return jsonify(done)
        # A frozen replica can deliver a write long after its sender gave up.
        if "expires" in body and time.time() > body["expires"]:
            log.info("update item=%d rejected: request expired", item_id)
            return jsonify({"error": "request expired"}), 503

        # Work out the new state first so a rejected write changes nothing.
        new = dict(book)
        if "price" in body:
            new["price"] = float(body["price"])
        if "quantity" in body:
            new["quantity"] = int(body["quantity"])
        if "quantity_delta" in body:
            new["quantity"] += int(body["quantity_delta"])
        if new["quantity"] < 0:
            log.info("update item=%d rejected: out of stock", item_id)
            return jsonify({"error": "out of stock", "title": book["title"],
                            "quantity": book["quantity"]}), 409
        new["version"] = book["version"] + 1
        if request_id:
            remember_request(new, request_id)

        # 1. invalidate the cache before touching the database file
        t0 = time.perf_counter()
        invalidate_cache(item_id, new["version"])
        t1 = time.perf_counter()
        # 2. write locally
        books[item_id] = new
        save_catalog(books)
        t2 = time.perf_counter()
        # 3. keep the backup(s) in sync
        replicate(new)
        t3 = time.perf_counter()

    timing = {"invalidate_ms": round((t1 - t0) * 1000, 2),
              "write_ms": round((t2 - t1) * 1000, 2),
              "replicate_ms": round((t3 - t2) * 1000, 2)}
    log.info("update item=%d %s -> quantity=%d price=%s v%d %s",
             item_id, body, new["quantity"], new["price"], new["version"], timing)
    return jsonify({**public(new), "timing": timing})


@app.route("/replicate/<int:item_id>", methods=["PUT"])
def replicate_in(item_id):
    """Internal: apply a write that the primary already made."""
    book = request.get_json(silent=True) or {}
    with lock:
        books = load_catalog()
        current = books.get(item_id)
        # Ignore a message older than what we already have (e.g. a resend).
        if current is not None and book.get("version", 0) <= current["version"]:
            return jsonify(current)
        books[item_id] = {k: book.get(k, "") for k in FIELDS}
        save_catalog(books)
    log.info("replicate item=%d from primary -> quantity=%d price=%s v%d",
             item_id, book["quantity"], book["price"], book["version"])
    return jsonify(books[item_id])


@app.route("/catalog", methods=["GET"])
def whole_catalog():
    """Return the full catalog."""
    with lock:
        books = load_catalog()
    return jsonify(list(books.values()))


if __name__ == "__main__":
    init_storage()
    sync_from_peers()
    port = int(os.environ.get("PORT", 5001))
    log.info("Catalog replica %s (%s) listening on port %d, peers=%s",
             REPLICA_ID, "primary" if IS_PRIMARY else f"backup of {PRIMARY_URL}", port, PEER_URLS)
    # threaded=True: each request runs in its own thread (concurrent requests)
    app.run(host="0.0.0.0", port=port, threaded=True)
