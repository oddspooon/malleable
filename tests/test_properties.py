"""Rules that hold for any name and any spec, tried on many made-up ones. The seed is fixed, so a failure repeats."""
import contextlib
import random
import re
from unittest import mock

from malleable import NameQuestion, SpecError, store
from malleable.compiler import Compiler
from tests.shop import Shop

FIELDS = ["sku", "brand", "price", "code", "discount", "shelf", "members_only", "member_percent"]
CALCULATIONS = ["price * {n}", "round(price / {n}, 2)", "case when price > {n} then 'yes' else 'no' end", "coalesce(price, {n})", "price between {n} and 90",
                "avg(price) over (partition by brand)", "count(*) over (partition by shelf)", "at(price, '2026-12-25')", "discount >= {n}"]
WORDS = ["Best", "month", "($)", "Price", "paid?", "Net", "%", "order", "select", "Terms", "and", "a.b", "x__n", "Caf\u00e9", "#1", "2nd", "price", "O'Neil", "Size/Pack", "\u4ef7\u683c"]
LISTS = ["Name the columns {}.", "Use these exact column names: {}.", "Use these headings in order: {}.", "Use {} as the headers.", "The column headings should be {}.",
         "I want {} as the column names, please."]


class Properties(Shop):
    def setUp(self):
        super().setUp()
        self.random = random.Random(20261229)

    def shown(self, request, columns, **spec):
        self.n += 1
        child = self.create(f"t{self.n}", request, {"columns": columns, **spec})
        names, rows = self.store.rows(child.name)
        self.assertEqual(names, [c["alias"] for c in child.spec["columns"]])
        self.assertEqual(len(rows), 3)
        return names

    def some_name(self):
        return " ".join(self.random.choices(WORDS, k=self.random.randint(1, 4)))

    def test_any_name_a_person_quotes_is_shown_exactly(self):
        for _ in range(80):
            name = self.some_name()
            with self.subTest(name):
                self.assertEqual(self.shown(f'the price in a column called "{name}"', ["sku", {"name": name, "expr": "price"}], order_by=[f'"{name}" desc']), ["sku", name])

    def test_any_length_of_name_is_kept(self):
        for length in (63, 64, 100, 500, 2000):
            name = "a" * length
            self.assertEqual(self.shown(f"a column called {name}", [{"name": name, "expr": "price"}]), [name])

    def test_listed_headings_are_all_kept_in_order(self):
        headings = ["Brand", "Page link", "Best month ($)", "Subscription required?", "Off (%)", "first_deal", "Size/Pack", "Terms and limits", "2nd price"]
        for _ in range(80):
            chosen = self.random.sample(headings, self.random.randint(2, 6))
            said = ", ".join(chosen[:-1]) + self.random.choice([" and ", ", and ", ", "]) + chosen[-1]
            request = self.random.choice(LISTS).format(said)
            spell = self.random.choice([str, lambda n: n.replace(" ", "_"), str.lower])
            columns = [{"name": spell(h), "expr": f} for h, f in zip(chosen, self.random.sample(FIELDS, len(chosen)), strict=True)]
            with self.subTest(request):
                self.assertEqual(self.shown(request, columns), chosen)

    def test_a_name_nobody_asked_for_is_never_shown_and_no_name_is_cut_or_numbered(self):
        for _ in range(80):
            exprs = self.random.sample(FIELDS, 2) + [c.format(n=self.random.randint(10, 80)) for c in self.random.sample(CALCULATIONS, 3)]
            labelled = self.shown("a table", [{"name": f"mine_{i}", "expr": e} for i, e in enumerate(exprs)])
            unlabelled = self.shown("a table", [{"expr": e} for e in exprs])
            with self.subTest(exprs):
                self.assertEqual(labelled, unlabelled)
                self.assertFalse([n for n in labelled if "mine" in n or re.search(r"_[0-9a-f]{8}$|_2$", n)])

    def standard(self, expr, **spec):
        """The name a source gets when it stands alone and nobody names it."""
        key = (expr, repr(spec))
        if key not in self.alone:
            self.alone[key] = self.view_names(self.create(f"alone{len(self.alone)}", "a table", {"columns": [{"expr": expr}], **spec}))[0]
        return self.alone[key]

    def view_names(self, child):
        """The column names the database itself holds for a child, which are the same for its version and its plain name."""
        one, both = ([r[0] for r in self.store.con.execute("select column_name from duckdb_columns() where table_name = ? "
                                                           "order by column_index", [view]).fetchall()] for view in (child.label, child.name))
        self.assertEqual(one, both)
        return one

    def test_every_name_in_the_database_is_the_standard_name_or_one_the_user_gave(self):
        home = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", "code", {"name": "mine_in", "expr": "price"}], "where": "shelf = 'front'"}}
        self.alone, built, asked = {}, 0, 0
        pool = [*FIELDS, "h.code", "h.mine_in", *(c.format(n=7) for c in CALCULATIONS)]

        def some_columns():
            """Sources with a mix of labels: from the model, from the user, or none. Returns the columns, the request and the names expected."""
            columns, said, expected = [], [], []
            for i, expr in enumerate(self.random.choices(pool, k=self.random.randint(1, 5))):
                who = self.random.choice(["model", "model", "user", "nobody"])
                columns.append({"expr": expr} if who == "nobody" else {"name": f"{'mine' if who == 'model' else 'yours'}_{i}", "expr": expr})
                expected.append(f"yours_{i}" if who == "user" else self.standard(expr, joins=[home]))
                said += [f"a column called yours_{i}"] * (who == "user")
            return columns, "a table with " + (" and ".join(said) or "some columns"), expected

        def tried(write, expected):
            nonlocal built, asked
            before = self.store.con.execute("select count(*) from _malleable.saved_view").fetchone()
            try:
                child = write()
            except NameQuestion:
                self.assertLess(len({n.lower() for n in expected}), len(expected))
                self.assertEqual(self.store.con.execute("select count(*) from _malleable.saved_view").fetchone(), before)
                asked += 1
                return None
            self.assertEqual(self.view_names(child), expected)
            built += 1
            return child

        for n in range(150):
            columns, request, expected = some_columns()
            with self.subTest(columns=columns, request=request):
                child = tried(lambda c=columns, r=request, n=n: self.create(f"p{n}", r, {"columns": c, "joins": [home]}), expected)
                if child is None:
                    continue
                more, request, names = some_columns()
                kept = [{"name": f"mine_{i}", "expr": c["expr"]} for i, c in enumerate(columns)]
                more = [{**c, "name": c["name"] + "_more"} if "name" in c else c for c in more]
                request, names = re.sub(r"(yours_\d)", r"\1_more", request), [re.sub(r"(yours_\d)", r"\1_more", n) for n in names]
                tried(lambda c=[*kept, *more], r=request, n=n: self.edit(f"p{n}", r, {"columns": c, "joins": [home]}), expected + names)
        self.assertGreater(built, 150)
        self.assertGreater(asked, 50)

    def test_the_last_check_stops_a_name_from_the_model_on_every_kind_of_write(self):
        self.shown("codes", ["sku", "code"])
        real = store.set_names

        def leaky(*args):
            stored = real(*args)
            stored["columns"][1] |= {"canonical": "coupon", "alias": "coupon", "asked": "called coupon"}
            return stored

        spec = {"columns": ["sku", {"name": "coupon", "expr": "code"}]}
        with mock.patch.object(store, "set_names", leaky):
            for write in (lambda: self.create("new", "codes", spec), lambda: self.edit("t1", "codes", spec)):
                with self.assertRaisesRegex(NameQuestion, r"Column 2 \(code\) is shown as 'coupon', a name you did not give"):
                    write()
        self.store.con.execute("update _malleable.saved_view set spec = replace(spec, '\"alias\": \"code\"', '\"alias\": \"coupon\"')")
        with self.assertRaisesRegex(NameQuestion, "'coupon', a name you did not give"):
            self.edit("t1", "only brand a", {"columns": ["sku", "coupon"], "from": {"columns": ["sku", "brand", {"name": "coupon", "expr": "code"}]}, "where": "brand = 'a'"})
        self.assertEqual([(c.name, c.version) for n in self.store.names() for c in self.store.history(n)], [("t1", 1)])

    def test_a_view_that_shows_another_name_is_never_kept(self):
        real = Compiler.compile
        with mock.patch.object(Compiler, "compile", lambda self_, spec: real(self_, spec).replace('as "code"', 'as "coupon"')), self.assertRaisesRegex(RuntimeError, "coupon"):
            self.shown("codes", ["sku", "code"])
        self.assertEqual(self.store.names(), [])

    def test_equal_defaults_ask_the_user_whatever_the_model_calls_them(self):
        for _ in range(100):
            expr = self.random.choice(CALCULATIONS).format(n=7)
            columns = [{"expr": expr} for _ in range(self.random.randint(2, 4))]
            apart = [columns[0], *({"name": f"apart_{i}", **c} for i, c in enumerate(columns[1:]))]
            for spec in (columns, apart):
                with self.subTest(expr), self.assertRaisesRegex(NameQuestion, "would (both|all) be named"):
                    self.shown("a table", spec)
            names = self.shown("a table with " + " and ".join(f"a column called apart_{i}" for i in range(len(columns) - 1)), apart)
            self.assertEqual(names[1:], [f"apart_{i}" for i in range(len(columns) - 1)])

    def test_a_malformed_spec_is_refused_and_never_crashes(self):
        inner = {"columns": ["brand", {"name": "x", "expr": "max(price)"}], "group_by": ["brand"]}
        whole = {"from": "record", "as_of": "2026-12-28", "columns": ["sku", {"name": "x", "expr": "price"}], "where": "price > 1", "order_by": ["price desc"], "limit": 2,
                 "group_by": ["sku", "price"], "having": "count(*) > 0", "joins": [{"as": "b", "spec": inner, "on": ["brand"], "kind": "left"}], "keep_empty_groups": True}
        junk = [None, 0, 1.5, True, "", " ", "x", "((", "a b c", [], {}, [None], [[]], [{}], [1], {"expr": 1}, {"name": "x"}, [{"expr": ["price"]}], "\x00", "*", "price;"]
        for key in whole:
            for bad in junk:
                self.refuses_or_builds({**whole, key: bad})
        for key in ("as", "spec", "on", "kind"):
            for bad in junk:
                self.refuses_or_builds({**whole, "joins": [{**whole["joins"][0], key: bad}]})
        for bad in junk:
            self.refuses_or_builds(bad)
            self.refuses_or_builds({"columns": ["sku", bad]})
            self.refuses_or_builds({"columns": [{"name": bad, "expr": "sku"}]})
            self.refuses_or_builds({"columns": ["sku"], "order_by": [{"expr": bad, "dir": bad}]})

    def refuses_or_builds(self, spec):
        self.n += 1
        with self.subTest(spec), contextlib.suppress(SpecError):
            self.create(f"t{self.n}", "a table", spec)

    def test_an_edit_that_names_nothing_keeps_every_name(self):
        for _ in range(60):
            exprs = self.random.sample(FIELDS, 2) + [c.format(n=self.random.randint(10, 80)) for c in self.random.sample(CALCULATIONS, 2)]
            name = self.some_name()
            before = self.shown(f'a table with a column called "{name}"', [*({"expr": e} for e in exprs[:-1]), {"name": name, "expr": exprs[-1]}])
            columns = [{"name": n, "expr": re.sub(r"(?<=[*/>=] )(\d+)", r"\1.0", e)} for n, e in zip(before, exprs, strict=True)]
            child = self.edit(f"t{self.n}", "only brand a", {"columns": columns, "where": "brand = 'a'"})
            with self.subTest(exprs):
                self.assertEqual(self.store.rows(child.label)[0], before)
