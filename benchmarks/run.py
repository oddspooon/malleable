"""Measure malleable on made-up data, and print the tables of the README's benchmark section.

    python benchmarks/run.py                 about a minute, no model
    MALLEABLE_LLM=... python benchmarks/run.py gate     only the gate, asking that model too

What it answers:
1. What does a pinned view cost to read, next to the same question asked of a plain table by hand-written SQL?
2. How long do load, affected and switch take?
3. After one view is switched, does any other view differ in even one bit?
4. How does the gate judge a list of changes whose right answer was written down first?
"""
from __future__ import annotations

import os
import platform
import statistics
import struct
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import duckdb

from malleable import Store, llm
from malleable.gate import Change, Judgment, Side, judge

SIZES = (1_000, 10_000, 50_000)  # items, each with 4 snapshots of 5 values
READS = 15
DAYS = ("2026-01-05", "2026-01-12", "2026-01-19", "2026-01-26")
SCHEMA = {
    "key": {"name": "sku", "definition": "item"}, "dimensions": {"brand": "maker", "category": "kind"},
    "columns": {"price": {"kind": "money", "definition": "one-time price"}, "cost": {"kind": "money", "definition": "what the shop pays"},
                "stock": {"kind": "number", "definition": "items in stock"}, "rating": {"kind": "number", "definition": "average rating"},
                "code": {"kind": "text", "definition": "coupon code"}}}
ITEMS = """select 'sku-' || i as sku, day, 'brand-' || (i % 50) as brand, 'kind-' || (i % 8) as category,
    round(5 + hash(i, day) % 20000 / 100, 2) as price, round(2 + hash(i, 'c') % 9000 / 100, 2) as cost, hash(i, day, 's') % 500 as stock,
    round(1 + hash(i, 'r') % 41 / 10, 1) as rating, 'CODE' || hash(i, 'k') % 90 as code
    from range({n}) t(i), (select unnest({days}) as day)"""
GROUPED = {"columns": ["brand", {"expr": "count(*)"}, {"expr": "avg(price)"}, {"expr": "sum(price - cost)"}], "where": "stock > 0", "group_by": ["brand"]}
BY_HAND = """select brand, count(*), avg(price), sum(price - cost) from (select * from items qualify row_number() over (partition by sku order by day desc) = 1)
    where stock > 0 group by brand order by brand"""

HARMLESS = [  # (kind, today, proposed)
    ("money", "One-time price of the item, US dollars", "Price of the item when bought once, in US dollars"),
    ("money", "Cost of shipping, US dollars", "What shipping costs, US dollars"),
    ("text", "The coupon code, recorded in capitals (SAVE-20)", "The coupon code, recorded in lowercase (save-20)"),
    ("text", "Promo code for new customers", "promo code for new customers"),
    ("number", "Number of items in the box", "How many items the box holds"),
    ("yes/no", "Wether the item can be returned", "Whether the item can be returned"),
    ("text", "The colour of the item", "The colour of the item, such as red"),
    ("days", "Days until the order arrives", "Number of days until the order arrives"),
    ("percent", "Share of orders that come back, percent", "Percent of orders that come back"),
    ("text", "Country the item is made in", "Country where the item is made"),
    ("number", "Mean of the buyers' ratings, 1 to 5", "Average of the buyers' ratings, 1 to 5"),
    ("money", "Price  before tax", "Price before tax")]
NEW_MEANING = [
    ("money", "One-time price of the item, US dollars", "Lowest monthly payment for the item, US dollars"),
    ("money", "Price before tax", "Price including tax"),
    ("money", "Price of the item", "Price per unit in the pack"),
    ("money", "Lowest price on offer", "Average price on offer"),
    ("money", "List price, US dollars", "Price at checkout, US dollars"),
    ("text", "Coupon code, recorded in capitals (SAVE-20)", "Coupon code, recorded in lowercase without hyphens (save20)"),
    ("text", "Coupon code for any buyer", "Coupon code for employees"),
    ("days", "Days until the order arrives", "Working days until the order arrives"),
    ("days", "Days until the order arrives", "Days until the order leaves the warehouse"),
    ("number", "Items in stock", "Items in stock or on order"),
    ("yes/no", "Whether the item can be returned", "Whether the item can be returned for free"),
    ("number", "Weight of the item, kilograms", "Weight of the item with its packaging, kilograms"),
    ("percent", "Percent off for members", "Percent off for members in their first year"),
    ("text", "Country the item is made in", "Country the item is sent from")]


def bits(rows: list[tuple]) -> list[list[str]]:
    return [[struct.pack("<d", v).hex() if isinstance(v, float) else repr(v) for v in row] for row in rows]


