"""Load the Olist Kaggle CSVs into Postgres using COPY (fast, streaming).

Usage:
    python scripts/load_olist.py --data-dir data/

Idempotent: truncates tables before loading, so it's safe to re-run.
"""
import argparse
import os
import sys
from pathlib import Path

import psycopg
from dotenv import load_dotenv

# (table, csv file, columns in CSV order). Order respects foreign keys.
TABLES = [
    ("category_translation", "product_category_name_translation.csv",
     ["product_category_name", "product_category_name_english"]),
    ("customers", "olist_customers_dataset.csv",
     ["customer_id", "customer_unique_id", "customer_zip_code_prefix", "customer_city", "customer_state"]),
    ("sellers", "olist_sellers_dataset.csv",
     ["seller_id", "seller_zip_code_prefix", "seller_city", "seller_state"]),
    ("products", "olist_products_dataset.csv",
     ["product_id", "product_category_name", "product_name_length", "product_description_length",
      "product_photos_qty", "product_weight_g", "product_length_cm", "product_height_cm", "product_width_cm"]),
    ("geolocation", "olist_geolocation_dataset.csv",
     ["geolocation_zip_code_prefix", "geolocation_lat", "geolocation_lng", "geolocation_city", "geolocation_state"]),
    ("orders", "olist_orders_dataset.csv",
     ["order_id", "customer_id", "order_status", "order_purchase_timestamp", "order_approved_at",
      "order_delivered_carrier_date", "order_delivered_customer_date", "order_estimated_delivery_date"]),
    ("order_items", "olist_order_items_dataset.csv",
     ["order_id", "order_item_id", "product_id", "seller_id", "shipping_limit_date", "price", "freight_value"]),
    ("order_payments", "olist_order_payments_dataset.csv",
     ["order_id", "payment_sequential", "payment_type", "payment_installments", "payment_value"]),
    ("order_reviews", "olist_order_reviews_dataset.csv",
     ["review_id", "order_id", "review_score", "review_comment_title", "review_comment_message",
      "review_creation_date", "review_answer_timestamp"]),
]

# Row counts of the public Kaggle release, used as a sanity check (warn only).
EXPECTED_ROWS = {
    "category_translation": 71, "customers": 99_441, "sellers": 3_095, "products": 32_951,
    "geolocation": 1_000_163, "orders": 99_441, "order_items": 112_650,
    "order_payments": 103_886, "order_reviews": 99_224,
}

ZIP_COLUMNS = [("customers", "customer_zip_code_prefix"),
               ("sellers", "seller_zip_code_prefix"),
               ("geolocation", "geolocation_zip_code_prefix")]


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="data", type=Path)
    args = parser.parse_args()

    missing = [f for _, f, _ in TABLES if not (args.data_dir / f).exists()]
    if missing:
        sys.exit(f"Missing CSVs in {args.data_dir}: {missing}")

    url = os.environ["ADMIN_DATABASE_URL"]
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute("TRUNCATE " + ", ".join(t for t, _, _ in TABLES) + " RESTART IDENTITY CASCADE")

        for table, filename, cols in TABLES:
            sql = f"COPY {table} ({', '.join(cols)}) FROM STDIN WITH (FORMAT csv, HEADER true)"
            with cur.copy(sql) as copy, open(args.data_dir / filename, "rb") as f:
                while chunk := f.read(1 << 20):
                    copy.write(chunk)
            print(f"loaded {table}")

        # Zip prefixes lose leading zeros in some exports; normalise to 5 chars.
        for table, col in ZIP_COLUMNS:
            cur.execute(f"UPDATE {table} SET {col} = lpad({col}, 5, '0') WHERE length({col}) < 5")

        conn.commit()

        print("\nRow count check:")
        for table, expected in EXPECTED_ROWS.items():
            cur.execute(f"SELECT COUNT(*) FROM {table}")
            actual = cur.fetchone()[0]
            flag = "ok " if actual == expected else "WARN"
            print(f"  [{flag}] {table:<22} {actual:>10,}  (expected {expected:,})")

        cur.execute("ANALYZE")
    print("\nDone.")


if __name__ == "__main__":
    main()
