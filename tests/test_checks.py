"""Specs that can only give a wrong view are refused, with every fault in one message, before anything is written."""
from malleable import SpecError
from malleable.compiler import ALLOWED
from tests.shop import A, B, C, Shop

DAY = "2026-12-25"
THEN = f"at(discount, '{DAY}')"
HOME = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", "discount", "member_percent"], "where": "shelf = 'front'"}}


class Checks(Shop):
    def refused(self, message, **spec):
        with self.assertRaisesRegex(SpecError, message):
            self.rows(**spec)
        self.assertEqual(self.store.names(), [])

    def test_a_function_that_is_not_allowed_is_refused_with_the_list(self):
        for expr in ("pow(price, -1)", "round(price * pow(price, -1), 1)", "printf('%g', price)", "sum(pow(price, 2)) over ()"):
            with self.subTest(expr), self.assertRaisesRegex(SpecError, r"function (pow|printf)\(\) is not allowed\. Allowed: abs, .*round, .*upper") as e:
                self.rows(columns=["sku", {"expr": expr}])
            for name in ALLOWED:
                self.assertIn(name, str(e.exception))

    def test_it_is_refused_wherever_it_stands(self):
        inner = {"columns": ["brand", {"name": "x", "expr": "pow(price, 2)"}]}
        for spec in ({"columns": ["sku"], "where": "pow(price, 2) > 1"}, {"columns": ["sku"], "order_by": ["pow(price, 2)"]}, {"from": inner, "columns": ["x"]},
                     {"columns": ["sku"], "joins": [{"as": "b", "spec": inner, "on": ["brand"]}]},
                     {"columns": ["brand"], "group_by": ["brand"], "having": "pow(max(price), 2) > 1"}):
            with self.subTest(spec):
                self.refused(r"pow\(\) is not allowed", **spec)

    def test_every_fault_is_in_one_message(self):
        with self.assertRaises(SpecError) as e:
            self.rows(columns=["code", {"expr": "h.discount || '%'"}, {"expr": "pow(price, 2)"}, "discount", "colour"], joins=[HOME])
        self.assertIn("pow() is not allowed", str(e.exception))
        self.assertIn("printf() is not allowed", self.message(columns=[{"expr": "pow(price, 2)"}, {"expr": "printf('%g', price)"}]))

    def test_a_question_for_the_user_is_never_joined_with_a_fault(self):
        said = self.message(columns=[{"expr": "pow(price, 2)"}, "discount", {"expr": "h.discount"}], joins=[HOME])
        self.assertTrue(said.startswith("Two columns would both be named 'discount'") and said.endswith("or remove one."), said)

    def message(self, **spec):
        with self.assertRaises(SpecError) as e:
            self.rows(**spec)
        return str(e.exception)

    def test_a_sign_is_never_added_to_a_value_that_shows_one(self):
        for expr in ("discount || '%'", "'$' || discount", "concat(discount, '%')", "discount || ' % off'", "member_percent || '%'", f"{THEN} || '%'",
                     "cast(discount as varchar) || '%'", "coalesce(discount, 'none') || '%'", "round(discount, 0) || '%'", "code || ': ' || discount || '%'",
                     "case when is_percent(discount) then discount || '%' else 'none' end",
                     "case when is_percent(discount) then concat(regexp_replace(concat(discount), '\\.0+$', ''), '%') when is_dollar(discount) then concat('$', discount) end",
                     "case when is_dollar(discount) then '$' || regexp_extract(cast(discount as varchar), '^([0-9]+)', 1) end",
                     "discount || case when is_percent(discount) then '%' else '' end"):
            with self.subTest(expr):
                self.refused("already shows its own % or \\$", columns=["sku", {"expr": expr}])
        self.refused("already shows", columns=[{"name": "deal", "expr": "discount"}, {"expr": "x || '%'"}], **{"from": {"columns": [{"name": "x", "expr": "discount"}, "discount"]}})

    def test_a_sign_can_be_added_to_a_plain_number(self):
        self.assertEqual(self.rows(columns=[{"expr": "'$' || price"}], where="price is not null"), [("$40.5",), ("$60",)])
        self.assertEqual(self.rows(columns=[{"expr": "discount || ' with ' || code"}], where="code is not null"), [("25% with O'NEIL",)])
        self.rows(columns=["brand", {"expr": "round(avg(discount) filter (where is_percent(discount)), 1) || '%'"}], group_by=["brand"])

    def test_a_number_is_not_compared_with_words(self):
        for where, message in (("price > '50'", "price is a number"), ("price = ''", "price is a number.*is null"), ("price between '1' and '9'", "is a number"),
                               ("price in ('50')", "is a number"), ("code = 5", "code holds text"), ("price = code", "different things"),
                               ("members_only = 'true'", "'yes', 'no'"), ("members_only = true", "'yes', 'no'"), ("members_only in ('Yes')", "'yes', 'no'"),
                               ("round(price, 0) = 'x'", "is a number"), ("price > member_percent", "different things")):
            with self.subTest(where):
                self.refused(message, columns=["sku"], where=where)

    def test_comparisons_that_make_sense_are_let_through(self):
        for where in ("price > 50", "50 < price", "discount = '25%'", "discount >= 25", "price is null", "code <> ''", "members_only = 'yes'", "price between 1 and 9",
                      "coalesce(code, '') = ''", f"at(price, '{DAY}') > price", "day >= '2026-12-01'", "snapshots > 1", "snapshots > price", "price < price * 2", "lower(code) = 'x'",
                      "discount > member_percent", "price <> null"):
            with self.subTest(where):
                self.rows(columns=["sku"], where=where)

    def change(self, was, now):
        """An item whose discount was and is now these values."""
        self.n += 1
        self.store.load([{"sku": f"z-{self.n}", "day": day, "brand": f"z{self.n}", "price": 5, "discount": value} for day, value in ((DAY, was), ("2026-12-28", now))])
        return f"sku = 'z-{self.n}'"

    def test_ten_dollars_and_ten_percent_are_different(self):
        same = "case when {} then 'no' else 'yes' end"
        for was, now, changed in (("$10", "10%", "yes"), ("10%", "10%", "no"), ("10%", None, "yes"), (None, None, "no"), ("10%", "20%", "yes")):
            here = self.change(was, now)
            for expr in (f"case when {THEN} is distinct from discount then 'yes' else 'no' end", same.format(f"coalesce({THEN}, '') = coalesce(discount, '')"),
                         same.format(f"coalesce({THEN}, 0) = coalesce(discount, 0)"), same.format(f"{THEN} is not distinct from discount")):
                with self.subTest(expr, was=was, now=now):
                    self.assertEqual(self.rows(columns=[{"expr": THEN}, "discount", {"expr": expr}], where=here), [(was, now, changed)])

    def test_amounts_in_different_units_are_neither_more_nor_less(self):
        here = self.change("$30", "20%")
        for expr, value in ((f"{THEN} > discount", None), (f"{THEN} - discount", None), (f"greatest({THEN}, discount)", None), (f"{THEN} <> discount", True)):
            with self.subTest(expr):
                self.assertEqual(self.rows(columns=[{"expr": expr}], where=here), [(value,)])
        here = self.change("30%", "20%")
        for expr, value in ((f"{THEN} > discount", True), (f"{THEN} - discount", 10.0), (f"greatest({THEN}, discount)", 30.0), (f"{THEN} <> discount", True)):
            with self.subTest(expr):
                self.assertEqual(self.rows(columns=[{"expr": expr}], where=here), [(value,)])

    def test_units_are_kept_through_a_join_and_an_inner_spec(self):
        self.assertEqual(self.rows(columns=["sku"], where="discount < h.discount and shelf = 'back'", joins=[HOME]), [])
        inner = {"columns": ["sku", "discount", {"name": "was", "expr": THEN}]}
        self.assertEqual(self.rows(columns=["sku", {"expr": "was is distinct from discount"}, {"expr": "was > discount"}], **{"from": inner}),
                         [(A, True, None), (B, True, None), (C, False, None)])

    def test_a_name_written_into_the_expression_is_refused_rather_than_lost(self):
        self.refused("Put the name in the column's \"name\"", columns=["sku", {"expr": "price as cost"}])
