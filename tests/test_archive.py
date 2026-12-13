"""Integration tests always replace the archive root with an empty temporary directory."""
import base64
import hashlib
import http.client
import io
import json
import os
import tempfile
import threading
import unittest
import urllib.parse
import zipfile
from pathlib import Path
from unittest.mock import patch

import backup_server as server
from backup_history import Archive
from backup_search import BackupSearch


SCOPE = {"account": "demo@example.org", "workspace": "personal"}


def conversation(cid="chat-1", text="红豆蛋糕", title="测试 #1", version=10):
    def node(role, value, parent):
        return {"parent": parent, "message": {"author": {"role": role}, "content": {"parts": [value]}}}

    original = {"conversation_id": cid, "current_node": "a", "mapping": {
        "u": node("user", "早饭", None), "a": node("assistant", text, "u"),
        "b": node("assistant", "仅在另一个分支", "u")
    }, "large": 9007199254740993}
    return {"id": cid, "title": title, "updatedAt": "2026-12-01T12:00:00Z", "remoteUpdateTime": version,
            "messages": [{"role": "user", "content": "早饭"}, {"role": "assistant", "content": text}],
            "rawConversation": json.dumps(original, ensure_ascii=False, indent=2) + "\n"}


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        paths = {key: self.root / path.relative_to(server.BACKUP_DIR)
                 for key, path in vars(server).items()
                 if isinstance(path, Path) and (key.startswith("LEGACY_") or key in ("ROOT_INDEX_HTML", "SPACES_JSON"))}
        env = patch.dict(os.environ, {"CGPT_EMBED_MODEL": ""})
        env.start()
        self.addCleanup(env.stop)
        fake = patch.multiple(server, BACKUP_DIR=self.root, SEARCH_ENGINE=BackupSearch(self.root), **paths)
        fake.start()
        self.addCleanup(fake.stop)
        self.space = server.resolve_space(SCOPE, create=True)
        self.archive = Archive(self.space.root, "chat-1")

    def save(self, body, space=None):
        return server.commit_conversation(space or self.space, dict(body), body["id"])

    def test_exact_raw_and_snapshot_after_rename(self):
        before = conversation()
        first = self.save(before)
        self.assertEqual(self.archive.raw.read_bytes(), before["rawConversation"].encode())
        self.assertIn("仅在另一个分支", self.archive.branches.read_text(encoding="utf-8"))
        self.assertNotIn("rawConversation", next(self.space.json_dir.glob("*.json")).read_text(encoding="utf-8"))
        self.assertTrue(self.save(before)["unchanged"])
        self.assertFalse(self.archive.history.exists())
        self.assertFalse(self.save(conversation(version=9))["written"])
        self.assertFalse(self.save(dict(before, expectedWriteRevision="old"))["written"])
        after = conversation(text="新内容", title="改了标题", version=20)
        self.save(after)
        self.assertFalse((self.space.json_dir / (first["baseName"] + ".json")).exists())
        self.assertEqual(self.archive.raw.read_text(encoding="utf-8"), after["rawConversation"])
        self.assertEqual(next(self.archive.history.glob("*/raw.json")).read_text(encoding="utf-8"),
                         before["rawConversation"])
        self.assertIn("红豆蛋糕", next(self.archive.history.glob("*/index.html")).read_text(encoding="utf-8"))
        for label in ("全部分支", "历史版本", "原始 JSON"):
            self.assertIn(label, self.space.index_html.read_text(encoding="utf-8"))
        server.rerender_all_existing(self.space)
        self.assertEqual(len(list(self.archive.history.glob("*/conversation.json"))), 1)
        self.assertEqual(self.archive.raw.read_text(encoding="utf-8"), after["rawConversation"])

    def test_raw_only_changes_and_old_client(self):
        old = conversation()
        old.pop("rawConversation")
        self.save(old)
        self.assertFalse(self.archive.raw.exists())
        self.save(conversation())
        self.assertTrue(self.archive.raw.exists())
        self.assertFalse(list(self.archive.history.glob("*/raw.json")))
        same_visible = conversation()
        same_visible["rawConversation"] = same_visible["rawConversation"].replace("仅在另一个分支", "新的备选")
        self.assertTrue(self.save(same_visible)["written"])
        self.assertIn("新的备选", self.archive.branches.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.archive.history.glob("*/raw.json"))), 1)

    def test_invalid_raw_and_write_errors_preserve_both_views(self):
        self.save(conversation())
        current = next(self.space.json_dir.glob("*.json"))
        original = {p: p.read_bytes() for p in (current, self.archive.raw, self.archive.branches, self.space.index_json)}
        with self.assertRaises(ValueError):
            self.save(dict(conversation(), rawConversation=conversation("other")["rawConversation"]))
        for method in ("write_exports", "save_index"):
            with patch.object(server, method, side_effect=OSError("disk full")):
                with self.assertRaisesRegex(OSError, "disk full"):
                    self.save(conversation(text="替换内容", version=20))
            for path, content in original.items():
                self.assertEqual(path.read_bytes(), content)
            self.assertFalse(list(self.archive.history.glob("*/conversation.json")))
        self.assertTrue(self.save(conversation(text="替换内容", version=20))["written"])
        self.assertEqual(len(list(self.archive.history.glob("*/conversation.json"))), 1)

    def test_legacy_merge_preserves_conflicting_files(self):
        old = server.legacy_space()
        self.save(conversation(text="根目录的旧文章"), old)
        # Simulate another pre-existing database, independent of the pending legacy root.
        with patch.object(server, "has_legacy_root", return_value=False):
            self.save(conversation(text="空间中的当前记录"))
        self.assertTrue(server.try_claim_legacy_root(self.space, ["chat-1"])["migrated"])
        self.assertIn("空间中的当前记录", self.archive.raw.read_text(encoding="utf-8"))
        conflicts = self.space.root / "migration-conflicts"
        self.assertIn("根目录的旧文章", next(conflicts.glob("*/raw/*.json")).read_text(encoding="utf-8"))

    def test_migration_includes_snapshots_and_historical_assets(self):
        first = conversation()
        first["branchAssets"] = [{"keyId": "abc", "filename": "memo_abc.txt"}]
        server.backup_assets.store_asset(self.space, {"filename": "memo_abc.txt", "base64": "YWJj", "keyId": "abc"})
        self.save(first)
        self.save(conversation(text="修改版", version=12))
        dst = server.resolve_space(dict(SCOPE, workspace="team1"), create=True)
        result = server.reclaim_conversations_from_sibling_spaces(dst, ["chat-1"])
        self.assertEqual(result["moved"], 1)
        moved = Archive(dst.root, "chat-1")
        self.assertFalse(self.archive.raw.exists())
        self.assertTrue(moved.raw.is_file() and moved.branches.is_file() and moved.history.is_dir())
        self.assertEqual((dst.assets_dir / "memo_abc.txt").read_bytes(), b"abc")
        self.assertIn("abc", json.loads((dst.root / "asset-integrity.json").read_bytes())["files"])

    def test_http_upload_search_recheck_and_portable_zip(self):
        httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.BackupHandler)
        th = threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        th.start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

        def request(route, body=None, code=200):
            c = http.client.HTTPConnection(*httpd.server_address, timeout=5)
            try:
                if body is None:
                    c.request("GET", route)
                else:
                    c.request("POST", route, json.dumps(dict(body, scope=SCOPE)), {"Content-Type": "application/json"})
                r = c.getresponse()
                raw = r.read()
                self.assertEqual(code, r.status, raw[:200])
                if route == "/search":
                    self.assertIsNone(r.getheader("Access-Control-Allow-Origin"))
                return json.loads(raw) if r.getheader("Content-Type").startswith("application/json") else raw
            finally:
                c.close()

        data = conversation()
        data["branchAssets"] = [{"keyId": "abc", "filename": "__ASSET__abc__"}]
        request("/conversation", data)
        request("/asset-failures", {"failures": [{"keyId": "abc", "conversationId": data["id"], "code": "timeout"}]})
        self.assertEqual(request("/verify-assets", {})["issues"], 1)
        payload = {"keyId": "abc", "filename": "memo_abc.txt", "base64": base64.b64encode(b"abc").decode(),
                   "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()}
        request("/asset", dict(payload, size=2), 400)
        request("/asset", payload)
        request("/rerender", {"conversationIds": [data["id"]]})
        self.assertEqual(request("/verify-assets", {})["issues"], 0)
        self.assertTrue(request("/status?account=demo%40example.org&workspace=personal")["rawArchive"])
        self.assertIn(b"<form", request("/search"))
        spaces = request("/search", {"action": "spaces"})["spaces"]
        self.assertEqual(len(spaces), 1)
        results = request("/search", {"action": "query", "query": "蛋糕"})["results"]
        self.assertEqual(results[0]["id"], "chat-1")
        self.assertFalse(request("/search", {"action": "query", "query": "仅在另一个分支"})["results"])
        read = {"action": "read", "id": "chat-1", "scopeKey": spaces[0]["scopeKey"]}
        self.assertIn("红豆蛋糕", request("/search", read)["text"])
        request("/search", dict(read, scopeKey="other"), 400)
        # /view/ serves styled HTML & assets same-origin only, blocking dotfiles & traversal
        html_path = results[0]["htmlPath"]
        conn = http.client.HTTPConnection(*httpd.server_address, timeout=5)
        conn.request("GET", "/view/" + urllib.parse.quote(html_path, safe="/"))
        vr = conn.getresponse()
        vbody = vr.read()
        self.assertEqual(vr.status, 200)
        self.assertIsNone(vr.getheader("Access-Control-Allow-Origin"))
        self.assertIn(b"chat-container", vbody)
        conn.request("GET", "/view/" + self.space.rel_dir + "/assets/memo_abc.txt")
        ar = conn.getresponse()
        self.assertEqual(ar.status, 200)
        self.assertIn("sandbox", ar.getheader("Content-Security-Policy") or "")
        self.assertEqual(ar.read(), b"abc")
        for blocked in ("/view/../backup_server.py", "/view/" + self.space.rel_dir + "/.index.json"):
            conn.request("GET", blocked)
            br = conn.getresponse()
            br.read()
            self.assertIn(br.status, (400, 403, 404))
        conn.close()
        request("/conversation", conversation(text="新版", version=11))
        with zipfile.ZipFile(io.BytesIO(request("/export-zip?all=1"))) as z:
            for suffix in ("raw/chat-1.json", "branches/chat-1.html", "asset-integrity.json", "附件校验报告.md",
                           ".scope.json", ".index.json", "history/chat-1/index.html"):
                self.assertIn(self.space.rel_dir + "/" + suffix, z.namelist())
        self.archive.raw.unlink()
        state = request("/status?account=demo%40example.org&workspace=personal&checkRaw=1")
        self.assertFalse(state["conversations"]["chat-1"]["hasRaw"])


if __name__ == "__main__":
    unittest.main()
