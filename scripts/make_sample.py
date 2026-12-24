"""Build a small, referentially consistent sample of the Olist dataset for CI.

CI cannot download the 126 MB Kaggle release, so it loads this sample instead.
Orders are chosen deterministically (seeded), then every row they depend on is
kept: their customers, items, products, sellers, payments and reviews, plus a
few geolocation rows per relevant zip prefix. A manifest.json records the row
counts so the loader can check them strictly.

Usage:
    python scripts/make_sample.py --src data/olist --out tests/fixtures/olist_sample
"""

from __future__ import annotations

import argparse
import csv
import json
import random
from collections import defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path

from querycraft.loader import MANIFEST_NAME, TABLES

Row = dict[str, str]


def read_rows(path: Path) -> tuple[list[str], list[Row]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        return list(reader.fieldnames or []), list(reader)


def write_rows(path: Path, header: list[str], rows: Iterable[Row]) -> int:
    n = 0
    with path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header, quoting=csv.QUOTE_MINIMAL)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
            n += 1
    return n


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--src", type=Path, default=Path("data/olist"))
    parser.add_argument("--out", type=Path, default=Path("tests/fixtures/olist_sample"))
    parser.add_argument("--orders", type=int, default=400)
    parser.add_argument("--geo-per-zip", type=int, default=2)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()

    files = {spec.table: spec.filename for spec in TABLES}
    data = {table: read_rows(args.src / fn) for table, fn in files.items()}

    rng = random.Random(args.seed)  # noqa: S311 - sampling, not cryptography
    all_orders = sorted(data["orders"][1], key=lambda r: r["order_id"])
    orders = rng.sample(all_orders, args.orders)
    order_ids = {r["order_id"] for r in orders}
    customer_ids = {r["customer_id"] for r in orders}

    items = [r for r in data["order_items"][1] if r["order_id"] in order_ids]
    product_ids = {r["product_id"] for r in items}
    seller_ids = {r["seller_id"] for r in items}

    customers = [r for r in data["customers"][1] if r["customer_id"] in customer_ids]
    sellers = [r for r in data["sellers"][1] if r["seller_id"] in seller_ids]
    zips = {r["customer_zip_code_prefix"] for r in customers} | {
        r["seller_zip_code_prefix"] for r in sellers
    }

    geo_seen: dict[str, int] = defaultdict(int)
    geolocation: list[Row] = []
    for r in data["geolocation"][1]:
        z = r["geolocation_zip_code_prefix"]
        if z in zips and geo_seen[z] < args.geo_per_zip:
            geo_seen[z] += 1
            geolocation.append(r)

    def keep(table: str, pred: Callable[[Row], bool]) -> list[Row]:
        return [r for r in data[table][1] if pred(r)]

    selected: dict[str, list[Row]] = {
        "category_translation": data["category_translation"][1],
        "customers": customers,
        "sellers": sellers,
        "products": keep("products", lambda r: r["product_id"] in product_ids),
        "geolocation": geolocation,
        "orders": orders,
        "order_items": items,
        "order_payments": keep("order_payments", lambda r: r["order_id"] in order_ids),
        "order_reviews": keep("order_reviews", lambda r: r["order_id"] in order_ids),
    }

    args.out.mkdir(parents=True, exist_ok=True)
    counts = {
        table: write_rows(args.out / files[table], data[table][0], selected[table])
        for table in files
    }
    manifest = {
        "description": "Deterministic CI sample of the Olist dataset",
        "source": "https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce",
        "license": "CC BY-NC-SA 4.0 (Olist)",
        "seed": args.seed,
        "orders": args.orders,
        "row_counts": counts,
    }
    (args.out / MANIFEST_NAME).write_text(json.dumps(manifest, indent=2) + "\n")
    for table, n in counts.items():
        print(f"{table:<22} {n:>6}")


if __name__ == "__main__":
    main()
