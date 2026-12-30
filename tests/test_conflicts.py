"""Many writers on one store: a change made from an old reading is refused, and nobody waits who does not have to."""
import threading

import duckdb

from malleable import ConflictError, GateRefused, SpecError, Store, planner
from tests.shop import Shop
from tests.test_changes import MONTHLY, PRICE, REWORDED, says

SKU, PAIR = {"columns": ["sku"]}, {"columns": ["sku", "price"]}


class Threads(Shop):
    def together(self, *jobs):
        """Run each job in a thread of its own, with a session of its own, and give back what each returned or raised."""
        out = [None] * len(jobs)

        def run(n, job):
            try:
                with self.store.session() as session:
                    out[n] = job(session)
            except Exception as e:
                out[n] = e
        threads = [threading.Thread(target=run, args=(n, job), daemon=True) for n, job in enumerate(jobs)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(60)
            self.assertFalse(t.is_alive(), "a thread hangs")
        return out


class ExpectedVersion(Shop):
    def setUp(self):
        super().setUp()
        self.store.create_view("shown", PAIR)

    def test_a_write_from_an_old_reading_is_refused_and_changes_nothing(self):
        self.reopen(says("merge"))
        self.store.edit_view("shown", SKU, expected_version=1)
        self.store.propose("price", REWORDED)
        self.store.merge("P1", expected_version=1)
        self.store.propose("price", PRICE)
        before = [self.store.con.execute(f"select * from _malleable.{t} order by all").fetchall() for t in ("saved_view", "meaning", "proposal", "event")]
        for name, write in (("shown", lambda v: self.store.edit_view("shown", PAIR, expected_version=v)), ("shown", lambda v: self.store.switch("shown", "price@1", expected_version=v)),
                            ("shown", lambda v: self.store.drop_view("shown", expected_version=v)), ("price@1", lambda v: self.store.merge("P2", expected_version=v))):
            for stale in (1, 3, 0):
                with self.subTest(name, stale=stale), self.assertRaisesRegex(ConflictError, rf"^{name} is at version 2, and you expected version {stale}.*Read {name} again.*retry with expected_version=2"):
                    write(stale)
        self.assertEqual([self.store.con.execute(f"select * from _malleable.{t} order by all").fetchall() for t in ("saved_view", "meaning", "proposal", "event")], before)
        self.assertEqual(self.store.edit_view("shown", PAIR, expected_version=2).version, 3)
        self.assertEqual(self.store.merge("P2", expected_version=2).version, 3)
        self.store.drop_view("shown", expected_version=3)
        self.assertEqual(self.store.names(), [])

    def test_a_definition_counts_its_merged_wordings(self):
        self.assertEqual(self.store.schema.find("price").version, 1)
        self.reopen(says("merge"))
        self.assertEqual(self.store.propose("price", REWORDED).version, 1)
        self.assertEqual(self.store.merge("P1").version, 2)
        self.assertEqual(self.store.schema.find("price").version, 2)
        self.reopen(says("new meaning"))
        self.store.propose("price", MONTHLY)
        self.assertEqual([self.store.schema.find(p).version for p in ("price@1", "price@2")], [2, 1])

    def test_the_gate_still_decides_when_the_version_is_right(self):
        self.reopen(says("new meaning"))
        self.store.propose("price", MONTHLY)
        with self.assertRaises(GateRefused):
            self.store.merge("P1", expected_version=1)

    def test_a_merge_can_be_sent_twice(self):
        self.reopen(says("merge"))
        self.store.propose("price", REWORDED)
        self.assertEqual(self.store.merge("P1", expected_version=1), self.store.merge("P1", expected_version=1))
        self.assertEqual(self.store.schema.find("price").version, 2)

    def test_only_a_view_can_be_dropped_and_not_a_version(self):
        with self.assertRaisesRegex(SpecError, "not a version of it: shown"):
            self.store.drop_view("shown@v1")

    def test_a_model_that_edits_an_old_reading_does_not_overwrite(self):
        def slow(system, message):
            self.store.edit_view("shown", {"columns": ["sku"], "limit": 1})
            return '{"columns": ["sku", "price"], "limit": 2}'
        self.reopen(slow)
        with self.assertRaises(ConflictError):
            planner.ask_edit(self.store, "shown", "two rows")
        self.assertEqual((self.store.view("shown").version, self.store.view("shown").spec["limit"]), (2, 1))


class ManyThreads(Threads):
    def setUp(self):
        super().setUp()
        self.store.create_view("tally", {"columns": ["sku"], "limit": 1})

    def test_no_update_is_lost(self):
        def count(session):
            stale = 0
            for _ in range(5):
                while True:
                    seen = session.view("tally")
                    try:
                        session.edit_view("tally", {"columns": ["sku"], "limit": seen.spec["limit"] + 1}, expected_version=seen.version)
                        break
                    except ConflictError:
                        stale += 1
            return stale
        refused = self.together(*[count] * 6)
        self.assertTrue(all(isinstance(n, int) for n in refused), refused)
        self.assertEqual([v.spec["limit"] for v in self.store.history("tally")], list(range(1, 32)))
        self.assertEqual([e.id for e in self.store.log()], list(range(1, len(self.store.log()) + 1)))

    def test_a_reader_does_not_wait_for_a_writer_and_sees_no_half_change(self):
        with self.store._transaction():
            self.store.edit_view("tally", {"columns": ["sku"], "limit": 2})
            self.assertEqual(self.together(lambda s: s.view("tally").version, lambda s: len(s.rows("tally")[1])), [1, 1])
        self.assertEqual(self.together(lambda s: s.view("tally").version), [2])

    def test_readers_and_writers_do_not_disturb_each_other(self):
        done = threading.Event()

        def read(session):
            reads = 0
            while not done.is_set():
                view = session.view("tally")
                assert len(session.rows(view.label)[1]) == min(view.spec["limit"], 3)
                assert len(session.rows("tally")[1]) in (1, 2, 3)
                reads += len(session.schema.columns) > 0
            return reads

        def write(session):
            try:
                for n in range(20):
                    session.edit_view("tally", {"columns": ["sku", "price"], "where": f"coalesce(price, 0) < {100 + n}", "limit": 1 + n % 3})
            finally:
                done.set()
            return "written"
        *reads, written = self.together(*[read] * 5, write)
        self.assertEqual((written, self.store.view("tally").version), ("written", 21))
        self.assertTrue(all(isinstance(n, int) and n for n in reads), reads)

    def test_a_slow_gate_holds_up_no_writer_and_its_verdict_on_an_old_wording_does_not_count(self):
        def slow(system, message):
            if "slowly" in message:
                self.assertEqual(self.together(lambda s: s.merge("P1").status), ["merged"])
            return says("merge")(system, message)
        self.reopen(slow)
        self.store.propose("price", REWORDED)
        with self.assertRaisesRegex(ConflictError, "price@1 went from version 1 to 2 while the gate judged"):
            self.store.propose("price", "price, slowly")
        self.assertEqual(len(self.store.proposals()), 1)

    def test_two_that_propose_the_same_get_one_proposal(self):
        for verdict, count in (("ask", 1), ("new meaning", 2)):
            both = threading.Barrier(2)

            def model(system, message, both=both, verdict=verdict):
                both.wait(30)
                return says(verdict)(system, message)
            self.reopen(model)
            out = self.together(*[lambda s, verdict=verdict: s.propose("price", f"price, {verdict}").label] * 2)
            with self.subTest(verdict):
                self.assertEqual(len(self.store.proposals()), count)
                self.assertTrue(out == ["P1", "P1"] or any(isinstance(o, SpecError) for o in out), out)


class OlderFile(Shop):
    def test_a_file_from_before_branches_opens_and_can_have_one(self):
        self.store.con.execute("drop table _malleable.branch")
        self.reopen()
        self.assertEqual(self.store.create_branch("a").name, "a")

    def test_a_closed_session_leaves_the_store_open(self):
        with self.store.session():
            pass
        self.assertEqual(self.store.names(), [])
        self.store.close()
        with self.assertRaises(duckdb.Error):
            self.store.names()
        self.store = Store(self.path)
