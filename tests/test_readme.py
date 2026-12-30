"""The README's quickstart and Python example do what the README says."""
import os
import re
import subprocess
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path

from scripts.readme import ROOT, TIME, compare


class Readme(unittest.TestCase):
    def test_the_quickstart_does_what_it_says(self):
        steps = compare((ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertGreater(len(steps), 5)
        for commands, said, printed in steps:
            with self.subTest(commands):
                self.assertEqual(TIME.sub("TIME", printed), TIME.sub("TIME", said))

    def test_the_python_example_runs_as_written_in_an_empty_folder(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        section = readme.split("\n## Python\n", 1)[1].split("\n## ", 1)[0]
        blocks = re.findall(r"```python\n(.*?)```", section, re.S)
        self.assertEqual(len(blocks), 1)
        env = {**os.environ, "MALLEABLE_LLM": ""}
        with tempfile.TemporaryDirectory(prefix="malleable-") as folder:
            path = Path(folder) / "example.py"
            path.write_text(blocks[0], encoding="utf-8")
            for _ in range(2):  # also runs a second time beside nothing it left behind
                done = subprocess.run([sys.executable, str(path)], cwd=folder, env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertIn("prices: [('lamp', 5.0)]", done.stdout)
                self.assertIn("other_prices: [('lamp', 60.0)]", done.stdout)

    def test_the_package_is_marked_as_typed(self):
        spec = find_spec("malleable")
        self.assertIsNotNone(spec)
        assert spec is not None and spec.origin is not None
        self.assertTrue(Path(spec.origin).with_name("py.typed").is_file())

    def test_the_clean_room_audit_names_no_internal_files(self):
        text = (ROOT / "CLEAN_ROOM.md").read_text(encoding="utf-8").lower()
        for name in ("child" + "db", "ss" + "db"):
            self.assertNotIn(name, text)
