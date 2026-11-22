import json
import logging
import os
import sys

import redis as redis_lib
from psycopg_pool import ConnectionPool

DB_DSN = os.getenv("DB_DSN", "postgresql://shop:shop@db:5432/shop")
REDIS_HOST = os.getenv("REDIS_HOST", "toxiproxy")  # Redis только через toxiproxy!
REDIS_PORT = int(os.getenv("REDIS_PORT", "6379"))


class JsonLog(logging.Formatter):
    def __init__(self, service):
        super().__init__()
        self.service = service

    def format(self, record):
        data = {
            "ts": round(record.created, 3),
            "level": record.levelname,
            "service": self.service,
            "msg": record.getMessage(),
        }
        data.update(getattr(record, "extra_fields", {}))
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False)


def setup_log(service):
    log = logging.getLogger(service)
    if not log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonLog(service))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False
    return log


def make_redis(socket_timeout=0.25):
    return redis_lib.Redis(
        host=REDIS_HOST,
        port=REDIS_PORT,
        socket_timeout=socket_timeout,
        socket_connect_timeout=1,
        decode_responses=True,
    )


def make_pool(max_size):
    return ConnectionPool(
        DB_DSN,
        min_size=1,
        max_size=max_size,
        timeout=2.0,
        open=True,
    )
