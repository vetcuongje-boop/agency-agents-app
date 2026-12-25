#!/usr/bin/env python3
"""Self-test for agency_agents_server.py (stdlib only).

    python3 tools/ios/python-agent/selftest.py
"""

import importlib.util
import json
import pathlib
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
REPO = HERE.parents[2]
spec = importlib.util.spec_from_file_location("aas", HERE / "agency_agents_server.py")
aas = importlib.util.module_from_spec(spec)
spec.loader.exec_module(aas)

CORPUS_DIR = REPO / "src-tauri" / "resources" / "corpus-baseline"


class FrontmatterRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = aas.Corpus(CORPUS_DIR)
        cls.agent = cls.corpus.agents["engineering-frontend-developer"]
        cls.raw = cls.agent["raw"]

    def test_corpus_loads(self):
        self.assertGreater(len(self.corpus.agents), 200)
        self.assertEqual(self.agent["name"], "Frontend Developer")
        self.assertEqual(self.agent["category"], "engineering")
        self.assertTrue(self.agent["body"].lstrip().startswith("# Frontend Developer"))

    def test_slugify(self):
        self.assertEqual(aas.slugify("Frontend Developer"), "frontend-developer")
        self.assertEqual(aas.slugify("AI/ML Engineer"), "ai-ml-engineer")
        self.assertEqual(aas.slugify("  --Weird__ Name-- "), "weird-name")

    def test_identity_render_is_raw(self):
        self.assertEqual(aas.render_agent(self.agent, self.raw, "claude-code"), self.raw)

    def test_codex_render(self):
        out = aas.render_agent(self.agent, self.raw, "codex")
        self.assertTrue(out.startswith('name = "Frontend Developer"\n'))
        self.assertIn("developer_instructions = ", out)

    def test_cursor_and_skill_render(self):
        cur = aas.render_agent(self.agent, self.raw, "cursor")
        self.assertIn('globs: ""', cur)
        self.assertIn("alwaysApply: false", cur)
        skill = aas.render_agent(self.agent, self.raw, "osaurus")
        self.assertIn("name: 'agency-frontend-developer'", skill)

    def test_opencode_color(self):
        out = aas.render_agent(self.agent, self.raw, "opencode")
        self.assertIn("color: '#00FFFF'", out)  # source color: cyan

    def test_unsupported_tool_raises(self):
        with self.assertRaises(ValueError):
            aas.render_agent(self.agent, self.raw, "aider")


class ExecutorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def test_write_read_list(self):
        ex = aas.ToolExecutor([self.root], allow_shell=False)
        result, ok = ex.execute({"name": "write_file", "arguments": {"path": "sub/note.txt", "content": "hello"}})
        self.assertTrue(ok, result)
        self.assertEqual((self.root / "sub" / "note.txt").read_text(), "hello")
        result, ok = ex.execute({"name": "read_file", "arguments": {"path": "sub/note.txt"}})
        self.assertTrue(ok)
        self.assertEqual(result, "hello")
        result, ok = ex.execute({"name": "list_files", "arguments": {"path": "sub"}})
        self.assertTrue(ok)
        self.assertIn("note.txt", result)

    def test_escape_blocked(self):
        ex = aas.ToolExecutor([self.root], allow_shell=False)
        result, ok = ex.execute({"name": "write_file", "arguments": {"path": "../evil.txt", "content": "x"}})
        self.assertFalse(ok)
        self.assertFalse((self.root.parent / "evil.txt").exists())

    def test_run_command_gate(self):
        ex = aas.ToolExecutor([self.root], allow_shell=False)
        result, ok = ex.execute({"name": "run_command", "arguments": {"program": "ls"}})
        self.assertFalse(ok)
        self.assertIn("not available", result)

    def test_loop_with_mock_provider(self):
        ex = aas.ToolExecutor([self.root], allow_shell=False)
        turns = iter([
            {"text": "", "tool_calls": [{"id": "c1", "name": "write_file",
                                          "arguments": {"path": "a.txt", "content": "by agent"}}]},
            {"text": "done", "tool_calls": []},
        ])
        reply, trace = aas.run_agent_loop(lambda w, s: next(turns), ex, "sys", [], "go")
        self.assertEqual(reply, "done")
        self.assertEqual(len(trace), 1)
        self.assertTrue(trace[0]["ok"])
        self.assertEqual((self.root / "a.txt").read_text(), "by agent")


class HttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data = pathlib.Path(cls.tmp.name) / "data"
        cls.home = pathlib.Path(cls.tmp.name) / "home"
        cls.home.mkdir(parents=True)
        aas.Handler.app = aas.App(CORPUS_DIR, cls.data, home_override=str(cls.home))
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), aas.Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_health_and_corpus(self):
        status, body = self.call("GET", "/health")
        self.assertEqual(status, 200)
        self.assertGreater(body["agents"], 200)
        status, body = self.call("GET", "/api/corpus/engineering-frontend-developer")
        self.assertEqual(status, 200)
        self.assertEqual(body["name"], "Frontend Developer")
        self.assertIn("Frontend Developer", body["body"])

    def test_install_claude_code(self):
        status, body = self.call("POST", "/api/install",
                                 {"slug": "engineering-frontend-developer", "tool": "claude-code"})
        self.assertEqual(status, 200, body)
        dest = pathlib.Path(body["dests"][0])
        self.assertTrue(dest.is_file())
        self.assertEqual(dest.suffix, ".md")
        status, installs = self.call("GET", "/api/installs")
        self.assertEqual(status, 200)
        states = {r["slug"]: r["state"] for r in installs}
        self.assertEqual(states.get("engineering-frontend-developer"), "current")

    def test_agent_local_stub_errors_loudly(self):
        status, session = self.call("POST", "/api/agent/sessions",
                                    {"slug": "engineering-frontend-developer", "provider": "localLlama"})
        self.assertEqual(status, 201, session)
        status, body = self.call("POST", f"/api/agent/sessions/{session['id']}/send",
                                 {"message": "hello"})
        self.assertGreaterEqual(status, 400)
        self.assertIn("llama", body["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
