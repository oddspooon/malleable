"""A made-up shop to try things on. Every brand, item, price and code is invented here, from a fixed seed."""
from __future__ import annotations

import csv
import json
import random
from collections.abc import Iterator
from pathlib import Path

BRANDS = ("Fernhollow", "Oddlark", "Pebblewick", "Quillmoor", "Tansy & Thorn")
CATEGORIES = ("lighting", "lighting", "kitchen", "kitchen", "desk", "desk")  # one per item of a brand
DAYS = ("2026-01-05", "2026-01-12", "2026-01-19")
PLANS = (4, 6, 12, 24)

SCHEMA = {
    "key": {"name": "sku", "definition": "the shop's item number"},
    "dimensions": {"brand": "who makes the item", "category": "kind of item"},
    "columns": {
        "price": {"kind": "money", "definition": "One-time price of the item, US dollars", "synonyms": ["cost"]},
        "discount": {"kind": "amount off", "definition": "Largest amount off that a coupon code gives"},
        "code": {"kind": "text", "definition": "The coupon code for the discount, recorded in capitals (SAVE-20)", "synonyms": ["coupon code"]},
        "in_stock": {"kind": "yes/no", "definition": "Whether the item can be sent today"},
        "rating": {"kind": "number", "definition": "Average of the buyers' ratings, 1 to 5"}},
    "rules": ["coupon-case"]}

VIEWS: dict[str, dict] = {
    "brand_deals": {
        "columns": ["brand", {"name": "lowest_price", "expr": "min(price)"},
                    {"name": "best_percent_off", "expr": "max(discount) filter (where is_percent(discount))"}],
        "group_by": ["brand"], "order_by": ["lowest_price"]},
    "category_prices": {"columns": ["category", {"expr": "count(*)"}, {"expr": "round(avg(price), 2)"}], "group_by": ["category"]},
    "under_30": {"columns": ["sku", "brand", "price"], "where": "price < 30 and in_stock = 'yes'", "order_by": ["price"]},
    "coupons": {"columns": ["sku", "discount", "code"], "where": "code is not null", "order_by": ["code"]}}


def rows(seed: int = 7) -> Iterator[dict[str, object]]:
    """One row per item and day. price is the one-time price, and price@2 the lowest monthly payment, if the item has a payment plan."""
    pick = random.Random(seed)
    for brand in BRANDS:
        for n, category in enumerate(CATEGORIES):
            price, plan = pick.randint(900, 14000) / 100, pick.choice((None, *PLANS))
            deal, rating = pick.choice(("", "", "10%", "15%", "25%", "$5", "$12")), pick.randint(30, 50) / 10
            for day in DAYS:
                if pick.random() < 0.25:
                    price = round(price * pick.uniform(0.85, 1.1), 2)
                yield {"sku": f"{brand[:4].upper()}-{n + 1:02}", "day": day, "brand": brand, "category": category, "price": f"{price:.2f}",
                       "discount": deal, "code": f"{brand[:4].upper()}{deal.strip('$%')}" if deal else "",
                       "in_stock": pick.choice(("yes", "yes", "yes", "no")), "rating": rating, "price@2": f"{price * 1.08 / plan:.2f}" if plan else ""}


def write(folder: Path) -> None:
    """The files of the demo: a schema, two CSV files and four specs."""
    (folder / "views").mkdir(parents=True)
    (folder / "schema.json").write_text(json.dumps(SCHEMA, indent=2) + "\n", encoding="utf-8")
    for name, spec in VIEWS.items():
        (folder / "views" / f"{name}.json").write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    made = list(rows())
    for file, header in (("items.csv", [h for h in made[0] if h != "price@2"]), ("monthly_prices.csv", ["sku", "day", "price@2"])):
        with (folder / file).open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, header, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(r for r in made if r[header[-1]] != "")