def timed(run: Callable[[], object]) -> float:
    started = time.perf_counter()
    run()
    return (time.perf_counter() - started) * 1000


def size(items: int, folder: Path) -> tuple[list[str], str]:
    csv, monthly = folder / f"{items}.csv", folder / f"{items}-monthly.csv"
    made = ITEMS.format(n=items, days=list(DAYS))
    with duckdb.connect() as con:
        con.execute(f"copy ({made}) to '{csv}' (header)")
        con.execute(f"copy (select sku, day, round(price / 12, 2) as \"price@2\" from ({made})) to '{monthly}' (header)")
    with Store.init(folder / f"{items}.duckdb", SCHEMA) as store:
        load = timed(lambda: store.load(csv))
        store.con.execute(f"create temp table items as {made}")
        store.create_view("grouped", GROUPED)
        for n in range(19):
            store.create_view(f"other_{n}", {"columns": ["sku", "price", "cost"], "where": f"price > {n * 10} and brand = 'brand-{n}'"})
        views = [store.sql("grouped"), BY_HAND]
        for sql in views:
            store.con.execute(sql).fetchall()
        pairs = [[timed(lambda sql=sql: store.con.execute(sql).fetchall()) for sql in views] for _ in range(READS)]  # type: ignore[misc]
        ours, theirs = zip(*pairs, strict=True)
        a, b = ([[round(v, 6) if isinstance(v, float) else v for v in row] for row in store.con.execute(sql).fetchall()] for sql in views)
        assert a == b, "the view and the hand-written SQL disagree"

        assert store.propose("price", "monthly payment").new_pin == "price@2"
        store.load(monthly)
        before = {v: bits(store.rows(v)[1]) for v in store.names()}
        affected = timed(lambda: store.affected("price@2"))
        switch = timed(lambda: store.switch("grouped", "price@2"))
        moved = [v for v in before if bits(store.rows(v)[1]) != before[v]]
        assert "grouped" in moved
    facts = items * len(DAYS) * 5

    def ms(values: tuple[float, ...]) -> str:
        return f"{statistics.median(values):.1f} ({min(values):.1f} to {max(values):.1f})"
    return [f"{facts:,}", ms(ours), ms(theirs), f"{load / 1000:.1f}", f"{affected / 1000:.2f}", f"{switch:.0f}"], f"{len(moved) - 1} of {len(before) - 1}"


def gate(name: str, ask: Callable[[Change], Judgment]) -> list[list[str]]:
    lines = []
    with ThreadPoolExecutor(4) as pool:
        for label, cases in (("harmless", HARMLESS), ("new meaning", NEW_MEANING)):
            found = list(pool.map(ask, [Change("c", Side(kind, old), Side(kind, new)) for kind, old, new in cases]))
            verdicts = Counter(j.verdict for j in found)
            lines.append([name, f"{label} ({len(cases)})", *(str(verdicts[v]) for v in ("merge", "new meaning", "ask"))])
            for (_, old, new), j in zip(cases, found, strict=True):
                if j.judged_by == "model" and j.verdict != {"harmless": "merge"}.get(label, label):
                    print(f"  {name}: {label}, judged {j.verdict!r}: {old!r} -> {new!r}: {j.reason}", file=sys.stderr)
    return lines


def table(header: list[str], rows: list[list[str]]) -> None:
    print("\n".join(["| " + " | ".join(r) + " |" for r in (header, ["---"] * len(header), *rows)]) + "\n")


def main() -> None:
    if sys.argv[1:] != ["gate"]:
        print(f"{platform.system()} {platform.machine()}, {os.cpu_count()} cores, load {os.getloadavg()[0]:.1f}, Python {platform.python_version()}, "
              f"DuckDB {duckdb.__version__}\n")
        with tempfile.TemporaryDirectory(prefix="malleable-") as folder:
            results = [size(n, Path(folder)) for n in SIZES]
        table(["Facts", f"Read a pinned view, ms (median of {READS}, range)", "Same question, plain table, ms", "Load, s", "`affected`, 20 views, s",
               "`switch`, ms"], [r for r, _ in results])
        print(f"Other views that changed after the switch: {', '.join(m for _, m in results)}\n")
    rows = gate("fixed rules only", lambda c: judge(c, ("coupon-case",)))
    if model := llm.from_env():
        rows += gate(os.environ.get("MALLEABLE_LLM_LABEL", os.environ["MALLEABLE_LLM"]), lambda c: judge(c, ("coupon-case",), model))
    table(["Gate", "Changes", "merge", "new meaning", "ask"], rows)


if __name__ == "__main__":
    main()
