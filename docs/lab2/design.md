# Bazar.com Lab 2: Replication, Caching and Consistency

Distributed Operating Systems, Fall 2026 | Yamama Sawalma, Lama Damere

## 1. Overview

Lab 2 makes the Lab 1 store faster under a higher load. The catalog now has seven books: the three new ones are *How to finish Project 3 on time*, *Why theory classes are so hard* and *Spring in the Pioneer Valley*. The system runs as five Python/Flask services, each in its own Docker container, and they talk only through HTTP REST with JSON:

| Service | Host port | Role |
|---|---|---|
| front-end | 5000 | The only entry point. It holds the in-memory LRU cache and load-balances requests to the replicas. It is not replicated. |
| catalog1 | 5001 | Catalog replica and **primary**. All writes are ordered here. |
| catalog2 | 5003 | Catalog replica and **backup**. It serves reads and forwards writes to catalog1. |
| order1, order2 | 5002, 5004 | Order replicas. Each one handles purchases and keeps a full copy of the order log. |

![Architecture](architecture.png)

Each replica has its own CSV file (`catalog.csv` or `orders.csv`) on its own Docker volume, so the data really is copied twice.

## 2. How it works

**Reads (info, search).** The front-end first looks in its cache. On a **hit** it answers at once without any network call. On a **miss** it sends the request to the next catalog replica in round-robin order, stores the reply in the cache and returns it. Every reply has an `X-Cache: HIT | MISS | OFF` header, so the client can see what happened.

**Purchases.** The front-end sends the purchase to the next order replica (round-robin). That order replica sends `PUT /update/<id> {"quantity_delta": -1}` to a catalog replica, again round-robin. The catalog primary checks and decrements the stock atomically, or answers *409 out of stock*. The order replica then gives the order a unique id (`order1-7`, `order2-3`, …), writes it to its CSV file and copies it to the other order replica with `POST /replicate_order`.

**Restock and price changes.** These are `PUT /update/<id>` through the front-end. They are writes, so they never use the cache.

**Catalog replication (primary-backup).** A backup that receives a write forwards it to the primary. The primary holds its lock for the whole write and does four things in order:

1. It sends `POST /invalidate/<id>` to the front-end **before** writing (server push).
2. It writes its own CSV file.
3. It sends the new state of the book to the backup with `PUT /replicate/<id>`.
4. It replies.

Because all writes go through one lock in one place, the replicas apply them in the same order, and two replicas can never both sell the last copy. Because the reply comes only after step 3, any read after a write returns sees the new value on either replica.

**Cache consistency.** An invalidation removes `info:<id>` from the cache, so the next read is a miss and fetches fresh data. One race remains: a read can be sent to a replica just before a write and come back just after the invalidation. To close it, every book has a `version` that grows with each write. The invalidation carries the new version, and the cache refuses to store any reply with an older one. Search results are cached too. They hold only ids and titles, which never change, so they need no invalidation.

**LRU.** The cache is an `OrderedDict` with a capacity (`CACHE_SIZE`, default 100). A hit moves the entry to the end. When the cache is full, the least recently used entry is evicted.

**Idempotent purchases.** If a replica is frozen, the sender gets no reply and cannot know whether the purchase was applied. Sending it again could take two copies. So the front-end gives every write a unique `request_id`, and a retry on the other replica uses the same id. The catalog primary saves the id and the result in the row of the book, in the same file write as the stock, and replicates them with it. If an id arrives again, it returns the saved result and does not touch the stock. The order log also keeps one order per id.

**Fail-over and recovery.** If a replica does not answer, the front-end and the order servers try the next one. A replica that restarts asks its peers for their state (`GET /catalog`, `GET /orders`) and copies anything newer, so it catches up on writes it missed. This was tested by stopping catalog2, buying books and restarting it (`docs/lab2/failover_output.txt`).

## 3. Experiments

