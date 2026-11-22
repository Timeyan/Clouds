import asyncio
import os
import random
import time

import httpx

API = os.getenv("API_URL", "http://api:8000")
RPS = max(0.1, float(os.getenv("RPS", "15")))
CONCURRENCY = max(1, int(os.getenv("CONCURRENCY", "50")))

stats = {"ok": 0, "err": 0}


async def one_request(client, semaphore):
    async with semaphore:
        choice = random.random()
        try:
            if choice < 0.5:
                response = await client.get("/products")
            elif choice < 0.8:
                response = await client.get(f"/products/{random.randint(1, 100)}")
            else:
                response = await client.post(
                    "/checkout",
                    json={
                        "product_id": random.randint(1, 100),
                        "qty": random.randint(1, 3),
                    },
                )
            if response.status_code >= 500:
                stats["err"] += 1
            else:
                stats["ok"] += 1
        except Exception:
            stats["err"] += 1


async def report():
    while True:
        await asyncio.sleep(10)
        total = stats["ok"] + stats["err"]
        print(
            f"ok={stats['ok']} err={stats['err']} "
            f"err_rate={(stats['err'] / total if total else 0):.2%}",
            flush=True,
        )
        stats["ok"] = 0
        stats["err"] = 0


async def main():
    limits = httpx.Limits(
        max_connections=CONCURRENCY,
        max_keepalive_connections=CONCURRENCY,
    )
    async with httpx.AsyncClient(base_url=API, timeout=10, limits=limits) as client:
        semaphore = asyncio.Semaphore(CONCURRENCY)
        reporter = asyncio.create_task(report())
        tasks = set()
        next_tick = time.time()
        print(
            f"loadgen started: {API}, rps={RPS}, concurrency={CONCURRENCY}",
            flush=True,
        )
        try:
            while True:
                now = time.time()
                if now < next_tick:
                    await asyncio.sleep(next_tick - now)
                next_tick += 1 / RPS
                if next_tick < time.time() - 1:
                    next_tick = time.time()
                task = asyncio.create_task(one_request(client, semaphore))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        finally:
            reporter.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(main())
