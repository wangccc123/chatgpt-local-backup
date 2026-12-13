import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import backup_assets as assets


def workspace(root):
    (root / "assets").mkdir(parents=True)
    (root / "json").mkdir()
    return SimpleNamespace(root=root, assets_dir=root / "assets", json_dir=root / "json", rel_dir=root.name)


def upload(data=b"abc", key="k1"):
    return dict(keyId=key, filename=f"demo_{key}.txt", size=len(data),
                sha256=hashlib.sha256(data).hexdigest(), base64=base64.b64encode(data).decode())


class AssetTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.space = workspace(Path(self.temp.name) / "first")
        self.path = self.space.assets_dir / "demo_k1.txt"

    def doc(self, key="k1", name="demo_k1.txt", branch=False):
        ref = {"keyId": key, "filename": name}
        doc = {"id": "c", "title": "标题", "messages": []}
        if branch:
            doc["branchAssets"] = [ref]
        else:
            doc["messages"].append({"assets": [ref]})
        (self.space.json_dir / "c.json").write_text(json.dumps(doc), encoding="utf-8")

    def test_reject_mismatch_before_writing(self):
        for invalid in ({"size": 5}, {"base64": "%"}, {"sha256": None},
                        {"filename": "../demo_k1.txt"}, {"keyId": "other"}):
            with self.assertRaises(ValueError):
                assets.store_asset(self.space, {**upload(), **invalid})
        self.assertFalse(self.path.exists())
        self.assertFalse((self.space.root / assets.MANIFEST).exists())

    def test_repair_missing_and_same_size_corruption(self):
        self.doc(branch=True)
        result = assets.store_asset(self.space, upload())
        self.assertEqual(result["sha256"], upload()["sha256"])
        self.assertEqual(assets.asset_map(self.space), {"k1": self.path.name})
        mtime = self.path.stat().st_mtime_ns
        self.path.write_bytes(b"xyz")
        os.utime(self.path, ns=(mtime, mtime))
        report = assets.verify_assets(self.space)
        self.assertEqual(report["repairKeys"], {"c": ["k1"]})
        self.assertIn("SHA-256 与记录不符", Path(report["report"]).read_text(encoding="utf-8"))
        self.assertEqual(assets.asset_map(self.space), {})
        with self.assertRaises(ValueError):
            assets.store_asset(self.space, upload(b"xyz"))
        assets.store_asset(self.space, upload())
        self.assertEqual(assets.verify_assets(self.space)["issues"], 0)
        self.path.unlink()
        self.assertEqual(assets.verify_assets(self.space)["issues"], 1)
        assets.store_asset(self.space, upload())
        self.assertEqual(assets.verify_assets(self.space)["issues"], 0)

    def test_legacy_baseline_and_placeholder(self):
        self.doc(name="__ASSET__k1__")
        self.path.write_bytes(b"")
        self.assertEqual(assets.verify_assets(self.space)["issues"], 1)
        self.path.write_bytes(b"abc")
        report = assets.verify_assets(self.space)
        self.assertEqual((report["baselined"], report["issues"]), (1, 1))
        self.assertIn("待回填", Path(report["report"]).read_text(encoding="utf-8"))
        self.doc()
        self.assertEqual(assets.verify_assets(self.space)["issues"], 0)
        self.path.write_bytes(b"xxx")
        self.assertEqual(assets.verify_assets(self.space)["issues"], 1)

    def test_failures_keep_reason_exclude_oversize(self):
        self.doc(name="__ASSET__k1__")
        for code in ("download", "oversize"):
            failure = dict(conversationId="c", filename="demo.txt", keyId="k1", code=code, httpStatus=403)
            assets.record_failures(self.space, {"failures": [failure]})
            report = assets.verify_assets(self.space)
            self.assertEqual(report["issues"], 1)
            summary = Path(report["report"]).read_text(encoding="utf-8")
            self.assertIn(assets.REASONS[code], summary)
            self.assertEqual(report["repairKeys"], {} if code == "oversize" else {"c": ["k1"]})
        assets.store_asset(self.space, upload())
        self.doc()
        self.assertEqual(assets.verify_assets(self.space)["issues"], 0)

    def test_shared_migration(self):
        assets.store_asset(self.space, upload())
        failure = dict(conversationId="z", keyId="k2", code="timeout")
        assets.record_failures(self.space, {"failures": [failure]})
        other = workspace(Path(self.temp.name) / "second")
        shutil.copy2(self.path, other.assets_dir / self.path.name)
        assets.move_records(self.space, other, ["z"], {self.path.name})
        self.assertEqual(assets.verify_assets(self.space)["issues"], 0)
        self.assertEqual(assets.verify_assets(other)["issues"], 1)
        self.assertEqual(assets.asset_map(other), assets.asset_map(self.space))
        self.assertEqual(assets.verify_assets(other)["baselined"], 0)

    def test_independent_workspaces_and_unreadable_doc(self):
        assets.store_asset(self.space, upload())
        other = workspace(Path(self.temp.name) / "second")
        assets.store_asset(other, upload(b"xyz"))
        self.assertEqual(self.path.read_bytes(), b"abc")
        (self.space.json_dir / "bad.json").write_bytes(b"{")
        self.assertEqual(assets.verify_assets(self.space)["unreadable"], 1)
        self.assertEqual(assets.verify_assets(other)["unreadable"], 0)

    def test_corrupt_manifest_preserves_baseline_and_allows_listing(self):
        assets.store_asset(self.space, upload())
        manifest = self.space.root / assets.MANIFEST
        manifest.write_bytes(b"{")
        self.assertEqual(assets.asset_map(self.space), {})
        with self.assertRaises(ValueError):
            assets.verify_assets(self.space)
        with self.assertRaises(ValueError):
            assets.store_asset(self.space, upload())
        self.assertEqual(manifest.read_bytes(), b"{")
