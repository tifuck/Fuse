"""Cost the usage history recorded before every billing provider had a rate.

Usage: python -m scripts.backfill_usage_costs [--apply]

Run from the tree whose schema you mean (/root/fuse is fuse_live, /root/fuse-dev
is fuse_dev). OpenRouter events were stored without cost, and API-key
providers had no rates. --apply reads the OpenRouter catalog, imports its
rates, prices every model that served unpriced usage (pricing.auto_price over
all history), then reprices the events of every OpenRouter price row. Safe
while Fuse runs: each step is a price save and its reprice walk, as on the
pricing page. Without --apply it only reports the unpriced events.
"""
from __future__ import annotations

import argparse
import asyncio

from app import db, pricing
from app.sources import openrouter

UNPRICED = """SELECT source_type, COUNT(*) AS n FROM usage_events
              WHERE pricing_known=0 AND reported_cost_micros IS NULL AND total_tokens>0
              GROUP BY source_type ORDER BY n DESC"""


def report(label: str) -> None:
    for row in db.fetchall(UNPRICED):
        print(f"{label}: {row['source_type']}: {row['n']} unpriced event(s)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true", help="price and reprice the history")
    args = parser.parse_args()
    report("before")
    if not args.apply:
        return
    catalog = asyncio.run(openrouter.fetch_catalog(force=True))
    if not catalog.get("by_id"):
        raise SystemExit("OpenRouter catalog unavailable; nothing changed")
    asyncio.run(pricing.sync_openrouter_prices(catalog))
    priced = pricing.auto_price(catalog, since_days=36500)
    print(f"auto-priced {len(priced)} model(s)")
    # OpenRouter price rows saved before Fuse costed OpenRouter never repriced its history.
    for row in db.fetchall(
        """SELECT p.model FROM model_prices p WHERE p.provider='openrouter'
           AND EXISTS (SELECT 1 FROM usage_events e WHERE e.source_type='openrouter' AND e.model=p.model)"""
    ):
        db.reprice_model("openrouter", row["model"])
    report("after")


if __name__ == "__main__":
    main()
