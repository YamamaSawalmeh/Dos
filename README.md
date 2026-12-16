# Bazar.com: A Multi-tier Online Book Store

Labs 1 and 2 of Distributed Operating Systems (Fall 2026).

Lab 2 adds three things on top of Lab 1:

- **Replication.** There are two catalog replicas (primary-backup) and two order replicas.
- **Caching.** The front-end keeps an in-memory LRU cache. Catalog replicas push an invalidation to it before every write, so the cache stays consistent.
- **Load balancing.** The front-end sends requests to the replicas in round-robin order and skips a replica that is down.

| Service | Host port | Folder | Role |
|---|---|---|---|
| front-end | 5000 | `frontend/` | cache + load balancer, the only entry point |
| catalog1 | 5001 | `catalog/` | catalog replica, **primary** (orders all writes) |
| catalog2 | 5003 | `catalog/` | catalog replica, backup |
| order1 | 5002 | `order/` | order replica |
| order2 | 5004 | `order/` | order replica |

A command-line client and the experiment script are in `client/`. The documents and outputs are in `docs/`:

- Lab 1: `docs/design.docx`
- Lab 2: `docs/lab2/`

## Requirements

- Docker with Docker Compose
- Python 3.10+ with `pip install -r requirements.txt`, for the client
- matplotlib, only for the plots of `benchmark.py`

## Run with Docker (recommended)

```bash
docker compose up -d --build
docker compose ps            # all five containers should be "Up"
```

Then use the client from the host:

```bash
python client/client.py search "undergraduate school"
python client/client.py info 5             # run twice: MISS, then HIT
python client/client.py purchase 5         # invalidates book 5 in the cache
python client/client.py restock 5 10       # new stock arrives
python client/client.py price 5 33         # change a price
python client/client.py orders             # list all orders
python client/client.py concurrent 2 10    # 10 purchases at the same time
python client/client.py cache              # cache statistics and contents
python client/client.py replicas 5         # book 5 on each replica: they agree
python client/client.py demo               # full scenario
python client/benchmark.py                 # Lab 2 experiments -> docs/lab2/
```

To see the logs, or to stop everything and reset the data:

```bash
docker compose logs -f
docker compose down -v
```

## Run without Docker

```bash
pip install -r requirements.txt
python run_local.py            # start all five services, run the demo, stop
python run_local.py bench      # start all five services, run the experiments, stop
python run_local.py serve      # start all five services and keep them running
```

## Configuration

Each service reads its settings from environment variables, so the replicas can run on different machines:

| Variable | Used by | Meaning |
|---|---|---|
| `REPLICA_ID` | catalog, order | name used in logs and order ids |
| `PRIMARY_URL` | catalog | address of the primary; empty on the primary itself |
| `PEER_URLS` | catalog, order | the other replicas of the same service |
| `FRONTEND_URL` | catalog | where cache invalidations are sent |
| `CATALOG_URLS` | front-end, order | the catalog replicas (comma-separated) |
| `ORDER_URLS` | front-end | the order replicas (comma-separated) |
| `CACHE_ENABLED`, `CACHE_SIZE` | front-end | turn the cache on or off; maximum number of entries |

## Repository layout

```
catalog/    catalog service + seed_catalog.csv (7 books)
order/      order service
frontend/   front-end: cache + load balancer
client/     client.py (command-line client), benchmark.py (experiments)
docs/       Lab 1 design and outputs
docs/lab2/  Lab 2 design, outputs, performance results and plots
docker-compose.yml, run_local.py
```
