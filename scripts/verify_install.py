"""Prove a clean install: a new virtual environment, pip install, the README's quickstart, then the MCP server spoken to in raw JSON-RPC.

    python scripts/verify_install.py [FOLDER]      FOLDER keeps the environment; without it a temporary one is used
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def talk(program: Path, folder: Path) -> None:
    server = subprocess.Popen([str(program), "mcp"], cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert server.stdin and server.stdout

    def send(method: str, params: dict | None = None, number: int | None = None) -> dict:
        message = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {}), **({"id": number} if number else {})}
        assert server.stdin and server.stdout
        server.stdin.write(json.dumps(message) + "\n")
        server.stdin.flush()
        if number is None:
            return {}
        print(f"-> {json.dumps(message)}")
        answer: dict = json.loads(server.stdout.readline())
        assert answer["id"] == number and "result" in answer, answer
        return answer["result"]

    hello = send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "verify", "version": "0"}}, 1)
    print(f"<- {json.dumps(hello['serverInfo'])}\n")
    send("notifications/initialized")
    print(f"<- {', '.join(t['name'] for t in send('tools/list', {}, 2)['tools'])}\n")
    read = send("tools/call", {"name": "read_view", "arguments": {"view": "deals"}}, 3)
    print(f"<- {json.dumps(json.loads(read['content'][0]['text']))}\n")
    assert not read.get("isError")
    send("tools/call", {"name": "propose_change", "arguments": {"column": "price", "definition": "Lowest monthly payment, US dollars"}}, 4)
    refused = send("tools/call", {"name": "merge_change", "arguments": {"proposal": "P1", "expected_version": 1}}, 5)
    print(f"<- isError {refused['isError']}: {refused['content'][0]['text']}\n")
    assert refused["isError"] and "Refused by the gate" in refused["content"][0]["text"]
    server.stdin.close()
    assert server.wait(timeout=20) == 0


def verify(folder: Path) -> None:
    env_dir, shop = folder / "venv", folder / "shop"
    venv.create(env_dir, with_pip=True, clear=True)
    programs = env_dir / "bin"
    print(f"$ pip install .   (in a new environment, Python {sys.version.split()[0]})", flush=True)
    subprocess.run([programs / "pip", "install", "--quiet", "--disable-pip-version-check", ROOT], check=True)
    print(subprocess.run([programs / "pip", "list", "--disable-pip-version-check"], check=True, capture_output=True, text=True).stdout, flush=True)
    env = {**os.environ, "PATH": f"{programs}{os.pathsep}{os.environ['PATH']}"}
    subprocess.run([programs / "python", "-m", "scripts.readme"], check=True, cwd=ROOT, env=env)
    print("\nThe MCP server, spoken to directly:\n", flush=True)
    shop.mkdir()
    for args in (["init", "--demo"], ["create", "deals", "demo/views/brand_deals.json"]):
        subprocess.run([programs / "malleable", *args], check=True, cwd=shop)
    talk(programs / "malleable", shop)
    print("Clean install, quickstart and MCP server: all passed")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        verify(Path(sys.argv[1]).resolve())
    else:
        with tempfile.TemporaryDirectory(prefix="malleable-") as made:
            verify(Path(made))
