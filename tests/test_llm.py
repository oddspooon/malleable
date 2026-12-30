"""The real SDKs against a stand-in server on this machine. No key and no outside connection."""
import json
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from malleable import ModelError, llm

ANTHROPIC = {"id": "m", "type": "message", "role": "assistant", "model": "x", "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn", "stop_sequence": None,
             "usage": {"input_tokens": 1, "output_tokens": 1}}
OPENAI = {"id": "r", "object": "response", "created_at": 0, "model": "x", "status": "completed", "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
          "output": [{"id": "m", "type": "message", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "hello", "annotations": []}]}]}
CHAT = {"id": "c", "object": "chat.completion", "created": 0, "model": "x", "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "hello"}}]}


class Providers(unittest.TestCase):
    def setUp(self):
        self.got, self.status, self.answer = [], 200, {}
        test = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                test.got.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                body = json.dumps(test.answer).encode()
                self.send_response(test.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_port}"
        env = mock.patch.dict("os.environ", {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_API_KEY": "none", "OPENAI_BASE_URL": url, "OPENAI_API_KEY": "none", "MALLEABLE_LOCAL_URL": url})
        env.start()
        self.addCleanup(env.stop)

    def test_each_provider_sends_both_parts_and_returns_the_text(self):
        for name, answer, path, model in (("anthropic", ANTHROPIC, "/v1/messages", llm.CLAUDE), ("anthropic:other", ANTHROPIC, "/v1/messages", "other"),
                                          ("openai:some-model", OPENAI, "/responses", "some-model"), ("local:tiny:7b", CHAT, "/chat/completions", "tiny:7b")):
            with self.subTest(name):
                self.answer = answer
                self.assertEqual(llm.from_name(name)("the rules", "the question"), "hello")
                sent_to, body = self.got.pop()
                self.assertEqual((sent_to, body["model"]), (path, model))
                self.assertIn("the rules", json.dumps(body))
                self.assertIn("the question", json.dumps(body))

    def test_a_failed_call_is_a_model_error(self):
        self.status, self.answer = 400, {"error": {"message": "no such model"}}
        for name in ("anthropic", "openai:x", "local:x"):
            with self.subTest(name), self.assertRaisesRegex(ModelError, "no such model"):
                llm.from_name(name)("s", "m")

    def test_a_reply_that_was_cut_off_is_a_model_error(self):
        for name, answer in (("anthropic", {**ANTHROPIC, "stop_reason": "max_tokens"}), ("openai:x", {**OPENAI, "status": "incomplete"})):
            self.answer = answer
            with self.subTest(name), self.assertRaises(ModelError):
                llm.from_name(name)("s", "m")

    def test_a_command_reads_the_prompt_and_prints_the_reply(self):
        self.assertEqual(llm.from_name(f"command:{sys.executable} -c 'print(input())'")("the rules", "the question").strip(), "the rules")
        for line in (f"{sys.executable} -c 'exit(3)'", "no-such-program-here"):
            with self.subTest(line), self.assertRaises(ModelError) as e:
                llm.from_name("command:" + line + " --key secret")("s", "m")
            self.assertNotIn("secret", str(e.exception))

    def test_no_model_unless_one_is_named(self):
        with mock.patch.dict("os.environ", {"MALLEABLE_LLM": ""}):
            self.assertIsNone(llm.from_env())
        for name in ("gpt", "openai", "local:", "command:", "command:echo 'open"):
            with self.subTest(name), self.assertRaises(ModelError):
                llm.from_name(name)

    def test_a_missing_extra_is_installed_from_source(self):
        for name in ("anthropic", "openai"):
            with self.subTest(name), mock.patch("builtins.__import__", side_effect=ImportError(name)), self.assertRaises(ModelError) as e:
                llm.package(name)
            self.assertIn(f"pip install '.[{name}]'", str(e.exception))
            self.assertNotIn(f"malleable[{name}]", str(e.exception))
