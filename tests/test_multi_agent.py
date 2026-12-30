"""Six agents at once on one server: another process, over HTTP. Each agent has a connection of its own."""
import json
import os
import signal
import socket
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import anyio
from mcp.client.client import Client
from mcp.client.streamable_http import streamable_http_client

from malleable import Store
from tests.shop import A, B, C, Shop

AGENTS = [f"agent-{x}" for x in "abcdef"]
SKU, PAIR = {"columns": ["sku"]}, {"columns": ["sku", "price"]}
CASES = ["capitals", "capital letters", "upper case", "uppercase", "small letters", "small-letters", "lower case", "lowercase", "all capitals", "all capital letters"]
WORDINGS = [f"coupon code, {verb} in {case} (SAVE-20)" for verb in ("written", "stored", "saved") for case in CASES if case != "small-letters"]


class Served(Shop):
    model = ""

    def setUp(self):
        super().setUp()
        self.store.create_view("shared", {**SKU, "limit": 1})
        self.store.create_view("prices", PAIR)
        self.store.close()
        self.counts = Counter()
        self.serve()

    def serve(self):
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        env = {**os.environ, "MALLEABLE_AUTHOR": "server", "MALLEABLE_LLM": self.model, "PYTHONPATH": os.pathsep.join(sys.path)}
        self.server = subprocess.Popen([sys.executable, "-m", "malleable", "--store", self.path, "mcp", "--transport", "streamable-http", "--port", str(self.port)],
                                       env=env, cwd=Path(self.path).parent, stderr=subprocess.PIPE, text=True)
        self.addCleanup(self.server.stderr.close)
        self.addCleanup(self.server.wait)
        self.addCleanup(self.server.kill)
        for _ in range(300):
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            self.assertIsNone(self.server.poll(), "the server stopped")
            time.sleep(0.1)
        self.fail("the server did not start")

    def stop(self):
        """Stop the server as an operator does, and open the store that it left."""
        self.server.send_signal(signal.SIGTERM)
        self.server.wait(30)
        said = self.server.stderr.read()
        self.assertIn(f"http://127.0.0.1:{self.port}/mcp", said)
        self.assertNotIn("Traceback", said)
        self.assertFalse(Path(self.path + ".wal").exists(), "the store was not closed")
        self.store = Store(self.path, author="tester")
        return self.store

    def together(self, *works):
        """Run the works at once, each as an agent of its own."""
        async def agent(work, name):
            async with Client(streamable_http_client(f"http://127.0.0.1:{self.port}/mcp")) as client:
                async def call(tool, **arguments):
                    result = await client.call_tool(tool, arguments)
                    text = "".join(c.text for c in result.content).removeprefix(f"Error executing tool {tool}: ")
                    self.counts["calls"] += 1
                    if result.is_error:
                        kind = "branch conflicts" if tool == "merge_branch" else "stale writes refused"
                        self.counts[kind if tool != "delete_branch" and text.startswith("Conflict") else "other errors"] += 1
                    return (True, text) if result.is_error else (False, json.loads(text))
                await work(name, call)

        async def run():
            with anyio.fail_after(100):
                async with anyio.create_task_group() as group:
                    for n, work in enumerate(works):
                        group.start_soon(agent, work, AGENTS[n])
        anyio.run(run)

    def report(self, **more):
        print(json.dumps({"test": self._testMethodName, "agents": len(AGENTS), **self.counts, **more}))

    async def seen(self, call, view, branch="main"):
        _, store = await call("describe_store", branch=branch)
        return next(v for v in store["views"] if v["name"] == view)


