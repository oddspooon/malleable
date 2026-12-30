"""The naming rule: the store's names, names the request asks for, default names, names kept on edits, and clashes."""
import unittest

from malleable import NameQuestion, SpecError, naming
from tests.shop import Shop

COUNT, AVG = "count(*)", "round(avg(price), 2)"
HOME = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", "code"], "where": "shelf = 'front'"}}


class Naming(Shop):
    def names(self, request, *columns, **spec):
        self.n += 1
        return self.store.rows(self.create(f"t{self.n}", request, {"columns": list(columns), **spec}).name)[0]

    def by_brand(self, request, *columns, **spec):
        return self.names(request, "brand", *columns, group_by=["brand"], **spec)[1:]

    def edited(self, request, *columns, **spec):
        return self.store.rows(self.edit("t1", request, {"columns": list(columns), **spec}).label)[0]

    # ---- the store's names

    def test_a_field_keeps_its_own_name_whatever_the_model_calls_it(self):
        self.assertEqual(self.names("each page and its promo code", {"name": "record", "expr": "sku"}, {"name": "promo_code", "expr": "code"}), ["sku", "code"])

    def test_a_field_taken_from_an_inner_spec_keeps_its_own_name(self):
        inner = {"columns": [{"name": "cost", "expr": "price"}]}
        self.assertEqual(self.names("prices", "cost", **{"from": inner}), ["price"])

    # ---- names the request asks for

    def test_a_name_is_used_when_the_request_gives_it(self):
        for request in ("the code, called coupon", "the code in a column named 'coupon'", 'call the code "coupon"', "show the code as coupon",
                        "rename code to coupon", "change the column name to coupon",
                        "add a column \u201ccoupon\u201d with the code"):
            with self.subTest(request):
                self.assertEqual(self.names(request, {"name": "coupon", "expr": "code"}), ["coupon"])

    def test_a_name_is_overridden_when_the_request_only_mentions_the_word(self):
        for request in ("which pages have a coupon", "rename coupon to code", "do not call it coupon", "pages with coupon codes, called code", "code"):
            with self.subTest(request):
                self.assertEqual(self.names(request, {"name": "coupon", "expr": "code"}), ["code"])

    def test_a_name_is_written_as_the_user_typed_it(self):
        self.assertEqual(self.names("a column called sale price", {"name": "sale_price", "expr": "price"}), ["sale_price"])
        self.assertEqual(self.names("a column called 'Sale Price'", {"name": "sale_price", "expr": "price"}), ["Sale Price"])

    def test_the_spec_records_the_words_that_asked(self):
        self.create("p", "the code, called coupon", {"columns": [{"name": "coupon", "expr": "code"}, "sku"]})
        self.assertEqual(self.kept_in_full("p"), [{"source": {"field": "code"}, "canonical": "code", "alias": "coupon", "asked": "called coupon"},
                                                   {"source": {"field": "sku"}, "canonical": "sku", "alias": "sku"}])

    def test_a_claim_by_the_model_that_a_name_was_asked_for_is_not_trusted(self):
        child = self.create("p", "codes", {"columns": [{"name": "coupon", "expr": "code", "asked": "called coupon"}]})
        self.assertEqual(child.spec["columns"], [{"source": {"field": "code"}, "canonical": "code", "alias": "code"}])

    # ---- the source and the alias are kept apart

    def kept_in_full(self, view):
        return self.store.view(view).spec["columns"]

    def kept(self, view="t1"):
        return [(c["source"], c["canonical"], c["alias"]) for c in self.kept_in_full(view)]

    def test_a_calculation_keeps_its_source_and_default_name_under_an_alias(self):
        self.by_brand("the average price called typical", {"name": "typical", "expr": AVG})
        self.assertEqual(self.kept(), [({"field": "brand"}, "brand", "brand"), ({"expr": AVG}, "avg_price", "typical")])

    def test_an_unrequested_name_reaches_neither_the_alias_nor_the_canonical_name(self):
        self.names("codes", {"name": "coupon", "expr": "code"}, {"name": "twice", "expr": "price * 2"})
        self.assertEqual(self.kept(), [({"field": "code"}, "code", "code"), ({"expr": "price * 2"}, "price_times_2", "price_times_2")])

    def test_the_model_cannot_write_the_stored_keys(self):
        with self.assertRaisesRegex(SpecError, "a column is"):
            self.names("codes", {"expr": "code", "alias": "coupon"})
        with self.assertRaisesRegex(SpecError, "a column is"):
            self.names("codes", {"expr": "code", "canonical": "coupon"})

    def test_the_same_source_has_the_same_canonical_name_whatever_it_is_called(self):
        self.names("the price called cost", {"name": "cost", "expr": "price"})
        self.names("the price called amount", {"name": "amount", "expr": "price"})
        self.assertEqual([self.kept(t)[0][:2] for t in ("t1", "t2")], [({"field": "price"}, "price")] * 2)

    def test_a_source_never_mentions_another_columns_alias(self):
        self.names("the price called cost, a double and a total", {"name": "cost", "expr": "price + 1"}, {"name": "double", "expr": "cost * 2"},
                   {"name": "total", "expr": "double + cost"}, where="price is not null")
        self.assertEqual([c[0] for c in self.kept()],
                         [{"expr": "price + 1"}, {"expr": "(price + 1) * 2"}, {"expr": "((price + 1) * 2) + (price + 1)"}])
        self.assertEqual(self.store.rows("t1")[1], [(41.5, 83.0, 124.5), (61.0, 122.0, 183.0)])

    def test_a_field_read_through_an_inner_spec_is_still_that_field(self):
        inner = {"columns": [{"name": "cost", "expr": "price"}, {"name": "whole", "expr": "cast(price as integer)"}]}
        self.names("the price, and the whole price called whole", "cost", "whole", **{"from": inner})
        self.assertEqual([c[0] for c in self.kept()], [{"field": "price", "expr": "cost"}, {"expr": "whole"}])

    def test_a_name_given_for_a_clash_changes_the_alias_and_not_the_canonical_name(self):
        self.names("the price, and the price again called again", "price", {"name": "again", "expr": "price"})
        self.assertEqual([c[1:] for c in self.kept()], [("price", "price"), ("price", "again")])
        self.edited("drop the first one", {"name": "again", "expr": "price"})
        self.assertEqual([c[1:] for c in self.kept()], [("price", "again")])

    def test_columns_of_an_older_version_can_be_read(self):
        self.names("codes", "code")
        self.edited("rename code to coupon", {"name": "coupon", "expr": "code"})
        self.assertEqual([self.kept(v)[0][2] for v in ("t1", "t1@v1", "t1@v2")], ["coupon", "code", "coupon"])

    # ---- default names

    def test_default_names_for_group_columns(self):
        for expr, name in {
            COUNT: "count_records", "count(sku)": "count_records", "count(code)": "count_code",
            "count(*) filter (where code is not null)": "count_code", "sum(case when code is not null then 1 else 0 end)": "count_code",
            "count(distinct shelf)": "count_distinct_shelf",
            "count(*) filter (where members_only = 'yes')": "count_records_where_members_only_is_yes",
            AVG: "avg_price", "min(price)": "min_price", "max(price) - min(price)": "max_price_minus_min_price",
            "avg(price) filter (where price is not null)": "avg_price", "avg(discount) filter (where is_percent(discount))": "avg_discount",
            "avg(price) filter (where shelf = 'back')": "avg_price_where_shelf_is_back",
            "string_agg(code, ', ')": "list_code", "arg_min(sku, price)": "sku_at_min_price",
        }.items():
            with self.subTest(expr):
                self.assertEqual(self.by_brand("r", {"name": "whatever", "expr": expr}), [name])
                self.assertEqual(self.by_brand("r", {"expr": expr}), [name])

    def test_default_names_for_row_columns(self):
        for expr, name in {
            "case when code is not null then 'yes' else 'no' end": "has_code", "case when code is null then 'no' else 'yes' end": "has_code", "not (code is null)": "has_code",
            "case when price > 5 then 'no' else 'yes' end": "not_price_over_5",
            "code is null": "no_code", "discount >= 25": "discount_at_least_25", "25 <= discount": "discount_at_least_25",
            "members_only = 'yes'": "members_only_is_yes", "price between 1 and 2.5": "price_from_1_to_2_5",
            "case members_only when 'yes' then 'a' when 'no' then 'b' end": "case_members_only",
            "at(price, '2026-12-25')": "price_on_2026_12_25", "changed(code)": "code_changed", "round(price)": "price_rounded",
            "price * 2": "price_times_2", "100 - price": "value_100_minus_price", "coalesce(price, 0)": "price_or_0",
            "avg(price) over (partition by brand)": "avg_price_within_brand", "count(*) over (partition by brand)": "count_records_within_brand",
            "price * 100.0": "price_times_100", "price * 1.50": "price_times_1_5", "lower(brand)": "lower_brand",
        }.items():
            with self.subTest(expr):
                self.assertEqual(self.names("r", {"name": "whatever", "expr": expr}), [name])

    def test_counts_are_named_after_what_a_row_is(self):
        self.assertEqual(self.by_brand("r", {"expr": COUNT}, **{"from": "snapshot"}), ["count_snapshots"])
        brands = {"columns": ["brand"], "group_by": ["brand"]}
        self.assertEqual(self.names("r", {"expr": COUNT}, **{"from": brands}), ["count_brands"])

    def test_a_joined_group_value_says_its_group(self):
        brand = {"as": "b", "on": ["brand"], "spec": {"columns": ["brand", {"name": "x", "expr": "avg(price)"}], "group_by": ["brand"]}}
        self.assertEqual(self.names("r", {"name": "brand_average", "expr": "b.x"}, joins=[brand]), ["avg_price_within_brand"])

    def test_a_long_name_is_never_cut(self):
        expr = "case when price > 1 and code is not null and discount > 5 and member_percent > 5 then 'yes' else 'no' end"
        [name] = self.names("r", {"expr": expr})
        self.assertEqual(name, "price_over_1_and_has_code_and_discount_over_5_and_member_percent_over_5")
        self.assertEqual(self.names("other", {"name": "z", "expr": expr}), [name])

    def test_sorts_and_filters_follow_a_label_to_its_new_name(self):
        columns = [{"name": "price", "expr": "max(price)"}, {"name": "n", "expr": COUNT}]
        child = self.create("p", "r", {"columns": ["brand", *columns], "group_by": ["brand"], "having": "price > 1 and n > 0 and max(price) > 2",
                                             "order_by": ["price desc", "n"]})
        self.assertEqual(self.store.rows("p"), (["brand", "max_price", "count_records"], [("b", 60.0, 1), ("a", 40.5, 2)]))
        self.assertEqual(child.spec["having"], "max_price > 1 and count_records > 0 and max(price) > 2")
        self.assertEqual([o["expr"] for o in child.spec["order_by"]], ["max_price", "count_records"])

    def test_a_label_after_other_alphabets_is_rewritten_in_place(self):
        self.names("r", "sku", {"name": "drop", "expr": "price - 1"}, where="code <> 'caf\u00e9\u2019s' and drop > 0")
        self.assertEqual(self.store.view("t1").spec["where"], "code <> 'caf\u00e9\u2019s' and price_minus_1 > 0")

    # ---- edits

    def test_an_edit_keeps_names_when_the_meaning_is_unchanged(self):
        self.by_brand("the average price called typical, and a count", {"name": "typical", "expr": AVG}, {"expr": COUNT})
        self.assertEqual(self.edited("only products, no rounding", "brand", {"name": "mean", "expr": "avg(price)"}, {"name": "pages", "expr": COUNT},
                                     group_by=["brand"], where="shelf = 'back'"), ["brand", "typical", "count_records"])
        self.assertEqual(self.store.view("t1").spec["columns"][1]["asked"], "called typical")

    def test_dropping_a_renamed_column_does_not_pass_its_alias_to_its_twin(self):
        self.names("the price, and the price again called cost", "price", {"name": "cost", "expr": "price"})
        self.assertEqual(self.edited("drop cost", "price"), ["price"])

    def test_carrying_an_alias_keeps_its_source_and_canonical_name(self):
        self.by_brand("the average price called typical", {"name": "typical", "expr": AVG})
        self.edited("only products", "brand", {"name": "typical", "expr": AVG}, group_by=["brand"], where="shelf = 'back'", order_by=["typical desc"])
        self.assertEqual(self.kept()[1], ({"expr": AVG}, "avg_price", "typical"))
        self.assertEqual(self.store.rows("t1")[1], [("b", 60.0), ("a", 40.5)])

    def test_a_column_whose_meaning_changed_gets_a_new_default_name(self):
        self.by_brand("the average price called typical", {"name": "typical", "expr": AVG})
        self.assertEqual(self.edited("use the median instead", "brand", {"name": "typical", "expr": "median(price)"}, group_by=["brand"],
                                     order_by=["typical desc"]), ["brand", "median_price"])

    def test_an_edit_can_rename_any_column_and_the_name_then_stays(self):
        self.by_brand("the average price", {"expr": AVG})
        self.assertEqual(self.edited("Rename avg_price to typical and brand to company", {"name": "company", "expr": "brand"}, {"name": "typical", "expr": AVG},
                                     group_by=["brand"]), ["company", "typical"])
        self.assertEqual(self.edited("add a count", "brand", {"expr": AVG}, {"expr": COUNT}, group_by=["brand"]), ["company", "typical", "count_records"])

    def test_an_edit_cannot_rename_a_column_nobody_asked_to_rename(self):
        self.names("codes", "sku", "code")
        self.assertEqual(self.edited("only brand a", "sku", {"name": "coupon", "expr": "code"}, where="brand = 'a'"), ["sku", "code"])

    def test_a_changed_column_can_be_named_by_the_edit(self):
        self.by_brand("the average price", {"expr": AVG})
        self.assertEqual(self.edited("make it the median, called middle", "brand", {"name": "middle", "expr": "median(price)"}, group_by=["brand"]), ["brand", "middle"])

    # ---- clashes

    def asks(self, message, call, *args, **spec):
        with self.assertRaisesRegex(NameQuestion, message):
            call(*args, **spec)

    def test_a_clash_asks_the_user_and_names_the_real_sources(self):
        with self.assertRaises(NameQuestion) as e:
            self.names("r", "sku", "code", {"expr": "h.code"}, joins=[HOME])
        self.assertEqual(str(e.exception), "Two columns would both be named 'code': column 2 (code) and column 3 (h.code, from the joined table where shelf = 'front'). "
                                           "Which alias do you want for each? Rename one of them in your request, or remove one.")
        self.assertEqual(self.store.names(), [])

    def test_a_label_from_the_model_never_settles_a_clash(self):
        both = r"would both be named 'code': column 2 \(code\) and column 3 \(h\.code"
        self.asks(both, self.names, "r", "sku", "code", {"name": "home_code", "expr": "h.code"}, joins=[HOME])
        self.asks(both, self.names, "r", "sku", {"name": "page_code", "expr": "code"}, {"name": "home_code", "expr": "h.code"}, joins=[HOME])
        self.asks("would both be named 'price'", self.names, "r", "price", {"name": "price_2", "expr": "price"})
        self.asks("Three columns would all be named 'price'", self.names, "r", "price", {"name": "again", "expr": "price"}, {"name": "more", "expr": "price"})
        self.assertEqual(self.store.names(), [])

    def test_equal_labels_on_a_clash_ask_the_user_too(self):
        self.asks("would both be named 'code'", self.names, "r", "code", {"name": "code", "expr": "h.code"}, joins=[HOME])

    def test_equal_labels_on_columns_that_do_not_clash_are_a_fault_of_the_spec(self):
        for spec in ({"columns": [{"name": "x", "expr": "sku"}, {"name": "X", "expr": "code"}]},
                     {"from": {"columns": [{"name": "x", "expr": "sku"}, {"name": "x", "expr": "code"}]}, "columns": ["x"]}):
            with self.assertRaisesRegex(SpecError, "uses the label 'x' for two different columns") as e:
                self.create("p", "r", spec)
            self.assertNotIsInstance(e.exception, NameQuestion)

    def test_aliases_from_the_user_settle_a_clash(self):
        self.assertEqual(self.names("the code, and the home page code called home_code", "code", {"name": "home_code", "expr": "h.code"}, joins=[HOME]), ["code", "home_code"])
        self.assertEqual(self.names('codes in columns called "Theirs" and "Ours"', {"name": "Theirs", "expr": "code"}, {"name": "Ours", "expr": "h.code"}, joins=[HOME]), ["Theirs", "Ours"])
        named = {**HOME, "spec": {**HOME["spec"], "columns": ["brand", {"name": "home_code", "expr": "code"}]}}
        self.assertEqual(self.names("the code, and the home page code called home_code", "code", "h.home_code", joins=[named]), ["code", "home_code"])

    def test_every_clash_is_in_one_question(self):
        home = {**HOME, "spec": {"columns": ["brand", "code", "discount"], "where": "shelf = 'front'"}}
        self.asks("named 'code': column 1 .* named 'discount': column 2 .* Which alias", self.names, "r", "code", "discount", "h.code", "h.discount", joins=[home])

    def test_a_question_shows_what_a_private_label_stands_for(self):
        def count(kind):
            return {"columns": ["brand", {"name": f"{kind}_pages", "expr": "count(*)"}], "where": f"shelf = '{kind}'", "group_by": ["brand"]}
        joins = [{"as": kind[0], "on": ["brand"], "spec": count(kind)} for kind in ("back", "front")]
        with self.assertRaises(NameQuestion) as e:
            self.names("r", "brand", "coalesce(b.back_pages, 0)", "coalesce(f.front_pages, 0)", joins=joins)
        self.assertIn("column 2 (coalesce(count(*), 0), from the joined table where shelf = 'back') and "
                      "column 3 (coalesce(count(*), 0), from the joined table where shelf = 'front')", str(e.exception))
        self.asks(r"column 1 \(price\) and column 2 \(price\)", self.names, "r", "cost", "sum", **{"from": {"columns": [{"name": "cost", "expr": "price"}, {"name": "sum", "expr": "price"}]}})
        self.asks(r"column 2 \(\(price \+ 1\) \* 2\) and column 3 \(\(price \+ 1\) \* 2\)", self.names, "r", {"name": "x", "expr": "price + 1"}, "x * 2", "(price + 1) * 2")

    def test_a_clash_inside_an_inner_spec_asks_the_user(self):
        self.asks("Two columns in an inner step would both be named 'avg_price'", self.names, "r", "sku",
                  **{"from": {"columns": ["sku", {"expr": "avg(price) over ()"}, {"expr": "round(avg(price) over (), 2)"}]}})

    def test_a_name_the_user_gave_can_clash_with_a_default(self):
        for label in ({}, {"name": "mean"}):
            self.asks(r"named 'avg_price': column 2 \(round\(avg\(price\), 2\)\) and column 3 \(max\(price\)\)", self.by_brand, "max price called avg_price",
                      {**label, "expr": AVG}, {"name": "avg_price", "expr": "max(price)"})

    def test_an_edit_that_clashes_leaves_the_view_as_it_was(self):
        self.names("codes", "sku", "code")
        before = self.everything()
        self.asks("would both be named 'code'", self.edited, "add the home page code", "sku", "code", {"name": "home_code", "expr": "h.code"}, joins=[HOME])
        self.assertEqual(self.everything(), before)
        self.assertEqual(self.edited("add the home page code as home_code", "sku", "code", {"name": "home_code", "expr": "h.code"}, joins=[HOME]), ["sku", "code", "home_code"])

    def everything(self):
        return [self.store.con.execute(q).fetchall() for q in ("select * from _malleable.saved_view order by all", "select view_name, sql from duckdb_views() where not internal order by all")]

    def test_a_name_given_in_an_edit_wins_over_a_carried_name(self):
        self.names("the code called deal, and the discount", {"name": "deal", "expr": "code"}, "discount")
        self.assertEqual(self.edited("rename discount to deal", {"name": "x", "expr": "code"}, {"name": "deal", "expr": "discount"}), ["code", "deal"])

    def test_two_columns_cannot_be_given_one_name(self):
        self.asks(r"named 'deal': column 1 \(code\) and column 2 \(discount\)", self.names, "called deal", {"name": "deal", "expr": "code"}, {"name": "Deal", "expr": "discount"})


class AskedFor(unittest.TestCase):
    def test_the_matched_words_are_returned(self):
        self.assertEqual(naming.asked("average_price", "Rename avg_price to average_price and sort by it"), ("average_price", "Rename avg_price to average_price"))
        self.assertIsNone(naming.asked("avg_price", "Rename avg_price to average_price and sort by it"))
        self.assertIsNone(naming.asked("price", "a column called price_paid"))
