# Data model: how the Olist tables relate

GitHub renders the diagram below automatically. Source of truth: [`sql/01_schema.sql`](../sql/01_schema.sql).

- **Solid lines** are real foreign keys that Postgres enforces.
- **Dotted lines** are soft joins with no constraint. This is where most query bugs hide.

```mermaid
erDiagram
  CUSTOMERS ||--o{ ORDERS : "places"
  ORDERS ||--|{ ORDER_ITEMS : "contains"
  ORDERS ||--o{ ORDER_PAYMENTS : "paid by"
  ORDERS ||--o{ ORDER_REVIEWS : "reviewed in"
  PRODUCTS ||--o{ ORDER_ITEMS : "sold as"
  SELLERS ||--o{ ORDER_ITEMS : "fulfils"
  CATEGORY_TRANSLATION |o..o{ PRODUCTS : "soft: translates"
  GEOLOCATION }o..o{ CUSTOMERS : "soft: zip prefix"
  GEOLOCATION }o..o{ SELLERS : "soft: zip prefix"

  CUSTOMERS {
    text customer_id PK "one per ORDER"
    text customer_unique_id "real person"
    text customer_zip_code_prefix
    char customer_state
  }
  ORDERS {
    text order_id PK
    text customer_id FK
    text order_status
    timestamp order_purchase_timestamp
    timestamp order_delivered_customer_date
    timestamp order_estimated_delivery_date
  }
  ORDER_ITEMS {
    text order_id PK, FK
    int order_item_id PK
    text product_id FK
    text seller_id FK
    numeric price "revenue basis"
    numeric freight_value
  }
  ORDER_PAYMENTS {
    text order_id PK, FK
    int payment_sequential PK
    text payment_type
    numeric payment_value
  }
  ORDER_REVIEWS {
    bigint review_row_id PK "surrogate"
    text order_id FK
    int review_score "1 to 5"
  }
  PRODUCTS {
    text product_id PK
    text product_category_name "Portuguese"
  }
  SELLERS {
    text seller_id PK
    text seller_zip_code_prefix
    char seller_state
  }
  CATEGORY_TRANSLATION {
    text product_category_name PK
    text product_category_name_english
  }
  GEOLOCATION {
    text geolocation_zip_code_prefix "NOT unique"
    float geolocation_lat
    float geolocation_lng
  }
```

## Reading the diagram

| Notation | Meaning |
|---|---|
| `\|\|--o{` | one to zero-or-many (a customer has 0..n orders) |
| `\|\|--\|{` | one to one-or-many (an order has at least 1 item) |
| `}o..o{` | many to many through a soft key (zip prefix) |

`orders` is the hub: every fact table (items, payments, reviews) hangs off it.

## Traps the diagram explains

These are also the pitfall ids in [`semantic/glossary.yaml`](../semantic/glossary.yaml) and the tags in the eval set.

| Pitfall | Why it happens | Correct pattern |
|---|---|---|
| `customer_id_trap` | `customers` has one row **per order**, so one person has many `customer_id`s | count `DISTINCT customer_unique_id` |
| `payment_fanout` | an order has many items **and** many payments; joining both repeats each item once per payment | aggregate payments per order first, then join |
| `review_fanout` | same with reviews | aggregate reviews per order or seller first |
| `geolocation_fanout` | one zip prefix has many geolocation rows | aggregate geolocation by zip before joining |
| `portuguese_category` | category names are Portuguese; some have no translation (so no FK) | `LEFT JOIN category_translation` + `COALESCE` |

## Table sizes (full dataset)

| Table | Rows |
|---|---:|
| geolocation | 1,000,163 |
| order_items | 112,650 |
| order_payments | 103,886 |
| customers | 99,441 |
| orders | 99,441 |
| order_reviews | 99,224 |
| products | 32,951 |
| sellers | 3,095 |
| category_translation | 71 |
