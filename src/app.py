import asyncio
import json
import random
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel
from prometheus_client import Counter, Gauge, Histogram, make_asgi_app

from common import make_pool, make_redis, setup_log

log = setup_log("api")
POOL_MAX = 5

REQS = Counter("http_requests_total", "HTTP requests", ["method", "path", "status"])
LAT = Histogram(
    "http_request_duration_seconds",
    "HTTP latency",
    ["path"],
    buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
CACHE_LAT = Histogram(
    "cache_operation_duration_seconds",
    "Redis ops latency",
    ["op"],
    buckets=(0.005, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5),
)
POOL_IN_USE = Gauge("db_pool_in_use", "DB connections in use")
POOL_SIZE = Gauge("db_pool_size", "DB pool max size")
POOL_WAIT = Gauge("db_pool_requests_waiting", "Requests waiting for a DB connection")
QUEUE_LEN = Gauge("orders_queue_length", "Orders waiting in Redis queue")

API_MODES = {"none", "error_burst", "db_slow", "pool_leak"}
WORKER_MODES = {"none", "slow", "cpu_burn", "memory_leak", "overload", "crash"}
CHAOS = {"mode": "none", "until": 0.0}
deps = {"pool": None, "redis": None}


def chaos_mode():
    if time.time() > CHAOS["until"]:
        CHAOS["mode"] = "none"
    return CHAOS["mode"]


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = None
    for attempt in range(30):
        try:
            pool = make_pool(POOL_MAX)
            with pool.connection() as conn:
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS products "
                    "(id serial PRIMARY KEY, name text, price numeric)"
                )
                conn.execute(
                    "CREATE TABLE IF NOT EXISTS orders "
                    "(id serial PRIMARY KEY, product_id int, qty int, "
                    "status text DEFAULT 'new', created_at timestamptz DEFAULT now())"
                )
                if conn.execute("SELECT count(*) FROM products").fetchone()[0] == 0:
                    with conn.cursor() as cur:
                        cur.executemany(
                            "INSERT INTO products (name, price) VALUES (%s, %s)",
                            [
                                (f"item-{i}", round(random.uniform(5, 500), 2))
                                for i in range(100)
                            ],
                        )
            deps["pool"] = pool
            log.info("database initialized")
            break
        except Exception as exc:
            log.warning(f"db not ready ({attempt + 1}/30): {exc}")
            if pool is not None:
                try:
                    pool.close()
                except Exception:
                    pass
            pool = None
            await asyncio.sleep(2)

    if deps["pool"] is None:
        raise RuntimeError("database is not reachable at startup")

    deps["redis"] = make_redis()
    POOL_SIZE.set(POOL_MAX)

    async def refresh():
        while True:
            try:
                stats = deps["pool"].get_stats()
                POOL_IN_USE.set(
                    max(0, stats.get("pool_size", 0) - stats.get("pool_available", 0))
                )
                POOL_WAIT.set(stats.get("requests_waiting", 0))
            except Exception:
                pass
            try:
                QUEUE_LEN.set(deps["redis"].llen("orders:queue"))
            except Exception:
                pass
            await asyncio.sleep(5)

    task = asyncio.create_task(refresh())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if deps["pool"] is not None:
            deps["pool"].close()


app = FastAPI(title="mini-shop API", lifespan=lifespan)


@app.middleware("http")
async def metrics_mw(request: Request, call_next):
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
    except Exception:
        status = 500
        raise
    finally:
        duration = time.perf_counter() - started
        route = request.scope.get("route")
        path = getattr(route, "path", None) or request.url.path
        if not path.startswith(("/metrics", "/chaos")):
            REQS.labels(request.method, path, str(status)).inc()
            LAT.labels(path).observe(duration)
            log.info(
                "request",
                extra={
                    "extra_fields": {
                        "path": path,
                        "status": status,
                        "duration_ms": round(duration * 1000, 1),
                    }
                },
            )
    return response


class CheckoutIn(BaseModel):
    product_id: int = 1
    qty: int = 1


