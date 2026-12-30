"""Run the README's quickstart. Each ```bash block is run line by line, and the ```text block after it is what it prints.

    python -m scripts.readme           compare
    python -m scripts.readme --write   put what it prints now into the README
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEP = re.compile(r"```bash\n(.*?)```\n(?:\n```text\n(.*?)```\n)?", re.S)
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00")


def quickstart(readme: str) -> tuple[str, str, str]:
    """The README before, in and after the part that is run."""
    start, end = readme.index("### 1."), readme.index("### Without the demo")
    return readme[:start], readme[start:end], readme[end:]


def run(commands: str, folder: str) -> str:
    env = {**os.environ, "MALLEABLE_AUTHOR": "you", "MALLEABLE_LLM": "", "MALLEABLE_STORE": "malleable.duckdb"}
    return subprocess.run(["bash"], input=commands, cwd=folder, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120).stdout


def compare(readme: str) -> list[tuple[str, str, str]]:
    """(commands, what the README says they print, what they print) for each step, in a new folder."""
    with tempfile.TemporaryDirectory(prefix="malleable-") as folder:
        return [(m[1], m[2] or "", run(m[1], folder)) for m in STEP.finditer(quickstart(readme)[1])]


def main() -> int:
    path = ROOT / "README.md"
    before, middle, after = quickstart(path.read_text(encoding="utf-8"))
    steps = compare(before + middle + after)
    if sys.argv[1:] == ["--write"]:
        printed = iter(out for _, _, out in steps)
        middle = STEP.sub(lambda m: f"```bash\n{m[1]}```\n\n```text\n{next(printed)}```\n", middle)
        path.write_text(before + middle + after, encoding="utf-8")
        return 0
    wrong = [s for s in steps if TIME.sub("TIME", s[1]) != TIME.sub("TIME", s[2])]
    for commands, _, out in steps:
        print(f"$ {commands.rstrip().replace(chr(10), chr(10) + '$ ')}\n{out}")
    for commands, said, _ in wrong:
        print(f"NOT WHAT THE README SAYS\n{commands}{said}", file=sys.stderr)
    print(f"{len(steps)} steps, {len(wrong)} differ from the README")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
