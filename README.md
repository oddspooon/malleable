# malleable

Change what a column means without changing anyone's saved view.

malleable is a developer tool over [DuckDB](https://duckdb.org). It keeps facts, versioned column definitions, and saved views in one file. When someone proposes another definition for a column, a gate decides whether the meaning is the same. If it is not, the change is stopped, and the new meaning gets its own version. Each view stays on the old meaning until its owner switches it.

You can use it from the command line, from Python, or from an AI agent over MCP. A language model is optional.

> The name is a working name. The package is not on PyPI yet.

## Split and braid

A shared table has one definition per column. If somebody changes `price` from "one-time price" to "monthly payment", every report that reads `price` changes, and nothing fails.

malleable treats a definition like a line of history that can split and join again:

```text
                                           "price when bought once"
                                              same meaning: merge
                                          .-------------------------.
 price@1  "one-time price"  -------------'---------------------------'---->  category_prices, under_30
                                  \
                                   \  "lowest monthly payment"
                                    \ another meaning: kept apart
 price@2                             '------------------------------------>  brand_deals, after switch
```

- **Split.** Another meaning becomes `price@2`. No view reads it until you switch one.
- **Braid.** Another wording of the same meaning goes back into `price@1`. No view changes.

Three rules hold this together:

- Facts are only added. A correction is a new fact, and the old one stays in the file.
- A view is pinned to the meanings it was made with, such as `price@1`.
- Only `switch` moves a view to another meaning. It moves one view, and the old version stays readable as `name@v1`.

Loading values for `price@2` does not move the views on `price@1` either. A day that was recorded only under `price@2` does not count as a snapshot for them.

## Quickstart

You need Python 3.12 or newer. You do not need an API key.

```bash
git clone https://github.com/oddspooon/malleable
cd malleable
python3 -m venv .venv
. .venv/bin/activate
pip install .
```

### 1. Make a store with a made-up shop

```bash
malleable init --demo
```

```text
Made malleable.duckdb and the folder demo. Loaded 90 snapshots and 402 facts about a made-up shop.
```

This also writes the folder `demo`, with the CSV files and view specs that the next steps use.

### 2. Save some views

```bash
malleable create brand_deals demo/views/brand_deals.json
malleable create category_prices demo/views/category_prices.json
malleable create under_30 demo/views/under_30.json
malleable show brand_deals
```

```text
Made brand_deals@v1, which reads price@1, discount@1
Made category_prices@v1, which reads price@1
Made under_30@v1, which reads price@1, in_stock@1
brand          lowest_price  best_percent_off
-------------  ------------  ----------------
Pebblewick     10.1          25.0
Fernhollow     13.1          25.0
Oddlark        15.42         15.0
Tansy & Thorn  30.47         25.0
Quillmoor      41.22         15.0
```

### 3. Propose a harmless change

The shop records coupon codes in capitals. Somebody wants lowercase. The schema of the demo has the rule that coupon codes are not case-sensitive, so the gate clears the change.

```bash
malleable propose code "The coupon code for the discount, recorded in lowercase (save-20)"
malleable merge P1
```

```text
P1 for code@1: merge
  Why: Coupon codes are not case-sensitive: SAVE20 and save20 are one code. A change that only alters the letter case in which codes are written is harmless.
  No view changes. To put the wording in force: malleable merge P1
Merged P1. code@1 now reads: The coupon code for the discount, recorded in lowercase (save-20)
No view changed.
```

### 4. Propose another meaning, and watch the gate stop it

```bash
malleable propose price "Lowest monthly payment for the item, US dollars"
malleable merge P2
```

```text
P2 for price@1: new meaning
  Why: on how often, the definition today says one-time and the proposed one says monthly
  It is kept apart as price@2. price@1 and every view that reads it stay as they are.
  To use it, load values in a price@2 column, look at: malleable affected price@2
Refused: P2 is a new meaning, so it cannot replace price@1. It is kept apart as price@2. To use it in one view: malleable switch VIEW price@2
```

`merge` ends with exit code 3, and nothing has changed.

### 5. Look before you switch

Load values for the new meaning. Then ask which views it would change.

```bash
malleable load demo/monthly_prices.csv
malleable affected price@2
malleable diff brand_deals price@2
```

```text
Loaded 0 snapshots and 66 facts
view             reads    on price@2
---------------  -------  ----------------------------
brand_deals      price@1  5 rows out, 5 rows in, of 5
category_prices  price@1  3 rows out, 3 rows in, of 3
under_30         price@1  4 rows out, 14 rows in, of 4

Nothing was changed. To move one view: malleable switch VIEW price@2
brand_deals: price@1 -> price@2: 5 rows out, 5 rows in, of 5
   brand          lowest_price  best_percent_off
-  -------------  ------------  ----------------
-  Pebblewick     10.1          25.0
-  Fernhollow     13.1          25.0
-  Oddlark        15.42         15.0
-  Tansy & Thorn  30.47         25.0
-  Quillmoor      41.22         15.0
+  Pebblewick     0.91          25.0
+  Oddlark        2.53          15.0
+  Fernhollow     4.66          25.0
+  Quillmoor      4.82          15.0
+  Tansy & Thorn  5.0           25.0
```

### 6. Opt one view in

```bash
malleable switch brand_deals price@2
malleable show brand_deals
malleable list
```

```text
Switched brand_deals from price@1 to price@2: 5 rows out, 5 rows in, of 5
No other view changed. The old one is brand_deals@v1. To go back: malleable switch brand_deals price@1
brand          lowest_price  best_percent_off
-------------  ------------  ----------------
Pebblewick     0.91          25.0
Oddlark        2.53          15.0
Fernhollow     4.66          25.0
Quillmoor      4.82          15.0
Tansy & Thorn  5.0           25.0
view             version  reads
---------------  -------  -------------------
brand_deals      2        price@2, discount@1
category_prices  1        price@1
under_30         1        price@1, in_stock@1
```

`brand_deals` now shows monthly payments. The other views still read `price@1`, and `malleable show brand_deals@v1` still shows the one-time prices.

### 7. Read what happened

```bash
malleable log
```

```text
#   when                       who  what           about               detail
--  -------------------------  ---  -------------  ------------------  -----------------------------------------------------------------
1   2026-12-30T19:51:15+00:00  you  init           sku
2   2026-12-30T19:51:15+00:00  you  load           items.csv           snapshots 90, facts 402
3   2026-12-30T19:51:15+00:00  you  create         brand_deals@v1
4   2026-12-30T19:51:16+00:00  you  create         category_prices@v1
5   2026-12-30T19:51:16+00:00  you  create         under_30@v1
6   2026-12-30T19:51:16+00:00  you  propose        P1 code@1           merge
7   2026-12-30T19:51:17+00:00  you  merge          P1 code@1           The coupon code for the discount, recorded in lowercase (save-20)
8   2026-12-30T19:51:17+00:00  you  propose        P2 price@1          new meaning
9   2026-12-30T19:51:17+00:00  you  merge refused  P2 price@1          new meaning
10  2026-12-30T19:51:17+00:00  you  load           monthly_prices.csv  snapshots 0, facts 66
11  2026-12-30T19:51:18+00:00  you  switch         brand_deals@v2      price@2
```

### Without the demo

Describe your own data in a JSON file, and run `malleable init --schema schema.json`:

```json
{
  "key": {"name": "sku", "definition": "item number"},
  "dimensions": {"brand": "who makes the item"},
  "columns": {
    "price": {"kind": "money", "definition": "One-time price, US dollars", "synonyms": ["cost"]},
    "code": {"kind": "text", "definition": "Coupon code"}
  },
  "rules": ["coupon-case", "Prices never include tax."]
}
```

The kinds are `money`, `percent`, `amount off` (`10%` or `$5`), `days`, `number`, `text`, and `yes/no`.

Then load CSV files with `malleable load`. A file has the key, a `day` such as `2026-01-31`, and any of the columns. `price@2` in the header records values for the second meaning. `quote:price` records the words that support a price.

## Specs

A view is a JSON spec. The same spec over the same facts always gives the same SQL and the same rows, to the last bit of a sum.

```json
{
  "columns": ["brand", {"name": "lowest_price", "expr": "min(price)"}],
  "where": "in_stock = 'yes'",
  "group_by": ["brand"],
  "order_by": ["lowest_price"]
}
```

| Key | What it does |
| --- | --- |
| `from` | `"record"` (the default) gives one row per key, from its newest snapshot. `"snapshot"` gives one row per key and day. Another spec gives that spec's rows. |
| `as_of` | Ignores snapshots after a day, such as `"2026-01-31"`. |
| `columns` | Names, or `{"expr": ...}` for calculations. |
| `where`, `group_by`, `having`, `order_by`, `limit` | As in SQL. `keep_empty_groups` keeps the group with no value. |
| `joins` | `[{"as": "b", "spec": {...}, "on": ["brand"], "kind": "left"}]` |

Expressions are short pieces of DuckDB SQL. malleable parses each one and writes new SQL from the parts it allows, so a spec cannot reach other tables or files. Extra functions are `at(price, '2026-01-05')`, `changed(price)`, `quote(price)`, `is_percent(discount)`, `is_dollar(discount)`, and `filled(a, b)`.

### Names

A column has a standard name, such as `price` or `avg_price`. Another name comes only from you: from a spec you wrote by hand, or from the words of your request ("called typical"). A model cannot rename a column. When two columns would have the same name, malleable asks you and saves nothing.

## The gate

`propose` gives one of three verdicts. `merge` obeys the verdict in the command line, in Python, and over MCP. There is no flag to force it.

| Verdict | What happens | `merge` |
| --- | --- | --- |
| `merge` | The wording waits for `merge`. | Puts the wording in force. No view changes. |
| `new meaning` | The definition becomes `price@2`. | Refuses. Nobody can overrule this verdict. |
| `ask` | The proposal waits for a person: `malleable decide P1 same --why "..."`, or `new`. | Refuses this proposal, and every other one for the same column, until a person has answered. The answer is logged with a name. |

Fixed rules come first. Another kind is always a new meaning. A domain rule can clear a change that a definition alone cannot explain. `coupon-case` in [rules.py](src/malleable/rules.py) is the example. It accepts one form of definition, "coupon code ..., recorded in capitals (SAVE20)", and leaves every other form to the model or to a person.

What the rules cannot settle goes to a language model, which sees the two definitions, the note, and the rules, and never the data. Without a model, a short list of words such as "monthly" or "before tax" marks a new meaning, and everything else is an `ask`. A failed call or an unreadable reply is an `ask` too.

## Language models

`MALLEABLE_LLM` names a model. It is used by `ask`, which makes a view from plain English, and by the gate.

| `MALLEABLE_LLM` | Needs |
| --- | --- |
| `anthropic` or `anthropic:MODEL` | `pip install '.[anthropic]'` and `ANTHROPIC_API_KEY` |
| `openai:MODEL` | `pip install '.[openai]'` and `OPENAI_API_KEY` |
| `local:MODEL` | `pip install '.[openai]'` and a server with OpenAI's chat API, such as Ollama. `MALLEABLE_LOCAL_URL` is its address. |
| `command:PROGRAM ARGS` | Any program that reads the prompt on standard input and prints the reply. |

```bash
export MALLEABLE_LLM=anthropic
malleable ask cheap 'In-stock items under $25 with a coupon code, cheapest first'
malleable ask cheap 'only lighting items' --edit
```

`ask` sends the model your request, the column definitions, up to 25 values of each dimension, and up to 8 values of each text column. If those values are private, use a local model.

## Branches

A branch is a separate copy of the views and column definitions. Anyone who can use the store can read, change, and delete any branch. It reads the facts of `main`. Nothing you do on it shows on `main` or on another branch until you merge it.

```bash
malleable branch cheaper
malleable --branch cheaper create under_30 my_spec.json --edit
malleable --branch cheaper show under_30
malleable merge-branch cheaper --preview
malleable merge-branch cheaper
```

`merge-branch` lands everything the branch changed, or nothing.

- **The gate still decides.** `propose` and `merge` work on a branch as they do on `main`. A new wording reaches `main` only with the proposal that the gate cleared, and a question that waits on `main` for the same column stops the merge.
- **Conflicts are yours to settle.** If `main` changed the same view or definition since the branch began, the merge is refused. The message names each one, with its version then, on `main`, and on the branch. This also holds when both sides made the same edit. To go on, make a new branch from `main` and make the change again there.
- **A number means one thing.** If two branches each add a meaning of `price`, one gets `price@2` and the other `price@3`. A merge never renames or renumbers anything, so `main` can have a gap. Deleting a branch gives no number back, for a meaning or for a proposal. If you make a branch again under an old name, a view on it can have higher versions than on `main`, also for its older versions: the old branch used those numbers for something else.
- **Facts stay on `main`.** `load` and `add-column` do not work on a branch. A new meaning needs values before a view can switch to it, so merge the branch first, then load them.
- **A branch's views are not in the file's list of views.** Read them with `malleable --branch`, with Python, or over MCP. Other DuckDB clients see `main`.
- **A question asked on a branch waits only there.** Deleting the branch drops the question. The log keeps it. The MCP tool `delete_branch` refuses while the branch has changes or open proposals that are not merged, unless the agent sets `discard_unmerged`.

In Python, `store.on("cheaper")` gives the store as the branch sees it. `create_branch`, `list_branches`, `preview_branch_merge`, `merge_branch`, and `delete_branch` do the rest.

## Python

Save this as `example.py` and run `python example.py`. It makes its own temporary store and needs no language model.

```python
from pathlib import Path
from tempfile import TemporaryDirectory

from malleable import GateRefused, Store

schema = {
    "key": {"name": "sku", "definition": "item number"},
    "columns": {"price": {"kind": "money", "definition": "One-time price, US dollars"}},
}

with TemporaryDirectory() as folder, Store.init(Path(folder) / "shop.duckdb", schema) as store:
    store.load([{"sku": "lamp", "day": "2026-01-01", "price": "60"}])
    store.create_view("prices", {"columns": ["sku", "price"]})
    store.create_view("other_prices", {"columns": ["sku", "price"]})

    proposal = store.propose("price", "Price per month, US dollars")
    try:
        store.merge(proposal.label)
    except GateRefused as refusal:
        print(refusal)

    new_pin = proposal.new_pin
    if new_pin is None:
        raise RuntimeError("expected a separate meaning")
    store.load([{"sku": "lamp", "day": "2026-01-01", new_pin: "5"}])
    for effect in store.affected(new_pin):
        print(effect.view.name, "before:", effect.before, "after:", effect.after)
    store.switch("prices", new_pin)
    print("prices:", store.rows("prices")[1])
    print("other_prices:", store.rows("other_prices")[1])
```

`Store.init(path, schema)` makes a store. Threads can share one: give each thread its own `store.session()`. `create_view`, `edit_view`, `load`, `rows`, `diff`, `decide`, and `log` match the commands. `planner.ask(store, name, request)` does what `malleable ask` does. `model` can be any function that takes `(system, message)` and returns text. Use `Store.init(path, schema, model=...)` or `Store(path, model=...)`, for example with `malleable.llm.from_env()`.

## MCP

`malleable mcp` serves a store to one AI agent on standard input and output. A client configuration looks like this:

```json
{"mcpServers": {"malleable": {"command": "malleable", "args": ["--store", "/path/to/malleable.duckdb", "mcp"]}}}
```

### Many agents on one store

To let several agents share a store, run one server over HTTP:

```bash
malleable --store shop.duckdb mcp --transport streamable-http --host 127.0.0.1 --port 8000
```

Each agent connects to `http://127.0.0.1:8000/mcp`. This one process owns the file. Agents read at the same time, and it makes their changes one at a time. A model call by the gate holds up nobody else.

**Nobody overwrites a change they have not seen.** Each view and each column definition has a version, which `describe_store` shows. To edit, switch, or merge, an agent sends the version it read as `expected_version`. If somebody changed the definition since, the tool answers "Conflict", names both versions, and changes nothing. The agent reads again and retries. A view that was dropped and made again goes on from its last version number, so an old number never fits the new view. To merge a branch, an agent sends the versions that `preview_branch_merge` gave for `main` and for the branch, and a change to either one since is a conflict. In Python, `expected_version` is optional on `edit_view`, `switch`, `drop_view`, and `merge`, and a mismatch raises `ConflictError`.

**An agent can work on a branch.** See [Branches](#branches). The other tools take the branch's name as `branch`.

Know these limits before you share a server:

- It has no login and no TLS. Anyone who can reach the address can use every tool, on every branch. Keep it on `127.0.0.1`, or put it behind a reverse proxy that checks who is asking.
- It is one process on one machine. DuckDB locks the file, so other `malleable` commands cannot open the store while the server runs. To answer an `ask`, stop the server, run `malleable decide`, and start the server again.
- The log names the server's `MALLEABLE_AUTHOR` as the author of every change, not the agent. The names of branches are the only trace of who did what.

### What an agent can do

An agent can read, create, propose, merge, compare, switch, and work on branches. A refusal comes back as a tool error. An agent has no tool to answer an `ask`. An agent that can also run shell commands can run `malleable decide`, so limit its shell if that matters to you.

## Benchmark

`python benchmarks/run.py` makes the data, checks that the view and the hand-written SQL give the same answer, and prints these tables.

Linux x86_64, 8 cores, load 5.1, Python 3.13.5, DuckDB 2.0.1

| Facts | Read a pinned view, ms (median of 15, range) | Same question, plain table, ms | Load, s | `affected`, 20 views, s | `switch`, ms |
| --- | --- | --- | --- | --- | --- |
| 20,000 | 8.7 (8.3 to 9.9) | 2.8 (2.6 to 3.0) | 0.1 | 0.45 | 44 |
| 200,000 | 34.8 (29.9 to 42.1) | 7.6 (7.1 to 11.0) | 0.4 | 0.98 | 93 |
| 1,000,000 | 73.9 (67.4 to 87.9) | 22.1 (20.2 to 24.3) | 1.2 | 2.39 | 205 |

Other views that changed after the switch: 0 of 19, 0 of 19, 0 of 19

| Gate | Changes | merge | new meaning | ask |
| --- | --- | --- | --- | --- |
| fixed rules only | harmless (12) | 2 | 0 | 10 |
| fixed rules only | new meaning (14) | 0 | 6 | 8 |
| Claude Sonnet 5.6 | harmless (12) | 12 | 0 | 0 |
| Claude Sonnet 5.6 | new meaning (14) | 0 | 14 | 0 |

### Rerun the model rows

From the repository folder, install the Anthropic extra and set your API key and the model:

```bash
pip install '.[anthropic]'
export ANTHROPIC_API_KEY=your-key
MALLEABLE_LLM=anthropic:claude-sonnet-5-6 MALLEABLE_LLM_LABEL="Claude Sonnet 5.6" python benchmarks/run.py gate
```

This reruns both the fixed-rule rows and the model rows. This provider may charge for API calls. Any other setting under [Language models](#language-models) also works, such as `local:MODEL`. Leave out `gate` to rerun the whole benchmark with the model. `MALLEABLE_LLM_LABEL` only sets the name printed in the table.

The original model run used Claude Sonnet 5.6 through Claude Code's command line, with tools disabled:

```bash
MALLEABLE_LLM='command:claude -p --model claude-sonnet-5-6 --tools ""' MALLEABLE_LLM_LABEL="Claude Sonnet 5.6" python benchmarks/run.py gate
```

The original wrapper also disabled other Claude Code settings and session persistence, and used the command line's own login instead of an API key. The command above needs Claude Code installed and signed in.

Read the numbers with these limits in mind:

- A pinned view is slower than a plain table. Each read pivots the facts again, and the pivot is most of the time. If a view is read often, copy it into a table.
- The data is made up and regular. The machine was shared with other work. Expect other numbers on yours.
- "0 of 19" follows from the design, because the SQL of a view names its pins. The test suite checks it with random runs of proposals, merges, loads, and switches.
- We wrote the 26 changes and their right answers ourselves, along with the rules and the prompt. We chose these changes; they are not random samples. No change of meaning was merged among these 14. That result does not measure an error rate, and it does not estimate the gate's accuracy on other definitions.
- The model rows are one run through a command-line program, and a model can answer differently the next time. An earlier run, with a slightly looser `coupon-case` rule, called one harmless change a new meaning.

## What it is not

- It is not a database server. One process at a time can open a store, as with any DuckDB file. [The HTTP server](#many-agents-on-one-store) shares that one process between agents, on one machine.
- It is not a warehouse, a pipeline, or a scheduler. It does not collect data, and it does not tell you whether a value is true.
- It is not access control. Anyone who can write the file can change it with plain SQL, and the gate does not see that.
- It is not proof that two definitions mean the same. A model can be wrong, and a proposer can try again with other words after a `new meaning`. The log keeps every attempt. Read a proposal before you run `merge`.
- It is not a way to rename columns, and one view cannot read `price@1` and `price@2` side by side yet.
- It is not stable. The file format can change before version 1.0.

## Development

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e . && pip install --group dev
scripts/check
```

`pip install --group` needs pip 25.1 or newer. `scripts/check` runs lint, types, tests, and a clean install. `python -m scripts.readme --write` refreshes the output blocks of the quickstart.

[CLEAN_ROOM.md](CLEAN_ROOM.md) describes where this code and its data came from.

## License

[Apache License 2.0](LICENSE)
