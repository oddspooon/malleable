"""From a request to a view, with a stand-in for the model: what it is told, and what its reply may do."""
import json
import re

from malleable import ModelError, NameQuestion, SpecError, planner
from malleable.compiler import ALLOWED
from tests.shop import A, B, C, Shop

FRONT = {"as": "h", "on": ["brand"], "spec": {"columns": ["brand", "code"], "where": "shelf = 'front'"}}
CLASH = {"columns": ["sku", "code", {"name": "front_code", "expr": "h.code"}], "joins": [FRONT]}


class Planner(Shop):
    def replies(self, *replies):
        """A model that gives these replies in turn. Returns the messages it got."""
        sent, left = [], [r if isinstance(r, str) else json.dumps(r) for r in replies]

        def model(system, message):
            sent.append(message)
            return left.pop(0)
        self.reopen(model)
        return sent

    def test_a_reply_becomes_a_view(self):
        sent = self.replies({"columns": ["sku", {"name": "coupon", "expr": "code"}], "where": "price > 41"})
        plan = planner.ask(self.store, "codes", "codes of items over $41")
        self.assertEqual((plan.view.label, plan.calls, len(sent)), ("codes@v1", 1, 1))
        self.assertEqual(self.store.rows("codes"), (["sku", "code"], [(C, None)]))

    def test_a_refused_reply_is_repaired_once(self):
        sent = self.replies({"columns": ["colour"]}, {"columns": ["sku"]}, "sorry", "sorry")
        self.assertEqual(planner.ask(self.store, "fixed", "items").calls, 2)
        self.assertIn("unknown column 'colour'", sent[1])
        with self.assertRaisesRegex(SpecError, "not one JSON object"):
            planner.ask(self.store, "never", "items")
        self.assertEqual((len(sent), self.store.names()), (4, ["fixed"]))

    def test_a_name_the_model_left_out_goes_back_to_it(self):
        sent = self.replies({"columns": ["sku", "code"]}, {"columns": ["sku", {"name": "coupon", "expr": "code"}]})
        planner.ask(self.store, "p", "items, with the code in a column called coupon")
        self.assertIn("gives the name coupon", sent[1])
        self.assertEqual(self.store.rows("p")[0], ["sku", "coupon"])

    def test_a_question_about_names_goes_to_the_user_and_not_to_the_model(self):
        for replies in ([CLASH], [{"columns": ["colour"]}, CLASH]):
            sent = self.replies(*replies)
            with self.subTest(len(replies)), self.assertRaisesRegex(NameQuestion, "^Two columns would both be named 'code'"):
                planner.ask(self.store, "p", "items, their code and the code of the front shelf")
            self.assertEqual((len(sent), self.store.names()), (len(replies), []))

    def test_an_edit_shows_the_model_the_spec_it_can_write_back(self):
        self.create("prices", "the code called coupon, and the price", {"columns": [{"name": "coupon", "expr": "code"}, "price"]})
        sent = self.replies({"columns": ["price"], "where": "price > 50"})
        planner.ask_edit(self.store, "prices", "drop the code, and only over $50")
        for part in ("the code called coupon, and the price", "only over $50", '{"name": "coupon", "expr": "code", "asked": "called coupon"}'):
            self.assertIn(part, sent[0])
        self.assertEqual(self.store.rows("prices"), (["price"], [(60.0,)]))


    def new_meaning(self, column, definition, kind=None):
        proposal = self.store.propose(column, definition, kind=kind)
        if proposal.verdict == "ask":
            proposal = self.store.decide(proposal.label, same_meaning=False, reason="a different meaning for this test")
        self.assertIsNotNone(proposal.new_pin, proposal)
        return proposal.new_pin

    def test_an_edit_of_a_switched_view_describes_only_the_revisions_it_is_pinned_to(self):
        self.create("prices", "price, code and member percent", {"columns": ["sku", "price", "code", "member_percent"]})
        prices = self.new_meaning("price", "Lowest monthly payment for the item, US dollars")
        codes = self.new_meaning("code", "The name of the supplier that sends the item")
        members = self.new_meaning("member_percent", "Whether the item can be returned", "yes/no")
        self.store.load([{"sku": A, "day": "2026-12-30", "brand": "a", "shelf": "front",
                          prices: "5", codes: "SUPPLIER-ONLY", members: "yes"}])
        for pin in (prices, codes, members):
            self.store.switch("prices", pin)

        sent = []
        answers = iter([
            "not json",
            {"columns": ["sku"]},
            {"columns": ["sku", "price", "code", "member_percent"]},
            {"columns": ["sku", "price", "code", "member_percent"]},
        ])

        def model(system, message):
            sent.append(system)
            pins = self.store.edit_pins("prices")
            effective = self.store.schema.pinned(pins).columns
            context = system + "\n" + message
            for name, column in effective.items():
                lines = [line for line in system.splitlines() if line.startswith(f"- {name} (")]
                self.assertEqual(len(lines), 1, name)
                self.assertTrue(lines[0].startswith(f"- {name} ({column.kind}): {column.definition}. Revision: {column.pin}."), lines[0])
                for other in self.store.schema.revisions[name].values():
                    if other.rev != column.rev:
                        self.assertNotIn(other.definition, context)
            for name, rev in re.findall(r"\b([a-z][a-z0-9_]*)@([1-9][0-9]*)\b", context):
                if name in effective:
                    self.assertEqual(int(rev), effective[name].rev, f"{name}@{rev} differs from the view's pin {effective[name].pin}")
            return json.dumps(answer) if isinstance(answer := next(answers), dict) else answer

        self.reopen(model)
        planner.ask_edit(self.store, "prices", "only the sku")
        self.assertEqual(len(sent), 2)  # the first call and the retry
        self.assertIn('For example: ["SUPPLIER-ONLY"]', sent[0])
        self.assertNotIn("O'NEIL", sent[0])
        self.assertIn("to 2026-12-30.", sent[0])

        # A removed column keeps its pin if an edit adds it again.
        planner.ask_edit(self.store, "prices", "bring back the price, the code and the member percent")
        self.assertEqual(self.store.view("prices").pins, {"price": 2, "code": 2, "member_percent": 2})
        self.store.switch("prices", "price@1")
        planner.ask_edit(self.store, "prices", "keep these columns")
        self.assertEqual(self.store.view("prices").pins["price"], 1)

    def test_values_follow_the_pinned_revision(self):
        pin = self.new_meaning("code", "The name of the supplier that sends the item")
        self.store.load([{"sku": A, "day": "2026-12-30", "brand": "only-new", pin: "SUPPLIER-ONLY"}])
        rev = int(pin.split("@")[1])
        self.assertEqual(self.store.values("code"), ["O'NEIL"])
        self.assertEqual(self.store.values("code", pins={"code": rev}), ["SUPPLIER-ONLY"])
        self.assertEqual(self.store.values(pin), ["SUPPLIER-ONLY"])
        self.assertNotIn("2026-12-30", self.store.values("day", 400, pins={"code": 1}))
        self.assertIn("2026-12-30", self.store.values("day", 400, pins={"code": rev}))
        self.assertIn("only-new", self.store.values("brand", 25, pins={"code": rev}))
        self.assertNotIn("only-new", self.store.values("brand", 25, pins={"code": 1}))

    def test_without_a_model_it_says_what_to_do(self):
        with self.assertRaisesRegex(ModelError, "MALLEABLE_LLM"):
            planner.ask(self.store, "p", "items")

    def test_the_prompt_holds_the_columns_and_every_function_and_no_row(self):
        text = planner.system_prompt(self.store)
        for column in self.store.schema.columns.values():
            self.assertIn(f"- {column.name} ({column.kind}): {column.definition}", text)
        listed = text.split("Allowed functions: ")[1].split(".\n")[0]
        for name in ALLOWED:
            self.assertIn(name, listed)
        self.assertNotRegex(text, r"%[A-Z]+%")
        for private in (A, B, C, "40.5"):
            self.assertNotIn(private, text)

    def test_every_example_in_the_prompt_works(self):
        for n, (request, spec) in enumerate(planner.EXAMPLES):
            with self.subTest(request):
                self.store.rows(self.create(f"e{n}", request.replace("%KEY%", "sku"), json.loads(json.dumps(spec).replace("%KEY%", "sku"))).name)
