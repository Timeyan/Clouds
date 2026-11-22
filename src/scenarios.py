"""Генератор инцидентов: включает поломку, ждёт, выключает, пишет ground truth."""

import argparse
import datetime
import fcntl
import json
import os
import pathlib
import random
import signal
import time
import uuid

import httpx

API = os.getenv("API_URL", "http://localhost:8000")
TOXI = os.getenv("TOXI_URL", "http://localhost:8474")
JOURNAL = pathlib.Path(os.getenv("JOURNAL", "ground_truth/incidents.jsonl"))

SCENARIOS = {
    "db_degradation": dict(
        team="database",
        root_cause="Деградация запросов к БД на пути checkout (медленные запросы/блокировки)",
        steps=[{"type": "chaos", "target": "api", "mode": "db_slow"}],
        alerts=["HighLatencyP95"],
    ),
    "pool_exhaustion": dict(
        team="database",
        root_cause="Исчерпание пула соединений к PostgreSQL (утечка соединений в checkout)",
        steps=[{"type": "chaos", "target": "api", "mode": "pool_leak"}],
        alerts=["DBPoolSaturation", "DBPoolWaiting", "HighErrorRate", "HighLatencyP95"],
    ),
    "bad_deploy": dict(
        team="platform",
        root_cause="Регресс после релиза: checkout случайно отдаёт 500",
        steps=[{"type": "chaos", "target": "api", "mode": "error_burst"}],
        alerts=["HighErrorRate"],
    ),
    "network_latency": dict(
        team="network",
        root_cause="Сетевая деградация до Redis (кэш/очередь): задержка ~500мс",
        steps=[{"type": "toxic", "attrs": {"latency": 500, "jitter": 150}}],
        alerts=["CacheLatencyHigh", "HighErrorRate"],
    ),
    "cache_outage": dict(
        team="network",
        root_cause="Redis фактически недоступен по сети (обрыв до кэша и очереди)",
        steps=[{"type": "toxic", "attrs": {"latency": 10000, "jitter": 0}}],
        alerts=["CacheLatencyHigh", "HighErrorRate"],
    ),
    "worker_overload": dict(
        team="compute",
        root_cause="Воркер перегружен: CPU + замедленная обработка, растёт очередь",
        steps=[{"type": "chaos", "target": "worker", "mode": "overload"}],
        alerts=["WorkerCPUHigh", "QueueBacklog"],
    ),
    "worker_memory_leak": dict(
        team="compute",
        root_cause="Утечка памяти в воркере обработки заказов",
        steps=[{"type": "chaos", "target": "worker", "mode": "memory_leak"}],
        alerts=["WorkerMemoryHigh"],
    ),
    "worker_crash": dict(
        team="compute",
        root_cause="Воркер падает в цикле (crashloop)",
        steps=[{"type": "chaos", "target": "worker", "mode": "crash"}],
        alerts=["ServiceDown", "QueueBacklog"],
    ),
}


def journal(entry):
    JOURNAL.parent.mkdir(parents=True, exist_ok=True)
    with open(JOURNAL, "a") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


def apply_step(step, duration):
    if step["type"] == "chaos":
        httpx.post(
            f"{API}/chaos",
            json={
                "target": step["target"],
                "mode": step["mode"],
                "seconds": duration + 60,
            },
            timeout=10,
        ).raise_for_status()
    elif step["type"] == "toxic":
        # Сначала убираем старый toxic, чтобы сценарий можно было перезапускать.
        httpx.delete(f"{TOXI}/proxies/redis/toxics/latency", timeout=10)
        httpx.post(
            f"{TOXI}/proxies/redis/toxics",
            timeout=10,
            json={
                "name": "latency",
                "type": "latency",
                "stream": "downstream",
                "attributes": step["attrs"],
            },
        ).raise_for_status()
    else:
        raise ValueError(f"unknown step type: {step['type']}")


def cleanup():
    try:
        httpx.delete(f"{API}/chaos", timeout=10)
    except Exception as exc:
        print(f"cleanup api: {exc}")
    try:
        httpx.delete(f"{TOXI}/proxies/redis/toxics/latency", timeout=10)
    except Exception as exc:
        print(f"cleanup toxiproxy: {exc}")


def acquire_lock():
    """Не даём двум сценариям одновременно выключать chaos друг друга."""
    lock_path = JOURNAL.parent / ".scenario.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(lock_path, "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another scenario is already running")
    return handle


def run(name, duration):
    lock = acquire_lock()  # noqa: F841 — держим lock до конца сценария
    scenario = SCENARIOS[name]
    incident_id = uuid.uuid4().hex[:8]
    journal(
        {
            "incident_id": incident_id,
            "event": "started",
            "scenario": name,
            "expected_team": scenario["team"],
            "expected_root_cause": scenario["root_cause"],
            "expected_alerts": scenario["alerts"],
            "started_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "duration_s": duration,
        }
    )
    print(
        f"[{incident_id}] {name}: поломка включена на {duration}с "
        f"(ожидаемая команда: {scenario['team']})"
    )
    try:
        for step in scenario["steps"]:
            apply_step(step, duration)
        time.sleep(duration)
    finally:
        cleanup()
        journal(
            {
                "incident_id": incident_id,
                "event": "finished",
                "scenario": name,
                "finished_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
        )
        print(f"[{incident_id}] {name}: поломка выключена")


def _terminate(signum, frame):
    raise SystemExit(128 + signum)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, _terminate)
    signal.signal(signal.SIGTERM, _terminate)
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenario", choices=list(SCENARIOS))
    parser.add_argument("--random", action="store_true")
    parser.add_argument("--duration", type=int, default=300)
    parser.add_argument("--list", action="store_true")
    parser.add_argument("--cleanup", action="store_true")
    args = parser.parse_args()

    if args.list:
        for name, scenario in SCENARIOS.items():
            print(
                f"{name:22s} -> {scenario['team']:9s} | {scenario['root_cause']}"
            )
    elif args.cleanup:
        cleanup()
        print("всё выключено")
    else:
        selected = args.scenario or (
            random.choice(list(SCENARIOS)) if args.random else None
        )
        if not selected:
            parser.error("укажи --scenario или --random")
        run(selected, args.duration)
