import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from backup_mcp import MCP, MODERN, PREFIX
from backup_search import BackupSearch


def request(number, method, **params):
    return {"jsonrpc": "2.0", "id": number, "method": method, "params": params}


class MCPTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, message in (("personal", "猫咪和多肉"), ("team", "团队机密")):
            folder = self.root / "alice" / name / "json"
            folder.mkdir(parents=True)
            (folder / "one.json").write_text(json.dumps({
                "id": "cid", "messages": [{"role": "user", "content": message}]
            }), encoding="utf-8")
        self.server = MCP(BackupSearch(self.root, allowed_scope="alice::personal"))

    def test_modern_stateless(self):
        meta = {PREFIX + "protocolVersion": MODERN, PREFIX + "clientCapabilities": {}}
        discovery = self.server.handle(request(1, "server/discover", _meta=meta))["result"]
        self.assertIn(MODERN, discovery["supportedVersions"])
        self.assertIn("tools", discovery["capabilities"])
        self.assertEqual("complete", discovery["resultType"])
        self.assertIn(PREFIX + "serverInfo", discovery["_meta"])
        result = self.server.handle(request(2, "tools/call", _meta=meta, name="search",
                                            arguments={"query": "猫咪"}))["result"]
        self.assertEqual("complete", result["resultType"])
        self.assertIn("猫咪", result["content"][0]["text"])
        meta[PREFIX + "protocolVersion"] = "2099-01-01"
        error = self.server.handle(request(3, "tools/list", _meta=meta))["error"]
        self.assertEqual(-32022, error["code"])
        self.assertIn(MODERN, error["data"]["supported"])
        self.assertEqual(-32602, self.server.handle(request(4, "server/discover"))["error"]["code"])

    def test_no_unrestricted_tools_or_paths(self):
        self.server.handle(request(1, "initialize", protocolVersion="2025-11-25"))
        for name, args in (("write", {}), ("list_spaces", {"path": "/"}), ("search", {}),
                           ("search", {"query": "hello", "scope": None})):
            error = self.server.handle(request(2, "tools/call", name=name, arguments=args))["error"]
            self.assertEqual(-32602, error["code"])
        for args in ({"scope": "alice::team", "id": "cid"},
                     {"scope": "alice::personal", "id": "../team/json/one.json"},
                     {"scope": "alice::personal", "id": "cid", "limit": 1000000}):
            result = self.server.handle(request(3, "tools/call", name="read_conversation",
                                                arguments=args))["result"]
            self.assertTrue(result["isError"])
            self.assertNotIn("团队机密", str(result))

    def test_stdio_handshake_and_scope(self):
        script = Path(__file__).resolve().parents[1] / "backup_mcp.py"
        messages = [
            request(1, "initialize", protocolVersion="2025-06-18", capabilities={},
                    clientInfo={"name": "test", "version": "1"}),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request(2, "tools/list"),
            request(3, "tools/call", name="list_spaces"),
            request(4, "tools/call", name="search", arguments={"query": "cat", "mode": "semantic"}),
            request(5, "tools/call", name="read_conversation",
                    arguments={"id": "cid", "scope": "alice::personal"}),
        ]
        process = subprocess.run(
            [sys.executable, "-B", str(script), "--root", str(self.root), "--scope", "alice::personal"],
            input="bad json\n" + "\n".join(map(json.dumps, messages)) + "\n",
            encoding="utf-8", capture_output=True, timeout=10, check=True,
            env={**os.environ, "CGPT_EMBED_MODEL": ""},
        )
        rows = [json.loads(line) for line in process.stdout.splitlines()]
        self.assertEqual(-32700, rows[0]["error"]["code"])
        self.assertEqual([1, 2, 3, 4, 5], [r["id"] for r in rows[1:]])
        init, tools, spaces, search, read = [r["result"] for r in rows[1:]]
        self.assertEqual("2025-06-18", init["protocolVersion"])
        self.assertEqual({"list_spaces", "search", "read_conversation"},
                         {t["name"] for t in tools["tools"]})
        self.assertTrue(all(t["annotations"]["readOnlyHint"] for t in tools["tools"]))
        self.assertNotIn("团队机密", process.stdout)
        self.assertNotIn("alice::team", process.stdout)
        self.assertIn("alice::personal", str(spaces))
        self.assertIn("猫咪", str(search))
        self.assertIn("猫咪", str(read))
