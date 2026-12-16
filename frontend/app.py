"""
Front-end Server - Bazar.com (Lab 2: cache + load balancing)
============================================================

The only service clients talk to. It is NOT replicated. Compared with Lab 1
it does three new things:

1. In-memory cache (inside this process, used through plain function calls)
   The results of read requests (info and search) are kept in an LRU cache.
   A read is answered from the cache when possible and only goes to a catalog
   replica on a miss. Writes (purchase, update) always go to the back end.
   The catalog primary sends POST /invalidate/<id> before it changes a book,
   and the book is removed from the cache (server-push invalidation).

2. Load balancing
   There are two catalog replicas and two order replicas. Each request is sent
   to the next replica in round-robin order (per request). If that replica
   does not answer, the next one is tried (simple fail-over).

3. Idempotent writes
   Every purchase and update gets a unique "request_id" here. If a replica does
   not reply, the write is sent to the other replica with the same id, and the
   back end applies it only once.

Endpoints
---------
GET    /search/<topic>       cached read  -> catalog GET /search/<topic>
GET    /info/<item_id>       cached read  -> catalog GET /info/<item_id>
POST   /purchase/<item_id>   write        -> order   POST /purchase/<item_id>
PUT    /update/<item_id>     write        -> catalog PUT /update/<item_id> (restock / price)
GET    /orders               read         -> order   GET /orders
POST   /invalidate/<item_id> called by the catalog: drop the book from the cache
GET    /cache                cache statistics and contents
PUT    /cache                change settings: {"enabled": bool, "capacity": n}
DELETE /cache                empty the cache and reset the statistics

Every reply to search/info carries an X-Cache header: HIT, MISS or OFF.

Environment
-----------
CATALOG_URLS   comma-separated catalog replica addresses
ORDER_URLS     comma-separated order replica addresses
CACHE_ENABLED  "1" (default) or "0"
CACHE_SIZE     maximum number of cached entries (default 100)
"""

import itertools
import logging
import os
import threading
import uuid
from collections import OrderedDict

import requests
from flask import Flask, jsonify, request

CATALOG_URLS = [u.strip().rstrip("/") for u in os.environ.get(
    "CATALOG_URLS", "http://127.0.0.1:5001,http://127.0.0.1:5003").split(",") if u.strip()]
ORDER_URLS = [u.strip().rstrip("/") for u in os.environ.get(
    "ORDER_URLS", "http://127.0.0.1:5002,http://127.0.0.1:5004").split(",") if u.strip()]
READ_TIMEOUT = 3
WRITE_TIMEOUT = 12  # an order replica may itself try both catalog replicas

