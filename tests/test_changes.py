"""What a change of meaning can and cannot do to saved views. This is the promise of the whole tool."""
import json
import random

import duckdb

from malleable import GateRefused, ModelError, SpecError, Store
from tests.shop import A, B, C, Shop
from tests.test_ordering import bits

DAY = "2026-12-28"
PRICE = "one-time price of the item, US dollars"
MONTHLY = "lowest monthly price of the item, US dollars"
REWORDED = "price of the item when bought once, in US dollars"
INNER = {"columns": ["brand", {"name": "avg", "expr": "avg(price)"}], "group_by": ["brand"]}
READERS = {
    "shown": {"columns": ["sku", "price"]}, "filtered": {"columns": ["sku"], "where": "PRICE > 41"}, "sorted": {"columns": ["sku"], "order_by": ["price desc"]},
    "joined": {"columns": ["sku", {"expr": "b.avg"}], "joins": [{"as": "b", "spec": INNER, "on": ["brand"]}]}, "nested": {"from": INNER, "columns": ["avg"]},
    "dated": {"columns": ["sku", {"expr": "at(price, '2026-12-25')"}]}, "moved": {"columns": ["sku"], "where": "changed(price)"}, "summed": {"columns": [{"expr": "sum(price * 1.1)"}]}}
OTHERS = {"other": {"columns": ["sku", "discount"]}, "plain": {"columns": ["sku"]}}


def says(verdict, reason="because"):
    return lambda system, message: json.dumps({"verdict": verdict, "reason": reason})


