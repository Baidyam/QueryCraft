"""Run every gold SQL in the eval set against the database (as the read-only
user) to make sure your reference answers actually execute. Run this whenever
you add questions.

Usage:
    python scripts/check_gold.py --eval eval/seed_questions.jsonl
"""
import argparse
import json
import os
import sys

import psycopg
from dotenv import load_dotenv


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser()
    parser.add_argument("--eval", default="eval/seed_questions.jsonl")
    args = parser.parse_args()

    with open(args.eval) as f:
        items = [json.loads(line) for line in f if line.strip()]

    failures = 0
    with psycopg.connect(os.environ["READER_DATABASE_URL"], autocommit=True) as conn:
        for item in items:
            sql = item.get("gold_sql")
            if not sql:
                print(f"[skip] {item['id']}  ({item.get('expected_behavior', 'no gold SQL')})")
                continue
            try:
                with conn.cursor() as cur:
                    cur.execute(sql)
                    rows = cur.fetchall()
                print(f"[ ok ] {item['id']}  {len(rows)} rows  | {item['question']}")
            except Exception as e:  # report and keep going
                failures += 1
                print(f"[FAIL] {item['id']}  {type(e).__name__}: {str(e).splitlines()[0]}")

    print(f"\n{len(items)} questions, {failures} failures")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
