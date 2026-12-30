"""What views show, and what a spec may not do."""
import os

import duckdb

from malleable import SpecError
from tests.shop import A, B, C, Shop


class Views(Shop):
    def test_a_record_row_holds_its_newest_snapshot_in_key_order(self):
        self.assertEqual(self.rows(columns=["sku", "price"]), [(A, None), (B, 40.5), (C, 60.0)])

    def test_as_of_uses_the_snapshot_on_or_before_the_day_and_leaves_out_later_records(self):
        self.assertEqual(self.rows(columns=["sku", "price"], as_of="2026-12-26"), [(A, None), (B, 50.0)])
        self.assertEqual(self.rows(columns=["sku"], as_of="2026-01-01"), [])

    def test_a_spec_that_cannot_run_is_refused_and_one_that_breaks_later_says_so(self):
        for message, spec in (("as_of must be a day", {"columns": ["sku"], "as_of": "2026-99-99"}), ("a day in quotes", {"columns": [{"expr": "at(price, '2026-99-99')"}]}),
                              ("one or more columns", {"columns": [{"expr": "filled()"}]}), ("refused this spec", {"columns": [{"expr": "cast(code as integer)"}]}),
                              ("refused this spec", {"columns": ["sku"], "where": "brand"}), ("unknown spec keys: 1, x", {"columns": ["sku"], 1: 2, "x": 3}),
                              ("not valid text", {"columns": ["sku"], "where": "brand = '\udc80'"})):
            with self.subTest(message):
                self.assertRaisesRegex(SpecError, message, self.store.create_view, "t", spec)
        self.store.load([{"sku": B, "day": "2026-12-28", "code": "7"}])
        self.store.create_view("cast", {"columns": ["price", {"name": "n", "expr": "cast(code as integer)"}]})
        self.store.create_view("fine", {"columns": ["price"]})
        self.store.load([{"sku": B, "day": "2026-12-28", "code": "x"}])
        with self.assertRaisesRegex(SpecError, "cast@v1 cannot be read. A value does not fit"):
            self.store.rows("cast")
        self.store.propose("price", "price per month")
        self.store.load([{"sku": B, "day": "2026-12-28", "price@2": 3}])
        effects = {e.view.name: e for e in self.store.affected("price@2")}
        self.assertTrue("cannot be read" in str(effects["cast"].problem) and effects["fine"].changed)

    def test_snapshot_rows(self):
        self.assertEqual(self.rows(**{"from": "snapshot"}, columns=["sku", "day"], where="brand = 'a'"),
                         [(A, "2026-12-25"), (A, "2026-12-28"), (B, "2026-12-25"), (B, "2026-12-28")])

    def test_percent_and_dollar_discounts_are_told_apart(self):
        self.assertEqual(self.rows(columns=["sku"], where="is_percent(discount) and discount > 20"), [(B,)])
        self.assertEqual(self.rows(columns=["sku"], where="is_dollar(discount)"), [(A,)])

    def test_changed_ignores_snapshots_without_an_answer(self):
        self.assertEqual(self.rows(columns=["sku"], where="changed(members_only)"), [(A,)])

    def test_two_days_side_by_side(self):
        self.assertEqual(self.rows(columns=["sku", {"name": "drop", "expr": "at(price, '2026-12-25') - price"}], where="drop > 0"), [(B, 9.5)])

    def test_rollup_drops_empty_groups_unless_asked(self):
        spec = {"columns": ["category", {"name": "pages", "expr": "count(*)"}], "group_by": ["category"]}
        self.assertEqual(self.rows(**spec), [("lamp", 1), ("mug", 1)])
        self.assertEqual(self.rows(**spec, keep_empty_groups=True), [("lamp", 1), ("mug", 1), (None, 1)])

    def test_sort_puts_empty_last_and_breaks_ties_by_key(self):
        self.assertEqual(self.rows(columns=["sku"], order_by=["price desc"]), [(C,), (B,), (A,)])
        self.assertEqual(self.rows(columns=["sku"], order_by=["price DESC NULLS LAST"]), [(C,), (B,), (A,)])
        self.assertEqual(self.rows(columns=["sku"], order_by=["brand desc"]), [(C,), (A,), (B,)])

    def test_a_group_column_named_like_a_field_sorts_by_the_column(self):
        self.assertEqual(self.rows(columns=["brand", {"name": "price", "expr": "max(price)"}], group_by=["brand"],
                                   having="price > 1", order_by=["price desc"]), [("b", 60.0), ("a", 40.5)])

    def test_an_aggregate_in_having_or_sort_reads_the_field_not_the_column_of_that_name(self):
        self.assertEqual(self.rows(columns=["brand", {"name": "price", "expr": "max(price)"}], group_by=["brand"],
                                   having="max(price) is not null", order_by=["min(price) desc"]), [("b", 60.0), ("a", 40.5)])

    def test_best_row_in_each_group_is_picked_after_the_other_filters(self):
        self.assertEqual(self.rows(columns=["sku"], where="shelf = 'back' and row_number() over (partition by brand order by price desc) <= 1"),
                         [(B,), (C,)])

    def test_join_and_nested_spec(self):
        brand = {"columns": ["brand", {"name": "top", "expr": "max(price)"}], "group_by": ["brand"]}
        self.assertEqual(self.rows(columns=["sku", {"name": "top", "expr": "b.top"}], where="price is not null",
                                   joins=[{"as": "b", "spec": brand, "on": ["brand"]}]), [(B, 40.5), (C, 60.0)])
        self.assertEqual(self.rows(**{"from": brand}, columns=[{"name": "best", "expr": "max(top)"}]), [(60.0,)])

    def test_quotes_in_values_stay_values(self):
        self.assertEqual(self.rows(columns=["sku"], where="code = 'O''NEIL'"), [(B,)])

    def test_unsafe_or_unknown_expressions_are_refused(self):
        self.refused("unknown column 'colour'", columns=["colour"])
        self.refused("not allowed", columns=[{"name": "x", "expr": "(select max(price) from _malleable.fact)"}])
        self.refused("not allowed", columns=[{"name": "x", "expr": "read_text('/etc/passwd')"}])
        self.refused("not allowed", columns=[{"name": "x", "expr": "getenv('HOME')"}])
        self.refused("not a query", columns=["sku"], where="price > 1 from _malleable.fact")
        self.refused("one expression|cannot read", columns=["sku"], where="1=1; drop table fact")
        self.refused("not allowed", columns=[{"name": "x", "expr": "*"}])
        self.refused("bad column name", columns=[{"name": 'x" from _malleable.fact --', "expr": "sku"}])
        self.refused("unknown spec keys", columns=["sku"], sql="select 1")
        self.refused("as_of", columns=["sku"], as_of="2026-12-25' or 1=1")
        self.refused("limit", columns=["sku"], limit="5; drop")

    def test_a_refused_spec_leaves_nothing_behind(self):
        self.refused("refused this spec", columns=[{"name": "x", "expr": "sum(brand)"}])
        self.assertEqual(self.store.names(), [])
        self.assertEqual(self.rows(columns=["sku"], limit=1), [(A,)])

    def test_an_edit_adds_a_version_and_the_old_one_still_reads(self):
        self.create("prices", "r", {"columns": ["sku", "price"]})
        self.edit("prices", "only b", {"columns": ["sku"], "where": "brand = 'b'"})
        self.assertEqual(self.store.rows("prices"), (["sku"], [(C,)]))
        self.assertEqual(len(self.store.rows("prices@v1")[1]), 3)
        self.assertEqual([v.version for v in self.store.history("prices")], [1, 2])

    def test_views_survive_reopening_and_open_in_plain_duckdb(self):
        self.create("prices", "r", {"columns": ["sku"], "order_by": ["price desc"], "limit": 2})
        self.reopen()
        self.assertEqual(self.store.rows("prices")[1], [(C,), (B,)])
        self.store.close()
        moved = self.path + ".moved"
        os.rename(self.path, moved)
        with duckdb.connect(moved, read_only=True) as con:
            self.assertEqual(con.execute("from prices").fetchall(), [(C,), (B,)])
        os.rename(moved, self.path)
        with duckdb.connect() as con:
            con.execute(f"attach '{self.path}' as elsewhere (read_only)")
            self.assertEqual(con.execute("from elsewhere.prices").fetchall(), [(C,), (B,)])
        self.reopen()

    def test_drop_removes_every_version_of_one_view(self):
        for name in ("one", "two"):
            self.create(name, "r", {"columns": ["sku"]})
        self.edit("one", "r", {"columns": ["brand"]})
        self.store.drop_view("one")
        self.assertEqual(self.store.names(), ["two"])
        for gone in ("one", "one@v1"):
            with self.assertRaisesRegex(SpecError, "no view"):
                self.store.rows(gone)
        self.assertEqual(len(self.store.rows("two")[1]), 3)

    def test_a_view_name_is_a_plain_word_and_is_used_once(self):
        self.create("prices", "r", {"columns": ["sku"]})
        for name, message in (("prices", "already"), ("Prices", "bad view name"), ("a b", "bad view name"), ('x"; drop', "bad view name"), ("", "bad view name"), (None, "bad view name")):
            with self.subTest(name), self.assertRaisesRegex(SpecError, message):
                self.create(name, "r", {"columns": ["sku"]})
