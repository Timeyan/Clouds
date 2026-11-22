# mini-shop: стенд для инцидентов и оценки агентов

Небольшой управляемый стенд: **FastAPI + worker + PostgreSQL + Redis + toxiproxy**, сверху **Prometheus + Alertmanager + Loki/Grafana**. Поломки настоящие (медленные SQL-запросы, утечка соединений, CPU/RAM, падения процессов, сетевые задержки), поэтому алерты тоже настоящие, и агентам есть что расследовать.

Стенд задуман как полигон для сравнения агентов **с RAG и без RAG**: сценарии пишут `ground_truth.jsonl`, агенты — `agent_decisions.jsonl`, а метрики (accuracy маршрутизации, точность root cause, время до вердикта) считаются их джойном.

## Архитектура

```
loadgen ──HTTP──> api ──SQL──> postgres <──UPDATE── worker
                   │ cache/queue ▲                    │ brpop
                   ▼             └──── redis <────────┘
                toxiproxy (сюда включаются сетевые поломки)
Prometheus ──rules──> Alertmanager ──webhook──> sink (IRP-lite) ──> ваши агенты
scenarios.py: включает поломку → ждёт → выключает → пишет ground_truth.jsonl
```

- **api** — витрина товаров и checkout; кэш и очередь в Redis, заказы в PostgreSQL.
- **worker** — разбирает `orders:queue`, обновляет статус заказа.
- **toxiproxy** — единственный путь api/worker к Redis; через него включаются latency/toxic.
- **Prometheus** — собирает метрики api, worker, postgres-exporter, redis-exporter.
- **Alertmanager** — отправляет firing/resolved в `sink`.
- **sink** — складывает алерты и вердикты агентов в JSONL; сюда же потом пишет координатор.
- **Loki/Promtail/Grafana** — логи контейнеров (профиль `logs`).
- **scenarios.py** — генератор инцидентов и ground truth.

## Быстрый старт

Нужен запущенный Docker (Docker Desktop, OrbStack, Colima — не важно). Проверка:

```bash
docker info
```

Поднять всё (ядро + нагрузку + логи + Grafana):

```bash
docker compose --profile load --profile logs --profile ui up -d --build
```

Проверить, что сервис жив:

```bash
curl localhost:8000/products
curl -X POST localhost:8000/checkout \
  -H 'content-type: application/json' \
  -d '{"product_id": 1, "qty": 2}'
curl localhost:9000/healthz
```

Посмотреть состояние:

```bash
docker compose ps
docker compose logs --tail=50 api
docker compose logs --tail=50 worker
```

## Сценарии

```bash
docker compose exec api python scenarios.py --list
```

| Сценарий | Что ломается | Ожидаемые алерты | Команда |
|---|---|---|---|
| `db_degradation` | медленные запросы checkout | `HighLatencyP95` | database |
| `pool_exhaustion` | утечка соединений к БД | `DBPoolSaturation`, `DBPoolWaiting`, `HighErrorRate`, `HighLatencyP95` | database |
| `bad_deploy` | 35% checkout → 500 | `HighErrorRate` | platform |
| `network_latency` | +500 мс до Redis через toxiproxy | `CacheLatencyHigh`, `HighErrorRate` | network |
| `cache_outage` | Redis «недоступен» по сети | `CacheLatencyHigh`, `HighErrorRate` | network |
| `worker_overload` | CPU-голод + рост очереди | `WorkerCPUHigh`, `QueueBacklog` | compute |
| `worker_memory_leak` | утечка памяти воркера | `WorkerMemoryHigh` | compute |
| `worker_crash` | crashloop воркера | `ServiceDown`, `QueueBacklog` | compute |

Запуск одного инцидента:

```bash
docker compose exec api python scenarios.py --scenario pool_exhaustion --duration 300
```

Случайный сценарий:

```bash
docker compose exec api python scenarios.py --random --duration 300
```

Аварийно выключить всё:

```bash
docker compose exec api python scenarios.py --cleanup
```

Поломки API/worker самоистекают: `scenarios.py` ставит `until = now + duration + 60`. Toxics в toxiproxy снимаются в `finally` при нормальном завершении, Ctrl-C и SIGTERM. Если процесс убит через `kill -9`, выполните `scenarios.py --cleanup` — иначе latency/toxic останется висеть.

### Тайминг алертов

Правила с `rate(...[2m])` (`HighErrorRate`, `HighLatencyP95`, `CacheLatencyHigh`) и `for: 1m` дают первый firing примерно через **3 минуты** после начала поломки. Instant-алерты (`DBPoolSaturation`, `DBPoolWaiting`, `ServiceDown`) приходят раньше — обычно через 1–2 минуты; `WorkerMemoryHigh` — через ~2–3 минуты; `QueueBacklog` и `WorkerCPUHigh` — через ~1.5–2.5 минуты.

`for` уменьшен до `1m` для демо, чтобы на 300-секундном сценарии у агента оставалось время на реакцию. В «продакшн»-режиме можно вернуть `2m` — тогда первый firing будет ~4 минуты, а `--duration` стоит увеличить до 360–420 секунд.

## Куда смотреть

| Что | URL |
|---|---|
| API | http://localhost:8000 |
| Sink (алерты/вердикты) | http://localhost:9000 |
| Prometheus | http://localhost:9090 |
| Alertmanager | http://localhost:9093 |
| Grafana | http://localhost:3000 (admin/admin, анонимный viewer тоже включён) |
| Toxiproxy API | http://localhost:8474 |
| PostgreSQL | localhost:5432 (shop/shop) |

Полезные запросы:

