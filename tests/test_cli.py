"""The command line: what it prints, what it refuses, and the exit codes scripts rely on."""
import contextlib
import io
import json
import os
from pathlib import Path
from unittest import mock

from malleable.cli import main
from tests.shop import Shop

DAY = "2026-12-28"


class CommandLine(Shop):
    def setUp(self):
        super().setUp()
        self.store.create_view("prices", {"columns": ["sku", "price"]})
        self.store.create_view("costs", {"columns": ["price"]})
        self.store.close()
        self.folder = Path(self.path).parent
        env = mock.patch.dict(os.environ, {"MALLEABLE_LLM": "", "MALLEABLE_AUTHOR": "tester"})
        env.start()
        self.addCleanup(env.stop)

    def run_it(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(main(["--store", self.path, *args]), code, err.getvalue())
        return out.getvalue() if code == 0 else err.getvalue()

    def file(self, name, text):
        path = self.folder / name
        path.write_text(text if isinstance(text, str) else json.dumps(text))
        return str(path)

    def test_a_new_meaning_is_refused_and_then_used_by_one_view(self):
        prices, costs = self.run_it("show", "prices"), self.run_it("show", "costs")
        self.assertIn("new meaning", self.run_it("propose", "price", "monthly price, US dollars"))
        self.assertRegex(self.run_it("merge", "P1", code=3), "^Refused: P1 is a new meaning.*kept apart as price@2")
        self.run_it("load", self.file("m.csv", f"sku,day,price@2\na-2,{DAY},3.5\nb-1,{DAY},4\n"))
        self.assertEqual((self.run_it("show", "prices"), self.run_it("show", "costs")), (prices, costs))
        self.assertRegex(self.run_it("affected", "P1"), r"(?s)costs +price@1 .*prices +price@1 +2 rows out, 2 rows in, of 3")
        self.assertRegex(self.run_it("diff", "prices", "price@2"), r"(?s)- +a-2 +40\.5.*\+ +a-2 +3\.5")
        self.assertIn("No other view changed", self.run_it("switch", "prices", "price@2"))
        self.assertEqual((self.run_it("show", "prices@v1"), self.run_it("show", "costs")), (prices, costs))
        self.assertIn("3.5", self.run_it("show", "prices"))
        self.assertRegex(self.run_it("log"), r"(?s)merge refused +P1 price@1 +new meaning.*switch +prices@v2 +price@2")

    def test_an_ask_waits_for_an_answer(self):
        self.assertIn("ask", self.run_it("propose", "price", "what the item costs, once, US dollars"))
        self.assertIn("nobody has answered", self.run_it("merge", "P1", code=3))
        self.run_it("decide", "P1", "same", "--why", "the same number")
        self.assertIn("No view changed", self.run_it("merge", "P1"))
        self.assertIn("what the item costs", self.run_it("columns"))

    def test_a_spec_by_hand_keeps_its_names_and_a_request_decides_otherwise(self):
        spec = self.file("s.json", {"columns": [{"name": "Off", "expr": "discount"}, "code"]})
        self.run_it("create", "mine", spec)
        self.assertTrue(self.run_it("show", "mine").startswith("Off "))
        self.run_it("create", "theirs", spec, "--request", "discounts and codes")
        self.assertTrue(self.run_it("show", "theirs").startswith("discount "))
        clash = self.file("c.json", {"columns": ["code", {"expr": "code"}]})
        self.assertRegex(self.run_it("create", "clash", clash, code=4), "^Question: Two columns would both be named 'code'")
        self.assertNotIn("clash", self.run_it("list"))

    def test_an_edit_adds_a_version_and_drop_removes_the_view(self):
        self.run_it("create", "prices", self.file("s.json", {"columns": ["sku"], "limit": 1}), "--edit")
        self.assertEqual(self.run_it("show", "prices").split(), ["sku", "---", "a-1"])
        self.assertIn("40.5", self.run_it("show", "prices@v1"))
        self.assertIn('"limit": 1', self.run_it("show", "prices", "--spec"))
        self.assertIn("_malleable.snapshot", self.run_it("show", "prices", "--sql"))
        self.run_it("drop", "prices")
        self.assertRegex(self.run_it("show", "prices", code=1), "^Error: no view 'prices'")

    def test_ask_uses_the_named_model(self):
        spec = self.file("reply.json", {"columns": ["sku", "price"], "where": "price > 50"})
        self.assertRegex(self.run_it("ask", "dear", "items over $50", code=1), "MALLEABLE_LLM")
        with mock.patch.dict(os.environ, {"MALLEABLE_LLM": f"command:cat {spec}"}):
            self.assertRegex(self.run_it("ask", "dear", "items over $50"), r"(?s)Made dear@v1, which reads price@1.*b-1 +60\.0")

    def test_a_branch_is_edited_looked_at_and_merged(self):
        self.assertIn("Made the branch mine from main", self.run_it("branch", "mine"))
        self.assertRegex(self.run_it("branches"), r"mine +main +tester")
        self.run_it("--branch", "mine", "create", "prices", self.file("s.json", {"columns": ["sku"], "limit": 1}), "--edit")
        self.assertIn("40.5", self.run_it("show", "prices"))
        self.assertEqual(self.run_it("--branch", "mine", "show", "prices").split(), ["sku", "---", "a-1"])
        self.assertRegex(self.run_it("merge-branch", "mine", "--preview"), r"(?s)prices +1 +2 +3 rows out, 1 row in.*Nothing was changed")
        self.assertIn("40.5", self.run_it("show", "prices"))
        self.assertIn("Merged mine into main", self.run_it("merge-branch", "mine"))
        self.assertEqual(self.run_it("show", "prices").split(), ["sku", "---", "a-1"])
        self.assertIn("nothing that main does not have", self.run_it("merge-branch", "mine"))

    def test_a_branch_that_conflicts_is_shown_refused_and_deleted(self):
        self.run_it("branch", "mine")
        for where in ("mine", "main"):
            self.run_it("--branch", where, "create", "prices", self.file("s.json", {"columns": ["sku"], "limit": 1}), "--edit")
        self.assertRegex(self.run_it("merge-branch", "mine", "--preview"), r"(?s)CONFLICT.*prices was at version 1 when the branch began")
        self.assertRegex(self.run_it("merge-branch", "mine", code=1), "^Error: mine cannot be merged, and nothing was changed")
        self.assertIn("Deleted", self.run_it("delete-branch", "mine"))
        self.assertRegex(self.run_it("--branch", "mine", "list", code=1), "no branch 'mine'")

    def test_wrong_usage_ends_with_2(self):
        spec = self.file("s.json", {"columns": ["price"]})
        for args, message in ((("create", "prices", spec, "--edit", "--pin", "price@1"), "takes no --pin"), (("create", "prices", spec, "--edit", "--held-at", "1"), "takes no --pin"),
                              (("--branch", "mine", "mcp"), "--branch does not go with"), (("show", "prices", "--limit", "-1"), "not a whole number")):
            err = io.StringIO()
            with self.subTest(args), contextlib.redirect_stderr(err), self.assertRaises(SystemExit) as stopped:
                main(["--store", self.path, *args])
            self.assertEqual(stopped.exception.code, 2)
            self.assertIn(message, err.getvalue())

    def test_plain_errors(self):
        for args, message in ((("load", "none.csv"), "no file"), (("create", "x", "none.json"), "cannot read"), (("create", "x", self.file("bad.json", "{")), "is not JSON"),
                              (("create", "x", self.file("deep.json", '{"from":' * 100_000)), "is not JSON"),
                              (("switch", "prices", "price@2"), "has no revision 2"), (("merge", "P9"), "no proposal P9"), (("init", "--schema", self.file("s.json", {})), "Error")):
            with self.subTest(message):
                self.assertRegex(self.run_it(*args, code=1), message)

    def test_a_store_from_a_schema_file(self):
        self.path = str(self.folder / "new.duckdb")
        schema = {"key": {"name": "city", "definition": "name"}, "columns": {"rain": {"kind": "number", "definition": "millimetres"}}}
        self.assertIn("1 column: rain", self.run_it("init", "--schema", self.file("schema.json", schema)))
        self.run_it("add-column", "wind", "--kind", "number", "--definition", "knots")
        self.run_it("load", self.file("w.csv", "city,day,rain,wind\nOslo,2026-01-02,3,10\n"))
        self.run_it("create", "wet", self.file("v.json", {"columns": ["city", "rain", "wind"]}))
        self.assertRegex(self.run_it("show", "wet"), r"Oslo +3\.0 +10\.0")

    def test_a_preview_names_the_question_that_stops_a_merge(self):
        self.run_it("branch", "mine")
        self.run_it("--branch", "mine", "propose", "code", "coupon code, written in lowercase (save-20)")
        self.run_it("--branch", "mine", "merge", "P1")
        self.assertIn("To merge: malleable merge-branch mine", self.run_it("merge-branch", "mine", "--preview"))
        self.run_it("propose", "code", "what to type at the till")
        said = self.run_it("merge-branch", "mine", "--preview")
        self.assertRegex(said, "(?s)the gate asked about P2 for code@1.*Nothing was changed. This stops the merge")
        self.assertNotIn("To merge:", said)
        self.assertIn("the gate asked about P2", self.run_it("merge-branch", "mine", code=3))
