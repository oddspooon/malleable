"""Names and column order that a request gives, in the many ways people write them."""
from malleable import NameQuestion, SpecError
from malleable.wording import asked, out_of_order, spoken, unmet
from tests.shop import C, Shop

DECK = [("Brand", "brand"), ("Link", "sku"), ("Best month ($)", "price"), ("Subscription required?", "members_only")]


class NamesInARequest(Shop):
    def names(self, request, *columns, **spec):
        self.n += 1
        return self.store.rows(self.create(f"t{self.n}", request, {"columns": list(columns), **spec}).name)[0]

    def test_every_way_to_list_headings_keeps_them_all_as_written(self):
        for request in ("Name the columns Brand, Link, Best month ($), and Subscription required? (for the brand, URL, price and terms).",
                        "Use these exact column names: Brand, Link, Best month ($), Subscription required? Sort by brand.",
                        "Use these headings in order: Brand, Link, Best month ($), Subscription required?",
                        "For the deck. Use Brand, Link, Best month ($) and Subscription required? as the headers. Order by Best month ($), lowest first.",
                        "Show Brand, Link, Best month ($) and Subscription required?, in that order.",
                        "Four columns called Brand, Link, Best month ($) and Subscription required?",
                        "The column headers should be Brand, Link, Best month ($) and Subscription required?",
                        'Name the columns "Brand", "Link", "Best month ($)" and "Subscription required?".',
                        "Use these headings:\n- Brand\n- Link\n- Best month ($)\n- Subscription required?\nSort by brand."):
            for spell in (str, lambda n: n.replace(" ", "_")):
                with self.subTest(request, spelled=spell("a b")):
                    self.assertEqual(self.names(request, *({"name": spell(n), "expr": e} for n, e in DECK)), [n for n, _ in DECK])

    def test_a_heading_that_is_only_a_capital_away_from_a_field_is_kept(self):
        self.assertEqual(self.names("Use Brand and Price as the headers", "brand", "price"), ["Brand", "Price"])

    def test_one_name_in_the_ways_people_ask_for_it(self):
        for request in ("add a money_back column at the end", "add another money_back column", "a column called money_back", "show the guarantee as money_back",
                        "the guarantee labelled money_back", "put the refund words in money_back", 'the guarantee in a "money_back" column'):
            with self.subTest(request):
                self.assertEqual(self.names(request, {"name": "money_back", "expr": "code"}), ["money_back"])

    def test_every_way_to_answer_the_question_about_a_clash_gives_the_alias(self):
        home = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", "code"], "where": "shelf = 'front'"}}
        for answer in ("call column 2 homepage", "name column 2 homepage", 'call column 2 "homepage"', "rename column 2 to homepage", "alias column 2 as homepage", "the alias for column 2 is homepage",
                       "use the alias homepage for column 2", "use homepage as the alias for column 2", "column 2: homepage", "column 2 should be homepage"):
            with self.subTest(answer):
                self.assertEqual(self.names(f"the code and the home page's code. {answer}", "code", {"name": "homepage", "expr": "h.code"}, joins=[home]), ["code", "homepage"])
        for silent in ("the code and the homepage code", "do not use the alias homepage", "column 2 comes from the homepage"):
            with self.subTest(silent), self.assertRaisesRegex(NameQuestion, "would both be named 'code'"):
                self.names(silent, "code", {"name": "homepage", "expr": "h.code"}, joins=[home])

    def test_signs_and_capitals_in_one_name_are_kept(self):
        for request, label, name in (('a column called "Best month ($)"', "Best_month_($)", "Best month ($)"), ("price called Best month ($)", "Best month ($)", "Best month ($)"),
                                     ("price called Best month ($)", "best_month", "Best month ($)"), ("price in a column called 'Paid?'", "Paid?", "Paid?"),
                                     ("price labelled Sale Price", "sale_price", "Sale Price"), ("price called sale price", "sale_price", "sale_price")):
            with self.subTest(request, label=label):
                self.assertEqual(asked(label, request)[0], name)

    def test_a_word_that_is_not_given_as_a_name_is_not_one(self):
        for label, request in (("coupon", "which pages have a coupon"), ("sale_price", "do not call it sale_price"), ("sale_price", "drop the sale_price column"),
                               ("sale_price", "rename sale_price to price_paid"), ("deal", "show the deal, the terms and the link"), ("typical", "the average price"),
                               ("welcome_deal", "Show the brand, url and welcome deal"), ("link", "Sort by link, then brand")):
            with self.subTest(request):
                self.assertIsNone(asked(label, request))

    def test_a_name_on_a_column_of_a_joined_spec_is_kept(self):
        home = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", {"name": "home_discount", "expr": "discount"}], "where": "shelf = 'front'"}}
        request = "Show the page, its discount, and the home page's discount in a column called home_discount."
        for column in ("h.home_discount", {"expr": "h.home_discount"}, {"name": "home_discount", "expr": "h.home_discount"}):
            with self.subTest(column):
                self.assertEqual(self.names(request, "sku", "discount", column, joins=[home]), ["sku", "discount", "home_discount"])

    def test_a_sort_can_use_a_heading_with_spaces_and_signs(self):
        for sort in ("Best month ($) desc", '"Best month ($)" desc', "price desc"):
            self.names("Use Link and Best month ($) as the headers", {"name": "Link", "expr": "sku"}, {"name": "Best month ($)", "expr": "price"}, order_by=[sort])
            self.assertEqual(self.store.rows(f"t{self.n}")[1][0], (C, 60.0))

    def test_a_heading_that_is_a_word_of_sql_works_in_sorts_and_filters(self):
        self.names("the price called order, over 50", "sku", {"name": "order", "expr": "price + 0"}, where='"order" > 50', order_by=['"order" desc'])
        self.assertEqual(self.store.rows("t1"), (["sku", "order"], [(C, 60.0)]))

    def test_a_dropped_name_is_refused(self):
        for request, missing in (("Name the columns page and coupon", "coupon"), ("the page and its code in a column called coupon", "coupon"), ("Rename code to coupon.", "coupon"),
                                 ("add a promo_code column", "promo_code")):
            with self.subTest(request), self.assertRaisesRegex(SpecError, missing):
                self.names(request, {"name": "record", "expr": "sku"}, "code")

    def test_the_order_of_the_request_is_kept(self):
        for request in ("Show brand, SKU and price.", "Give me brand, sku, and price, cheapest first", "Name the columns brand, link and price"):
            columns = [{"name": "brand", "expr": "brand"}, {"name": "link", "expr": "sku"}, {"name": "price", "expr": "price"}]
            with self.subTest(request):
                self.assertEqual(self.names(request, *columns)[0], "brand")
                with self.assertRaisesRegex(SpecError, "order"):
                    self.names(request, columns[1], columns[0], columns[2])

    def test_a_sort_is_not_read_as_a_column_order(self):
        self.said = spoken(self.store.schema)
        self.assertEqual(out_of_order("Show price, sorted by brand and url", ["sku", "brand", "price"], self.said), [])
        self.assertEqual(out_of_order("Show the price and the discount", ["sku", "price", "discount"], self.said), [])
        self.assertEqual(unmet("Pages with a price. Order by brand and URL.", ["sku", "brand"], ["sku", "brand"], self.said), [])