`client/benchmark.py` sends 200 requests per measurement from the host to the Docker containers and reports the times in milliseconds. The full output and data are in `docs/lab2/`.

| Request | avg | median | p95 |
|---|---|---|---|
| info, no cache | 10.2 | 9.0 | 22.9 |
| info, cache miss | 10.4 | 8.9 | 24.4 |
| info, cache hit | **6.9** | **5.1** | 20.9 |
| search, no cache / cache hit | 10.3 / 6.4 | 9.1 / 5.0 | 20.2 / 15.6 |
| buy, cache off / cache on | 28.5 / 30.4 | 27.7 / 29.3 | 39.8 / 45.5 |

![Response time with and without cache](latency_cache.png)

**How much does caching help?** A cache hit takes one network hop instead of two and skips the CSV read. The median info query drops from 9.0 to 5.1 ms (about 43%), and the average drops from 10.2 to 6.9 ms (1.5×). About 4.5 ms of every request is the host-to-Docker port-forwarding path, so the gain *inside* the system is larger than these numbers show. A miss costs the same as no cache (10.4 ms vs 10.2 ms), so the cache adds no measurable overhead.

**Overhead of consistency.** For each write, the catalog primary measured its own steps over 400 writes: invalidate 3.4 ms, CSV write 0.3 ms, replicate to the backup 3.9 ms. A purchase therefore pays about 7 ms for consistency, of its 28–30 ms total. With the cache on, a buy is about 2 ms slower, because the invalidated book has to be removed from a cache that holds it. The first read after an invalidation is a miss: 9.0 ms, against 5.3 ms for a hit.

**Consistency tests (all 9 pass).**

- A repeated read is a hit with the same data.
- A purchase, a restock and a price change each remove the book from the cache, and the next read is a miss with the new value.
- When all 7 books are cached, 7 purchases invalidate all of them.
- Both catalog replicas and both order logs are identical.
- 10 concurrent purchases of a book with 3 copies give exactly 3 successes, with stock 0 on both replicas.
- With capacity 3, LRU evicts the least recently used book.

## 4. Design trade-offs

- **Primary-backup instead of writing at any replica.** It is simple and gives strong consistency with no overselling. The cost is that every write passes through catalog1, and writes stop if catalog1 is down; reads still work.
- **Synchronous replication.** The buyer waits about 4 ms longer, but no reader can ever see two different stock values after a purchase.
- **Cache inside the front-end process.** This uses function calls instead of REST, so a hit is as cheap as possible. The cache is lost if the front-end restarts. That is safe, because the cache only holds copies.
- **Per-request round-robin.** It is easy and spreads load evenly. It does not adapt to a slow replica (least-loaded would).
- **Retry with a request id.** A purchase succeeds even when catalog2 or an order replica is frozen, but it is slower because of the timeout.
- **Known limitation.** If catalog1 itself is frozen, purchases fail with *504* and no stock is taken. With catalog2 frozen, some of many simultaneous purchases can also get *504*, because each write waits for the backup.
- **Order replicas are both active.** Order ids are prefixed with the replica name, so they never clash and no coordination is needed.

## 5. Possible improvements

- **Primary election.** If catalog1 fails, catalog2 could take over as primary, for example with a heartbeat and the Bully algorithm.
- **Persistent retry queue for replication.** A write that a backup missed would be resent until it arrives.
- **Least-loaded balancing, or more replicas.** The front-end could pick the least busy replica.
- **Time-to-live on cache entries.** This would protect the cache if an invalidation is lost.
- **Run behind a production server (gunicorn) and use SQLite.** Both would give faster I/O.

## 6. How to run

**With Docker:**

- `docker compose up -d --build` starts the five containers.
- `python client/client.py demo` runs the demo.
- `python client/benchmark.py` runs the experiments.

**Without Docker:**

- `pip install -r requirements.txt`, then `python run_local.py` (demo) or `python run_local.py bench` (experiments).
