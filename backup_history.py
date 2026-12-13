"""Lossless conversation responses and immutable, per-conversation history."""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from backup_branches import render_branches


def file_key(cid: str) -> str:
    """Keep conventional IDs readable without interpreting arbitrary IDs as paths."""
    if re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", cid):
        return cid
    return "~" + hashlib.sha256(cid.encode()).hexdigest()


def atomic_write(path: Path, data: str) -> None:
    path.parent.mkdir(exist_ok=True, parents=True)
    temp = path.with_name("." + uuid4().hex + ".tmp")
    try:
        temp.write_bytes(data.encode("utf-8"))
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def validate_raw(raw: str, cid: str) -> dict:
    if not isinstance(raw, str):
        raise ValueError("rawConversation 应为原始 JSON 文本")
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get("mapping"), dict) or not data["mapping"]:
        raise ValueError("会话原文缺少 mapping")
    if str(data.get("conversation_id") or data.get("id") or cid) != cid:
        raise ValueError("会话原文 ID 与备份 ID 不一致")
    return data


def _page(title, content):
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title><style>
body{{max-width:840px;margin:40px auto;padding:0 20px;font:16px/1.7 system-ui;color:#21332f}}
a{{color:#057562}}h1{{font-size:24px;overflow-wrap:anywhere}}
article{{border-top:1px solid #dce6e3;padding:16px 0;overflow-wrap:anywhere}}
pre{{font:inherit;white-space:pre-wrap;overflow-wrap:anywhere}}small{{color:#546962}}
</style><body><h1>{html.escape(title)}</h1>{content}</body></html>"""


def _preview(doc, has_raw):
    links = '<a href="../index.html">← 历史版本</a> · <a href="conversation.json">整理版 JSON</a>'
    if has_raw:
        links += ' · <a href="raw.json">原始 JSON</a> · <a href="branches.html">历史分支</a>'
    parts = [links]
    for message in doc.get("messages", []):
        role = "我" if message.get("role") == "user" else "ChatGPT"
        parts.append(f'<article><b>{role}</b><pre>{html.escape(message.get("content") or "")}</pre></article>')
    return _page(str(doc.get("title") or "历史对话"), "".join(parts))


class Archive:
    def __init__(self, root: Path, cid: str):
        self.cid = cid
        self.key = file_key(cid)
        self.raw = root / "raw" / (self.key + ".json")
        self.branches = root / "branches" / (self.key + ".html")
        self.history = root / "history" / self.key
        self.created = None

    @contextmanager
    def transaction(self, *exports):
        """Revert atomic replacements if a later export or index write fails."""
        paths = (self.raw, self.branches, self.history / "index.html", *exports)
        with tempfile.TemporaryDirectory(dir=self.raw.parent.parent, prefix=".saving-") as tmp:
            saved = {}
            for i, path in enumerate(paths):
                if path.is_symlink():
                    raise OSError("无法覆盖符号链接")
                if path.is_file():
                    saved[path] = Path(tmp) / str(i)
                    try:
                        os.link(path, saved[path])
                    except OSError:
                        shutil.copyfile(path, saved[path])
            try:
                yield
            except BaseException:
                for path in paths:
                    if path in saved:
                        saved[path].replace(path)
                    else:
                        path.unlink(missing_ok=True)
                if self.created:
                    shutil.rmtree(self.created)
                raise

    def update(self, previous: Path | None, doc: dict, raw: str | None, amap: dict | None = None) -> bool:
        """Run under the server write lock, before replacing any visible exports."""
        data = validate_raw(raw, self.cid) if raw is not None else None
        prior_bytes = previous.read_bytes() if previous and previous.is_file() else None
        prior_doc = json.loads(prior_bytes) if prior_bytes else None
        if prior_doc and prior_doc.get("id") != self.cid:
            raise ValueError("已有记录的会话 ID 不匹配")
        old_raw = self.raw.read_bytes() if self.raw.is_file() else None
        raw_changed = raw is not None and raw.encode("utf-8") != old_raw
        doc_changed = prior_doc != doc
        repair = data is not None and not self.branches.is_file()
        if not (raw_changed or doc_changed or repair):
            return False
        # Prepare the browser page before changing any current data.
        page = render_branches(data, doc["title"], amap=amap) if data is not None else None
        if prior_doc and (doc_changed or raw_changed):
            self._snapshot(prior_bytes, prior_doc, old_raw, amap=amap)
        if page is not None:
            atomic_write(self.branches, page)
            if raw_changed:
                atomic_write(self.raw, raw)
        elif doc_changed and prior_doc and old_raw:
            # An old client cannot supply an up-to-date mapping. Its predecessor
            # is still available in history and the new record can be backfilled.
            self.raw.unlink(missing_ok=True)
            self.branches.unlink(missing_ok=True)
        return True

    def _snapshot(self, prior_bytes, doc, old_raw, amap=None):
        self.history.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
        version = stamp + "-" + uuid4().hex[:8]
        with tempfile.TemporaryDirectory(dir=self.history, prefix=".staging-") as tmp:
            d = Path(tmp)
            (d / "conversation.json").write_bytes(prior_bytes)
            if old_raw:
                (d / "raw.json").write_bytes(old_raw)
                original = validate_raw(old_raw.decode("utf-8"), self.cid)
                (d / "branches.html").write_text(
                    render_branches(original, doc["title"], amap=amap, assets_prefix="../../../assets/"),
                    encoding="utf-8",
                )
            (d / "index.html").write_text(_preview(doc, bool(old_raw)), encoding="utf-8")
            self.created = d.rename(self.history / version)
        self.rebuild_history(doc)

    def rebuild_history(self, doc):
        rows = ['<a href="../../index.html">← 空间目录</a><p>按归档时间倒序排列。附件由各版本共用。</p>']
        for path in sorted(self.history.iterdir(), reverse=True):
            if not re.fullmatch(r"\d{8}T\d{6}\.\d{6}Z-[a-f0-9]{8}", path.name):
                continue
            utc = datetime.strptime(path.name.split("-")[0], "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=timezone.utc)
            label = utc.astimezone().strftime("%Y-%m-%d %H:%M:%S %z")
            note = "含原始分支" if (path / "raw.json").exists() else "仅整理版"
            rows.append(f'<article><a href="{path.name}/index.html">{label}</a> · <small>{note}</small></article>')
        atomic_write(self.history / "index.html", _page("历史版本 · " + str(doc.get("title") or self.cid), "".join(rows)))
