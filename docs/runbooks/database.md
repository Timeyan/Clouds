# Runbook: проблемы с БД

## Симптомы

- `HighLatencyP95` на `/checkout` (p95 > 1 c).
- `DBPoolSaturation` (пул соединений заполнен > 90%).
- `DBPoolWaiting` (запросы ждут свободное соединение).
- `DBConnectionsHigh` (число подключений к PostgreSQL близко к `max_connections`).
- Ответы API `503 db unavailable`, в логах `db failure` / `PoolTimeout`.

## Диагностика

1. Посмотреть состояние пула в Prometheus:
   - `db_pool_in_use`, `db_pool_size`, `db_pool_requests_waiting`.
   - Если `in_use / size` близко к 1, а `waiting > 0` — пул исчерпан.
2. Проверить PostgreSQL:
   ```sql
   SELECT pid, state, wait_event_type, wait_event, now() - query_start AS age, query
   FROM pg_stat_activity
   WHERE datname = 'shop'
   ORDER BY age DESC;
   ```
   Искать `idle in transaction`, `Lock`, длинные запросы.
3. Топ запросов по времени (если включён `pg_stat_statements`):
   ```sql
   SELECT query, calls, mean_exec_time, total_exec_time
   FROM pg_stat_statements
   ORDER BY mean_exec_time DESC
   LIMIT 10;
   ```
4. Проверить, не закончились ли соединения:
   ```sql
   SHOW max_connections;
   SELECT count(*) FROM pg_stat_activity;
   ```
5. Сопоставить с логами API: ошибки `PoolTimeout`, `too many connections`, медленные checkout.

## Типовые причины

- Медленные запросы без индексов, тяжёлые агрегации, `pg_sleep`/блокировки.
- Утечка соединений в коде: соединение берут из пула и не возвращают.
- Слишком маленький пул при высоком RPS.
- `max_connections` исчерпан другими клиентами/репликами.
- Долгие транзакции, которые держат блокировки.

## Действия

1. Если виноват конкретный запрос — завершить зависшие транзакции:
   ```sql
   SELECT pg_terminate_backend(pid)
   FROM pg_stat_activity
   WHERE datname = 'shop' AND state = 'idle in transaction';
   ```
2. Добавить/проверить индекс под медленный запрос.
3. Если пул мал — увеличить `POOL_MAX` (и согласовать с `max_connections`).
4. Если причина в коде приложения (утечка соединений) — откатить релиз или исправить `with pool.connection()`.
5. При перегрузке PostgreSQL — временно ограничить нагрузку/включить backpressure.

## Эскалация

Команда `database` (`#db-oncall`). Если корневая причина в коде приложения — совместно с `platform`.

## Проверка после устранения

- `db_pool_in_use / db_pool_size` вернулся к норме, `db_pool_requests_waiting = 0`.
- p95 `/checkout` < 1 c, доля 5xx < 5%.
- В `pg_stat_activity` нет долгих `idle in transaction` и ожиданий блокировок.
