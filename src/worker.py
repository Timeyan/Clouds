import gc
import json
import os
import sys
import threading
import time

from prometheus_client import Counter, Histogram, start_http_server

from common import make_pool, make_redis, setup_log

log = setup_log("worker")
PROCESSED = Counter("orders_processed_total", "Processed orders")
PROC_LAT = Histogram(
    "order_processing_duration_seconds",
    "Order processing time",
    buckets=(0.01, 0.05, 0.2, 0.5, 1, 2, 5, 10),
)
LEAK = []
BURN = {"thread": None, "stop": threading.Event()}


def burn_loop():
    while not BURN["stop"].is_set():
        _ = sum(i * i for i in range(5000))


def ensure_burn():
    BURN["stop"].clear()
    if BURN["thread"] is None or not BURN["thread"].is_alive():
        BURN["thread"] = threading.Thread(target=burn_loop, daemon=True)
        BURN["thread"].start()


def stop_burn():
    BURN["stop"].set()


def read_mode(redis):
    try:
        raw = redis.get("chaos:worker")
        if not raw:
            return "none", 0.0
        data = json.loads(raw)
        if time.time() > data.get("until", 0):
            return "none", 0.0
        return data.get("mode", "none"), data.get("until", 0.0)
    except Exception:
        return "none", 0.0


def tick(redis, pool):
    mode, _ = read_mode(redis)

    if mode == "crash":
        log.error("fatal: unhandled error, worker exiting")
        sys.stdout.flush()
        os._exit(1)

    if mode in ("cpu_burn", "overload"):
        ensure_burn()
    else:
        stop_burn()

    if mode == "none" and LEAK:
        LEAK.clear()
        gc.collect()

    try:
        item = redis.brpop("orders:queue", timeout=1)
    except Exception as exc:
        log.warning(f"queue unavailable: {exc}")
        time.sleep(1)
        return

    if not item:
        return

    started = time.perf_counter()
    if mode == "slow":
        time.sleep(2.0)
    if mode == "overload":
        time.sleep(1.0)
    if mode == "memory_leak":
        LEAK.append(bytearray(1_000_000))

    try:
        order = json.loads(item[1])
    except Exception as exc:
        log.error(f"bad order payload: {exc}")
        return

    try:
        with pool.connection() as conn:
            conn.execute(
                "UPDATE orders SET status='processed' WHERE id=%s",
                (order["order_id"],),
            )
        PROCESSED.inc()
        PROC_LAT.observe(time.perf_counter() - started)
        log.info(
            "order processed",
            extra={"extra_fields": {"order_id": order["order_id"]}},
        )
    except Exception as exc:
        log.error(f"process failed: {exc}")
        try:
            redis.lpush("orders:queue", item[1])
        except Exception:
            pass
        time.sleep(1)


def main():
    start_http_server(9101)
    redis = make_redis(socket_timeout=5)
    pool = None
    while pool is None:
        candidate = None
        try:
            candidate = make_pool(3)
            with candidate.connection() as conn:
                conn.execute("SELECT 1")
            pool = candidate
        except Exception as exc:
            log.warning(f"db not ready: {exc}")
            if candidate is not None:
                try:
                    candidate.close()
                except Exception:
                    pass
            time.sleep(2)

    log.info("worker started")
    while True:
        tick(redis, pool)


if __name__ == "__main__":
    main()
