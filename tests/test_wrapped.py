"""Tests for wrapped.py: security properties first, then parsing on a synthetic log.

    python -m unittest discover -s tests -v      (from the skill folder)
"""
import ast
import json
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "..", "wrapped.py")
sys.path.insert(0, os.path.join(HERE, ".."))
import wrapped  # noqa: E402

NETWORK = {"socket", "urllib", "http", "requests", "httpx", "ftplib", "smtplib", "telnetlib", "ssl",
           "asyncio", "webbrowser", "subprocess", "xmlrpc", "aiohttp"}


def line(**kw):
    return json.dumps(kw) + "\n"


class Security(unittest.TestCase):
    def test_no_network_or_process_imports(self):
        with open(SRC, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertFalse(names & NETWORK, f"network/process modules imported: {names & NETWORK}")

    def test_html_has_no_external_resources(self):
        self.assertNotRegex(wrapped.HTML, r"(src|href)\s*=\s*[\"']https?://")
        self.assertNotIn("fetch(", wrapped.HTML)
        self.assertNotIn("XMLHttpRequest", wrapped.HTML)

    def test_scrub_hides_tokens(self):
        self.assertNotIn("abcdef", wrapped.scrub("key sk-ant-abcdefghijklmnop end"))
        self.assertEqual(wrapped.scrub("Atlas"), "Atlas")


class Parsing(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.path = os.path.join(self.dir, "s.jsonl")
        ts = "2026-11-03T21:%02d:00.000Z"
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(line(type="custom-title", customTitle="Secret project", sessionId="x"))
            f.write(line(type="user", timestamp=ts % 0, cwd="C:\\Users\\a\\Atlas",
                         message={"role": "user", "content": "please build the thing, my password is hunter2"}))
            f.write(line(type="assistant", timestamp=ts % 1, message={
                "id": "m1", "model": "claude-opus-5-5",
                "usage": {"input_tokens": 10, "output_tokens": 1000, "cache_read_input_tokens": 5000,
                          "cache_creation": {"ephemeral_1h_input_tokens": 200, "ephemeral_5m_input_tokens": 0}},
                "content": [{"type": "text", "text": "You're absolutely right."},
                            {"type": "tool_use", "name": "Write",
                             "input": {"file_path": "C:\\x\\app.py", "content": "a\nb\nc"}},
                            {"type": "tool_use", "name": "Bash", "input": {"command": "git commit -m x && pytest"}}]}))
            # same message id again (split content block): usage must not double
            f.write(line(type="assistant", timestamp=ts % 1, message={
                "id": "m1", "model": "claude-opus-5-5", "usage": {"output_tokens": 1000},
                "content": [{"type": "tool_use", "name": "mcp__homeassistant__HassTurnOn", "input": {}}]}))
            f.write(line(type="user", timestamp=ts % 2, message={"content": [
                {"type": "tool_result", "is_error": True, "content": "The user doesn't want to proceed"}]}))
            f.write(line(type="user", timestamp=ts % 5, message={"content": "[Request interrupted by user]"}))
            # from another session and from a schedule: not typed by the user
            f.write(line(type="user", timestamp=ts % 6, origin={"kind": "peer", "from": "x"},
                         message={"content": "do the other thing"}))
            f.write(line(type="user", timestamp=ts % 6, promptSource="system", message={"content": "tick"}))
            # typed on the phone, in Danish, with a swear and a thanks
            f.write(line(type="user", timestamp=ts % 7, clientPlatform="ios", origin={"kind": "human"},
                         message={"content": "fuck det virker ikke, tak"}))
            f.write(line(type="system", subtype="compact_boundary", timestamp=ts % 8))

    def test_parse_counts(self):
        _, d = wrapped.parse_file((self.path, False))
        self.assertEqual(d["prompts"], 2)
        self.assertEqual(d["auto_prompts"], {"peer": 1, "system": 1})
        self.assertEqual(d["platform"]["phone"], 1)
        self.assertEqual(d["lang"]["Danish"], 1)
        self.assertEqual((d["swears"], d["polite"], d["compactions"]), (1, 2, 1))
        self.assertEqual(d["longest_auto"], 3)
        self.assertNotIn("virker", json.dumps(d, default=list))
        self.assertEqual(d["interrupts"], 1)
        self.assertEqual(d["rejections"], 1)
        self.assertEqual(d["tools"]["Write"], 1)
        self.assertEqual(d["mcp"]["homeassistant"], 1)
        self.assertEqual(d["commits"], 1)
        self.assertEqual(d["tests"], 1)
        self.assertEqual(d["lines_written"], 3)
        self.assertEqual(d["absolutely_right"], 1)
        self.assertEqual(d["models"]["claude-opus-5-5"][1], 1000)   # deduped by message id
        self.assertEqual(len(d["minutes"]), 9)                     # 21:00-21:08 gap-filled

    def test_no_prompt_text_stored(self):
        _, d = wrapped.parse_file((self.path, False))
        blob = json.dumps(d, default=list)
        self.assertNotIn("hunter2", blob)
        self.assertNotIn("build the thing", blob)

    def test_share_mode_hides_names(self):
        _, d = wrapped.parse_file((self.path, False))
        d["k"] = "x"
        s = wrapped.aggregate({self.path: d}, "2026", share=True)
        blob = json.dumps(s)
        for secret in ("Secret project", "Atlas", "app.py"):
            self.assertNotIn(secret, blob)
        s2 = wrapped.aggregate({self.path: d}, "2026", share=False)
        self.assertIn("Atlas", json.dumps(s2))

    def test_cost_uses_cache_prices(self):
        _, d = wrapped.parse_file((self.path, False))
        s = wrapped.aggregate({self.path: d}, "2026", share=False)
        # opus-5-5: 10*4 + 1000*20 + 5000*0.20 + 200*4*2 = 22640 per million
        self.assertAlmostEqual(s["cost"], 0.02, places=2)

    def test_device_pack_round_trip(self):
        _, d = wrapped.parse_file((self.path, False))
        d["k"] = "x"
        pack = os.path.join(self.dir, "laptop.json")
        wrapped.export_pack({self.path: d}, "Laptop", pack)
        with open(pack, encoding="utf-8") as f:
            raw = f.read()
        self.assertNotIn("C:\\\\Users", raw)            # no paths leave the machine
        self.assertNotIn("hunter2", raw)
        dev, extra = wrapped.load_pack(pack)
        self.assertEqual(dev, "Laptop")
        e = next(iter(extra.values()))
        self.assertEqual(e["minutes"], d["minutes"])
        merged = {"local": dict(d, minutes=[m + 10_000 for m in d["minutes"]])}
        merged.update(extra)
        s = wrapped.aggregate(merged, "2026", share=False)
        self.assertEqual(s["sessions"], 2)
        self.assertEqual(sorted(x[0] for x in s["devices"]), sorted(["Laptop", wrapped.this_device()]))
        self.assertIn("Atlas", json.dumps(s["top_projects"]))
        per = {r["device"]: r for r in s["per_device"]}
        self.assertEqual(set(per), {"Laptop", wrapped.this_device()})
        self.assertEqual(per["Laptop"]["sessions"] + per[wrapped.this_device()]["sessions"], s["sessions"])
        s3 = wrapped.aggregate(merged, "2026", share=True)
        self.assertNotIn("Atlas", json.dumps(s3))


class Demo(unittest.TestCase):
    def test_demo_logs_build_a_wrapped(self):
        root = tempfile.mkdtemp()
        logs = os.path.join(root, "logs")
        wrapped.make_demo_logs(logs, "2026")
        files = wrapped.collect(root, 2, quiet=True, root=logs)
        s = wrapped.aggregate(files, "2026", share=False)
        self.assertEqual(s["sessions"], 150)
        self.assertGreater(s["subagent_runs"], 0)
        self.assertGreater(s["cost"], 0)
        html_path = os.path.join(root, "w.html")
        wrapped.write_html(s, html_path)
        with open(html_path, encoding="utf-8") as f:
            self.assertIn("shop-backend", f.read())
        self.assertNotIn("shop-backend", json.dumps(wrapped.aggregate(files, "2026", share=True)))


if __name__ == "__main__":
    unittest.main()