logging.basicConfig(level=logging.INFO, format="%(asctime)s [FRONTEND] %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)
log = logging.getLogger("frontend")

app = Flask(__name__)


# --------------------------------------------------------------------------- #
# LRU cache
# --------------------------------------------------------------------------- #
class LRUCache:
    """A thread-safe LRU cache of read results.

    Keys are ("info", id) or ("search", topic). An OrderedDict keeps the
    entries in least- to most-recently-used order, so evicting the oldest one
    is popitem(last=False).

    min_version[id] remembers the newest version the catalog announced in an
    invalidation. A reply carrying an older version (a read that was already on
    its way when the book changed) is not stored, so the cache never goes back
    to a stale value.
    """

    def __init__(self, capacity, enabled=True):
        self.capacity = capacity
        self.enabled = enabled
        self.lock = threading.Lock()
        self.data = OrderedDict()
        self.min_version = {}
        self.stats = {"hits": 0, "misses": 0, "invalidations": 0, "evictions": 0}

    def get(self, key):
        with self.lock:
            if key in self.data:
                self.data.move_to_end(key)  # now the most recently used
                self.stats["hits"] += 1
                return self.data[key]
            self.stats["misses"] += 1
            return None

    def put(self, key, value):
        with self.lock:
            if key[0] == "info" and value.get("version", 0) < self.min_version.get(key[1], 0):
                return  # stale reply, newer data exists
            self.data[key] = value
            self.data.move_to_end(key)
            while len(self.data) > self.capacity:
                old, _ = self.data.popitem(last=False)
                self.stats["evictions"] += 1
                log.info("cache evict %s (LRU)", old)

    def invalidate(self, item_id, version):
        """Drop the book from the cache. Search results hold only ids and
        titles, which never change, so they stay."""
        with self.lock:
            self.min_version[item_id] = max(version, self.min_version.get(item_id, 0))
            removed = self.data.pop(("info", item_id), None) is not None
            self.stats["invalidations"] += 1
        return removed

    def resize(self, capacity):
        with self.lock:
            self.capacity = capacity
            while len(self.data) > capacity:
                self.data.popitem(last=False)
                self.stats["evictions"] += 1

    def clear(self):
        with self.lock:
            self.data.clear()
            for k in self.stats:
                self.stats[k] = 0

    def snapshot(self):
        with self.lock:
            return {"enabled": self.enabled, "capacity": self.capacity, "size": len(self.data),
                    **self.stats, "keys": [f"{k[0]}:{k[1]}" for k in self.data]}


cache = LRUCache(int(os.environ.get("CACHE_SIZE", 100)),
                 os.environ.get("CACHE_ENABLED", "1") != "0")


# --------------------------------------------------------------------------- #
# Load balancing
# --------------------------------------------------------------------------- #
class RoundRobin:
    """Picks the replicas of one service in turn; skips a replica that is down."""

    def __init__(self, name, urls):
        self.name, self.urls = name, urls
        self.counter = itertools.count()
        self.lock = threading.Lock()

    def send(self, method, path, **kwargs):
        """Return (replica_url, response), or (None, HTTP error status).

        503: no replica could be reached. 504: a replica got the request but
        did not reply in time, so the result is unknown.
        """
        timeout = READ_TIMEOUT if method == "GET" else WRITE_TIMEOUT
        error = 503
        with self.lock:
            start = next(self.counter)
        for i in range(len(self.urls)):
            url = self.urls[(start + i) % len(self.urls)]
            try:
                return url, requests.request(method, url + path, timeout=timeout, **kwargs)
            except requests.RequestException as e:
                log.warning("%s replica %s unreachable: %s", self.name, url, e)
                if isinstance(e, requests.ReadTimeout):
                    error = 504
        return None, error


catalogs = RoundRobin("catalog", CATALOG_URLS)
orders = RoundRobin("order", ORDER_URLS)


def forward(balancer, method, path, **kwargs):
    """Send a request to the next replica and relay its JSON reply and status."""
    url, r = balancer.send(method, path, **kwargs)
    if url is None:
        return None, {"error": f"no {balancer.name} replica available"}, r
    log.info("%s %s -> %s (%d)", method, path, url, r.status_code)
    return url, r.json(), r.status_code


def write_body():
    """The JSON body of a write, with a request_id (the client may send its own)."""
    return {"request_id": uuid.uuid4().hex, **(request.get_json(silent=True) or {})}


def cached_read(key, path):
    """Answer a read from the cache, or from a catalog replica on a miss."""
    if not cache.enabled:
        _, body, status = forward(catalogs, "GET", path)
        return jsonify(body), status, {"X-Cache": "OFF"}

    hit = cache.get(key)
    if hit is not None:
        log.info("GET %s -> cache HIT", path)
        return jsonify(hit), 200, {"X-Cache": "HIT"}

    _, body, status = forward(catalogs, "GET", path)
    if status == 200:
        cache.put(key, body)
    return jsonify(body), status, {"X-Cache": "MISS"}


# --------------------------------------------------------------------------- #
# Client-facing endpoints
# --------------------------------------------------------------------------- #
@app.route("/search/<path:topic>", methods=["GET"])
def search(topic):
    return cached_read(("search", topic.strip().lower()), f"/search/{topic}")


@app.route("/info/<int:item_id>", methods=["GET"])
def info(item_id):
    return cached_read(("info", item_id), f"/info/{item_id}")


@app.route("/purchase/<int:item_id>", methods=["POST"])
def purchase(item_id):
    _, body, status = forward(orders, "POST", f"/purchase/{item_id}", json=write_body())
    return jsonify(body), status


@app.route("/update/<int:item_id>", methods=["PUT"])
def update(item_id):
    _, body, status = forward(catalogs, "PUT", f"/update/{item_id}",
                              json=write_body())
    return jsonify(body), status


@app.route("/orders", methods=["GET"])
def order_list():
    _, body, status = forward(orders, "GET", "/orders")
    return jsonify(body), status


# --------------------------------------------------------------------------- #
# Cache management
# --------------------------------------------------------------------------- #
@app.route("/invalidate/<int:item_id>", methods=["POST"])
def invalidate(item_id):
    version = int((request.get_json(silent=True) or {}).get("version", 0))
    removed = cache.invalidate(item_id, version)
    log.info("invalidate item=%d v%d -> %s", item_id, version,
             "removed from cache" if removed else "was not cached")
    return jsonify({"removed": removed})


@app.route("/cache", methods=["GET"])
def cache_stats():
    return jsonify(cache.snapshot())


@app.route("/cache", methods=["PUT"])
def cache_config():
    body = request.get_json(silent=True) or {}
    if "enabled" in body:
        cache.enabled = bool(body["enabled"])
    if "capacity" in body:
        cache.resize(int(body["capacity"]))
    log.info("cache settings -> enabled=%s capacity=%d", cache.enabled, cache.capacity)
    return jsonify(cache.snapshot())


@app.route("/cache", methods=["DELETE"])
def cache_clear():
    cache.clear()
    return jsonify(cache.snapshot())


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    log.info("Front-end listening on port %d (catalogs=%s, orders=%s, cache=%s size=%d)",
             port, CATALOG_URLS, ORDER_URLS, cache.enabled, cache.capacity)
    app.run(host="0.0.0.0", port=port, threaded=True)
