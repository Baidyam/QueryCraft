"""Load the Olist CSVs into Postgres.

Production properties:
* Atomic: TRUNCATE, COPY, clean-up and validation run in ONE transaction. If
  any step fails, including the row-count check, nothing is committed and the
  previous data stays in place.
* Idempotent: safe to re-run; it always reloads from scratch.
* Validated: CSV headers must match the expected columns, and row counts must
  match the dataset manifest (strict by default).
* Works on the full Kaggle release or on the small CI sample: a directory may
  carry a `manifest.json` with its own expected row counts.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import psycopg

from querycraft.db import connect

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class TableSpec:
    table: str
    filename: str
    columns: tuple[str, ...]


# Order respects foreign keys: parents before children.
TABLES: tuple[TableSpec, ...] = (
    TableSpec(
        "category_translation",
        "product_category_name_translation.csv",
        ("product_category_name", "product_category_name_english"),
    ),
    TableSpec(
        "customers",
        "olist_customers_dataset.csv",
        (
            "customer_id",
            "customer_unique_id",
            "customer_zip_code_prefix",
            "customer_city",
            "customer_state",
        ),
    ),
    TableSpec(
        "sellers",
        "olist_sellers_dataset.csv",
        ("seller_id", "seller_zip_code_prefix", "seller_city", "seller_state"),
    ),
    TableSpec(
        "products",
        "olist_products_dataset.csv",
        (
            "product_id",
            "product_category_name",
            "product_name_lenght",
            "product_description_lenght",
            "product_photos_qty",
            "product_weight_g",
            "product_length_cm",
            "product_height_cm",
            "product_width_cm",
        ),
    ),
    TableSpec(
        "geolocation",
        "olist_geolocation_dataset.csv",
        (
            "geolocation_zip_code_prefix",
            "geolocation_lat",
            "geolocation_lng",
            "geolocation_city",
            "geolocation_state",
        ),
    ),
    TableSpec(
        "orders",
        "olist_orders_dataset.csv",
        (
            "order_id",
            "customer_id",
            "order_status",
            "order_purchase_timestamp",
            "order_approved_at",
            "order_delivered_carrier_date",
            "order_delivered_customer_date",
            "order_estimated_delivery_date",
        ),
    ),
    TableSpec(
        "order_items",
        "olist_order_items_dataset.csv",
        (
            "order_id",
            "order_item_id",
            "product_id",
            "seller_id",
            "shipping_limit_date",
            "price",
            "freight_value",
        ),
    ),
    TableSpec(
        "order_payments",
        "olist_order_payments_dataset.csv",
        ("order_id", "payment_sequential", "payment_type", "payment_installments", "payment_value"),
    ),
    TableSpec(
        "order_reviews",
        "olist_order_reviews_dataset.csv",
        (
            "review_id",
            "order_id",
            "review_score",
            "review_comment_title",
            "review_comment_message",
            "review_creation_date",
            "review_answer_timestamp",
        ),
    ),
)

# The raw CSV misspells two product columns ("lenght"); map CSV -> DB names.
CSV_TO_DB_COLUMN = {
    "product_name_lenght": "product_name_length",
    "product_description_lenght": "product_description_length",
}

# Row counts of the public Kaggle release.
FULL_DATASET_ROWS: dict[str, int] = {
    "category_translation": 71,
    "customers": 99_441,
    "sellers": 3_095,
    "products": 32_951,
    "geolocation": 1_000_163,
    "orders": 99_441,
    "order_items": 112_650,
    "order_payments": 103_886,
    "order_reviews": 99_224,
}

ZIP_COLUMNS = (
    ("customers", "customer_zip_code_prefix"),
    ("sellers", "seller_zip_code_prefix"),
    ("geolocation", "geolocation_zip_code_prefix"),
)

MANIFEST_NAME = "manifest.json"


class LoadError(RuntimeError):
    pass


def expected_row_counts(data_dir: Path) -> dict[str, int]:
    manifest = data_dir / MANIFEST_NAME
    if manifest.exists():
        counts: dict[str, int] = json.loads(manifest.read_text())["row_counts"]
        return counts
    return dict(FULL_DATASET_ROWS)


def _read_header(path: Path) -> list[str]:
    with path.open(encoding="utf-8-sig") as f:  # utf-8-sig strips a BOM if present
        first = f.readline().strip()
    return [c.strip().strip('"') for c in first.split(",")]


def validate_files(data_dir: Path) -> None:
    """Fail fast, before touching the database, if any CSV is missing or malformed."""
    problems: list[str] = []
    for spec in TABLES:
        path = data_dir / spec.filename
        if not path.exists():
            problems.append(f"missing {spec.filename}")
            continue
        header = _read_header(path)
        if tuple(header) != spec.columns:
            problems.append(f"{spec.filename}: header {header} != expected {list(spec.columns)}")
    if problems:
        raise LoadError(f"invalid data directory {data_dir}:\n  " + "\n  ".join(problems))


def _copy_table(cur: psycopg.Cursor[Any], spec: TableSpec, data_dir: Path) -> None:
    db_cols = ", ".join(CSV_TO_DB_COLUMN.get(c, c) for c in spec.columns)
    sql = f"COPY {spec.table} ({db_cols}) FROM STDIN WITH (FORMAT csv, HEADER true)"
    with cur.copy(sql) as copy, (data_dir / spec.filename).open("rb") as f:
        while chunk := f.read(1 << 20):
            copy.write(chunk)


def load_dataset(admin_url: str, data_dir: Path, *, strict: bool = True) -> dict[str, int]:
    """Load every table. Returns the final row count per table."""
    validate_files(data_dir)
    expected = expected_row_counts(data_dir)
    started = time.perf_counter()

    with connect(admin_url) as conn:
        with conn.transaction(), conn.cursor() as cur:
            cur.execute(
                "TRUNCATE " + ", ".join(s.table for s in TABLES) + " RESTART IDENTITY CASCADE"
            )

            for spec in TABLES:
                t0 = time.perf_counter()
                _copy_table(cur, spec, data_dir)
                log.info(
                    "loaded table",
                    extra={"table": spec.table, "seconds": round(time.perf_counter() - t0, 2)},
                )

            # Some exports drop leading zeros from zip prefixes; normalise to 5 chars.
            for table, col in ZIP_COLUMNS:
                cur.execute(
                    f"UPDATE {table} SET {col} = lpad({col}, 5, '0') WHERE length({col}) < 5"
                )

            counts: dict[str, int] = {}
            mismatches: list[str] = []
            for spec in TABLES:
                cur.execute(f"SELECT COUNT(*) FROM {spec.table}")
                row = cur.fetchone()
                actual = int(row[0]) if row else 0
                counts[spec.table] = actual
                want = expected.get(spec.table)
                if want is not None and actual != want:
                    mismatches.append(f"{spec.table}: {actual:,} rows, expected {want:,}")

            if mismatches:
                msg = "row count check failed:\n  " + "\n  ".join(mismatches)
                if strict:
                    # Raising inside the transaction rolls everything back.
                    raise LoadError(
                        msg + "\nNothing was committed. Use --no-strict to load anyway."
                    )
                log.warning(msg)

        # Refresh planner statistics after the commit.
        conn.execute("ANALYZE")

    log.info(
        "load complete",
        extra={
            "tables": len(counts),
            "rows": sum(counts.values()),
            "seconds": round(time.perf_counter() - started, 1),
        },
    )
    return counts
