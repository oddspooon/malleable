"""A branch changes nothing outside itself, and joins main whole, through the gate, or not at all."""
import json
import random

from malleable import ConflictError, GateRefused, SpecError
from tests.shop import A, B, C, Shop
from tests.test_changes import MONTHLY, PRICE, REWORDED, says
from tests.test_ordering import bits

DAY = "2026-12-28"
SKU, PAIR, CODES = {"columns": ["sku"]}, {"columns": ["sku", "price"]}, {"columns": ["code"], "where": "code is not null"}
AGAIN = "price of the item when it is bought once, US dollars"


class Branches(Shop):
    def setUp(self):
        super().setUp()
        self.store.create_view("shown", PAIR)
        self.store.create_view("codes", CODES)
        self.reopen(says("merge"))

    def on(self, branch):
        return self.store.on(branch)

    def state(self, branch="main"):
        """Every definition and row that a branch shows and, for main, that any DuckDB client sees."""
        s = self.on(branch)
        views = {v.label: (v, bits(s.rows(v.label)[1])) for n in s.names() for v in s.history(n)}
        sql = s.con.execute("select view_name, sql from duckdb_views() where not internal order by 1").fetchall()
        return s.schema.revisions, views, s.proposals(), sql if branch == "main" else None

    def verdict(self, verdict):
        self.reopen(says(verdict))

    def reword(self, branch, definition, column="price"):
        return self.on(branch).merge(self.on(branch).propose(column, definition).label)

    def refused(self, error, message, name, **options):
        """A refused merge changes nothing but the log, which says why."""
        before = self.state(), self.state(name)
        with self.assertRaisesRegex(error, message) as raised:
            self.store.merge_branch(name, **options)
        self.assertEqual((self.state(), self.state(name)), before)
        last = self.store.log()[-1]
        self.assertEqual((last.action, last.subject, last.detail["why"]), ("merge refused", name, str(raised.exception)))
        return str(raised.exception)

    # ---- alone on a branch

    def test_a_branch_starts_as_main_and_shows_the_same_rows(self):
        made = self.store.create_branch("agent-a")
        self.assertEqual((made.name, made.from_branch, made.author, made.base["shown"], made.base["price@1"]), ("agent-a", "main", "tester", 1, 1))
        self.assertEqual(self.state("agent-a")[:2], self.state()[:2])
        self.assertEqual([b.name for b in self.store.list_branches()], ["agent-a"])

    def test_what_happens_on_a_branch_shows_nowhere_else(self):
        for name in ("a", "b"):
            self.store.create_branch(name)
        before, a = (self.state(), self.state("b")), self.on("a")
        a.edit_view("shown", SKU, expected_version=1)
        a.create_view("mine", PAIR)
        a.drop_view("codes")
        self.reword("a", REWORDED)
        self.verdict("new meaning")
        self.on("a").propose("price", MONTHLY)
        self.assertEqual((self.state(), self.state("b")), before)
        a = self.on("a")
        self.assertEqual((a.names(), a.view("shown").version, a.schema.find("price").definition), (["mine", "shown"], 2, REWORDED))
        self.assertEqual(a.rows("mine")[1], self.store.rows("shown")[1])
        self.assertEqual({e.subject for e in self.store.log() if e.subject.endswith("on the branch a")},
                         {"shown@v2 on the branch a", "mine@v1 on the branch a", "codes on the branch a", "P1 price@1 on the branch a", "P2 price@1 on the branch a"})

    def test_a_branch_reads_the_facts_of_main(self):
        self.store.create_branch("a")
        self.store.load([{"sku": B, "day": DAY, "price": 41}])
        self.assertEqual(self.on("a").rows("shown")[1], [(A, None), (B, 41.0), (C, 60.0)])
        for change in (lambda: self.on("a").load([{"sku": B, "day": DAY, "price": 1}]), lambda: self.on("a").add_column("rating", "number", "stars")):
            with self.assertRaisesRegex(SpecError, "on main: the branch a has its own definitions"):
                change()
        self.assertEqual(self.store.rows("shown")[1], [(A, None), (B, 41.0), (C, 60.0)])

    def test_the_gate_holds_on_a_branch(self):
        self.store.create_branch("a")
        self.verdict("new meaning")
        self.on("a").propose("price", MONTHLY)
        with self.assertRaisesRegex(GateRefused, "P1 is a new meaning"):
            self.on("a").merge("P1")
        with self.assertRaisesRegex(SpecError, "price@2 has no values yet.*new on the branch a, merge the branch"):
            self.on("a").switch("shown", "price@2")

    def test_a_branch_looks_first_and_switches_alone(self):
        self.verdict("new meaning")
        self.store.propose("price", MONTHLY)
        self.store.load([{"sku": s, "day": DAY, "price@2": p} for s, p in ((A, "9"), (B, "13.5"), (C, "4"))])
        self.store.create_branch("a")
        before, a = self.state(), self.on("a")
        self.assertEqual([(e.view.name, e.changed) for e in a.affected("price@2")], [("shown", True)])
        with self.assertRaises(ConflictError):
            a.switch("shown", "price@2", expected_version=2)
        self.assertEqual(a.switch("shown", "price@2", expected_version=1).after, a.rows("shown")[1])
        self.assertEqual(self.state(), before)
        self.store.merge_branch("a")
        self.assertEqual((self.store.view("shown").pins, self.store.rows("shown")[1]), ({"price": 2}, [(A, 9.0), (B, 13.5), (C, 4.0)]))

    def test_a_number_never_means_two_things(self):
        self.verdict("new meaning")
        for name in ("a", "b"):
            self.store.create_branch(name)
        made = [self.on(b).propose("price", f"price per {word}") for b, word in (("a", "week"), ("b", "year"), ("main", "month"))]
        self.assertEqual([(p.label, p.new_pin) for p in made], [("P1", "price@2"), ("P2", "price@3"), ("P3", "price@4")])
        for name in ("b", "a"):
            self.store.merge_branch(name)
        self.assertEqual({r: c.definition for r, c in self.store.schema.revisions["price"].items()}, {1: PRICE, 2: "price per week", 3: "price per year", 4: "price per month"})

    # ---- joining main

    def test_a_merge_puts_everything_in_force_and_the_branch_goes_on(self):
        self.store.create_branch("a")
        a = self.on("a")
        a.edit_view("shown", SKU)
        a.edit_view("shown", {**SKU, "limit": 1})
        a.create_view("mine", PAIR)
        a.drop_view("codes")
        self.reword("a", REWORDED)
        self.reword("a", AGAIN)
        before, plan = self.state(), self.store.preview_branch_merge("a")
        self.assertEqual([(c.name, c.base, c.main, c.branch, c.conflict) for c in plan.changes],
                         [("codes", 1, 1, 0, None), ("mine", 0, 0, 1, None), ("price@1", 1, 1, 3, None), ("shown", 1, 1, 3, None)])
        self.assertEqual([(c.rows_out, c.rows_in) for c in plan.changes if c.name == "shown"], [(3, 1)])
        self.assertEqual((self.state(), plan.expected_main_versions), (before, {"codes": 1, "mine": 0, "price@1": 1, "shown": 1}))
        shown = self.state("a")
        self.store.merge_branch("a", plan.expected_main_versions)
        self.assertEqual((self.state()[:2], self.state("a")[:2]), (shown[:2], shown[:2]))
        self.assertEqual(self.store.schema.find("price").version, 3)
        self.assertEqual(self.store.con.execute("from shown").fetchall(), [(A,)])
        self.assertEqual(self.store.con.execute('from "shown@v1"').fetchall(), [(A, None), (B, 40.5), (C, 60.0)])
        last = self.store.log()[-1]
        self.assertEqual((last.action, last.subject, last.detail), ("merge branch", "a", {"versions": {"codes": 0, "mine": 1, "price@1": 3, "shown": 3}, "proposals": ["P1", "P2"]}))
        events = len(self.store.log())
        self.assertEqual((self.store.merge_branch("a").changes, len(self.store.log())), ([], events))
        self.on("a").edit_view("shown", PAIR, expected_version=3)
        self.store.merge_branch("a")
        self.assertEqual(self.store.view("shown").version, 4)
        self.reopen()
        self.assertEqual(self.store.rows("shown")[1], [(A, None), (B, 40.5), (C, 60.0)])

    def test_what_main_changed_meanwhile_is_kept(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        self.store.edit_view("codes", {**CODES, "limit": 1})
        self.reword("main", REWORDED)
        self.store.merge_branch("a")
        self.assertEqual((self.store.view("shown").version, self.store.view("codes").version, self.store.schema.find("price").definition), (2, 2, REWORDED))

    def test_both_changed_the_same_and_neither_wins(self):
        for name in ("a", "b"):
            self.store.create_branch(name)
            self.on(name).edit_view("shown", {**SKU, "limit": 1 if name == "a" else 2})
            self.on(name).create_view("new", SKU)
            self.reword(name, REWORDED if name == "a" else AGAIN)
        self.on("b").edit_view("codes", {**CODES, "limit": 1})
        self.store.merge_branch("a")
        said = self.refused(ConflictError, "^b cannot be merged, and nothing was changed", "b")
        for part in ("new was not there when the branch began", "shown was at version 1 when the branch began. On main it was changed since and is at version 2",
                     "price@1 was at version 1", repr(REWORDED), repr(AGAIN), "Neither side was picked"):
            self.assertIn(part, said)
        plan = self.store.preview_branch_merge("b")
        self.assertEqual([(c.name, bool(c.conflict)) for c in plan.changes], [("codes", False), ("new", True), ("price@1", True), ("shown", True)])
        self.assertEqual(self.store.view("codes").version, 1)

    def test_the_same_edit_made_twice_is_still_a_conflict(self):
        for name in ("a", "b"):
            self.store.create_branch(name)
            self.on(name).edit_view("shown", SKU)
        self.store.merge_branch("a")
        self.refused(ConflictError, "shown was at version 1", "b")

    def test_a_view_that_main_dropped_or_made_again_is_a_conflict(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        self.store.drop_view("shown")
        self.refused(ConflictError, "shown was at version 1 when the branch began. On main it was changed since and is not there", "a")
        self.store.create_view("shown", {**PAIR, "limit": 1})
        self.refused(ConflictError, "is at version 2. The branch changed it too: there it is at version 2", "a")

    def test_a_view_made_again_on_a_branch_replaces_the_one_on_main(self):
        self.store.edit_view("shown", {**PAIR, "limit": 1})
        self.store.create_branch("a")
        self.on("a").drop_view("shown")
        self.on("a").create_view("shown", SKU)
        self.store.merge_branch("a")
        self.assertEqual((self.store.rows("shown"), self.store.view("shown").version), ((["sku"], [(A,), (B,), (C,)]), 3))
        with self.assertRaises(SpecError):
            self.store.view("shown@v2")

    def test_one_new_meaning_on_two_branches_is_a_conflict(self):
        self.verdict("new meaning")
        for name in ("a", "b"):
            self.store.create_branch(name)
            self.on(name).propose("price", MONTHLY)
        self.store.merge_branch("a")
        self.refused(ConflictError, "price@3 is a new meaning on the branch, and main has the same one as price@2", "b")

    def test_a_new_meaning_that_was_reworded_on_its_branch_lands_with_both_wordings(self):
        self.store.create_branch("a")
        self.verdict("new meaning")
        self.on("a").propose("price", MONTHLY)
        self.verdict("merge")
        self.reword("a", "lowest price per month, US dollars", "price@2")
        self.on("a").create_view("monthly", PAIR, pins={"price": 2})
        shown = self.state("a")[:2]
        self.store.merge_branch("a", {"price@2": 0, "monthly": 0})
        self.assertEqual((self.state()[:2], self.state("a")[:2]), (shown, shown))
        self.assertEqual(self.store.schema.find("price@2").version, 2)
        self.store.load([{"sku": A, "day": DAY, "price@2": 9}])
        self.assertEqual((self.store.rows("monthly")[1], self.on("a").rows("monthly")[1]), ([(A, 9.0), (B, None), (C, None)],) * 2)

    def test_a_question_that_waits_on_main_stops_a_merge(self):
        self.store.create_branch("a")
        self.reword("a", REWORDED)
        self.on("a").edit_view("shown", SKU)
        self.verdict("ask")
        self.assertEqual(self.store.propose("price", AGAIN).status, "waiting")
        before, plan = self.state(), self.store.preview_branch_merge("a")
        self.assertEqual((plan.can_merge, plan.conflicts, len(plan.blocked)), (False, [], 1))
        self.assertIn(plan.blocked[0], self.refused(GateRefused, "the gate asked about P2 for price@1, and nobody has answered", "a"))
        self.assertEqual(self.state(), before)
        self.store.create_branch("b")
        self.on("b").edit_view("shown", SKU)
        self.assertTrue(self.store.preview_branch_merge("b").can_merge)
        self.store.decide("P2", same_meaning=False, reason="not the same")
        self.assertTrue(self.store.preview_branch_merge("a").can_merge)
        self.store.merge_branch("a")
        self.assertEqual(self.store.schema.find("price").definition, REWORDED)

    def test_a_question_that_waits_on_a_branch_stays_there(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        self.verdict("ask")
        self.on("a").propose("price", REWORDED)
        self.assertEqual(self.store.merge_branch("a").left_open, ["P1"])
        self.assertEqual((self.store.proposals(), self.store.schema.find("price").definition), ([], PRICE))
        self.on("a").decide("P1", same_meaning=True, reason="it is the same price")
        self.on("a").merge("P1", expected_version=1)
        self.store.merge_branch("a")
        self.assertEqual((self.store.schema.find("price").definition, self.store.proposal("P1").status), (REWORDED, "merged"))

    def test_an_old_preview_does_not_count(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        expected = self.store.preview_branch_merge("a").expected_main_versions
        self.refused(ConflictError, "shown is at version 1 on main, and you expected version 2", "a", expected_main_versions={"shown": 2})
        self.on("a").edit_view("codes", {**CODES, "limit": 1})
        self.refused(ConflictError, "a changes codes too, and you gave no version for it", "a", expected_main_versions=expected)
        plan = self.store.preview_branch_merge("a")
        self.on("a").edit_view("shown", PAIR)
        self.refused(ConflictError, "shown is at version 3 on a, and you expected version 2", "a", expected_main_versions=plan.expected_main_versions,
                     expected_branch_versions=plan.expected_branch_versions)
        self.store.merge_branch("a", {**plan.expected_main_versions, "price@1": 1}, self.store.preview_branch_merge("a").expected_branch_versions)

    def test_a_branch_from_a_branch_can_follow_it_to_main(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        self.reword("a", REWORDED)
        self.store.create_branch("b", from_branch="a")
        self.on("b").edit_view("shown", {**SKU, "limit": 1})
        self.reword("b", AGAIN)
        self.store.create_branch("c", from_branch="b")
        self.store.merge_branch("a")
        self.store.merge_branch("b")
        self.assertEqual((self.store.view("shown").version, self.store.schema.find("price").definition), (3, AGAIN))
        self.assertEqual(self.store.merge_branch("c").changes, [])

    def test_a_deleted_branch_is_gone_and_the_log_names_what_went(self):
        before = self.state()
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        with self.assertRaisesRegex(ConflictError, "a has changes that are not merged: shown. Nothing was deleted"):
            self.store.delete_branch("a", discard=False)
        self.store.delete_branch("a")
        self.assertEqual((self.state(), self.store.list_branches()), (before, []))
        self.assertEqual(self.store.log()[-1].detail, {"not merged": {"shown": 2}})
        with self.assertRaisesRegex(SpecError, "no branch 'a'. Branches: main"):
            self.on("a")
        self.assertEqual(self.store.create_branch("a").base["shown"], 1)

    def test_open_proposals_are_not_dropped_unless_told(self):
        for verdict in ("merge", "ask"):
            with self.subTest(verdict):
                self.verdict(verdict)
                self.store.create_branch("a")
                label = self.on("a").propose("price", REWORDED).label
                with self.assertRaisesRegex(ConflictError, f"a has changes that are not merged: {label}. Nothing was deleted"):
                    self.store.delete_branch("a", discard=False)
                self.assertEqual(self.on("a").proposal(label).definition, REWORDED)
                self.store.delete_branch("a", discard=True)
                self.assertEqual(self.store.list_branches(), [])
        self.store.create_branch("a")
        self.store.delete_branch("a", discard=False)

    def test_a_branch_needs_a_plain_new_name(self):
        self.store.create_branch("a")
        for name, message in (("a", "already"), ("main", "already"), ("A", "bad branch name"), ('x"y', "bad branch name"), ("", "bad branch name"), (None, "bad branch name")):
            with self.subTest(name), self.assertRaisesRegex(SpecError, message):
                self.store.create_branch(name)
        for act in (self.store.merge_branch, self.store.delete_branch, self.store.preview_branch_merge):
            with self.assertRaisesRegex(SpecError, "Name another branch"):
                act("main")
            with self.assertRaisesRegex(SpecError, "no branch 'nowhere'"):
                act("nowhere")

    # ---- a number is used once

    def test_a_view_made_again_never_takes_an_old_version(self):
        self.store.edit_view("shown", SKU)
        self.store.drop_view("shown")
        self.assertEqual(self.store.create_view("shown", PAIR).version, 3)
        for stale in (lambda: self.store.edit_view("shown", SKU, expected_version=1), lambda: self.store.switch("shown", "price@1", expected_version=2),
                      lambda: self.store.drop_view("shown", expected_version=2)):
            with self.assertRaisesRegex(ConflictError, "shown is at version 3"):
                stale()
        self.assertEqual([v.label for v in self.store.history("shown")], ["shown@v3"])
        self.store.drop_view("shown")
        self.reopen()
        self.store.create_branch("a")
        self.assertEqual(self.on("a").create_view("shown", SKU).version, 4)
        self.store.merge_branch("a")
        self.assertEqual((self.store.view("shown").version, self.store.edit_view("shown", PAIR, expected_version=4).version), (4, 5))

    def test_an_edit_that_names_a_version_does_not_get_around_the_newest(self):
        self.store.edit_view("shown", SKU)
        with self.assertRaisesRegex(SpecError, "edit the view itself, not a version of it: shown"):
            self.store.edit_view("shown@v1", {**SKU, "limit": 1}, expected_version=1)
        self.assertEqual(self.store.view("shown").version, 2)

    def test_a_stale_edit_of_a_view_that_a_merge_replaced_is_refused(self):
        self.store.create_branch("a")
        self.on("a").drop_view("shown")
        self.on("a").create_view("shown", SKU)
        self.store.merge_branch("a")
        with self.assertRaisesRegex(ConflictError, "shown is at version 2, and you expected version 1"):
            self.store.edit_view("shown", PAIR, expected_version=1)
        self.assertEqual(self.store.view("shown").spec["columns"][0]["alias"], "sku")

    def test_a_preview_from_before_a_view_was_made_again_does_not_count(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        plan = self.store.preview_branch_merge("a")
        self.on("a").drop_view("shown")
        self.on("a").create_view("shown", {**PAIR, "limit": 1})
        self.on("a").edit_view("shown", {**PAIR, "limit": 2})
        self.refused(ConflictError, "shown is at version 4 on a, and you expected version 2", "a", expected_main_versions=plan.expected_main_versions,
                     expected_branch_versions=plan.expected_branch_versions)
        for name in ("shown", "codes"):
            self.store.drop_view(name)
            self.store.create_view(name, PAIR)
        self.on("a").drop_view("codes")
        self.refused(ConflictError, "shown was at version 1 when the branch began. On main it was changed since and is at version 2", "a",
                     expected_main_versions=plan.expected_main_versions, expected_branch_versions=plan.expected_branch_versions)

    def test_a_view_that_main_made_and_dropped_since_does_not_come_back_under_its_version(self):
        self.store.create_branch("a")
        self.on("a").create_view("new", SKU)
        self.store.create_view("new", PAIR)
        self.store.drop_view("new")
        self.refused(ConflictError, "new is at version 1 on the branch, and main has used the versions of new up to 1 since the branch began", "a")
        self.store.delete_branch("a")
        self.store.create_branch("a")
        self.assertEqual(self.on("a").create_view("new", SKU).version, 2)
        self.store.merge_branch("a")

    def test_a_branch_made_again_under_its_name_is_another_branch(self):
        self.store.create_branch("a")
        self.on("a").edit_view("shown", SKU)
        self.reword("a", REWORDED)
        plan = self.store.preview_branch_merge("a")
        self.store.delete_branch("a")
        self.store.create_branch("a")
        self.assertEqual(self.on("a").edit_view("shown", {**SKU, "limit": 1}).version, 3)
        with self.assertRaisesRegex(ConflictError, "shown is at version 3"):
            self.on("a").edit_view("shown", PAIR, expected_version=2)
        self.assertEqual(self.on("a").rows("shown@v1")[1], self.store.rows("shown")[1])
        self.store.delete_branch("a")
        self.store.create_branch("a")
        self.reword("a", AGAIN)
        self.refused(ConflictError, "a was deleted and made again", "a", expected_branch_versions={**plan.expected_branch_versions, "shown": 1})

    def test_a_branch_from_before_versions_were_remembered_still_works(self):
        self.store.edit_view("shown", SKU)
        self.store.create_branch("a")
        self.on("a").edit_view("shown", PAIR)
        self.store.con.execute('alter table _malleable."base:a" drop column version; drop table _malleable.highest')
        self.reopen(says("merge"))
        self.assertEqual([(c.name, c.base, c.main, c.branch) for c in self.store.preview_branch_merge("a").changes], [("shown", 2, 2, 3)])
        self.store.merge_branch("a")
        self.store.drop_view("shown")
        self.assertEqual(self.store.create_view("shown", SKU).version, 4)

    def test_a_deleted_branch_gives_no_proposal_or_revision_number_back(self):
        self.store.create_branch("a")
        old = self.on("a").propose("price", REWORDED)
        self.verdict("new meaning")
        kept = self.on("a").propose("price", MONTHLY)
        self.assertEqual((old.label, kept.label, kept.new_pin), ("P1", "P2", "price@2"))
        self.store.delete_branch("a")
        self.reopen(says("merge"))
        self.store.create_branch("a")
        new = self.on("a").propose("price", AGAIN)
        with self.assertRaisesRegex(SpecError, "no proposal P1 on the branch a"):
            self.on("a").merge("P1", expected_version=1)
        self.assertEqual((new.label, self.on("a").schema.find("price").definition), ("P3", PRICE))
        self.verdict("new meaning")
        with self.assertRaisesRegex(SpecError, "price has no revision 2"):
            self.on("a").create_view("monthly", PAIR, pins={"price": 2})
        made = [self.on(b).propose("price", f"price per {word}") for b, word in (("a", "week"), ("main", "year"))]
        self.assertEqual([(p.label, p.new_pin) for p in made], [("P4", "price@3"), ("P5", "price@4")])
        self.assertEqual(self.store.propose("code", "another code").new_pin, "code@2")

    def test_no_version_that_main_dropped_comes_back_under_a_newer_one(self):
        self.store.create_branch("a")
        self.store.create_view("new", PAIR)
        self.store.drop_view("new")
        self.on("a").create_view("new", SKU)
        self.on("a").edit_view("new", {**SKU, "limit": 1})
        plan = self.store.preview_branch_merge("a")
        self.assertEqual([(c.name, c.main, c.branch, bool(c.conflict)) for c in plan.changes], [("new", 0, 2, True)])
        self.assertFalse(plan.can_merge)
        self.refused(ConflictError, "new is at version 2 on the branch, and main has used the versions of new up to 1.*new@v1 would mean two things", "a")

    def test_a_stale_edit_on_a_branch_made_again_is_refused(self):
        """Main has reached the version that the agent read on the old branch, with other content."""
        self.store.create_branch("a")
        stale = self.on("a").edit_view("shown", {**SKU, "limit": 1}).version
        self.store.edit_view("shown", {**PAIR, "limit": 2})
        self.assertEqual(self.store.view("shown").version, stale)
        self.store.delete_branch("a")
        self.reopen(says("merge"))
        self.store.create_branch("a")
        before, a = self.state("a"), self.on("a")
        for act in (lambda: a.edit_view("shown", SKU, expected_version=stale), lambda: a.switch("shown", "price@1", expected_version=stale),
                    lambda: a.drop_view("shown", expected_version=stale)):
            with self.assertRaisesRegex(ConflictError, "shown is at version 3, and you expected version 2"):
                act()
        self.assertEqual(self.state("a"), before)
        self.assertEqual(a.rows("shown"), self.store.rows("shown"))
        self.assertEqual(self.store.preview_branch_merge("a").changes, [])
        self.store.delete_branch("a", discard=False)
        self.store.create_branch("a")
        a = self.on("a")
        for old in (2, 3):
            with self.assertRaisesRegex(ConflictError, "shown is at version 4"):
                a.edit_view("shown", SKU, expected_version=old)
        a.edit_view("shown", SKU, expected_version=4)
        self.store.merge_branch("a")
        self.assertEqual([v.version for v in self.store.history("shown")], [1, 2, 5])
        self.assertEqual([v.version for v in self.on("a").history("shown")], [1, 4, 5])  # shown@v2 was another view on the first a
        (meanings, views, *_), (meanings_a, views_a, *_) = self.state(), self.state("a")
        self.assertEqual(meanings_a, meanings)
        same = {"shown@v2": "shown@v4"}
        self.assertEqual({label: (v.spec, v.request, rows) for label, (v, rows) in views_a.items()},
                         {same.get(label, label): (v.spec, v.request, rows) for label, (v, rows) in views.items()})

    def test_a_merge_brings_no_view_to_a_branch_under_a_version_it_used(self):
        self.store.create_branch("a")
        stale = self.on("a").create_view("new", SKU).version
        self.on("a").drop_view("new")
        self.store.create_view("new", PAIR)
        self.on("a").edit_view("codes", {**CODES, "limit": 1})
        self.store.merge_branch("a")
        self.assertEqual(self.on("a").rows("new"), self.store.rows("new"))
        with self.assertRaisesRegex(ConflictError, "new is at version 2, and you expected version 1"):
            self.on("a").edit_view("new", SKU, expected_version=stale)
        self.assertEqual(self.store.merge_branch("a").changes, [])

    def test_no_old_version_on_a_branch_made_again_means_another_view(self):
        """Main has gone past the version that the old branch used, so only a version in the middle of the history meets it."""
        self.store.create_branch("a")
        self.on("a").edit_view("shown", {**PAIR, "limit": 1})
        self.assertEqual(self.on("a").rows("shown@v2")[0], ["sku", "price"])
        self.store.delete_branch("a")
        self.store.edit_view("shown", SKU)
        self.store.edit_view("shown", {**SKU, "limit": 2})
        self.store.create_branch("a")
        a = self.on("a")
        for old in (2, 3):
            with self.subTest(old), self.assertRaisesRegex(SpecError, f"no view 'shown@v{old}'"):
                a.rows(f"shown@v{old}")
        self.assertEqual([v.version for v in a.history("shown")], [1, 4, 5])
        self.assertEqual([a.rows(v.label) for v in a.history("shown")], [self.store.rows(v.label) for v in self.store.history("shown")])
        self.assertEqual((a.rows("shown"), self.store.preview_branch_merge("a").changes), (self.store.rows("shown"), []))
        a.edit_view("shown", {**SKU, "limit": 1}, expected_version=5)
        self.store.merge_branch("a")
        self.assertEqual([[v.version for v in self.on(b).history("shown")] for b in ("main", "a")], [[1, 2, 3, 6], [1, 4, 5, 6]])
        self.store.edit_view("shown", PAIR)
        a.edit_view("codes", {**CODES, "limit": 1})
        self.store.merge_branch("a")
        self.assertEqual([[v.version for v in self.on(b).history("shown")] for b in ("main", "a")], [[1, 2, 3, 6, 7], [1, 4, 5, 6, 7]])

    def test_a_merge_brings_no_old_version_to_a_branch_under_a_number_it_used(self):
        self.store.create_branch("a")
        self.on("a").create_view("new", {**PAIR, "limit": 1})
        self.on("a").edit_view("new", {**PAIR, "limit": 2})
        self.on("a").drop_view("new")
        self.store.create_view("new", SKU)
        for limit in (1, 2):
            self.store.edit_view("new", {**SKU, "limit": limit})
        for limit in (1, 2):
            self.on("a").edit_view("codes", {**CODES, "limit": limit})
            self.store.merge_branch("a")
            for old in (1, 2, 3):
                with self.subTest(old, limit=limit), self.assertRaisesRegex(SpecError, f"no view 'new@v{old}'"):
                    self.on("a").rows(f"new@v{old}")
            self.assertEqual([v.version for v in self.on("a").history("new")], [4, 5, 6])
            self.assertEqual(self.on("a").rows("new"), self.store.rows("new"))

    def test_a_branch_from_before_numbers_were_remembered_gives_none_back(self):
        """Its deletion is the first thing that happens, so nothing has been given out since."""
        self.verdict("new meaning")
        for n, before in enumerate(("drop table _malleable.highest; drop table if exists _malleable.past_version", "delete from _malleable.highest")):
            with self.subTest(before):
                self.store.create_branch("a")
                made = self.on("a").propose("price", f"price per {'week' if n else 'month'}")
                self.assertEqual((made.label, made.new_pin), (f"P{2 * n + 1}", f"price@{2 * n + 2}"))
                stale = self.on("a").edit_view("shown", {**SKU, "limit": n + 1}).version
                self.store.con.execute(before)
                self.reopen(says("new meaning"))
                self.store.delete_branch("a")
                made = self.store.propose("price", f"price per {'day' if n else 'year'}")
                self.assertEqual((made.label, made.new_pin), (f"P{2 * n + 2}", f"price@{2 * n + 3}"))
                self.store.create_branch("a")
                self.assertGreater(self.on("a").edit_view("shown", SKU).version, stale)
                self.store.delete_branch("a")

    # ---- many of them

    def any_run(self, seed):
        """30 random steps. After each one, only the branch it was made on has moved, and main too when that branch joined it.
        A label of a view never means another view later on the same branch, also when the branch was made again."""
        pick, merged, conflicts, meant = random.Random(seed), 0, 0, {}
        self.reopen(lambda system, message: json.dumps({"verdict": pick.choice(["merge", "merge", "new meaning", "ask"]), "reason": "r"}))
        names = ["main", "a", "b"]
        for name in names[1:]:
            self.store.create_branch(name)
        after = {n: self.state(n) for n in names}
        for n in range(30):
            before, where, action = after, pick.choice(names), pick.choice(["propose", "merge", "edit", "edit", "create", "drop", "join", "join"])
            s = self.on(where)
            try:
                if action == "propose":
                    s.propose("price", f"wording {n}")
                elif action == "merge":
                    s.merge(pick.choice(s.proposals()).label if s.proposals() else "P999")
                elif action == "edit":
                    s.edit_view(pick.choice(["shown", "codes"]), {**SKU, "limit": n + 1})
                elif action == "create":
                    s.create_view(f"v{n % 3}", PAIR)
                elif action == "drop":
                    s.drop_view(f"v{n % 3}")
                elif where != "main":
                    merged += bool(self.store.merge_branch(where).changes)
            except ConflictError:
                conflicts += 1
                self.store.delete_branch(where)
                self.store.create_branch(where)
            except (GateRefused, SpecError):
                pass
            after = {name: self.state(name) for name in names}
            moved = {name for name in names if before[name] != after[name]}
            with self.subTest(n, action=action):
                self.assertLessEqual(moved, {where, "main"} if action == "join" else {where})
                for name in names:
                    for label, (view, _) in after[name][1].items():
                        self.assertEqual(meant.setdefault((name, label), view), view, name)
        self.assertGreater(min(merged, conflicts), 0)

    def test_any_run_of_changes_stays_on_its_branch_1(self):
        self.any_run(1)

    def test_any_run_of_changes_stays_on_its_branch_2(self):
        self.any_run(2)

    def test_any_run_of_changes_stays_on_its_branch_3(self):
        self.any_run(3)
