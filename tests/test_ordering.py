"""Reading a view again never changes a value, not even its last bit. Tried on many made-up views over made-up prices."""
import os
import random
import struct
import tempfile
import unittest

import duckdb

from malleable import Store
from malleable.syntax import ident

DAYS = ("2026-12-28", "2026-12-29")
PLAIN = ["avg(price)", "sum(price)", "stddev(price)", "avg(price * 1.1)", "sum(price) / 3", "avg(price) filter (where price > 40)", "any_value(price)",
         "round(avg(member_percent), 1)", "median(price)", "sum(case when price > 50 then price else member_percent end)"]
# Without a written order these have no one answer.
UNSETTLED = ["avg(distinct price)", "mode(code)", "min_by(sku, code)", "string_agg(sku order by code)", "string_agg(distinct code)", "max_by(price, code)"]
WINDOWS = ["avg(price) over (partition by brand)", "sum(price) over (partition by brand order by code)", "first_value(price) over (partition by brand order by code)",
           "last_value(price) over (partition by brand order by code)", "row_number() over (partition by brand order by code)", "lag(price) over (order by code)"]


def bits(rows):
    return [[struct.pack("<d", v).hex() if isinstance(v, float) else repr(v) for v in row] for row in rows]


class Ordering(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.random, self.path = random.Random(20261230), os.path.join(folder.name, "prices.duckdb")
        schema = {"key": {"name": "sku", "definition": "item"}, "dimensions": {"brand": "maker", "category": "kind"}, "columns": {
            "price": {"kind": "money", "definition": "price"}, "member_percent": {"kind": "percent", "definition": "off"}, "code": {"kind": "text", "definition": "code"}}}
        self.store = Store.init(self.path, schema)
        self.addCleanup(lambda: self.store.close())
        self.store.load([{"sku": f"s{p}", "day": d, "brand": f"brand{p % 6}", "category": f"kind{p % 4}", "price": f"{self.random.randint(100, 9999) / 100:.2f}",
                          "member_percent": self.random.randint(1, 60) / 4, "code": f"C{self.random.randint(1, 4)}"} for p in range(120) for d in DAYS])

    def stored_in_another_order(self):
        """The same facts, laid out differently on disk."""
        self.store.close()
        with duckdb.connect(self.path) as con:
            for table in ("snapshot", "fact"):
                con.execute(f"create or replace table _malleable.{table} as select * exclude (n) from (select *, row_number() over () as n from _malleable.{table}) "
                            f"order by hash(n, {self.random.random()})")
        self.store = Store(self.path)
        self.store.con.execute(f"set threads = {self.random.choice([1, 2, 8])}")

    def rows(self, sql):
        return bits(self.store.con.execute(sql).fetchall())

    def grouped(self, calculations):
        by = self.random.choice(["brand", "category", "code"])
        return {"from": self.random.choice(["record", "snapshot"]), "columns": [by, *self.named(calculations)], "group_by": [by]}

    def named(self, calculations):
        return [{"name": f"c{i}", "expr": e} for i, e in enumerate(self.random.sample(calculations, 3))]

    def any_spec(self):
        inner = self.grouped(PLAIN + UNSETTLED)
        by = inner["group_by"][0]
        return self.random.choice([
            self.grouped(PLAIN + UNSETTLED),
            {"from": self.random.choice(["record", "snapshot"]), "columns": ["sku", *self.named(WINDOWS)]},
            {"from": inner, "columns": self.named([f"{f}(c{i})" for f in ("any_value", "mode", "count") for i in range(3)])},
            {"from": {"columns": ["code", "price"]}, "columns": ["code", *self.named(PLAIN[:4])], "group_by": ["code"]},
            {"from": {"columns": ["brand", "code", "price"]}, "columns": ["brand", "code", "price", *self.named(WINDOWS)]},
            {"columns": ["brand", {"name": "total", "expr": "sum(price * j.x)"}], "group_by": ["brand"],
             "joins": [{"as": "j", "on": [by], "spec": {**inner, "columns": [by, {"name": "x", "expr": "avg(price)"}]}}]},
            {"columns": ["brand", {"name": "share", "expr": "avg(price) / sum(avg(price)) over ()"}], "group_by": ["brand"]}])

    def test_every_later_read_agrees_to_the_bit(self):
        first = {}
        for n in range(100):
            view = self.store.create_view(f"t{n}", self.any_spec(), "r")
            first[view.label] = self.rows(f"from {ident(view.label)}")
        for _ in range(2):
            self.stored_in_another_order()
            for label, rows in first.items():
                with self.subTest(label):
                    self.assertEqual(self.rows(f"from {ident(label)}"), rows)
                    self.assertEqual(self.rows(self.store.sql(label)), rows)
