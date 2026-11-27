# SQL-проверки

Запросы предназначены для read-only проверки состояния. Не включают коды активации, user IDs, usernames, payment IDs или другие персональные/секретные поля.

## Сводка активационных кодов

```sql
SELECT source, days, status, COUNT(*) AS count
FROM activations
GROUP BY source, days, status
ORDER BY source, days, status;
```

## Свободные и использованные коды по источнику

```sql
SELECT source,
       COUNT(*) FILTER (WHERE used_by IS NULL AND status = 'available') AS available,
       COUNT(*) FILTER (WHERE status = 'activated') AS activated,
       COUNT(*) FILTER (WHERE status IN ('activating', 'failed')) AS requires_attention
FROM activations
GROUP BY source
ORDER BY source;
```

## Статусы заказов

```sql
SELECT status, COUNT(*) AS count
FROM orders
GROUP BY status
ORDER BY status;
```

## Проверка паритета пользователей без вывода идентификаторов

```sql
SELECT COUNT(*) AS total_users,
       COUNT(*) FILTER (WHERE is_blocked) AS blocked_users
FROM users;
```

Перед запуском лучше проверять схему конкретной среды. Не выполнять `UPDATE`/`DELETE` по этим примерам: они намеренно только читают данные.
