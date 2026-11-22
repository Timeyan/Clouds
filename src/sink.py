import json
import os
import pathlib
import threading
import time

from fastapi import FastAPI, Request

DATA = pathlib.Path(os.getenv("DATA_DIR", "/data"))
DATA.mkdir(parents=True, exist_ok=True)
_lock = threading.Lock()

app = FastAPI(title="alert sink / IRP-lite")


def _append(name, obj):
    with _lock:
        with open(DATA / name, "a") as handle:
            handle.write(json.dumps(obj, ensure_ascii=False) + "\n")


def _tail(name, limit):
    path = DATA / name
    if not path.exists():
        return []
    lines = path.read_text().splitlines()[-limit:]
    result = []
    for line in lines:
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return result


@app.post("/alerts")
async def alerts(request: Request):
    payload = await request.json()
    saved = 0
    for alert in payload.get("alerts", []):
        _append(
            "alerts.jsonl",
            {
                "received_at": time.time(),
                "status": alert.get("status"),
                "labels": alert.get("labels"),
                "annotations": alert.get("annotations"),
                "startsAt": alert.get("startsAt"),
                "fingerprint": alert.get("fingerprint"),
            },
        )
        saved += 1
    return {"saved": saved}


@app.get("/alerts")
def list_alerts(limit: int = 50):
    return _tail("alerts.jsonl", limit)


@app.post("/decisions")
async def decisions(request: Request):
    _append("agent_decisions.jsonl", {"received_at": time.time(), **(await request.json())})
    return {"ok": True}


@app.get("/decisions")
def list_decisions(limit: int = 50):
    return _tail("agent_decisions.jsonl", limit)


@app.get("/healthz")
def healthz():
    return {"ok": True}