class MultiAgent(Served):
    def test_reads_run_at_once_and_agree(self):
        answers = []

        async def work(name, call):
            for _ in range(5):
                answers.append(json.dumps([await call("read_view", view="prices"), await call("describe_store"), await call("spec_guide"),
                                           await call("list_branches")], sort_keys=True))
        self.together(*[work] * 6)
        self.assertEqual((len(answers), len(set(answers))), (30, 1))
        self.assertEqual(json.loads(answers[0])[0][1]["rows"], [[A, None], [B, 40.5], [C, 60.0]])
        self.report()

    def test_no_update_to_a_view_is_lost(self):
        """Each agent adds 1 to the limit of one view, 5 times. The first time, all of them have read the same version."""
        ready, wrote, first = [], [], []

        async def work(name, call):
            for n in range(5):
                view = await self.seen(call, "shared")
                if n == 0:
                    ready.append(name)
                    while len(ready) < 6:
                        await anyio.sleep(0.005)
                while True:
                    spec = {**view["spec"], "limit": view["spec"]["limit"] + 1}
                    error, said = await call("create_view", name="shared", request="r", spec=spec, edit=True, expected_version=view["version"])
                    if n == 0 and len(first) < 6 and name not in [f[0] for f in first]:
                        first.append((name, error))
                    if not error:
                        wrote.append(said["version"])
                        break
                    self.assertRegex(said, "^Conflict, your change was not made: shared is at version .*Read shared again.*retry")
                    view = await self.seen(call, "shared")
        self.together(*[work] * 6)
        self.assertEqual(sum(not error for _, error in first), 1)
        self.assertGreaterEqual(self.counts["stale writes refused"], 5)
        self.assertEqual(sorted(wrote), list(range(2, 32)))
        store = self.stop()
        self.assertEqual([v.spec["limit"] for v in store.history("shared")], list(range(1, 32)))
        self.report(written=len(wrote), lost=30 - (store.view("shared").version - 1))

    def test_no_update_to_a_definition_is_lost(self):
        ready, merged = [], []

        async def work(name, call):
            mine = WORDINGS[AGENTS.index(name)]
            _, proposal = await call("propose_change", column="code", definition=mine)
            self.assertEqual((proposal["verdict"], proposal["column_version"]), ("merge", 1))
            ready.append(name)
            while len(ready) < 6:
                await anyio.sleep(0.005)
            while True:
                error, done = await call("merge_change", proposal=proposal["proposal"], expected_version=proposal["column_version"])
                if not error:
                    merged.append((done["column_version"], mine))
                    return
                self.assertRegex(done, "^Conflict, your change was not made: code@1 is at version")
                while True:
                    error, proposal = await call("propose_change", column="code", definition=mine)
                    if not error:
                        break
                    self.assertIn("while the gate judged", proposal)
        self.together(*[work] * 6)
        self.assertGreaterEqual(self.counts["stale writes refused"], 5)
        self.assertEqual(sorted(v for v, _ in merged), [2, 3, 4, 5, 6, 7])
        store = self.stop()
        in_force = store.con.execute("select wording, definition from _malleable.meaning where column_name = 'code' and wording > 1 order by 1").fetchall()
        self.assertEqual(in_force, sorted(merged))
        self.report(written=len(merged), lost=6 - len(in_force))

    def test_branches_stay_apart_and_join_through_the_gate(self):
        """All six work alone on a branch of their own, and each makes a view named "mine". Then all six merge at once, and one can be first."""
        edited, merged, conflicts = [], [], {}

        async def work(name, call):
            n = AGENTS.index(name)
            await call("create_branch", name=name)
            await call("create_view", name=f"view_{n}", request="r", spec=PAIR, branch=name)
            await call("create_view", name="mine", request="r", spec={**SKU, "limit": n + 1}, branch=name)
            if n in (0, 1):
                await call("create_view", name="shared", request="r", spec={**SKU, "limit": 10 + n}, edit=True, expected_version=1, branch=name)
            if n in (2, 3):
                _, proposal = await call("propose_change", column="code", definition=WORDINGS[n], branch=name)
                error, _ = await call("merge_change", proposal=proposal["proposal"], expected_version=1, branch=name)
                self.assertFalse(error)
            _, rows = await call("read_view", view="mine", branch=name)
            self.assertEqual(rows["row_count"], min(n + 1, 3))
            _, mine = await call("describe_store", branch=name)
            self.assertEqual({v["name"] for v in mine["views"]}, {"shared", "prices", "mine", f"view_{n}"})
            _, main = await call("describe_store")
            self.assertEqual([(v["name"], v["version"]) for v in main["views"]], [("prices", 1), ("shared", 1)])
            self.assertEqual({c["version"] for c in main["columns"]}, {1})
            error, said = await call("read_view", view="mine")
            self.assertTrue(error and "no view 'mine'" in said, said)
            edited.append(name)
            while len(edited) < 6:
                await anyio.sleep(0.005)

            _, plan = await call("preview_branch_merge", branch=name)
            error, done = await call("merge_branch", branch=name, expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
            if not error:
                merged.append(name)
                return
            self.assertRegex(done, "^Conflict, your change was not made: ")
            _, plan = await call("preview_branch_merge", branch=name)
            conflicts[name] = {c["name"]: c["conflict"] for c in plan["changes"] if c["conflict"]}
            self.assertFalse(plan["can_merge"])
            self.assertTrue(all(why in done for why in conflicts[name].values()), done)
        self.together(*[work] * 6)
        self.assertEqual((len(merged), len(conflicts)), (1, 5))
        self.assertTrue(all("mine" in names for names in conflicts.values()), conflicts)

        async def again(name, call):
            """What an agent does about a conflict: a new branch from what main is now, and its own work once more."""
            if name not in conflicts:
                return
            n = AGENTS.index(name)
            error, said = await call("delete_branch", name=name)
            self.assertTrue(error and "not merged" in said, said)
            error, said = await call("delete_branch", name=name, discard_unmerged=True)
            self.assertFalse(error, said)
            await call("create_branch", name=name)
            await call("create_view", name=f"view_{n}", request="r", spec=PAIR, branch=name)
            _, plan = await call("preview_branch_merge", branch=name)
            self.assertEqual([(c["name"], c["conflict"]) for c in plan["changes"]], [(f"view_{n}", None)])
            error, said = await call("merge_branch", branch=name, expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
            self.assertFalse(error, said)
        self.together(*[again] * 6)
        store, winner = self.stop(), merged[0]
        self.assertEqual(set(store.names()), {"shared", "prices", "mine", *(f"view_{n}" for n in range(6))})
        self.assertEqual(store.view("mine").spec["limit"], AGENTS.index(winner) + 1)
        self.assertEqual(Counter(e.action for e in store.log())["merge branch"], 6)
        self.report(branches_merged=6)

    def test_two_branches_that_touch_one_definition_conflict_and_the_others_merge(self):
        """Pairs: a and b reword one column, c and d edit one view, e and f touch nothing in common."""
        ready, out = [], {}

        async def work(name, call):
            n = AGENTS.index(name)
            await call("create_branch", name=name)
            if n < 2:
                _, proposal = await call("propose_change", column="code", definition=WORDINGS[n], branch=name)
                await call("merge_change", proposal=proposal["proposal"], expected_version=1, branch=name)
            elif n < 4:
                await call("create_view", name="shared", request="r", spec={**SKU, "limit": n}, edit=True, expected_version=1, branch=name)
            else:
                await call("create_view", name=f"own_{n}", request="r", spec=PAIR, branch=name)
            ready.append(name)
            while len(ready) < 6:
                await anyio.sleep(0.005)
            _, plan = await call("preview_branch_merge", branch=name)
            out[name] = await call("merge_branch", branch=name, expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
        self.together(*[work] * 6)
        lost = {name: said for name, (error, said) in out.items() if error}
        self.assertEqual((len(lost), len(lost.keys() & {"agent-a", "agent-b"}), len(lost.keys() & {"agent-c", "agent-d"})), (2, 1, 1), out)
        store = self.stop()
        for name, said in lost.items():
            pair, thing = (("agent-a", "agent-b"), "code@1") if name in ("agent-a", "agent-b") else (("agent-c", "agent-d"), "shared")
            won = AGENTS.index(next(p for p in pair if p != name))
            self.assertIn(thing, said)
            plan = store.preview_branch_merge(name)
            self.assertEqual([(c.name, c.base, c.main, c.branch) for c in plan.conflicts], [(thing, 1, 2, 2)])
            self.assertIn(f"{thing} was at version 1 when the branch began. On main it was changed since and is at version 2", plan.conflicts[0].conflict)
            now = store.schema.find("code").definition if thing == "code@1" else store.view("shared").spec["limit"]
            self.assertEqual(now, WORDINGS[won] if thing == "code@1" else won)
        self.assertLess({"own_4", "own_5"}, set(store.names()))
        self.report(branches_merged=6 - len(lost))

    def test_a_change_needs_the_version_that_was_read(self):
        async def work(name, call):
            for tool, arguments in (("create_view", {"name": "shared", "request": "r", "spec": SKU, "edit": True}), ("switch_view", {"view": "prices", "pin": "price@1"}),
                                    ("merge_change", {"proposal": "P1"}), ("merge_branch", {"branch": "x"})):
                error, said = await call(tool, **arguments)
                self.assertTrue(error and "expected_" in said, said)
            error, said = await call("switch_view", view="prices", pin="price@1", expected_version=2)
            self.assertTrue(error and said.startswith("Conflict"), said)
            error, said = await call("create_view", name="made", request="r", spec=SKU, expected_version=1)
            self.assertTrue(error and "set edit to true" in said, said)
        self.together(work)

    def test_a_stale_edit_of_a_view_made_again_is_refused(self):
        """There is no tool to drop a view, so the operator drops it on a branch, and an agent merges that."""
        self.stop()
        self.store.create_branch("swap")
        self.store.on("swap").drop_view("prices")
        self.store.on("swap").create_view("prices", SKU)
        self.store.close()
        self.serve()
        read, replaced = anyio.Event(), anyio.Event()

        async def reader(name, call):
            old = await self.seen(call, "prices")
            self.assertEqual(old["version"], 1)
            await call("create_branch", name=name)
            await call("create_view", name="prices", request="r", spec={**PAIR, "limit": 1}, edit=True, expected_version=1, branch=name)
            _, plan = await call("preview_branch_merge", branch=name)
            read.set()
            await replaced.wait()
            for tool, arguments in (("create_view", {"name": "prices", "request": "r", "spec": PAIR, "edit": True}), ("switch_view", {"view": "prices", "pin": "price@1"})):
                error, said = await call(tool, **arguments, expected_version=1)
                self.assertTrue(error and said.startswith("Conflict, your change was not made: prices is at version 2, and you expected version 1"), said)
            error, said = await call("merge_branch", branch=name, expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
            self.assertTrue(error and said.startswith("Conflict") and "prices was at version 1 when the branch began" in said, said)
            self.assertEqual((await call("read_view", view="prices"))[1]["columns"], ["sku"])

        async def replacer(name, call):
            await read.wait()
            _, plan = await call("preview_branch_merge", branch="swap")
            error, said = await call("merge_branch", branch="swap", expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
            self.assertFalse(error, said)
            replaced.set()
        self.together(reader, replacer)

    def test_a_branch_edit_after_the_preview_is_not_merged_unseen(self):
        previewed, edited = anyio.Event(), anyio.Event()

        async def merger(name, call):
            await call("create_branch", name="team")
            await call("create_view", name="shared", request="r", spec={**SKU, "limit": 2}, edit=True, expected_version=1, branch="team")
            _, plan = await call("preview_branch_merge", branch="team")
            self.assertTrue(plan["can_merge"])
            previewed.set()
            await edited.wait()
            main = {"expected_main_versions": plan["expected_main_versions"]}
            error, said = await call("merge_branch", branch="team", **main)
            self.assertTrue(error and "expected_branch_versions" in said, said)
            error, said = await call("merge_branch", branch="team", **main, expected_branch_versions=plan["expected_branch_versions"])
            self.assertTrue(error and said.startswith("Conflict") and "shared is at version 3 on team, and you expected version 2" in said, said)
            self.assertEqual((await self.seen(call, "shared"))["version"], 1)
            _, plan = await call("preview_branch_merge", branch="team")
            error, said = await call("merge_branch", branch="team", expected_main_versions=plan["expected_main_versions"],
                                     expected_branch_versions=plan["expected_branch_versions"])
            self.assertFalse(error, said)
            self.assertEqual((await self.seen(call, "shared"))["spec"]["limit"], 3)

        async def editor(name, call):
            await previewed.wait()
            error, said = await call("create_view", name="shared", request="r", spec={**SKU, "limit": 3}, edit=True, expected_version=2, branch="team")
            self.assertFalse(error, said)
            edited.set()
        self.together(merger, editor)

    def test_a_proposal_of_a_deleted_branch_cannot_be_merged_on_the_next(self):
        async def work(name, call):
            await call("create_branch", name="a")
            _, old = await call("propose_change", column="code", definition=WORDINGS[0], branch="a")
            error, said = await call("delete_branch", name="a")
            self.assertTrue(error and f"not merged: {old['proposal']}" in said, said)
            await call("delete_branch", name="a", discard_unmerged=True)
            await call("create_branch", name="a")
            _, new = await call("propose_change", column="code", definition=WORDINGS[1], branch="a")
            self.assertEqual((old["proposal"], new["proposal"]), ("P1", "P2"))
            error, said = await call("merge_change", proposal="P1", expected_version=1, branch="a")
            self.assertTrue(error and "no proposal P1" in said, said)
            error, _ = await call("merge_change", proposal="P2", expected_version=1, branch="a")
            self.assertFalse(error)
            _, asked = await call("propose_change", column="code", definition="what to type at the till")
            self.assertEqual(asked["status"], "waiting")
            _, plan = await call("preview_branch_merge", branch="a")
            self.assertFalse(plan["can_merge"])
            self.assertIn("the gate asked about P3 for code@1", plan["blocked_by"][0])
        self.together(work)


class SlowGate(Served):
    """The model answers only when the file "go" exists."""
    model = """command:sh -c 'touch asked; while [ ! -e go ]; do sleep 0.05; done; echo "{\\"verdict\\": \\"merge\\"}"'"""

    def test_nobody_waits_while_the_gate_asks_its_model(self):
        folder, order = Path(self.path).parent, []

        async def propose(name, call):
            error, said = await call("propose_change", column="price", definition="price when bought once, US dollars")
            self.assertEqual((error, said["verdict"]), (False, "merge"))
            order.append("proposed")

        async def others(name, call):
            while not (folder / "asked").exists():
                await anyio.sleep(0.01)
            error, said = await call("create_view", name=name.replace("-", "_"), request="r", spec=PAIR)
            self.assertFalse(error, said)
            await call("read_view", view="prices")
            order.append(name)
            if len(order) == 5:
                (folder / "go").touch()
        self.together(propose, *[others] * 5)
        self.assertEqual(order[-1], "proposed")