```bash
# последние алерты, пришедшие в sink
curl localhost:9000/alerts

# последние вердикты агентов
curl localhost:9000/decisions

# активные алерты в Prometheus
curl -s 'localhost:9090/api/v1/alerts' | python -m json.tool

# цели Prometheus
curl -s 'localhost:9090/api/v1/targets' | python -m json.tool

# текущий chaos
curl -s localhost:8000/chaos | python -m json.tool

# toxics на Redis
curl -s localhost:8474/proxies/redis | python -m json.tool
```

В Grafana: **Explore → Loki → `{service="api"}`** (или `{service="worker"}`). Prometheus datasource уже провижинится.

## Ground truth и оценка

При запуске сценария в `data/ground_truth.jsonl` пишутся две записи:

```json
{"incident_id":"a1b2c3d4","event":"started","scenario":"pool_exhaustion","expected_team":"database","expected_root_cause":"...","expected_alerts":["DBPoolSaturation","..."],"started_at":"2026-11-22T18:00:00+00:00","duration_s":300}
{"incident_id":"a1b2c3d4","event":"finished","scenario":"pool_exhaustion","finished_at":"2026-11-22T18:05:00+00:00"}
```

Алерты складываются в `data/alerts.jsonl`, вердикты агента — в `data/agent_decisions.jsonl`. Пример вердикта:

```bash
curl -X POST localhost:9000/decisions \
  -H 'content-type: application/json' \
  -d '{
    "incident_id": "a1b2c3d4",
    "team": "database",
    "root_cause": "Пул соединений исчерпан из-за утечки в checkout",
    "confidence": 0.86,
    "evidence": ["DBPoolSaturation", "DBPoolWaiting", "HighLatencyP95"],
    "actions": ["проверить pg_stat_activity", "откатить релиз checkout"]
  }'
```

Метрики сравнения:

- **accuracy по team** — `expected_team` из ground truth vs `team` из решения;
- **точность root cause** — LLM-as-judge или ручная разметка;
- **time-to-verdict** — от `started_at` до `received_at` решения;
- **RAG vs no-RAG** — один и тот же набор сценариев, два прогона агента, сравнение метрик.

Важно: не давайте агенту доступ к `POST/DELETE /chaos` и к `data/ground_truth.jsonl` — это утечка ответов. Агенту достаточно алертов, метрик, логов и `docs/`.

## Подключение агентов

Alertmanager уже отправляет webhook в `sink`. Варианты:

1. **n8n**: раскомментируйте receiver в `monitoring/alertmanager.yml`:
   ```yaml
   - url: http://host.docker.internal:5678/webhook/alerts
     send_resolved: true
   ```
2. **Свой сервис (LangGraph/FastAPI)**: поднимите его на хосте и направьте webhook на `host.docker.internal:<port>`, либо добавьте сервис в compose и используйте его DNS-имя.
3. **Pull-модель**: агент сам опрашивает `GET :9000/alerts`, `GET :9090/api/v1/alerts`, Loki API и пишет вердикт в `POST :9000/decisions`.

Агенту полезно дать:

- `GET :9000/alerts` — история алертов;
- Prometheus API (`/api/v1/query`, `/api/v1/query_range`) — метрики;
- Loki через Grafana (`/api/datasources/proxy/...`) — логи;
- `docs/teams.yaml` и `docs/runbooks/*.md` — корпус для RAG;
- `POST :9000/decisions` — вердикт.

## Структура проекта

```
.
├── docker-compose.yml
├── Dockerfile
├── requirements.txt
├── src/
│   ├── app.py          # API, метрики, /chaos
│   ├── worker.py       # обработка очереди, метрики, chaos-режимы
│   ├── common.py       # логи, Redis, пул PostgreSQL
│   ├── loadgen.py      # генератор трафика
│   ├── sink.py         # приём алертов и вердиктов
│   └── scenarios.py    # сценарии + ground truth
├── monitoring/
│   ├── prometheus.yml
│   ├── alerts.yml
│   ├── alertmanager.yml
│   ├── toxiproxy.json
│   ├── promtail.yml
│   └── grafana-datasources.yml
├── docs/
│   ├── teams.yaml
│   ├── postmortem_template.md
│   └── runbooks/
│       ├── database.md
│       ├── network.md
│       ├── compute.md
│       └── platform.md
└── data/               # runtime: ground_truth.jsonl, alerts.jsonl, agent_decisions.jsonl
```

## Остановка и сброс

```bash
# остановить, сохранить данные PostgreSQL
docker compose --profile load --profile logs --profile ui down

# остановить и удалить volume с БД
docker compose --profile load --profile logs --profile ui down -v

# удалить runtime-артефакты
rm -f data/*.jsonl
```

## Замечания и troubleshooting

- **Docker daemon не запущен** — `docker info` выдаст ошибку. Запустите Docker Desktop/OrbStack/Colima.
- **Порты заняты** — проверьте `lsof -i :8000` и при необходимости поменяйте маппинг в `docker-compose.yml`.
- **API unhealthy на старте** — смотрите `docker compose logs api`; API ждёт PostgreSQL и инициализирует таблицы. Если БД недоступна, контейнер перезапустится.
- **`/metrics` и редирект** — FastAPI монтирует метрики в `/metrics`, поэтому Prometheus скрейпит `/metrics/` (с конца), чтобы не ловить 307.
- **Promtail не видит Docker socket** — профиль `logs` можно не включать; ядро и алерты работают без Loki. На macOS/OrbStack `/var/run/docker.sock` обычно является symlink на сокет OrbStack.
- **Версии Python-зависимостей** зафиксированы в `requirements.txt` для воспроизводимости.
- **`src/` примонтирован в контейнеры** — после правок кода перезапустите затронутые сервисы (`docker compose restart api worker sink`).
- **`toxiproxy`** влияет только на Redis. Поломки БД и воркера включаются через `/chaos` API, а не через toxiproxy.