class Changes(Shop):
    def setUp(self):
        super().setUp()
        for name, spec in {**READERS, **OTHERS}.items():
            self.store.create_view(name, spec)

    def everything(self):
        """Every view, in every version, with its SQL and its rows to the bit."""
        sql = dict(self.store.con.execute("select view_name, sql from duckdb_views() where not internal").fetchall())
        return {name: (text, bits(self.store.con.execute(f'from "{name}"').fetchall())) for name, text in sql.items()}

    def meanings(self):
        return self.store.con.execute("select * from _malleable.meaning order by all").fetchall()

    def new_meaning(self):
        self.reopen(says("new meaning"))
        proposal = self.store.propose("price", MONTHLY)
        self.store.load([{"sku": s, "day": DAY, "price@2": p} for s, p in ((A, "9"), (B, "13.5"), (C, "4"))])
        return proposal

    # ---- the gate stops a change

    def test_a_new_meaning_is_never_merged(self):
        before = self.everything()
        self.reopen(says("new meaning"))
        proposal = self.store.propose("price", MONTHLY)
        self.assertEqual((proposal.verdict, proposal.status, proposal.new_pin), ("new meaning", "kept apart", "price@2"))
        meanings = self.meanings()
        for _ in range(2):
            with self.assertRaisesRegex(GateRefused, "P1 is a new meaning, so it cannot replace price@1. It is kept apart as price@2"):
                self.store.merge("P1")
        self.assertEqual(self.store.schema.find("price").definition, PRICE)
        self.assertEqual((self.meanings(), self.everything()), (meanings, before))
        self.assertEqual([e.action for e in self.store.log()[-3:]], ["propose", "merge refused", "merge refused"])

    def test_an_ask_is_not_merged_until_a_person_answers(self):
        before, meanings = self.everything(), self.meanings()
        self.reopen(says("ask"))
        self.assertEqual(self.store.propose("price", REWORDED).status, "waiting")
        with self.assertRaisesRegex(GateRefused, "nobody has answered"):
            self.store.merge("P1")
        self.assertEqual((self.meanings(), self.everything()), (meanings, before))
        self.store.decide("P1", same_meaning=True, reason="it is the same price")
        self.store.merge("P1")
        self.assertEqual(self.store.schema.find("price").definition, REWORDED)
        self.assertEqual(self.everything(), before)
        decided = next(e for e in self.store.log() if e.action == "decide")
        self.assertEqual((decided.author, decided.detail), ("tester", {"same_meaning": True, "reason": "it is the same price"}))

    def test_a_person_can_answer_that_it_is_new(self):
        self.reopen(says("ask"))
        self.store.propose("price", MONTHLY)
        self.assertEqual(self.store.decide(1, same_meaning=False, reason="monthly").new_pin, "price@2")
        with self.assertRaisesRegex(GateRefused, "new meaning"):
            self.store.merge(1)

    def test_an_answer_or_a_label_that_is_not_exact_does_nothing(self):
        self.reopen(says("ask"))
        self.store.propose("price", REWORDED)
        with self.assertRaisesRegex(SpecError, "True or False"):
            self.store.decide("P1", "new", "r")
        self.reopen(says("merge"))
        self.store.propose("code", "coupon code as printed")
        for label in ("P1.6", "1.6", "P 2", "PP2", "", "-1", "P02"):
            with self.subTest(label), self.assertRaisesRegex(SpecError, "no proposal"):
                self.store.merge(label)
        for label in ("shown@v1.4", "shown@v", "shown@v0", "shown@v 1"):
            with self.subTest(label), self.assertRaisesRegex(SpecError, "no view"):
                self.store.view(label)

    def test_nobody_can_overrule_a_new_meaning(self):
        self.new_meaning()
        with self.assertRaisesRegex(GateRefused, "not waiting for an answer"):
            self.store.decide("P1", same_meaning=True, reason="trust me")
        with self.assertRaises(GateRefused):
            self.store.merge("P1")

    def test_a_harmless_change_merges_and_moves_no_view(self):
        before = self.everything()
        self.reopen(says("merge"))
        self.assertEqual(self.store.propose("price", REWORDED).status, "ready")
        self.assertEqual(self.store.schema.find("price").definition, PRICE)
        self.store.merge("P1")
        now = self.store.schema.find("price")
        self.assertEqual((now.definition, now.pin, now.wording), (REWORDED, "price@1", 2))
        self.assertEqual(self.everything(), before)
        events = len(self.store.log())
        self.assertEqual(self.store.merge("P1").status, "merged")
        self.assertEqual(len(self.store.log()), events)

    def test_a_proposal_judged_against_an_older_wording_is_refused(self):
        self.reopen(says("merge"))
        self.store.propose("price", REWORDED)
        self.store.propose("price", "price of the item, bought once")
        self.store.merge("P1")
        with self.assertRaisesRegex(GateRefused, "older wording"):
            self.store.merge("P2")
        self.assertEqual(self.store.schema.find("price").definition, REWORDED)

    def test_a_model_that_fails_or_rambles_never_clears_a_change(self):
        def broken(system, message):
            raise ModelError("no answer")

        def late(system, message):
            raise TimeoutError
        for n, model in enumerate((broken, late, lambda s, m: None, lambda s, m: '{"a":' * 100_000 + "}", lambda s, m: "", lambda s, m: "merge", lambda s, m: '{"verdict": "Merge it"}', lambda s, m: '["merge"]'), 1):
            self.reopen(model)
            with self.subTest(n):
                self.assertEqual(self.store.propose("price", REWORDED + "!" * n).verdict, "ask")
                with self.assertRaises(GateRefused):
                    self.store.merge(n)

    def test_asking_again_does_not_get_around_a_person(self):
        self.reopen(says("ask"))
        first = self.store.propose("price", REWORDED)
        self.reopen(says("merge"))
        events = len(self.store.log())
        self.assertEqual(self.store.propose("price", f" {REWORDED} "), first)
        self.assertEqual(len(self.store.log()), events)
        self.assertEqual(self.store.propose("price", REWORDED + ", paid at once").status, "ready")
        with self.assertRaisesRegex(GateRefused, "the gate asked about P1 for price@1, and nobody has answered"):
            self.store.merge("P2")
        self.assertEqual(self.store.schema.find("price").definition, PRICE)
        self.store.decide("P1", same_meaning=False, reason="not sure")
        self.assertEqual(self.store.merge("P2").status, "merged")

    def test_what_a_provider_says_about_a_failure_is_not_kept(self):
        def broken(system, message):
            raise ModelError("bad key sk-very-secret")
        self.reopen(broken)
        with self.assertLogs("malleable.gate", "WARNING") as logged:
            self.assertEqual(self.store.propose("price", REWORDED).reason, "the model could not be asked")
        self.assertIn("sk-very-secret", logged.output[0])
        self.store.close()
        with open(self.path, "rb") as f:
            self.assertNotIn(b"very-secret", f.read())
        self.reopen()

    def test_another_kind_is_a_new_meaning_whatever_the_model_says(self):
        self.reopen(says("merge"))
        self.assertEqual(self.store.propose("price", PRICE, kind="text").new_pin, "price@2")

    def test_a_definition_that_is_in_force_already_is_not_proposed_again(self):
        self.new_meaning()
        for definition, message in ((PRICE, "price@1 means already$"), (MONTHLY, "malleable switch VIEW price@2")):
            with self.assertRaisesRegex(SpecError, message):
                self.store.propose("price", definition)

    # ---- opting in

    def test_facts_under_a_new_meaning_reach_no_view(self):
        before = self.everything()
        self.new_meaning()
        self.assertEqual(self.everything(), before)

    def test_a_file_for_one_meaning_moves_no_view_on_another_whatever_else_it_holds(self):
        self.new_meaning()
        self.store.switch("shown", "price@2")
        for mine, other in ((2, 1), (1, 2)):
            before = self.everything()
            rows = [{"sku": B, "day": "2026-12-30", "category": "garden", f"price@{mine}": 7}, {"sku": C, "day": DAY, "brand": "z", f"price@{mine}": ""},
                    {"sku": "new", "day": DAY, "brand": "z", f"price@{mine}": 1}]
            self.store.load(rows)
            changed = {n for n, now in self.everything().items() if before[n] != now}
            on_other = {v.label for n in READERS for v in self.store.history(n) if v.pins["price"] == other} | {n for n in READERS if self.store.view(n).pins["price"] == other}
            with self.subTest(mine):
                self.assertFalse(changed & on_other)
                self.assertIn("shown" if mine == 2 else "summed", changed)
                self.assertIsNone(self.store.load(rows).commit)

    def test_a_day_counts_for_a_meaning_once_a_file_records_it(self):
        self.new_meaning()
        self.store.load([{"sku": B, "day": "2026-12-30", "price@2": 7}])
        self.assertEqual(self.store.rows("shown")[1], [(A, None), (B, 40.5), (C, 60.0)])
        self.store.load([{"sku": B, "day": "2026-12-30", "price": 41}])
        self.assertEqual(self.store.rows("shown")[1], [(A, None), (B, 41.0), (C, 60.0)])
        self.store.switch("shown", "price@2")
        self.assertEqual(self.store.rows("shown")[1], [(A, 9.0), (B, 7.0), (C, 4.0)])

    def test_switch_moves_one_view_and_leaves_every_other_bit_as_it_was(self):
        self.new_meaning()
        for name in READERS:
            before = self.everything()
            effect = self.store.switch(name, "price@2")
            after = self.everything()
            with self.subTest(name):
                self.assertEqual(after.keys() - before.keys(), {f"{name}@v2"})
                self.assertEqual({n for n in before if before[n] != after[n]}, {name})
                self.assertEqual(self.store.view(name).pins, {"price": 2})
                self.assertEqual(self.store.rows(name)[1], effect.after)
                self.assertEqual(self.store.rows(f"{name}@v1")[1], effect.before)
        self.assertEqual(self.store.rows("shown"), (["sku", "price"], [(A, 9.0), (B, 13.5), (C, 4.0)]))

    def test_switching_back_shows_the_old_rows_again(self):
        self.new_meaning()
        before = self.store.rows("shown")
        self.store.switch("shown", "price@2")
        self.assertNotEqual(self.store.rows("shown"), before)
        self.store.switch("shown", "price@1")
        self.assertEqual(self.store.rows("shown"), before)
        self.assertEqual(self.store.view("shown").version, 3)

    def test_switching_twice_makes_one_version(self):
        self.new_meaning()
        self.store.switch("shown", "price@2")
        before, events = self.everything(), len(self.store.log())
        self.store.switch("shown", "price@2")
        self.assertEqual((self.everything(), len(self.store.log())), (before, events))

    def test_a_switch_that_makes_no_sense_changes_nothing(self):
        self.reopen(says("new meaning"))
        self.store.propose("price", MONTHLY)
        self.store.propose("price", "whether a price is shown", kind="yes/no")
        self.store.load([{"sku": A, "day": DAY, "price@3": "yes"}])
        before = self.everything()
        for name, pin, message in (("shown", "price@2", "price@2 has no values yet"), ("filtered", "price@3", "cannot take price@3: PRICE holds 'yes', 'no'"),
                                   ("other", "price@2", "other does not read price. It reads: discount"), ("shown", "price@9", "price has no revision 9"),
                                   ("shown", "colour@1", "no column 'colour'"), ("nobody", "price@2", "no view 'nobody'"), ("shown@v1", "price@2", "not a version of it"),
                                   ("shown", "price@x", "bad pin")):
            with self.subTest(message), self.assertRaisesRegex(SpecError, message):
                self.store.switch(name, pin)
        self.assertEqual(self.everything(), before)

    def test_an_edit_keeps_the_pin_and_a_new_view_starts_on_the_first_meaning(self):
        self.new_meaning()
        self.store.switch("shown", "price@2")
        self.store.edit_view("shown", {"columns": ["sku", "price", "brand"], "where": "brand = 'b'"})
        self.assertEqual(self.store.rows("shown")[1], [(C, 4.0, "b")])
        self.store.create_view("fresh", READERS["shown"])
        self.assertEqual(self.store.rows("fresh")[1], [(A, None), (B, 40.5), (C, 60.0)])
        self.store.create_view("ahead", READERS["shown"], pins={"price": 2})
        self.assertEqual(self.store.rows("ahead")[1], [(A, 9.0), (B, 13.5), (C, 4.0)])

    def test_a_column_that_comes_back_keeps_its_pin(self):
        self.new_meaning()
        self.store.switch("shown", "price@2")
        self.store.edit_view("shown", {"columns": ["sku"]})
        self.assertEqual(self.store.edit_view("shown", READERS["shown"]).pins, {"price": 2})

    def test_a_spec_cannot_set_its_own_pins(self):
        with self.assertRaisesRegex(SpecError, "unknown spec keys: pins"):
            self.store.create_view("t", {"columns": ["price"], "pins": {"price": 2}})
        with self.assertRaisesRegex(SpecError, "does not read price"):
            self.store.create_view("t", {"columns": ["sku"]}, pins={"price": 1})

    # ---- looking first

    def test_affected_names_every_view_that_reads_the_column_anywhere_and_changes_nothing(self):
        self.new_meaning()
        before = self.everything()
        effects = {e.view.name: e for e in self.store.affected("P1")}
        self.assertEqual(effects.keys(), READERS.keys())
        self.assertEqual({n for n, e in effects.items() if not e.changed}, set())
        self.assertEqual((effects["shown"].removed, effects["shown"].added), ([(A, None), (B, 40.5), (C, 60.0)], [(A, 9.0), (B, 13.5), (C, 4.0)]))
        self.assertEqual(self.everything(), before)
        self.store.switch("shown", "price@2")
        self.assertEqual({e.view.name for e in self.store.affected("price@2")}, READERS.keys() - {"shown"})

    def test_what_affected_shows_is_what_switch_does(self):
        self.new_meaning()
        shown = {e.view.name: e.after for e in self.store.affected("price@2")}
        for name, rows in shown.items():
            self.store.switch(name, "price@2")
            self.assertEqual(self.store.rows(name)[1], rows)

    def test_a_proposal_without_its_own_revision_has_nothing_to_compare(self):
        self.reopen(says("ask"))
        self.store.propose("price", REWORDED)
        with self.assertRaisesRegex(SpecError, "P1 has no revision of its own.*Views that read price: dated, filtered"):
            self.store.affected("P1")

    # ---- many of them

    def any_run(self, seed):
        """40 random steps. After each one, only what it may move has moved."""
        pick = random.Random(seed)
        self.reopen(lambda system, message: json.dumps({"verdict": pick.choice(["merge", "new meaning", "ask"]), "reason": "r"}))
        refused = merged = switched = loaded = 0
        after = self.everything()
        for n in range(40):
            before, action = after, pick.choice(["propose", "merge", "decide", "load", "switch", "switch", "reopen"])
            moved: set[str] = set()
            revs, known = list(self.store.schema.revisions["price"]), [p.id for p in self.store.proposals()] or [1]
            try:
                if action == "propose":
                    self.store.propose(f"price@{pick.choice(revs)}", f"wording {n}")
                elif action == "merge":
                    self.store.merge(pick.choice(known))
                    merged += 1
                elif action == "decide":
                    self.store.decide(pick.choice(known), pick.random() < 0.5, "r")
                elif action == "load" and len(revs) > 1:
                    rev, versions = pick.choice(revs), [v for name in READERS for v in self.store.history(name)]
                    moved = {v.label for v in versions if v.pins["price"] == rev} | {name for name in READERS if self.store.view(name).pins["price"] == rev}
                    moved |= {"other", "other@v1"}  # reads no price, so a new day counts for it
                    row = {"sku": pick.choice((A, B, C)), "day": pick.choice((DAY, DAY, "2026-12-26", "2026-12-31")), f"price@{rev}": pick.randint(1, 99)}
                    loaded += self.store.load([row if pick.random() < 0.5 else {**row, "brand": pick.choice("abc")}]).facts
                elif action == "switch":
                    name = pick.choice(list(READERS))
                    self.store.switch(name, f"price@{pick.choice(revs)}")
                    moved, switched = {name}, switched + 1
                elif action == "reopen":
                    self.reopen(self.store.model)
            except GateRefused:
                refused += 1
            except SpecError:
                pass
            after = self.everything()
            changed = {name for name in before if before[name] != after[name]}
            with self.subTest(n, action=action):
                self.assertLessEqual(changed, moved)
        self.assertGreater(min(refused, merged, switched, loaded), 0)

    def test_any_run_of_changes_moves_only_the_views_that_are_switched_1(self):
        self.any_run(1)

    def test_any_run_of_changes_moves_only_the_views_that_are_switched_2(self):
        self.any_run(2)

    def test_any_run_of_changes_moves_only_the_views_that_are_switched_3(self):
        self.any_run(5)

    def test_any_run_of_changes_moves_only_the_views_that_are_switched_4(self):
        self.any_run(12)


class OnDisk(Shop):
    def test_a_refusal_holds_for_another_process_that_opens_the_store(self):
        self.reopen(says("new meaning"))
        self.store.propose("price", MONTHLY)
        self.reopen(says("merge"))
        with self.assertRaises(GateRefused):
            self.store.merge("P1")

    def test_a_failed_write_leaves_no_trace(self):
        self.store.create_view("shown", READERS["shown"])
        before = self.store.con.execute("select count(*) from _malleable.event").fetchone()
        self.store.con.execute('create view "shown@v2" as select 1')
        with self.assertRaises(SpecError):
            self.store.edit_view("shown", {"columns": ["sku"]})
        self.assertEqual((self.store.con.execute("select count(*) from _malleable.event").fetchone(), self.store.view("shown").version), (before, 1))

    def test_a_file_that_is_not_a_store_is_refused(self):
        other = self.path + ".other"
        duckdb.connect(other).close()
        with self.assertRaisesRegex(Exception, "not a malleable store"):
            Store(other)
