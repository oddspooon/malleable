"""Loading facts: what is accepted, what is refused, and that nothing already recorded changes."""
from pathlib import Path

from malleable import MalleableError, SpecError, Store
from tests.shop import SCHEMA, A, B, C, Shop

DAY = "2026-12-28"


class Loading(Shop):
    def tables(self):
        return [self.store.con.execute(f"select * from _malleable.{t} order by all").fetchall() for t in ("snapshot", "fact", "event")]

    def test_loading_the_same_rows_again_adds_nothing(self):
        row = {"sku": "n-1", "day": DAY, "brand": "n", "price": "$1,299.50", "member_percent": "5", "discount": "$3", "quote:price": "now $1,299.50"}
        first = self.store.load([row])
        self.assertEqual((first.snapshots, first.facts), (1, 3))
        before = self.tables()
        again = self.store.load([row])
        self.assertEqual((again.commit, again.snapshots, again.facts), (None, 0, 0))
        self.assertEqual(self.tables(), before)
        self.assertEqual(self.rows(columns=["price", "member_percent", "discount", {"expr": "quote(price)"}], where="sku = 'n-1'"), [(1299.5, 5.0, "$3", "now $1,299.50")])

    def test_a_correction_is_added_and_the_old_value_is_kept(self):
        self.create("follows", "r", {"columns": ["price"], "where": f"sku = '{B}'"})
        held_at = self.store.log()[-1].id
        self.create("held", "r", {"columns": ["price"], "where": f"sku = '{B}'"}, held_at=held_at)
        facts = self.tables()[1]
        self.store.load([{"sku": B, "day": DAY, "price": "41"}])
        self.assertEqual((self.store.rows("follows")[1], self.store.rows("held")[1]), ([(41.0,)], [(40.5,)]))
        self.assertLess(set(facts), set(self.tables()[1]))
        self.store.load([{"sku": B, "day": DAY, "price": "40.5"}])
        self.assertEqual(self.store.rows("follows")[1], [(40.5,)])

    def test_a_file_without_dimensions_keeps_the_ones_the_record_has(self):
        self.store.load([{"sku": B, "day": DAY, "stock_days": 3}, {"sku": C, "day": "2026-12-30", "price": 61}])
        self.assertEqual(self.rows(columns=["sku", "brand", "category", "price"], where="sku <> 'a-1'"), [(B, "a", "lamp", 40.5), (C, "b", "mug", 61.0)])

    def test_no_row_is_lost_or_guessed_away(self):
        self.store.load([{"sku": "1", "day": DAY, "price": 5}, {"sku": "#2", "day": DAY, "price": 6}])
        self.assertEqual(self.rows(columns=["sku", "price"], where="sku in ('1', '#2')"), [("#2", 6.0), ("1", 5.0)])
        path = Path(self.path + ".csv")
        path.write_text(f"sku,day,price\nn-1,{DAY},5\nsku,day,price,code\nn-3,{DAY},7,x\n")
        with self.assertRaisesRegex(SpecError, "as CSV"):
            self.store.load(path)

    def test_a_file_name_is_a_name_and_not_a_pattern(self):
        folder = Path(self.path).parent / "brand=x"
        folder.mkdir()
        for name, key in (("i1.csv", "wrong"), ("i[1].csv", "right"), ("i*.csv", "star")):
            (folder / name).write_text(f"sku,day,price\n{key},{DAY},5\n")
        for name, key in (("i[1].csv", "right"), ("i*.csv", "star")):
            self.assertEqual(self.store.load(folder / name).snapshots, 1)
            self.assertEqual(self.rows(columns=["sku", "brand"], where=f"sku = '{key}'"), [(key, None)])
        self.assertEqual(self.rows(columns=["sku"], where="sku = 'wrong'"), [])

    def test_an_empty_dimension_is_not_filled_in_by_loading_again(self):
        rows = [{"sku": "n-1", "day": "2026-01-02", "brand": ""}, {"sku": "n-1", "day": "2026-01-03", "brand": "x"}]
        self.store.load(rows)
        self.assertIsNone(self.store.load(rows).commit)

    def test_a_bad_file_is_refused_whole(self):
        good = {"sku": "n-1", "day": DAY, "price": "5"}
        before = self.tables()
        for rows, message in (
                ([good, {**good, "sku": "n-2", "price": "five"}], "price@1 holds money, and this is not: n-2, 2026-12-28, five"),
                ([{**good, "price": "1,5"}], "holds money"), ([{**good, "price": "5; drop table x"}], "holds money"),
                ([{**good, "discount": "10"}], "amount off"), ([{**good, "members_only": "true"}], "yes/no"), ([{**good, "stock_days": "$3"}], "days"),
                ([{**good, "day": "2026-02-30"}], "a day such as"), ([{**good, "day": "28/12/2026"}], "a day such as"), ([{**good, "sku": " "}], "every row needs a sku"),
                ([{**good, "price": "9" * 400}], "number this large"), ([{**good, "code": "\udc80"}], "not valid"), ([good, good], "in the file once"), ([{"sku": "n-1", "price": "5"}], "needs the columns sku and day"),
                ([{**good, "colour": "red"}], "no column 'colour'"), ([{**good, "price@2": "5"}], "price has no revision 2"), ([{**good, "price@1": "5"}], "once"),
                ([{**good, "quote:code": "x"}], "needs the column it is about")):
            with self.subTest(message), self.assertRaisesRegex(SpecError, message):
                self.store.load(rows)
            self.assertEqual(self.tables(), before)

    def test_text_from_a_file_stays_text(self):
        nasty = 'x\'); drop table _malleable.fact; -- "quoted", \n next line'
        self.store.load([{"sku": "n'1", "day": DAY, "brand": nasty, "code": nasty}])
        self.assertEqual(self.rows(columns=["brand", "code"], where="sku = 'n''1'"), [(nasty, nasty)])

    def test_a_csv_file_loads_like_rows(self):
        path = Path(self.path + ".csv")
        path.write_text(f"sku,day,price,code\nn-1,{DAY},$7.25,\nn-2,{DAY},,X\n")
        loaded = self.store.load(path)
        self.assertEqual((loaded.snapshots, loaded.facts), (2, 2))
        for n, (text, message) in enumerate((("", "needs the columns"), ("sku,day,price,price\nn-3,2026-12-28,1,2\n", "'price' more than once"), ("sku,day,price\nn-3,2026-12-28\n", "as CSV"),
                                             ("sku,day,price\nn-3,2026-12-28,1,2\n", "as CSV"), ('sku,day,code\nn-3,2026-12-28,"open\n', "as CSV"))):
            path.write_text(text)
            with self.subTest(n), self.assertRaisesRegex(SpecError, message):
                self.store.load(path)
        for text in ("\ufeffsku,day,code\r\nn-4,2026-12-28,\"a, \"\"b\"\"\r\nc\"\r\n", "sku, day ,code\n# 1,2026-12-28,NULL\n"):
            path.write_bytes(text.encode())
            self.store.load(path)
        self.assertEqual(self.rows(columns=["sku", "code"], where="sku in ('n-4', '# 1')"), [("# 1", "NULL"), ("n-4", 'a, "b"\r\nc')])
        with self.assertRaisesRegex(SpecError, "no file"):
            self.store.load("nowhere.csv")