class ChaosIn(BaseModel):
    mode: str
    seconds: int = 180
    target: str = "api"


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/products")
def products():
    redis = deps["redis"]
    started = time.perf_counter()
    cached = None
    try:
        cached = redis.get("products:all")
        CACHE_LAT.labels("get").observe(time.perf_counter() - started)
    except Exception as exc:
        CACHE_LAT.labels("get").observe(time.perf_counter() - started)
        log.warning("cache get failed", extra={"extra_fields": {"err": str(exc)}})

    if cached:
        return json.loads(cached)

    try:
        with deps["pool"].connection() as conn:
            rows = conn.execute(
                "SELECT id, name, price FROM products ORDER BY id LIMIT 50"
            ).fetchall()
    except Exception as exc:
        log.error("db failure", extra={"extra_fields": {"err": str(exc)}})
        raise HTTPException(503, f"db unavailable: {type(exc).__name__}")
    data = [{"id": row[0], "name": row[1], "price": float(row[2])} for row in rows]
    try:
        redis.set("products:all", json.dumps(data), ex=30)
    except Exception:
        pass
    return data


@app.get("/products/{pid}")
def product(pid: int):
    redis = deps["redis"]
    key = f"product:{pid}"
    started = time.perf_counter()
    cached = None
    try:
        cached = redis.get(key)
        CACHE_LAT.labels("get").observe(time.perf_counter() - started)
    except Exception as exc:
        CACHE_LAT.labels("get").observe(time.perf_counter() - started)
        log.warning("cache get failed", extra={"extra_fields": {"err": str(exc)}})

    if cached:
        return json.loads(cached)

    try:
        with deps["pool"].connection() as conn:
            row = conn.execute(
                "SELECT id, name, price FROM products WHERE id=%s", (pid,)
            ).fetchone()
    except Exception as exc:
        log.error("db failure", extra={"extra_fields": {"err": str(exc)}})
        raise HTTPException(503, f"db unavailable: {type(exc).__name__}")
    if not row:
        raise HTTPException(404, "product not found")
    data = {"id": row[0], "name": row[1], "price": float(row[2])}
    try:
        redis.set(key, json.dumps(data), ex=30)
    except Exception:
        pass
    return data


@app.post("/checkout")
def checkout(body: CheckoutIn):
    mode = chaos_mode()
    if mode == "error_burst" and random.random() < 0.35:
        log.error(
            "checkout failed",
            extra={"extra_fields": {"err": "internal error"}},
        )
        raise HTTPException(500, "internal error")

    try:
        with deps["pool"].connection() as conn:
            if mode == "db_slow":
                conn.execute("SELECT pg_sleep(1.2)")
            order_id = conn.execute(
                "INSERT INTO orders (product_id, qty) VALUES (%s, %s) RETURNING id",
                (body.product_id, body.qty),
            ).fetchone()[0]
            if mode == "pool_leak":
                time.sleep(3.0)
    except Exception as exc:
        log.error(
            "db failure",
            extra={"extra_fields": {"err": str(exc)}},
        )
        raise HTTPException(503, f"db unavailable: {type(exc).__name__}")

    try:
        deps["redis"].lpush("orders:queue", json.dumps({"order_id": order_id}))
    except Exception as exc:
        log.error("queue push failed", extra={"extra_fields": {"err": str(exc)}})
        raise HTTPException(503, "queue unavailable")

    return {"order_id": order_id, "status": "queued"}


@app.post("/chaos")
def set_chaos(body: ChaosIn):
    if body.target not in ("api", "worker"):
        raise HTTPException(400, f"unknown target: {body.target}")

    if body.target == "api":
        if body.mode not in API_MODES:
            raise HTTPException(400, f"unknown api mode: {body.mode}")
        CHAOS.update(
            mode=body.mode,
            until=time.time() + body.seconds if body.mode != "none" else 0.0,
        )
        return {"target": "api", **CHAOS}

    if body.mode not in WORKER_MODES:
        raise HTTPException(400, f"unknown worker mode: {body.mode}")
    if body.mode == "none":
        deps["redis"].delete("chaos:worker")
    else:
        deps["redis"].set(
            "chaos:worker",
            json.dumps({"mode": body.mode, "until": time.time() + body.seconds}),
        )
    return {"target": "worker", "mode": body.mode, "seconds": body.seconds}


@app.get("/chaos")
def get_chaos():
    worker = {"mode": "none"}
    try:
        raw = deps["redis"].get("chaos:worker")
        if raw:
            worker = json.loads(raw)
    except Exception:
        pass
    return {
        "api": {"mode": chaos_mode(), "until": CHAOS["until"]},
        "worker": worker,
    }


@app.delete("/chaos")
def clear_chaos():
    CHAOS.update(mode="none", until=0.0)
    try:
        deps["redis"].delete("chaos:worker")
    except Exception:
        pass
    return {"ok": True}


app.mount("/metrics", make_asgi_app())
