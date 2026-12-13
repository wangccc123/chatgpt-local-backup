"""Project HTML layout, links, and compatibility with older flat archives."""
import json
import unittest
from unittest.mock import patch
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urljoin, urlsplit

import backup_server as server
from backup_mcp import MCP
from backup_search import BackupSearch

if __package__:
    from . import test_archive as archive
else:
    import test_archive as archive


class LocalLinks(HTMLParser):
    """Resolve real file URLs, including any document-wide <base href>."""

    def __init__(self, page):
        super().__init__()
        self.urls = []
        self.base = None
        self.feed(page.read_text(encoding="utf-8"))
        self.close()
        base = urljoin(page.as_uri(), self.base or "")
        parsed = (urlsplit(urljoin(base, url)) for url in self.urls)
        self.targets = {Path(unquote(p.path)).resolve() for p in parsed if p.scheme == "file"}

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "base" and self.base is None:
            self.base = attributes.get("href")
        if tag in ("a", "img"):
            url = attributes.get("src" if tag == "img" else "href")
            if url:
                self.urls.append(url)


def project(name="学习笔记", pid="g-study", **kwargs):
    return dict(archive.conversation(**kwargs), project=name, projectId=pid)


class ProjectTests(unittest.TestCase):
    # Reuse only the isolated fixture, without inheriting unrelated archive tests.
    setUp = archive.ArchiveTests.setUp
    save = archive.ArchiveTests.save

    def page(self, cid="chat-1", space=None):
        space = space or self.space
        meta = server.load_index(space)[cid]
        path = space.html_dir / meta["htmlFolder"] / (meta["baseName"] + ".html")
        self.assertTrue(path.is_file(), path)
        self.assertIn(path.resolve(), LocalLinks(space.index_html).targets)
        self.assertIn(space.index_html.resolve(), LocalLinks(path).targets)
        return path

    def make_flat(self, space, cid="chat-1"):
        """Simulate a pre-folder export with project metadata but no routing fields."""
        index = server.load_index(space)
        meta = index[cid]
        base = meta["baseName"]
        folder = meta.pop("htmlFolder", "")
        flat = space.html_dir / (base + ".html")
        if folder:
            (space.html_dir / folder / flat.name).replace(flat)
        doc_path = space.json_dir / (base + ".json")
        doc = json.loads(doc_path.read_bytes())
        for record in (meta, doc):
            record.pop("htmlFolder", None)
            record.pop("projectId", None)
        doc_path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        server.save_index(space, index)
        return flat

    def test_project_and_plain_exports(self):
        self.save(project())
        self.save(project(cid="chat-2", title="另一条"))
        self.save(archive.conversation(cid="plain"))
        index = server.load_index(self.space)
        self.assertEqual(index["plain"]["htmlFolder"], "")
        self.assertEqual(self.page("plain").parent, self.space.html_dir)
        for cid in ("chat-1", "chat-2"):
            self.assertEqual(index[cid]["htmlFolder"], "学习笔记")
            page = self.page(cid)
            self.assertEqual(page.parent, self.space.html_dir / "学习笔记")
            for folder, suffix in ((self.space.md_dir, ".md"), (self.space.json_dir, ".json")):
                self.assertTrue((folder / (page.stem + suffix)).is_file())

    def test_same_display_name_different_projects(self):
        self.save(project("资料", "g-a", cid="a"))
        self.save(project("资料", "g-b", cid="b"))
        self.save(project("资料", "g-b", cid="b2"))
        a, b, b2 = (self.page(cid).parent for cid in ("a", "b", "b2"))
        self.assertNotEqual(a, b)
        self.assertEqual(b, b2)
        self.assertEqual(a.parent, self.space.html_dir)
        self.assertEqual(b.parent, self.space.html_dir)

    def test_project_rename_groups_other_chats_but_not_a_namesake(self):
        self.save(project(cid="a"))
        self.save(project("", "g-study", cid="b"))
        self.save(project("学习笔记", "g-other", cid="c"))
        old = self.page("a").parent
        self.assertEqual(old, self.page("b").parent)
        other = self.page("c")
        raw_b = (self.space.root / "raw/b.json").read_bytes()
        self.save(project("课程", "g-study", cid="a", version=11))
        self.assertEqual(self.page("a").parent, self.space.html_dir / "课程")
        self.assertEqual(self.page("a").parent, self.page("b").parent)
        self.assertEqual(self.page("c"), other)
        self.assertFalse(old.exists())
        self.assertEqual((self.space.root / "raw/b.json").read_bytes(), raw_b)
        self.assertEqual({hit["id"] for hit in BackupSearch(self.root).search("课程")}, {"a", "b"})
        self.assertEqual(server.organize_project_html(self.space), 0)

    def test_startup_migrates_old_exports_without_touching_source_data(self):
        self.save(project())
        flat = self.make_flat(self.space)
        self.save(archive.conversation(cid="general"))
        untouched = {path: path.read_bytes() for sub in ("json", "markdown", "raw", "branches")
                     for path in (self.space.root / sub).iterdir()}
        server.prepare_backup_library()
        page = self.page()
        self.assertEqual(page.parent.name, "学习笔记")
        self.assertFalse(flat.exists())
        self.assertEqual(self.page("general").parent, self.space.html_dir)
        stamp = page.stat().st_mtime_ns
        server.prepare_backup_library()
        self.assertEqual(page.stat().st_mtime_ns, stamp)
        for path, original in untouched.items():
            self.assertEqual(path.read_bytes(), original)
        self.assertFalse(self.archive.history.exists())

    def test_failed_index_write_keeps_flat_view_until_retry(self):
        self.save(project())
        flat = self.make_flat(self.space)
        with patch.object(server, "save_index", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                server.organize_project_html(self.space)
        self.assertTrue(flat.is_file())
        server.organize_project_html(self.space)
        self.assertFalse(flat.exists())
        self.assertEqual(self.page().parent.name, "学习笔记")

    def test_copied_old_archive_with_missing_index(self):
        self.save(project())
        flat = self.make_flat(self.space)
        self.space.index_json.unlink()
        server.SPACES_JSON.unlink()
        server.prepare_backup_library()
        self.assertEqual(self.page().parent.name, "学习笔记")
        self.assertFalse(flat.exists())

    def test_project_path_cannot_follow_symlinks(self):
        outside = self.root / "outside"
        outside.mkdir()
        (self.space.html_dir / "学习笔记").symlink_to(outside, target_is_directory=True)
        self.save(project())
        self.assertTrue(self.page().resolve().parent.parent == self.space.html_dir.resolve())
        self.assertEqual(list(outside.iterdir()), [])

    def test_special_names_are_one_safe_directory(self):
        for i, name in enumerate(("../escape", r"..\bad/path:*?<>|", ".", "..", "笔记 #50% & 想法",
                                  str(self.root / "unexpected"))):
            cid = f"special-{i}"
            with self.subTest(project=name):
                self.save(project(name, "g-" + cid, cid=cid))
                folder = server.load_index(self.space)[cid]["htmlFolder"]
                self.assertNotIn(folder, ("", ".", ".."))
                self.assertNotRegex(folder, r'[/\\:*?"<>|\x00-\x1f]')
                self.assertEqual(self.page(cid).parent.resolve().parent, self.space.html_dir.resolve())
        self.assertFalse((self.root / "unexpected").exists())

    def test_move_rename_and_explicit_removal_delete_stale_pages(self):
        self.save(project())
        first = self.page()
        self.save(project("工作", "g-work", version=11))
        moved = self.page()
        self.assertNotEqual(first.parent, moved.parent)
        self.assertFalse(first.exists())
        self.save(project("工作", "g-work", version=12, title="新的标题"))
        renamed = self.page()
        self.assertNotEqual(moved.name, renamed.name)
        self.assertEqual(moved.parent, renamed.parent)
        self.assertFalse(moved.exists())
        self.save(archive.conversation(version=13, title="新的标题"))
        self.assertEqual(self.page(), renamed)
        self.save(dict(archive.conversation(version=14, title="新的标题"), projectRemoved=True))
        self.assertEqual(self.page().parent, self.space.html_dir)
        self.assertFalse(renamed.exists())
        self.assertFalse(server.load_index(self.space)["chat-1"].get("project"))
        self.assertEqual(list(self.space.html_dir.rglob("*.html")), [self.page()])

    def test_attachment_backfill_and_rerender_preserve_relative_links(self):
        body = project("文档 #1", text="![预览](../assets/__ASSET__pic__)\n\n[原文](../assets/__ASSET__doc__)")
        body["messages"][-1]["assets"] = [
            {"keyId": key, "filename": f"__ASSET__{key}__"} for key in ("pic", "doc")
        ]
        self.save(body)
        page = self.page()
        names = ("sample_pic.png", "notes_doc.txt")
        for key, name in zip(("pic", "doc"), names):
            server.backup_assets.store_asset(self.space, {"keyId": key, "filename": name, "base64": "YWJj"})
        server.local_attachment_operation(self.space, ["chat-1"])
        for stage in ("backfill", "rerender"):
            with self.subTest(stage=stage):
                if stage == "rerender":
                    server.rerender_all_existing(self.space)
                self.assertEqual(self.page(), page)
                links = LocalLinks(page).targets
                md = self.space.md_dir / (page.stem + ".md")
                self.assertIn(md.resolve(), LocalLinks(self.space.index_html).targets)
                for name in names:
                    self.assertIn((self.space.assets_dir / name).resolve(), links)
                    self.assertIn(f"(../assets/{name})", md.read_text(encoding="utf-8"))
                self.assertFalse((self.space.html_dir / page.name).exists())

    def test_organize_flat_archive_refreshes_search_and_mcp(self):
        self.save(project())
        flat = self.make_flat(self.space)
        engine = BackupSearch(self.root)
        before, = engine.search("红豆蛋糕")
        self.assertEqual(self.root / before["htmlPath"], flat)
        for _ in range(2):
            server.organize_project_html(self.space)
        page = self.page()
        self.assertEqual(page.parent, self.space.html_dir / "学习笔记")
        self.assertFalse(flat.exists())
        self.assertFalse(list(self.archive.history.glob("*/conversation.json")))
        hit, = engine.search("红豆蛋糕")
        self.assertEqual(self.root / hit["htmlPath"], page)
        mcp = MCP(engine)
        mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"}})
        for num, name, args in ((2, "search", {"query": "红豆蛋糕"}),
                                (3, "read_conversation", {"scope": hit["scopeKey"], "id": hit["id"]})):
            result = mcp.handle({"jsonrpc": "2.0", "id": num, "method": "tools/call",
                                 "params": {"name": name, "arguments": args}})["result"]
            self.assertFalse(result["isError"])
            data = json.loads(result["content"][0]["text"])
            item = data[0] if name == "search" else data
            self.assertEqual(self.root / item["htmlPath"], page)

    def test_flat_legacy_root_then_sibling_migration(self):
        old = server.legacy_space()
        self.save(project(), old)
        flat = self.make_flat(old)
        self.assertTrue(server.try_claim_legacy_root(self.space, ["chat-1"])["migrated"])
        self.assertFalse(flat.exists())
        server.organize_project_html(self.space)
        self.save(project("工作", "g-work", cid="chat-2"))
        original = [self.page(cid) for cid in ("chat-1", "chat-2")]
        self.assertEqual(original[0].parent.name, "学习笔记")
        dst = server.resolve_space(dict(archive.SCOPE, workspace="team1"), create=True)
        self.assertEqual(server.reclaim_conversations_from_sibling_spaces(dst, ["chat-1", "chat-2"])["moved"], 2)
        server.organize_project_html(dst)
        for cid, source in zip(("chat-1", "chat-2"), original):
            self.assertFalse(source.exists())
            self.assertNotIn(cid, server.load_index(self.space))
            self.assertEqual(self.page(cid, dst).parent.name, source.parent.name)
