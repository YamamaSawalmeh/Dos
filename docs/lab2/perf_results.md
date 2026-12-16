# Lab 2 performance results

Caching makes an info query 1.5x faster on average (10.21 ms -> 6.9 ms). Consistency tests passed: 9/9.

### Query (read) response time

| Measurement | n | avg (ms) | median | p95 | min | max |
|---|---|---|---|---|---|---|
| info, no cache | 200 | 10.21 | 8.98 | 22.9 | 8.22 | 30.74 |
| search, no cache | 200 | 10.31 | 9.09 | 20.23 | 8.35 | 34.8 |
| info, cache miss | 196 | 10.39 | 8.88 | 24.43 | 8.13 | 33.37 |
| info, cache hit | 200 | 6.9 | 5.13 | 20.88 | 4.59 | 30.15 |
| search, cache hit | 200 | 6.41 | 5.04 | 15.58 | 4.54 | 29.15 |

### Buy (write) response time

| Measurement | n | avg (ms) | median | p95 | min | max |
|---|---|---|---|---|---|---|
| buy, cache off | 200 | 28.48 | 27.68 | 39.76 | 23.17 | 68.11 |
| buy, cache on | 200 | 30.44 | 29.25 | 45.52 | 25.14 | 59.99 |

### Time spent by the catalog primary in each step of a write

| Measurement | n | avg (ms) | median | p95 | min | max |
|---|---|---|---|---|---|---|
| invalidate_ms | 400 | 3.4 | 3.27 | 4.38 | 2.9 | 7.95 |
| write_ms | 400 | 0.31 | 0.29 | 0.42 | 0.26 | 0.97 |
| replicate_ms | 400 | 3.92 | 3.77 | 5.1 | 3.27 | 7.65 |

### Cache hit vs. read after invalidation

| Measurement | n | avg (ms) | median | p95 | min | max |
|---|---|---|---|---|---|---|
| hit after fill | 8 | 5.26 | 4.96 | 5.32 | 4.56 | 7.72 |
| miss after invalidation | 10 | 8.99 | 8.93 | 9.21 | 8.59 | 9.78 |
| invalidate request | 50 | 6.88 | 5.44 | 18.34 | 4.99 | 30.23 |

### Cache consistency tests

| Test | Result | Detail |
|---|---|---|
| T1 second read of a book is a cache hit with the same data | PASS | MISS then HIT |
| T2 purchase removes the book from the cache, next read sees new stock | PASS | stock 20 -> 19, read was MISS |
| T3 restock invalidates the cached book | PASS | stock 19 -> 24 |
| T4 price update invalidates the cached book | PASS | price 40.0 -> 42.5 |
| T5 cache filled with all 7 books, 7 purchases invalidate all of them | PASS | filled=True, emptied=True, fresh reads=True |
| T6 catalog replicas are identical | PASS | 2 replicas, 7 books |
| T6 order replicas are identical | PASS | 2 replicas, 418 orders |
| T7 10 concurrent purchases of a book with 3 copies -> exactly 3 succeed | PASS | 3 succeeded, replica stock=[0, 0], front-end read=0 (MISS) |
| T8 LRU: with capacity 3, reading a 4th book evicts the least recently used | PASS | cache now ['info:3', 'info:1', 'info:4'] |
