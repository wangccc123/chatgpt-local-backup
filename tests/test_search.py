import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import backup_search
from backup_search import BackupSearch


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.fs = tempfile.TemporaryDirectory()
        self.addCleanup(self.fs.cleanup)
        self.root = Path(self.fs.name)
        self.acc = self.root / "alice" / "个人"
        self.other = self.root / "alice" / "团队"
        for ws, key in ((self.acc, "A"), (self.other, "B")):
            (ws / "json").mkdir(parents=True)
            (ws / ".scope.json").write_text(json.dumps({
                "scopeKey": key, "accountLabel": "Alice", "workspaceLabel": ws.name,
                "relDir": "../ignored",
            }), encoding="utf-8")
        env = patch.dict(os.environ, {"CGPT_EMBED_MODEL": ""})
        env.start()
        self.addCleanup(env.stop)
        self.engine = BackupSearch(self.root)

    def add(self, ws, name, text, title="", project=""):
        path = ws / "json" / f"{name}.json"
        path.write_text(json.dumps({
            "id": name, "title": title, "project": project, "raw": "PRIVATE",
            "messages": [{"role": "user", "content": text},
                         {"role": "assistant", "content": "答"},
                         {"role": "tool", "content": "PRIVATE"}],
        }), encoding="utf-8")
        return path

    def test_fulltext_scope_metadata_and_pagination(self):
        self.add(self.acc, "one", "雪人% ABC/Def _1", "假期", "雪乡")
        self.add(self.other, "one", "雪人 仅团队可见")
        self.assertEqual(2, len(self.engine.search("雪人")))
        for q in ("雪", "abc/DEF", "假期", "雪乡", "%", "_1"):
            hit, = self.engine.search(q, scope="A")
            self.assertEqual(hit["accountLabel"], "Alice")
            self.assertEqual(hit["workspaceLabel"], "个人")
            self.assertEqual(hit["htmlPath"], "alice/个人/html/one.html")
            self.assertEqual(hit["id"], "one")
        self.assertFalse(self.engine.search("PRIVATE"))
        first = self.engine.read_conversation("one", "A", limit=4)
        last = self.engine.read_conversation("one", "A", offset=first["nextOffset"])
        self.assertIsNone(last["nextOffset"])
        self.assertEqual(first["text"] + last["text"], "用户：雪人% ABC/Def _1\n\n助手：答")
        self.assertEqual(first["total"], len(first["text"] + last["text"]))
        self.assertNotIn("仅团队", str(first))

    def test_language_and_distributional_matches_without_network(self):
        self.add(self.acc, "vacation", "计划周末出游")
        self.add(self.acc, "seed", "zebra grassland migration")
        self.add(self.acc, "context", "gazelle grassland migration")
        self.add(self.acc, "other", "研究量子方程")
        self.add(self.other, "another", "会议纪要")
        with patch("backup_search.http.client.HTTPConnection", side_effect=AssertionError):
            self.assertFalse(self.engine.search("travel"))
            for q in ("travel", "安排旅行"):
                self.assertEqual("vacation", self.engine.search(q, "semantic")[0]["id"])
            ids = [h["id"] for h in self.engine.search("zebra", "semantic")]
            self.assertEqual(["seed", "context"], ids)
            self.assertFalse(self.engine.search("zebra", "semantic", "B"))

    def test_legacy_and_unsafe_files(self):
        (self.root / "json").mkdir()
        self.add(self.root, "old", "旧版档案")
        raw = self.root / "raw" / "x" / "json"
        raw.mkdir(parents=True)
        target = self.add(raw.parent, "raw", "不应读取")
        (self.acc / "json" / "link.json").symlink_to(target)
        (self.root / "link").symlink_to(raw.parent.parent, target_is_directory=True)
        (self.acc / "json" / "corrupt.json").write_text("{", encoding="utf-8")
        self.assertFalse(self.engine.search("不应读取"))
        self.assertEqual("__legacy__", self.engine.search("旧版")[0]["scopeKey"])
        limited = BackupSearch(self.root, allowed_scope="A")
        self.assertEqual(["A"], [s["scopeKey"] for s in limited.spaces()])
        self.assertFalse(limited.search("旧版"))
        with self.assertRaises(ValueError):
            limited.search("旧版", scope="__legacy__")
        with self.assertRaises(ValueError):
            limited.read_conversation("../../raw", "A")

    def test_incremental_updates(self):
        self.add(self.acc, "one", "原始内容")
        p2 = self.add(self.acc, "two", "存在")
        with patch.object(backup_search, "_document", wraps=backup_search._document) as read:
            self.assertTrue(self.engine.search("原始"))
            self.assertTrue(self.engine.search("存在", "semantic"))
            self.assertEqual(2, read.call_count)
            self.add(self.acc, "one", "修改后的新内容")
            p2.unlink()
            self.assertFalse(self.engine.search("存在"))
            self.assertFalse(self.engine.search("原始"))
            self.assertTrue(self.engine.search("新内容"))
            self.assertEqual(3, read.call_count)

    def test_project_layout_refreshes_without_reloading_documents(self):
        self.add(self.acc, "one", "月球计划", project="探月")
        self.add(self.acc, "two", "普通会话")
        html = self.acc / "html"
        html.mkdir()
        flat = html / "one.html"
        flat.touch()
        index = self.acc / ".index.json"
        prefix = "alice/个人/html/"
        with patch.object(backup_search, "_document", wraps=backup_search._document) as read:
            self.assertEqual(prefix + "one.html", self.engine.search("月球")[0]["htmlPath"])
            for folder in ("探月_1234", "科研_1234"):
                (html / folder).mkdir()
                page = html / folder / "one.html"
                flat.rename(page)
                index.write_text(json.dumps({"one": {"baseName": "one", "projectId": "1234",
                                                      "htmlFolder": folder}}), encoding="utf-8")
                wanted = prefix + folder + "/one.html"
                self.assertEqual(wanted, self.engine.search("月球")[0]["htmlPath"])
                self.assertEqual(wanted, self.engine.read_conversation("one", "A")["htmlPath"])
                flat = page
            self.assertEqual(prefix + "two.html", self.engine.search("普通")[0]["htmlPath"])
            index.unlink()
            self.assertEqual(wanted, self.engine.search("月球")[0]["htmlPath"])
            self.assertEqual(2, read.call_count)

    def test_project_layout_rejects_unsafe_paths_and_symlinks(self):
        self.add(self.acc, "one", "火星计划", project="试验")
        html = self.acc / "html"
        html.mkdir()
        index = self.acc / ".index.json"
        other = self.other / "html"
        other.mkdir()
        (other / "one.html").touch()
        (html / "linked").symlink_to(other, target_is_directory=True)
        (html / "project").mkdir()
        (html / "project" / "one.html").symlink_to(other / "one.html")
        for folder in ("..", "../其他", "a/b", r"a\b", "/tmp", "linked", "project", 1, None):
            index.write_text(json.dumps({"one": {"baseName": "one", "htmlFolder": folder}}),
                             encoding="utf-8")
            hit, = self.engine.search("火星")
            self.assertEqual("alice/个人/html/one.html", hit["htmlPath"])
        index.unlink()
        (html / "one.html").symlink_to(other / "one.html")
        self.assertEqual("", self.engine.read_conversation("one", "A")["htmlPath"])

    @patch("backup_search.http.client.HTTPConnection")
    def test_optional_vectors_loopback_scope_chunks_and_cache(self, connect):
        self.add(self.acc, "similar", "月" * 1600 + "同一主题")
        self.add(self.other, "private", "团队内部资料")
        self.engine.model = "local-model"
        response = connect.return_value.getresponse.return_value
        response.status = 200
        batches = []

        def read(_):
            connect.assert_called_with("127.0.0.1", 11434, timeout=60)
            method, path, data, headers = connect.return_value.request.call_args[0]
            self.assertEqual(("POST", "/api/embed"), (method, path))
            body = json.loads(data)
            self.assertEqual("local-model", body["model"])
            self.assertNotIn("团队内部资料", str(body))
            batches.append(body["input"])
            return json.dumps({"embeddings": [
                [1, 0] if "同一主题" in s or s == "query" else [0, 1] for s in body["input"]
            ]})

        response.read.side_effect = read
        self.engine.search("query", scope="A")
        connect.assert_not_called()
        for _ in range(2):
            hit, = self.engine.search("query", "semantic", "A")
            self.assertEqual("similar", hit["id"])
        self.assertEqual([1, 3, 1], list(map(len, batches)))
        self.add(self.acc, "similar", "完全无关")
        self.assertFalse(self.engine.search("query", "semantic", "A"))
        response.status = 302
        with self.assertRaisesRegex(ValueError, "Ollama"):
            self.engine.search("query", "semantic", "A")

    def test_validation(self):
        for kwargs in ({"limit": True}, {"limit": 101}, {"mode": "unknown"}, {"scope": "../"}):
            with self.assertRaises(ValueError):
                self.engine.search("word", **kwargs)
        with self.assertRaises(ValueError):
            self.engine.search(" ")
        with self.assertRaises(ValueError):
            self.engine.read_conversation("x", "A", offset=-2)

    @patch("backup_search._embed")
    def test_failed_embedding_batch_resumes_without_partial_documents(self, embed):
        self.add(self.acc, "long", "甲" * 22000)
        self.add(self.acc, "short", "乙")
        self.engine.model = "local"
        sizes = []

        def vectors(model, texts):
            sizes.append(len(texts))
            if len(sizes) == 3:
                raise ValueError("模拟服务中断")
            return [[1, 0] if t == "query" or "甲" in t else [0, 1] for t in texts]

        embed.side_effect = vectors
        with self.assertRaisesRegex(ValueError, "中断"):
            self.engine.search("query", "semantic", "A")
        result = self.engine.search("query", "semantic", "A")
        self.assertEqual(["long"], [h["id"] for h in result])
        self.assertEqual([1, 16], sizes[:2])
        self.assertEqual(16, max(sizes[3:]))
        self.assertTrue(self.engine.search("query", "semantic", "A"))
        self.assertEqual(1, sizes[-1])
