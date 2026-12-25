# Структура базы данных

Все идентификаторы — целые первичные ключи. Все суммы — целые копейки (RUB minor units), количества — целые единицы товара. Удаление использованных справочников ограничено внешними ключами. SQLite запускается с `PRAGMA foreign_keys=ON` и WAL.

```mermaid
erDiagram
  PRODUCTS ||--o{ MARKETPLACE_PRODUCTS : maps
  MARKETPLACES ||--o{ MARKETPLACE_PRODUCTS : identifies
  PRODUCTS ||--o{ RECEIPTS : received
  PRODUCTS ||--o{ SALES : sold
  MARKETPLACES ||--o{ SALES : channel
  PRODUCTS ||--o{ RETURNS : returned
  SALES |o--o{ RETURNS : reverses
  PRODUCTS |o--o{ FINANCIAL_OPERATIONS : attributed
  MARKETPLACES |o--o{ FINANCIAL_OPERATIONS : charged
  SALES |o--o{ FINANCIAL_OPERATIONS : related
  SALES ||--o{ FIFO_ALLOCATIONS : costed
  RECEIPTS ||--o{ FIFO_ALLOCATIONS : consumed
  IDEMPOTENT_OPERATIONS {
    string scope PK
    string request_key PK
    string payload_hash
    int operation_id
  }
```

## Таблицы

| Таблица | Назначение и ограничения |
|---|---|
| `products` | Внутренний SKU (unique), название, активность. |
| `marketplaces` | Код площадки (unique) и отображаемое имя. |
| `marketplace_products` | Связь внутреннего товара с внешним ID/SKU; уникальность `(marketplace_id, external_product_id)`. |
| `receipts` | Партия прихода: товар, дата, положительное количество, цена единицы в копейках. Уникальность источника и внешнего ID; индекс товара/даты/ID. |
| `sales` | Продажа: товар, площадка, дата, положительное количество, цена единицы в копейках. Уникальность источника и внешнего ID; индексы по FIFO-порядку и площадке/дате. |
| `returns` | Возврат товара, необязательная исходная продажа, дата и количество; идемпотентный внешний ключ. |
| `financial_operations` | Комиссия, логистика, реклама и прочие денежные строки, опциональные связи с товаром/площадкой/продажей; сумма в копейках. |
| `fifo_allocations` | Распределённое количество продажи на партию поступления и стоимость единицы; уникальность пары продажи/партия. Пересоздаётся транзакционным FIFO-проигрыванием. |
| `idempotent_operations` | Уникальная пара типа операции и ключа повтора, SHA-256 проверенного тела, ID созданного поступления или продажи. Записывается в одной транзакции с операцией. ID относится к таблице, заданной типом операции. |

Импортируемые сущности имеют `source` и nullable `external_id`, с составным уникальным ограничением. SQLite трактует NULL как разные значения, поэтому такие строки допустимы только для ручного ввода. Для импортированных строк внешний ID обязателен на уровне импортного сервиса.

## FIFO и целостность

Товары из разных площадок используют общий `products.id`. В пределах даты сначала доступны все поступления, затем продажи по ID. Партии одной даты расходуются по ID. Пересчёт формирует `fifo_allocations` заново в транзакции записи. Индексы `(product_id, occurred_on, id)` поддерживают выборки партий и продаж.

Рабочий запрос `SALES_REPORT` находится в [analytics.py](../backend/services/analytics.py). Он возвращает одну строку на продажу с выручкой, себестоимостью и расходами. Ниже сокращённая версия агрегирования по площадке.

```sql
WITH sale_cost AS (
  SELECT sale_id, SUM(quantity * unit_cost_cents) AS cogs_cents
  FROM fifo_allocations
  GROUP BY sale_id
)
SELECT s.marketplace_id,
       SUM(s.quantity * s.unit_price_cents) AS revenue_cents,
       SUM(sc.cogs_cents) AS cogs_cents
FROM sales AS s
JOIN sale_cost AS sc ON sc.sale_id = s.id
WHERE s.occurred_on >= :start_date
  AND s.occurred_on <= :end_date
GROUP BY s.marketplace_id;
```

Для добавления расходов к отчёту используйте агрегирование `financial_operations` отдельно по продаже/площадке/периоду, чтобы соединение с несколькими FIFO-слоями не размножало сумму расходов.
