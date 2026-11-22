# Runbook: воркеры, CPU/RAM и очередь

## Симптомы

- `WorkerCPUHigh` (воркер устойчиво потребляет > 0.8 CPU-ядра).
- `WorkerMemoryHigh` (RSS > 300 МБ, возможная утечка).
- `QueueBacklog` (`orders_queue_length > 50`).
- `ServiceDown` для job `worker` (процесс не отвечает на scrape).
- В логах воркера: `worker crashing`, `process failed`, `queue unavailable`.

## Диагностика

1. Проверить состояние контейнера:
   ```bash
   docker compose ps worker
   docker compose logs --tail=100 worker
   ```
   Искать рестарты, `OOMKilled`, `exit code 1`, `crashloop`.
2. Проверить метрики:
   - `rate(process_cpu_seconds_total{job="worker"}[1m])`.
   - `process_resident_memory_bytes{job="worker"}`.
   - `orders_queue_length`.
   - `rate(orders_processed_total[1m])` — темп обработки.
3. Сравнить темп поступления заказов (checkout RPS) и темп обработки:
   - Если очередь растёт, а CPU/память в норме — воркер не успевает/заблокирован.
   - Если CPU высокий — перегрузка или CPU-burn.
   - Если память растёт — утечка.
4. Проверить, не включён ли chaos-режим:
   ```bash
   curl -s localhost:8000/chaos | python -m json.tool
   ```
5. Проверить БД: ошибки `process failed` могут быть следствием недоступности PostgreSQL.

## Типовые причины

- Всплеск нагрузки / недостаточная пропускная способность воркера.
- Утечка памяти в обработке заказов.
- Бесконечный цикл/CPU-burn.
- Падение процесса (исключение, OOM, crashloop).
- Блокировка на Redis/БД, из-за которой воркер не забирает заказы.
- Слишком маленький `mem_limit`.

## Действия

1. Если включён учебный chaos — выключить:
   ```bash
   curl -X DELETE localhost:8000/chaos
   ```
2. Перезапустить воркер:
   ```bash
   docker compose restart worker
   ```
3. При утечке — найти и исправить рост памяти, временно увеличить лимит/перезапускать.
4. При перегрузке — добавить реплики воркера или ограничить входящий поток.
5. При crashloop — смотреть traceback в логах и исправлять причину, а не только перезапускать.
6. Если очередь не разгружается — проверить Redis и БД.

## Эскалация

Команда `compute` (`#compute-oncall`). Если причина в Redis/БД — совместно с `network`/`database`.

## Проверка после устранения

- `up{job="worker"} = 1`, рестартов нет.
- CPU и RSS в норме, `orders_queue_length` снижается.
- `rate(orders_processed_total[1m])` соответствует темпу checkout.
- В логах нет `worker crashing`/`process failed`.
