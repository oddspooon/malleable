"""The MCP server as an agent meets it: another process, over standard input and output."""
import json
import os
import sys
from pathlib import Path

import anyio
from mcp.client.client import Client
from mcp.client.stdio import StdioServerParameters

from tests.shop import Shop

DAY = "2026-12-28"


class Server(Shop):
    def setUp(self):
        super().setUp()
        self.store.create_view("prices", {"columns": ["sku", "price"]})
        self.store.create_view("costs", {"columns": ["price"]})
        self.store.close()

    def session(self, work):
        env = {"MALLEABLE_AUTHOR": "agent", "PYTHONPATH": os.pathsep.join(sys.path)}

        async def run():
            server = StdioServerParameters(command=sys.executable, args=["-m", "malleable", "--store", self.path, "mcp"], env=env, cwd=Path(self.path).parent)
            async with Client(server) as client:
                async def call(tool, **arguments):
                    result = await client.call_tool(tool, arguments)
                    text = "".join(c.text for c in result.content)
                    return (True, text) if result.is_error else (False, json.loads(text))
                await work(client, call)
        anyio.run(run)

    def test_an_agent_meets_the_gate_and_can_switch_one_view(self):
        async def work(client, call):
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertEqual(set(tools), {"describe_store", "read_view", "spec_guide", "create_view", "propose_change", "merge_change", "affected_views", "diff_view",
                                          "switch_view", "read_log", "list_branches", "create_branch", "delete_branch", "preview_branch_merge", "merge_branch"})
            before = {v: await call("read_view", view=v) for v in ("prices", "costs")}
            _, proposal = await call("propose_change", column="price", definition="monthly price, US dollars")
            self.assertEqual((proposal["verdict"], proposal["kept_apart_as"]), ("new meaning", "price@2"))
            error, said = await call("merge_change", proposal="P1", expected_version=1)
            self.assertTrue(error)
            self.assertIn("Refused by the gate, nothing was changed: P1 is a new meaning", said)
            self.assertEqual({v: await call("read_view", view=v) for v in before}, before)
            error, said = await call("switch_view", view="prices", pin="price@2", expected_version=1)
            self.assertTrue(error and "no values yet" in said, said)

            self.reopen()
            self.store.load([{"sku": "a-2", "day": DAY, "price@2": "3.5"}])
            self.store.close()
            _, seen = await call("affected_views", target="price@2")
            self.assertEqual([(v["view"], v["changes"]) for v in seen["views"]], [("costs", True), ("prices", True)])
            _, one = await call("diff_view", view="prices", pin="price@2")
            self.assertIn(["a-2", 3.5], one["rows_in"])
            _, done = await call("switch_view", view="prices", pin="price@2", expected_version=1)
            self.assertEqual((done["view"], done["pins"]), ("prices@v2", {"price": 2}))
            self.assertEqual(await call("read_view", view="costs"), before["costs"])
            _, log = await call("read_log")
            self.assertEqual([e["action"] for e in log["entries"][-4:]], ["propose", "merge refused", "load", "switch"])
            self.assertEqual({e["author"] for e in log["entries"][-4:]}, {"agent", "tester"})
        self.session(work)

    def test_an_ask_stops_an_agent_and_it_has_no_tool_to_answer(self):
        async def work(client, call):
            _, proposal = await call("propose_change", column="price", definition="what the item costs, once, US dollars")
            self.assertEqual(proposal["status"], "waiting")
            error, said = await call("merge_change", proposal=proposal["proposal"], expected_version=proposal["column_version"])
            self.assertTrue(error and "nobody has answered" in said, said)
            self.assertFalse([t.name for t in (await client.list_tools()).tools if "decide" in t.name or "answer" in t.name])
            _, store = await call("describe_store")
            self.assertEqual([p["proposal"] for p in store["open_proposals"]], ["P1"])
        self.session(work)

    def test_an_agent_makes_a_view_and_its_own_names_do_not_count(self):
        async def work(client, call):
            _, guide = await call("spec_guide")
            self.assertIn("one-time price of the item", guide["guide"])
            _, made = await call("create_view", name="codes", request="items with a code", spec={"columns": ["sku", {"name": "coupon", "expr": "code"}], "where": "code is not null"})
            self.assertEqual((made["columns"], made["first_rows"]), (["sku", "code"], [["a-2", "O'NEIL"]]))
            error, said = await call("create_view", name="twice", request="codes twice", spec={"columns": ["code", {"name": "other", "expr": "code"}]})
            self.assertTrue(error and "Question for the user" in said, said)
            error, said = await call("create_view", name="bad", request="x", spec={"columns": ["read_text('/etc/passwd')"]})
            self.assertTrue(error and "not allowed" in said, said)
        self.session(work)
