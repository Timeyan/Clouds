# Runbook: сетевые проблемы и Redis

## Симптомы

- `CacheLatencyHigh` (p95 операций с Redis > 200 мс).
- `HighErrorRate` на API, ответы `503 queue unavailable`.
- В логах API/worker: `cache get failed`, `queue push failed`, `queue unavailable`, таймауты Redis.
- При этом сам Redis может быть жив: `redis_up = 1`, экспортёр Redis отвечает.

## Диагностика

1. Проверить, жив ли Redis и его экспортёр:
   - `redis_up{job="redis"}`.
   - `redis_connected_clients`, `redis_commands_processed_total`.
   - Если `redis_up = 1`, а клиенты таймаутят — проблема на сетевом пути, а не в самом Redis.
2. Проверить сетевой путь api/worker → Redis:
   ```bash
   docker compose exec api python -c "import redis; r=redis.Redis(host='toxiproxy', port=6379); print(r.ping())"
   docker compose exec worker python -c "import redis; r=redis.Redis(host='toxiproxy', port=6379); print(r.ping())"
   ```
   Таймаут/ошибка при живом Redis указывает на toxiproxy/сеть.
3. Посмотреть активные toxics:
   ```bash
   curl -s localhost:8474/proxies/redis | python -m json.tool
   ```
   Искать `latency` с большими `latency`/`jitter`.
4. Проверить логи api/worker на `TimeoutError`, `ConnectionError`, `redis.exceptions.TimeoutError`.
5. Проверить DNS и доступность:
   ```bash
   docker compose exec api getent hosts toxiproxy redis
   ```

## Типовые причины

- Включён latency/toxic в toxiproxy (сценарий `network_latency` / `cache_outage`).
- Сетевые проблемы между контейнерами, перегрузка bridge-сети.
- Неверный хост/порт Redis в конфигурации.
- Таймауты клиента слишком маленькие для текущей задержки.
- Redis перегружен (но тогда смотреть `redis_up`, latency самого Redis и его CPU).

## Действия

1. Убрать тестовый toxic, если он остался:
   ```bash
   curl -X DELETE localhost:8474/proxies/redis/toxics/latency
   ```
2. Если проблема не в toxiproxy — проверить сеть/DNS, перезапустить затронутый сервис.
3. При высокой задержке — увеличить таймауты клиента или уменьшить нагрузку.
4. Если Redis действительно недоступен — эскалировать в `network` и проверить инфраструктуру Redis.

## Эскалация

Команда `network` (`#net-oncall`). Если причина в самом Redis/его ресурсах — совместно с `compute`/`platform`.

## Проверка после устранения

- p95 `cache_operation_duration_seconds` < 200 мс.
- `503 queue unavailable` исчезли, доля 5xx < 5%.
- `redis-cli ping` из api/worker проходит быстро.
- Очередь `orders:queue` разгружается, воркер обрабатывает заказы.
