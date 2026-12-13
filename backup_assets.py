"""Per-workspace attachment checks. The server serializes writes under its disk lock."""
from __future__ import annotations

import base64
import hashlib
import json
import re
import tempfile
from datetime import datetime
from pathlib import Path


MANIFEST = "asset-integrity.json"
REPORT = "附件校验报告.md"
MAX_BYTES = 25 * 1024 * 1024
KEY = re.compile(r"[a-z0-9]{1,64}")
FILE_KEY = re.compile(r"_([a-z0-9]{1,64})\.[a-zA-Z0-9]+$")
REASONS = {
    "oversize": "超过单个附件 25 MiB 上限，已暂停自动重试",
    "empty": "文件为空",
    "missing": "本机文件缺失",
    "damaged": "本机文件大小或 SHA-256 与记录不符",
    "download": "下载失败或链接已失效",
    "timeout": "下载超时",
    "checksum": "下载端与本机校验结果不一致",
    "write": "本机写入或确认失败",
    "render": "文件已保存，会话链接待回填",
    "unreadable": "无法读取文件",
}


def _atomic(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    temp = Path(handle.name)
    try:
        with handle:
            handle.write(data)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _load(space):
    try:
        value = json.loads((space.root / MANIFEST).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"version": 1, "files": {}, "failures": {}}
    except ValueError as exc:
        raise ValueError("附件校验清单损坏，请先恢复 asset-integrity.json") from exc
    # Never silently reset the baseline when the manifest itself was damaged.
    if (not isinstance(value, dict) or value.get("version") != 1 or
            any(not isinstance(value.get(k), dict) for k in ("files", "failures"))):
        raise ValueError("附件校验清单格式无效")
    for key, record in value["files"].items():
        if not isinstance(record, dict) or not isinstance(record.get("filename"), str):
            raise ValueError("附件校验记录无效")
        name = record["filename"]
        match = FILE_KEY.search(name)
        if not match or match[1] != key or Path(name).name != name or (
                not record.get("issue") and not {"sha256", "size", "mtimeNs", "origin"} <= record.keys()):
            raise ValueError("附件校验记录不完整")
    for rows in value["failures"].values():
        if not isinstance(rows, dict) or any(
                not isinstance(r, dict) or r.get("code") not in REASONS or "filename" not in r
                for r in rows.values()):
            raise ValueError("附件失败记录无效")
    return value


def _save(space, state):
    _atomic(space.root / MANIFEST, json.dumps(state, ensure_ascii=False, indent=2).encode())


def _sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _inventory(space):
    found = {}
    if space.assets_dir.is_dir():
        for path in space.assets_dir.iterdir():
            match = FILE_KEY.search(path.name)
            if match and not path.is_symlink() and path.is_file():
                found[match[1]] = path
    return found


def asset_map(space):
    """Fast path for status queries. The explicit verification also rehashes unchanged files."""
    try:
        files = _load(space)["files"]
    except (ValueError, OSError):
        # Keep conversation backups running. Never treat unverifiable files as saved.
        return {}
    result = {}
    for key, path in _inventory(space).items():
        record = files.get(key)
        try:
            stat = path.stat()
            if not stat.st_size:
                continue
            if record and (record.get("issue") or record["filename"] != path.name or
                           stat.st_size != record["size"] or
                           (stat.st_mtime_ns != record["mtimeNs"] and _sha256(path) != record["sha256"])):
                continue
        except OSError:
            continue
        result[key] = path.name
    return result


def _record(path, digest, origin):
    stat = path.stat()
    return {"filename": path.name, "size": stat.st_size, "sha256": digest,
            "mtimeNs": stat.st_mtime_ns, "origin": origin}


def store_asset(space, body):
    key = str(body.get("keyId") or "")
    name = str(body.get("filename") or "")
    match = FILE_KEY.search(name)
    if (not match or match[1] != key or Path(name).name != name or name.startswith(".")
            or re.search(r'[\x00-\x1f\\/:*?"<>|]', name) or len(name.encode()) > 250):
        raise ValueError("附件名或标识符无效")
    if not isinstance(body.get("base64"), str):
        raise ValueError("附件数据无效")
    data = base64.b64decode(body["base64"], validate=True)
    if not data or len(data) > MAX_BYTES:
        raise ValueError("空文件或超过 25 MiB")
    digest = hashlib.sha256(data).hexdigest()
    # Legacy senders have neither field. A partial checksum must never be accepted.
    supplied = "sha256" in body or "size" in body
    if supplied and (body.get("sha256") != digest or body.get("size") != len(data)):
        raise ValueError("附件 SHA-256 或大小校验失败")
    state = _load(space)
    old = state["files"].get(key)
    if old and old.get("sha256") and old["sha256"] != digest:
        raise ValueError("附件 SHA-256 与既有基准冲突，已保留旧版本")
    if old:
        name = old["filename"]
    path = space.assets_dir / name
    if path.is_symlink():
        raise ValueError("附件不能为符号链接")
    if not path.is_file() or _sha256(path) != digest:
        _atomic(path, data)
    if _sha256(path) != digest:
        raise OSError("附件写入后 SHA-256 校验失败")
    state["files"][key] = _record(path, digest, "download" if supplied else "local")
    cleared = False
    for cid, failures in list(state["failures"].items()):
        cleared |= key in failures
        failures.pop(key, None)
        if not failures:
            del state["failures"][cid]
    _save(space, state)
    if cleared:
        _report(space, state)
    return {"ok": True, "filename": name, "size": len(data), "sha256": digest, "relDir": space.rel_dir}


def record_failures(space, body):
    rows = body.get("failures")
    if not isinstance(rows, list):
        raise ValueError("附件失败记录格式无效")
    state = _load(space)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("附件失败记录格式无效")
        cid, key, code = (str(row.get(k) or "") for k in ("conversationId", "keyId", "code"))
        if not cid or len(cid) > 256 or not KEY.fullmatch(key) or code not in REASONS:
            raise ValueError("附件失败记录内容无效")
        failure = {"code": code, "filename": str(row.get("filename") or key)[:160]}
        status = row.get("httpStatus")
        if isinstance(status, int) and 100 <= status <= 599:
            failure["httpStatus"] = status
        state["failures"].setdefault(cid, {})[key] = failure
    _save(space, state)
    _report(space, state)
    return {"ok": True, "recorded": len(rows)}


def _references(space):
    refs, titles, unreadable = {}, {}, []
    for path in space.json_dir.glob("*.json"):
        try:
            if path.is_symlink():
                raise ValueError()
            doc = json.loads(path.read_text(encoding="utf-8"))
            cid = str(doc["id"])
            titles[cid] = doc.get("title") or cid
            for msg in [*doc["messages"], {"assets": doc.get("branchAssets", [])}]:
                for item in msg.get("assets") or []:
                    key = str(item.get("keyId") or "")
                    if KEY.fullmatch(key):
                        name = str(item.get("filename") or "")
                        refs.setdefault(cid, {})[key] = name
                for key in re.findall(r"__ASSET__([a-z0-9]+)__", msg.get("content") or ""):
                    refs.setdefault(cid, {}).setdefault(key, "")
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            unreadable.append(path.name)
    return refs, titles, unreadable


def _cell(value):
    return re.sub(r"[\r\n\t|<>\x60\[\]!\\]", " ", str(value))


def _report(space, state, titles=None):
    titles = titles or {}
    rows = ["# 附件校验报告", "", "更新时间 " + datetime.now().astimezone().isoformat(timespec="seconds")]
    if state.get("verifiedAt"):
        rows += ["", "上次全量校验 " + state["verifiedAt"]]
    rows += ["", "首次核验旧附件只能建立本机基准，无法证明最初下载完整。修复后请再次校验。",
             "", "| 会话 | 会话 ID | 附件 | 标识 | 问题 |", "|---|---|---|---|---|"]
    for cid, failures in state["failures"].items():
        for key, info in failures.items():
            reason = REASONS[info["code"]]
            if info.get("httpStatus"):
                reason += " (HTTP " + str(info["httpStatus"]) + ")"
            cells = [titles.get(cid, "—"), cid or "—", info["filename"], key, reason]
            rows.append("| " + " | ".join(map(_cell, cells)) + " |")
    if not state["failures"]:
        rows.append("| — | — | — | — | 未发现异常 |")
    if state.get("unreadable"):
        rows += ["", "## 无法读取的会话，附件覆盖范围可能不完整", ""]
        rows.extend("- " + _cell(name) for name in state["unreadable"])
    _atomic(space.root / REPORT, ("\n".join(rows) + "\n").encode())


def verify_assets(space):
    """Hash each attachment once, including unreferenced files and secondary branches."""
    state = _load(space)
    files = state["files"]
    inventory = _inventory(space)
    refs, titles, unreadable = _references(space)
    good = baselined = 0
    for key in sorted(files.keys() | inventory.keys()):
        path = inventory.get(key)
        old = files.get(key)
        issue = None
        if path is None or (old and path.name != old["filename"]):
            issue = "missing"
        else:
            try:
                digest = _sha256(path)
                if not path.stat().st_size:
                    issue = "empty"
                elif old and old.get("sha256") and (digest != old["sha256"] or old["size"] != path.stat().st_size):
                    issue = "damaged"
                else:
                    files[key] = _record(path, digest, old.get("origin", "local") if old else "local")
                    good += 1
                    baselined += int(not old or not old.get("sha256"))
            except OSError:
                issue = "unreadable"
        if issue:
            files.setdefault(key, {"filename": path.name, "origin": "local"} if path else {})["issue"] = issue

    failures = {}
    linked = set()
    for cid, items in refs.items():
        for key, name in items.items():
            linked.add(key)
            old = state["failures"].get(cid, {}).get(key)
            entry = files.get(key)
            if entry and not entry.get("issue"):
                if name != entry["filename"]:
                    failures.setdefault(cid, {})[key] = {"filename": entry["filename"], "code": "render"}
            else:
                current = entry or {}
                fallback = {"filename": current.get("filename") or name or key, "code": current.get("issue", "missing")}
                # Preserve remote failure details, but always refresh local verification results.
                remote = old and old["code"] in ("oversize", "download", "timeout", "checksum", "write")
                failures.setdefault(cid, {})[key] = old if remote else fallback
    for key, entry in files.items():
        if key not in linked and entry.get("issue"):
            failures.setdefault("", {})[key] = {"filename": entry["filename"], "code": entry["issue"]}
    # A temporarily unreadable document must not erase its download errors.
    for cid, prior in state["failures"].items():
        if cid and cid not in titles:
            failures[cid] = prior
    state.update(failures=failures, unreadable=unreadable,
                 verifiedAt=datetime.now().astimezone().isoformat(timespec="seconds"))
    _save(space, state)
    _report(space, state, titles)
    repair = {cid: [key for key, row in items.items() if row["code"] != "oversize"]
              for cid, items in failures.items() if cid in titles}
    repair = {cid: keys for cid, keys in repair.items() if keys}
    return {"ok": True, "verified": good, "baselined": baselined, "unreadable": len(unreadable),
            "issues": sum(map(len, failures.values())), "repairKeys": repair,
            "report": str(space.root / REPORT)}


def move_records(src_space, dst_space, cids, moved_assets):
    """Called after files are moved. Shared attachments retain their source baseline."""
    if not (src_space.root / MANIFEST).is_file():
        return
    src, dst = _load(src_space), _load(dst_space)
    for key, record in list(src["files"].items()):
        name = record["filename"]
        if moved_assets is None or name in moved_assets:
            dst["files"].setdefault(key, record)
            if moved_assets is None or not (src_space.assets_dir / name).exists():
                del src["files"][key]
    for cid in cids:
        if cid in src["failures"]:
            dst["failures"].setdefault(cid, {}).update(src["failures"].pop(cid))
    _save(dst_space, dst)
    _report(dst_space, dst)
    if moved_assets is None:
        for name in (MANIFEST, REPORT):
            (src_space.root / name).unlink(missing_ok=True)
    else:
        _save(src_space, src)
        _report(src_space, src)