class Setup(Shop):
    def test_a_bad_schema_makes_no_file(self):
        price = {"kind": "money", "definition": "d"}
        key = SCHEMA["key"]
        for schema, message in (
                ([], "JSON object"), ({"key": key}, "at least one column"), ({"columns": {"price": price}}, "key must be"),
                ({"key": key, "columns": {"price": {"kind": "cash", "definition": "d"}}}, "Kinds: "), ({"key": key, "columns": {"price": {"kind": "money", "definition": " "}}}, "non-empty"),
                ({"key": key, "columns": {"price": {"kind": ["money"], "definition": "d"}}}, "Kinds: "),
                ({"key": key, "columns": {"order": price}}, "word of SQL"), ({"key": key, "columns": {"price__n": price}}, "bad name"), ({"key": key, "columns": {"Price": price}}, "bad name"),
                ({"key": key, "columns": {"day": price}}, "taken"), ({"key": key, "columns": {"sku": price}}, "taken"), ({"key": key, "columns": {"price": price}, "rules": [1]}, "rules"),
                ({"key": key, "columns": {"price": price}, "more": 1}, "JSON object with")):
            path = Path(self.path + ".new")
            with self.subTest(message), self.assertRaisesRegex(SpecError, message):
                Store.init(path, schema)
            self.assertFalse(path.exists())

    def test_a_store_is_never_made_over_another_file(self):
        with self.assertRaisesRegex(MalleableError, "already exists"):
            Store.init(self.path, SCHEMA)
        with self.assertRaisesRegex(MalleableError, "no store at"):
            Store(self.path + ".none")
        folder = Path(self.path).parent
        for path, message in ((folder / "none" / "x.duckdb", "cannot open"), (folder / "_malleable.duckdb", "cannot be named")):
            with self.assertRaisesRegex(MalleableError, message):
                Store.init(path, SCHEMA)
            self.assertFalse(path.exists())

    def test_any_name_that_is_accepted_can_be_read(self):
        kind = {"kind": "number", "definition": "d"}
        with Store.init(self.path + ".names", {"key": {"name": "n", "definition": "d"}, "columns": dict.fromkeys(("f_key", "f_day", "key", "value", "rev", "staged"), kind)}) as store:
            store.load([{"n": "1", "day": DAY, "f_key": 1, "f_day": 2, "key": 3, "value": 4, "rev": 5, "staged": 6}])
            store.create_view("staged", {"columns": ["n", "f_key", "f_day", "key", "value", "rev", "staged"], "where": "not changed(f_key)"})
            self.assertEqual(store.rows("staged")[1], [("1", 1.0, 2.0, 3.0, 4.0, 5.0, 6.0)])

    def test_a_column_can_be_added_later_but_not_redefined(self):
        self.store.add_column("rating", "number", "stars out of five")
        self.store.load([{"sku": A, "day": DAY, "rating": "4.5"}])
        self.assertEqual(self.rows(columns=["rating"], where="rating > 4"), [(4.5,)])
        for name in ("rating", "price"):
            with self.assertRaisesRegex(SpecError, "propose it"):
                self.store.add_column(name, "number", "something else")
        with self.assertRaisesRegex(SpecError, "taken"):
            self.store.add_column("brand", "text", "x")
