#!/usr/bin/env python3
"""
ChatGPT 本地实时备份接收服务（仅监听 127.0.0.1，完全本地离线运行，零第三方依赖）
- 自动将油猴脚本推送的对话、图片和附件写入本地文件夹
- 自动过滤 GPT 思考/检索过程与内部引用标记
- 将 ChatGPT 卡片组件 (<box>/<row>/<badge> 等) 与 Markdown 渲染为仿 ChatGPT 左右对话的高颜值离线网页
"""

from __future__ import annotations

import filecmp
import hashlib
import html
import io
import json
import mimetypes
import os
import re
import shutil
import unicodedata
import zipfile
from collections import Counter
from contextlib import nullcontext
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import RLock
from urllib.parse import parse_qs, quote, unquote, urlsplit
from uuid import uuid4

import backup_assets
from backup_branches import render_branches
from backup_history import Archive, atomic_write, file_key, validate_raw
from backup_search import BackupSearch

VIEW_ALLOWED_EXTS = {
    ".html", ".md", ".json", ".png", ".jpg", ".jpeg", ".gif", ".webp",
    ".svg", ".pdf", ".txt", ".csv", ".zip", ".docx", ".xlsx", ".pptx",
}

SERVER_VERSION = "6.6.2"
HOST = "127.0.0.1"
PORT = int(os.environ.get("CGPT_BACKUP_PORT", "18765"))
BACKUP_DIR = Path(
    os.environ.get(
        "CGPT_BACKUP_DIR",
        str(Path(__file__).resolve().parent / "backups"),
    )
).expanduser()

LEGACY_HTML_DIR = BACKUP_DIR / "html"
LEGACY_MD_DIR = BACKUP_DIR / "markdown"
LEGACY_JSON_DIR = BACKUP_DIR / "json"
LEGACY_ASSETS_DIR = BACKUP_DIR / "assets"
LEGACY_INDEX_JSON = BACKUP_DIR / ".index.json"
LEGACY_INDEX_HTML = BACKUP_DIR / "legacy-index.html"
ROOT_INDEX_HTML = BACKUP_DIR / "index.html"
SPACES_JSON = BACKUP_DIR / ".spaces.json"
RESERVED_ROOT_NAMES = {
    "html",
    "markdown",
    "json",
    "assets",
    "history",
    "raw",
    "branches",
    "index.html",
    "legacy-index.html",
    ".",
    "..",
}
CONVERSATION_WRITE_LOCK = RLock()
SEARCH_ENGINE = BackupSearch(BACKUP_DIR)


class SpacePaths:
    def __init__(
        self,
        root: Path,
        rel_dir: str,
        scope_key: str,
        account_id: str,
        account_label: str,
        workspace_id: str,
        workspace_label: str,
        is_legacy: bool = False,
    ) -> None:
        self.root = root
        self.rel_dir = rel_dir
        self.scope_key = scope_key
        self.account_id = account_id
        self.account_label = account_label
        self.workspace_id = workspace_id
        self.workspace_label = workspace_label
        self.is_legacy = is_legacy
        self.html_dir = root / "html"
        self.md_dir = root / "markdown"
        self.json_dir = root / "json"
        self.assets_dir = root / "assets"
        self.index_json = root / ".index.json"
        self.scope_json = root / ".scope.json"
        self.index_html = root / "index.html"


def sanitize_filename(name: str, max_len: int = 60) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", (name or "Untitled")).strip()
    return (cleaned or "Untitled")[:max_len]


def sanitize_dirname(name: str, fallback: str = "default", max_len: int = 64) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\x00]+', "_", str(name or "")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ._")
    if not cleaned or cleaned.lower() in RESERVED_ROOT_NAMES:
        cleaned = fallback
    return cleaned[:max_len].strip(" ._") or fallback


def _is_within_backup_dir(path: Path) -> bool:
    try:
        base = str(BACKUP_DIR.resolve())
        target = str(path.resolve())
        return os.path.commonpath([base, target]) == base
    except ValueError:
        return False


def has_legacy_root() -> bool:
    if LEGACY_INDEX_JSON.exists():
        return True
    if LEGACY_JSON_DIR.is_dir() and any(LEGACY_JSON_DIR.glob("*.json")):
        return True
    return False


def legacy_space() -> SpacePaths:
    return SpacePaths(
        root=BACKUP_DIR,
        rel_dir="",
        scope_key="__legacy__",
        account_id="legacy",
        account_label="历史旧版备份",
        workspace_id="legacy",
        workspace_label="默认空间",
        is_legacy=True,
    )


def ensure_space_dirs(space: SpacePaths) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    for d in (space.root, space.html_dir, space.md_dir, space.json_dir, space.assets_dir):
        d.mkdir(parents=True, exist_ok=True)


def load_spaces_registry() -> dict:
    try:
        data = json.loads(SPACES_JSON.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return discover_spaces_on_disk()


def discover_spaces_on_disk() -> dict:
    """当 .spaces.json 不存在时，自动扫描 backups/<账号>/<空间>/ 还原注册表。"""
    registry = {}
    if not BACKUP_DIR.exists():
        return registry
    for acc_dir in sorted(BACKUP_DIR.iterdir()):
        if not acc_dir.is_dir() or acc_dir.name.startswith(".") or acc_dir.name.lower() in RESERVED_ROOT_NAMES:
            continue
        for ws_dir in sorted(acc_dir.iterdir()):
            if not ws_dir.is_dir() or ws_dir.name.startswith("."):
                continue
            if not ((ws_dir / ".index.json").exists() or (ws_dir / ".scope.json").exists() or (ws_dir / "json").is_dir()):
                continue
            meta = {}
            try:
                meta = json.loads((ws_dir / ".scope.json").read_text(encoding="utf-8"))
            except Exception:
                pass
            account_id = str(meta.get("accountId") or acc_dir.name)
            account_label = str(meta.get("accountLabel") or account_id)
            workspace_id = str(meta.get("workspaceId") or ws_dir.name)
            workspace_label = str(meta.get("workspaceLabel") or ("个人空间" if workspace_id == "personal" else ws_dir.name))
            scope_key = str(meta.get("scopeKey") or f"{account_id}::{workspace_id}")
            rel_dir = f"{acc_dir.name}/{ws_dir.name}"
            idx = load_index_at(ws_dir / ".index.json")
            assets_dir = ws_dir / "assets"
            asset_cnt = sum(1 for p in assets_dir.iterdir() if p.is_file()) if assets_dir.is_dir() else 0
            registry[scope_key] = {
                "scopeKey": scope_key,
                "relDir": rel_dir,
                "accountId": account_id,
                "accountLabel": account_label,
                "workspaceId": workspace_id,
                "workspaceLabel": workspace_label,
                "conversations": len(idx),
                "assets": asset_cnt,
                "updatedAt": meta.get("updatedAt") or datetime.now().isoformat(timespec="seconds"),
            }
    return registry


def save_spaces_registry(registry: dict) -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    temp = SPACES_JSON.with_suffix(".json.tmp")
    temp.write_text(json.dumps(registry, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(SPACES_JSON)


def _is_generic_ws_label(label: str, workspace_id: str) -> bool:
    if not label:
        return True
    low = label.strip().lower()
    ws_low = workspace_id.strip().lower()
    return low in (ws_low, "workspace", "personal", "default") or low.startswith(("workspace_", "空间_"))


def _compute_workspace_dirname(workspace_id: str, workspace_label: str) -> str:
    if workspace_id == "personal":
        return "personal"
    short_id = sanitize_dirname(workspace_id, "ws", max_len=16)[:8]
    if not _is_generic_ws_label(workspace_label, workspace_id):
        pretty = sanitize_dirname(workspace_label, "workspace", max_len=36)
        if pretty.lower().endswith("_" + short_id.lower()):
            return pretty
        return f"{pretty}_{short_id}"
    return f"workspace_{short_id}"


def _persist_space_metadata(space: SpacePaths, index: dict | None = None) -> None:
    if space.is_legacy:
        return
    now_iso = datetime.now().isoformat(timespec="seconds")
    scope_meta = {
        "scopeKey": space.scope_key,
        "relDir": space.rel_dir,
        "accountId": space.account_id,
        "accountLabel": space.account_label,
        "workspaceId": space.workspace_id,
        "workspaceLabel": space.workspace_label,
        "updatedAt": now_iso,
    }
    temp = space.scope_json.with_suffix(".json.tmp")
    temp.write_text(json.dumps(scope_meta, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(space.scope_json)

    registry = load_spaces_registry()
    idx = index if index is not None else load_index(space)
    asset_cnt = sum(1 for p in space.assets_dir.iterdir() if p.is_file()) if space.assets_dir.is_dir() else 0
    registry[space.scope_key] = {
        **scope_meta,
        "conversations": len(idx),
        "assets": asset_cnt,
    }
    save_spaces_registry(registry)


def resolve_space(scope: dict | None, create: bool = False) -> SpacePaths:
    """将客户端传入的 account/workspace 解析为安全的本地目录，并保持历史目录名稳定。"""
    scope = scope or {}
    raw_acc = str(scope.get("account") or scope.get("accountId") or "").strip()
    raw_acc_label = str(scope.get("accountLabel") or "").strip()
    raw_ws = str(scope.get("workspace") or scope.get("workspaceId") or "").strip()
    raw_ws_label = str(scope.get("workspaceLabel") or "").strip()

    # 兼容旧版油猴脚本（未传任何 scope 参数）
    if not raw_acc and not raw_ws:
        if has_legacy_root():
            sp = legacy_space()
            if create:
                ensure_space_dirs(sp)
            return sp
        raw_acc = "default"
        raw_ws = "personal"

    account_id = (raw_acc or "default").lower() if "@" in raw_acc else (raw_acc or "default")
    account_label = raw_acc_label or account_id
    workspace_id = "personal" if (not raw_ws or raw_ws.lower() == "personal") else raw_ws
    workspace_label = raw_ws_label or ("个人空间" if workspace_id == "personal" else f"空间_{workspace_id[:8]}")
    scope_key = f"{account_id}::{workspace_id}"

    with CONVERSATION_WRITE_LOCK:
        registry = load_spaces_registry()
        existing = registry.get(scope_key)
        acc_dir_name = sanitize_dirname(account_id, "default_account", max_len=64)
        ws_dir_name = _compute_workspace_dirname(workspace_id, workspace_label)
        rel_dir = f"{acc_dir_name}/{ws_dir_name}"

        if existing and existing.get("relDir"):
            prev_rel = str(existing["relDir"])
            prev_root = BACKUP_DIR / prev_rel
            if _is_within_backup_dir(prev_root) and prev_root.exists():
                # 若旧目录是临时 workspace_<id> 且现在拿到了人类可读的空间名，则平滑升级目录名
                prev_ws_name = prev_root.name
                new_root = BACKUP_DIR / rel_dir
                if (
                    workspace_id != "personal"
                    and prev_ws_name.startswith("workspace_")
                    and not ws_dir_name.startswith("workspace_")
                    and prev_rel != rel_dir
                    and _is_within_backup_dir(new_root)
                    and not new_root.exists()
                ):
                    new_root.parent.mkdir(parents=True, exist_ok=True)
                    prev_root.rename(new_root)
                    existing["relDir"] = rel_dir
                    existing["workspaceLabel"] = workspace_label
                    existing["accountLabel"] = account_label
                    save_spaces_registry(registry)
                else:
                    rel_dir = prev_rel
                    if _is_generic_ws_label(workspace_label, workspace_id) and existing.get("workspaceLabel"):
                        workspace_label = str(existing["workspaceLabel"])
                    if not raw_acc_label and existing.get("accountLabel"):
                        account_label = str(existing["accountLabel"])

        target_root = BACKUP_DIR / rel_dir
        if not _is_within_backup_dir(target_root):
            rel_dir = "default_account/personal"
            target_root = BACKUP_DIR / rel_dir

        sp = SpacePaths(
            root=target_root,
            rel_dir=rel_dir,
            scope_key=scope_key,
            account_id=account_id,
            account_label=account_label,
            workspace_id=workspace_id,
            workspace_label=workspace_label,
            is_legacy=False,
        )
        if create:
            ensure_space_dirs(sp)
            _persist_space_metadata(sp)
        elif sp.root.exists() and existing:
            # 目录已存在且拿到了更清晰的标签，顺手更新展示名
            if (
                existing.get("workspaceLabel") != workspace_label
                or existing.get("accountLabel") != account_label
            ):
                _persist_space_metadata(sp)
                rebuild_space_index_html(sp, load_index(sp))
                rebuild_root_portal_html()
        return sp


def load_index_at(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return {}


def load_index(space: SpacePaths) -> dict:
    return load_index_at(space.index_json)


def save_index(space: SpacePaths, index: dict) -> None:
    ensure_space_dirs(space)
    temp = space.index_json.with_suffix(".json.tmp")
    temp.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(space.index_json)


def get_asset_map(space: SpacePaths) -> dict:
    return backup_assets.asset_map(space)


def resolve_asset_placeholders(text: str, amap: dict) -> str:
    if not text or "__ASSET__" not in text:
        return text
    return re.sub(
        r"__ASSET__([a-z0-9]+)__",
        lambda m: amap.get(m.group(1), m.group(0)),
        text,
    )


# ==================== 文本清洗、引用还原与 DIL 交互组件归一化 ====================

URL_MARKER_RE = re.compile(r"\ue200url\ue202([^\ue200\ue201\ue202]*)\ue202([^\ue200\ue201\ue202]+)\ue201")
ENTITY_MARKER_RE = re.compile(r"\ue200entity\ue202([^\ue200\ue201]*)\ue201")
# 严格以 \uE200 为起点、\uE201 为终点（中间可包含 \uE202 分隔符），绝不跨标签误吞正文！
CITE_PATTERN = re.compile(r"\ue200[^\ue200\ue201]*\ue201")


def _parse_entity_marker(m: re.Match) -> str:
    raw = m.group(1)
    try:
        arr = json.loads(raw)
        if isinstance(arr, list) and len(arr) >= 2 and isinstance(arr[1], str):
            return arr[1]
    except Exception:
        pass
    return ""


def normalize_dil_outside_fences(seg: str) -> str:
    """仅对非代码块区域清洗 ChatGPT 内部 DIL/GenUI 交互组件标签与引用标记。"""
    # 1. 还原 OpenAI 私有区 URL 与 Entity 标记（借鉴 pionxzh/chatgpt-exporter）
    seg = URL_MARKER_RE.sub(lambda m: f"[{m.group(1) or m.group(2)}]({m.group(2)})", seg)
    seg = ENTITY_MARKER_RE.sub(_parse_entity_marker, seg)
    seg = CITE_PATTERN.sub("", seg)
    seg = re.sub(r"[\ue200-\ue2ff]", "", seg)

    # 2. 拆开 <escape>...</escape>
    seg = re.sub(r"<escape>([\s\S]*?)</escape>", r"\1", seg)

    # 3. 清理 {@body const ... = DIL.useState(...)} 等响应式状态声明（支持嵌套大括号）
    seg = re.sub(r"\{@body\b[^\n]*\}\s*", "", seg)

    # 4. 转换 <Entity value="Google Flow" .../> -> Google Flow
    seg = re.sub(r'<Entity\b[^>]*?\bvalue="([^"]+)"[^>]*/?>', r"\1", seg)

    # 5. 转换 <Link url="..." title="..."/> 或 <Link href="...">...</Link>
    seg = re.sub(
        r'<Link\b[^>]*?\burl="([^"]+)"[^>]*?\btitle="([^"]+)"[^>]*/?>',
        r"[\2](\1)",
        seg,
    )
    seg = re.sub(
        r'<Link\b[^>]*?\btitle="([^"]+)"[^>]*?\burl="([^"]+)"[^>]*/?>',
        r"[\1](\2)",
        seg,
    )
    seg = re.sub(
        r'<Link\b[^>]*?\b(?:href|url)="([^"]+)"[^>]*>([\s\S]*?)</Link>',
        lambda m: f"[{m.group(2).strip() or m.group(1)}]({m.group(1)})",
        seg,
    )

    # 6. 转换按钮（注意属性中含 () => 箭头函数的 '>'，不能用 [^>]*）
    seg = re.sub(
        r'<button\b[\s\S]*?GenUI\.openUrl\("([^"]+)"\)\}[\s\S]*?>([\s\S]*?)</button>',
        lambda m: f'[{re.sub(r"<[^>]+>", "", m.group(2)).strip() or "打开链接"} ↗]({m.group(1)})',
        seg,
    )
    seg = re.sub(r"<button\b[\s\S]*?GenUI\.issueNewTurn[\s\S]*?</button>", "", seg)
    # 若上一轮已被转成 `[GenUI.openUrl("...")}>文字]` 或 `[GenUI.issueNewTurn...]`，一并修复清洗
    seg = re.sub(r'`\[GenUI\.openUrl\("([^"]+)"\)\}>([^\]]*)\]`', r"[\2 ↗](\1)", seg)
    seg = re.sub(r"`\[GenUI\.issueNewTurn[\s\S]*?\]`", "", seg)
    seg = re.sub(
        r"<button\b[^>]*>([\s\S]*?)</button>",
        lambda m: f"`[{re.sub(r'<[^>]+>', '', m.group(1)).strip()}]`" if m.group(1).strip() else "",
        seg,
    )

    # 7. 转换单选交互组 <radio-group> / <radio>
    seg = re.sub(r"</?radio-group\b[^>]*>", "\n", seg)
    seg = re.sub(r"<radio\b[^>]*>([\s\S]*?)</radio>", lambda m: f"\n- {m.group(1).strip()}\n", seg)

    # 8. 转换 <WritingBlock ...>...</WritingBlock> 与 :::writing{...} ... ::: 文档块
    seg = re.sub(
        r"<WritingBlock\b[^>]*>([\s\S]*?)</WritingBlock>",
        lambda m: f"\n<box>\n{m.group(1).strip()}\n</box>\n",
        seg,
    )
    seg = re.sub(
        r"^:::writing\{([^}\n]*)\}[ \t]*\n([\s\S]*?)\n:::[ \t]*$",
        lambda m: f"\n<box>\n{m.group(2).strip()}\n</box>\n",
        seg,
        flags=re.M,
    )

    # 9. 转换 <title ...>¥308.17</title> 与 <caption>...</caption>
    seg = re.sub(r"<title\b[^>]*>([\s\S]*?)</title>", lambda m: f"**{m.group(1).strip()}**", seg)
    seg = re.sub(r"<caption\b[^>]*>([\s\S]*?)</caption>", lambda m: f"\n*{m.group(1).strip()}*\n", seg)

    # 10. 清理 <Cite .../>、<AsyncImageGroup .../>、<CurrencyConverterWidget.../> 等自闭合内部组件及裸 file_0000... 引用 ID
    seg = re.sub(r"<Cite\b[^>]*?(?:/>|></Cite>)", "", seg)
    seg = re.sub(r"<[A-Z][A-Za-z0-9_]*\b[^>]*/\s*>", "", seg)
    seg = re.sub(r"\bfile_0000[a-f0-9]{20,}\b", "", seg)
    return seg


def clean_internal_tokens(text: str) -> str:
    if not text:
        return ""
    # 保护 ```...``` 代码块内部不被误清洗
    parts = re.split(r"(```[\s\S]*?```)", text)
    cleaned_parts = [
        p if p.startswith("```") else normalize_dil_outside_fences(p)
        for p in parts
    ]
    return re.sub(r"\n{3,}", "\n\n", "".join(cleaned_parts)).strip()


def filter_messages(messages: list) -> list:
    """清洗可见消息并保留全部正文、次序和附件。"""
    cleaned = []
    for m in messages or []:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        content = clean_internal_tokens(m.get("content") or "")
        assets = m.get("assets") or []
        if not content and not assets:
            continue
        cleaned.append({"role": role, "content": content, "assets": assets})

    # 浏览器已过滤过程消息；保留每条可见回复及其附件。
    return cleaned


# ==================== Markdown 导出（清洗 JSX 卡片标签） ====================

def strip_widget_tags_for_md(text: str) -> str:
    text = re.sub(r"<divider[^>]*/?>", "\n---\n", text)
    text = re.sub(r"<icon[^>]*/?>", "• ", text)
    text = re.sub(r"</?(?:box|row|col|card|stack|grid|list|item)[^>]*>", "\n", text)
    text = re.sub(r"<badge[^>]*>(.*?)</badge>", r" `[\1]` ", text, flags=re.S)
    text = re.sub(r"<text[^>]*>(.*?)</text>", r"\1", text, flags=re.S)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def render_markdown(conv: dict, messages: list) -> str:
    title = conv.get("title") or "Untitled"
    safe_title = title.replace('"', '\\"')
    updated = conv.get("updatedAt") or ""
    lines = [
        "---",
        f'title: "{safe_title}"',
        f'id: "{conv.get("id", "")}"',
        f'url: "{conv.get("url", "")}"',
        f'updated: "{updated}"',
        f"messages: {len(messages)}",
        "---",
        "",
        f"# {title}",
        "",
        f"> 备份时间：{updated[:19].replace('T', ' ')} ｜ 共 {len(messages)} 条消息",
        "",
        "---",
        "",
    ]
    turn = 0
    for m in messages:
        content = strip_widget_tags_for_md(m["content"])
        if m["role"] == "user":
            turn += 1
            lines.extend([f"## 🧑 第 {turn} 轮 · 我的提问", "", content, ""])
        else:
            lines.extend([f"## 🤖 第 {turn or 1} 轮 · GPT 回答", "", content, "", "---", ""])
    return "\n".join(lines)


# ==================== 高颜值 Markdown + ChatGPT 卡片组件转 HTML ====================

def render_inline_md(s: str) -> str:
    # 保护行内代码
    code_tokens = []

    def save_code(m):
        code_tokens.append(f'<code class="inline-code">{html.escape(m.group(1))}</code>')
        return f"\x00CODE{len(code_tokens) - 1}\x00"

    s = re.sub(r"`([^`\n]+)`", save_code, s)
    # 图片（若后台尚未下载完占位符，友好提示）
    def img_repl(m):
        alt_txt = html.escape(m.group(1))
        src_txt = m.group(2)
        if "__ASSET__" in src_txt:
            return '<span class="gpt-badge">⏳ 图片后台同步中...</span>'
        return f'<div class="img-wrap"><img src="{html.escape(src_txt)}" alt="{alt_txt}" loading="lazy" onclick="window.open(this.src,\'_blank\')" /></div>'

    s = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", img_repl, s)
    # 链接
    def link_repl(m):
        label_txt = m.group(1)
        href_txt = m.group(2)
        if "__ASSET__" in href_txt:
            return f'<span class="gpt-badge">⏳ {label_txt} (后台下载中)</span>'
        return f'<a href="{html.escape(href_txt)}" target="_blank" rel="noopener">{label_txt}</a>'

    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", link_repl, s)
    # 加粗 & 斜体
    s = re.sub(r"\*\*([^\n*]+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<!\*)\*([^\n*]+?)\*(?!\*)", r"<em>\1</em>", s)

    for idx, tok in enumerate(code_tokens):
        s = s.replace(f"\x00CODE{idx}\x00", tok)
    return s


def convert_gpt_widgets(text: str) -> str:
    """将 ChatGPT 内部的 <box>/<row>/<badge>/<text>/<divider>/<icon> 转为漂亮的 HTML 卡片组件。"""
    def badge_repl(m):
        attrs = m.group(1) or ""
        inner = render_inline_md(html.escape(m.group(2).strip()))
        color = "neutral"
        cm = re.search(r'color=["\']?([a-zA-Z]+)', attrs)
        if cm:
            color = cm.group(1).lower()
        return f'<span class="gpt-badge badge-{color}">{inner}</span>'

    def text_repl(m):
        attrs = m.group(1) or ""
        inner = render_inline_md(html.escape(m.group(2).strip()))
        color = ""
        cm = re.search(r'color=["\']?([a-zA-Z]+)', attrs)
        if cm:
            color = f" txt-{cm.group(1).lower()}"
        return f'<span class="gpt-text{color}">{inner}</span>'

    def icon_repl(m):
        attrs = m.group(1) or ""
        if "check" in attrs:
            return '<span class="gpt-icon">✅</span>'
        if "warn" in attrs or "alert" in attrs:
            return '<span class="gpt-icon">⚠️</span>'
        return '<span class="gpt-icon">✦</span>'

    # 先转换叶子标签
    text = re.sub(r"<divider[^>]*/?>", "\n\x01DIVIDER\x01\n", text)
    text = re.sub(r"<icon([^>]*)/?>", lambda m: f"\x01RAW:{icon_repl(m)}\x01", text)
    text = re.sub(r"<badge([^>]*)>(.*?)</badge>", lambda m: f"\x01RAW:{badge_repl(m)}\x01", text, flags=re.S)
    text = re.sub(r"<text([^>]*)>(.*?)</text>", lambda m: f"\x01RAW:{text_repl(m)}\x01", text, flags=re.S)

    # 再转换容器标签
    text = re.sub(r"<box[^>]*>", "\n\x01BOX_OPEN\x01\n", text)
    text = re.sub(r"</box>", "\n\x01BOX_CLOSE\x01\n", text)
    text = re.sub(r"<row[^>]*>", "\n\x01ROW_OPEN\x01\n", text)
    text = re.sub(r"</row>", "\n\x01ROW_CLOSE\x01\n", text)
    text = re.sub(r"<col[^>]*>", "\n\x01COL_OPEN\x01\n", text)
    text = re.sub(r"</col>", "\n\x01COL_CLOSE\x01\n", text)
    return text


def md_to_rich_html(md: str) -> str:
    # 1. 提取代码块，避免被后续规则误处理
    code_blocks = []

    def save_fence(m):
        lang = (m.group(1) or "text").strip()
        code = html.escape(m.group(2).rstrip("\n"))
        lang_cls = f' class="language-{html.escape(lang)}"' if lang and lang != "text" else ""
        block_html = (
            f'<div class="code-block no-katex">'
            f'<div class="code-header"><span>{html.escape(lang)}</span>'
            f'<button class="copy-btn" onclick="copyCode(this)">复制代码</button></div>'
            f"<pre><code{lang_cls}>{code}</code></pre></div>"
        )
        code_blocks.append(block_html)
        return f"\n\x00FENCE{len(code_blocks) - 1}\x00\n"

    md = re.sub(r"```([a-zA-Z0-9_+-]*)\n([\s\S]*?)```", save_fence, md)
    md = convert_gpt_widgets(md)

    lines = md.split("\n")
    out = []
    i = 0
    in_ul = False
    in_ol = False

    def close_lists():
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()

        if not stripped:
            close_lists()
            i += 1
            continue

        # 还原代码块占位
        fm = re.match(r"^\x00FENCE(\d+)\x00$", stripped)
        if fm:
            close_lists()
            out.append(code_blocks[int(fm.group(1))])
            i += 1
            continue

        # 还原卡片容器占位
        if stripped == "\x01BOX_OPEN\x01":
            close_lists()
            out.append('<div class="gpt-card">')
            i += 1
            continue
        if stripped == "\x01BOX_CLOSE\x01":
            close_lists()
            out.append("</div>")
            i += 1
            continue
        if stripped == "\x01ROW_OPEN\x01":
            close_lists()
            out.append('<div class="gpt-row">')
            i += 1
            continue
        if stripped == "\x01ROW_CLOSE\x01":
            close_lists()
            out.append("</div>")
            i += 1
            continue
        if stripped == "\x01COL_OPEN\x01":
            close_lists()
            out.append('<div class="gpt-col">')
            i += 1
            continue
        if stripped == "\x01COL_CLOSE\x01":
            close_lists()
            out.append("</div>")
            i += 1
            continue
        if stripped == "\x01DIVIDER\x01" or re.match(r"^[-*_]{3,}$", stripped):
            close_lists()
            out.append('<hr class="md-hr" />')
            i += 1
            continue

        # 表格检测
        if "|" in stripped and i + 1 < len(lines) and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*$", lines[i + 1]):
            close_lists()
            table_lines = []
            while i < len(lines) and "|" in lines[i]:
                table_lines.append(lines[i].strip())
                i += 1
            if len(table_lines) >= 2:
                def split_row(r):
                    r = r.strip().strip("|")
                    return [render_inline_md(html.escape(c.strip())) for c in r.split("|")]
                headers = split_row(table_lines[0])
                body_rows = [split_row(r) for r in table_lines[2:]]
                th_html = "".join(f"<th>{h}</th>" for h in headers)
                tr_html = "".join(
                    "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
                    for row in body_rows
                )
                out.append(f'<div class="table-wrap"><table><thead><tr>{th_html}</tr></thead><tbody>{tr_html}</tbody></table></div>')
            continue

        # 标题 H1-H6
        hm = re.match(r"^(#{1,6})\s+(.*)$", stripped)
        if hm:
            close_lists()
            lvl = len(hm.group(1))
            out.append(f"<h{lvl}>{render_inline_md(html.escape(hm.group(2)))}</h{lvl}>")
            i += 1
            continue

        # 引用块
        if stripped.startswith("> "):
            close_lists()
            q_lines = []
            while i < len(lines) and lines[i].strip().startswith("> "):
                q_lines.append(render_inline_md(html.escape(lines[i].strip()[2:])))
                i += 1
            out.append(f'<blockquote>{"<br>".join(q_lines)}</blockquote>')
            continue

        # 无序列表
        ulm = re.match(r"^[-*•]\s+(.*)$", stripped)
        if ulm:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            out.append(f"<li>{restore_raw(render_inline_md(html.escape(ulm.group(1))))}</li>")
            i += 1
            continue

        # 有序列表
        olm = re.match(r"^\d+\.\s+(.*)$", stripped)
        if olm:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append("<ol>")
                in_ol = True
            out.append(f"<li>{restore_raw(render_inline_md(html.escape(olm.group(1))))}</li>")
            i += 1
            continue

        # 普通段落
        close_lists()
        escaped = html.escape(stripped)
        out.append(f"<p>{restore_raw(render_inline_md(escaped))}</p>")
        i += 1

    close_lists()
    return "\n".join(out)


def restore_raw(s: str) -> str:
    return re.sub(
        r"\x01RAW:(.*?)\x01",
        lambda m: html.unescape(m.group(1)),
        s,
        flags=re.S,
    )


def render_chatgpt_html(conv: dict, messages: list, html_folder="") -> str:
    title = conv.get("title") or "Untitled"
    updated = (conv.get("updatedAt") or "")[:19].replace("T", " ")
    url = conv.get("url") or ""

    chat_blocks = []
    for m in messages:
        body_html = md_to_rich_html(m["content"])
        if html_folder:
            # Only generated links move a level deeper. Preserve quoted paths in prose and code.
            body_html = re.sub(r'(<(?:a href|img src)=")\.\./assets/', r'\g<1>../../assets/', body_html)
        if m["role"] == "user":
            chat_blocks.append(
                f'<div class="turn user-turn">'
                f'  <div class="user-bubble">{body_html}</div>'
                f"</div>"
            )
        else:
            chat_blocks.append(
                f'<div class="turn assistant-turn">'
                f'  <div class="gpt-avatar" title="ChatGPT">✦</div>'
                f'  <div class="assistant-body">{body_html}</div>'
                f"</div>"
            )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{html.escape(title)} - ChatGPT 备份</title>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/styles/github-dark.min.css" crossorigin="anonymous" />
<script defer src="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.11.1/highlight.min.js" crossorigin="anonymous"></script>
<link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.11/katex.min.css" crossorigin="anonymous" />
<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.11/katex.min.js" crossorigin="anonymous"></script>
<script defer src="https://cdnjs.cloudflare.com/ajax/libs/KaTeX/0.16.11/contrib/auto-render.min.js" crossorigin="anonymous"></script>
<style>
  :root {{
    --bg: #ffffff;
    --bg-sub: #f9fafb;
    --text: #0d0d0d;
    --text-muted: #6b7280;
    --border: #e5e7eb;
    --user-bg: #f4f4f4;
    --user-text: #0d0d0d;
    --card-bg: #f9fafb;
    --code-bg: #0f172a;
    --code-header: #1e293b;
    --inline-code: #f3f4f6;
    --accent: #10a37f;
  }}
  [data-theme="dark"] {{
    --bg: #212121;
    --bg-sub: #171717;
    --text: #ececec;
    --text-muted: #9ca3af;
    --border: #333333;
    --user-bg: #2f2f2f;
    --user-text: #ececec;
    --card-bg: #2a2a2a;
    --code-bg: #0d0d0d;
    --code-header: #1a1a1a;
    --inline-code: #333333;
    --accent: #19c37d;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    background: var(--bg);
    color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, "PingFang SC", "Hiragino Sans GB", sans-serif;
    line-height: 1.75;
    font-size: 15.5px;
    transition: background .2s, color .2s;
  }}
  .topbar {{
    position: sticky;
    top: 0;
    z-index: 50;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    padding: 12px 24px;
    background: var(--bg);
    border-bottom: 1px solid var(--border);
    backdrop-filter: blur(8px);
  }}
  .topbar-left {{ display: flex; align-items: center; gap: 14px; min-width: 0; }}
  .back-btn {{
    text-decoration: none;
    color: var(--text-muted);
    font-size: 13.5px;
    padding: 5px 10px;
    border-radius: 8px;
    border: 1px solid var(--border);
    white-space: nowrap;
  }}
  .back-btn:hover {{ background: var(--user-bg); color: var(--text); }}
  .top-title {{
    font-weight: 600;
    font-size: 15px;
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }}
  .topbar-right {{ display: flex; align-items: center; gap: 10px; flex-shrink: 0; }}
  .meta-pill {{ font-size: 12px; color: var(--text-muted); }}
  .theme-btn {{
    background: transparent;
    border: 1px solid var(--border);
    color: var(--text);
    padding: 5px 10px;
    border-radius: 8px;
    cursor: pointer;
    font-size: 12.5px;
  }}
  .theme-btn:hover {{ background: var(--user-bg); }}
  .chat-container {{
    max-width: 820px;
    margin: 0 auto;
    padding: 32px 20px 80px;
    display: flex;
    flex-direction: column;
    gap: 26px;
  }}
  .turn {{ display: flex; width: 100%; }}
  /* 用户消息靠右，仿 ChatGPT 气泡 */
  .user-turn {{ justify-content: flex-end; }}
  .user-bubble {{
    max-width: 78%;
    background: var(--user-bg);
    color: var(--user-text);
    padding: 12px 18px;
    border-radius: 20px 20px 6px 20px;
    word-break: break-word;
  }}
  .user-bubble p:first-child {{ margin-top: 0; }}
  .user-bubble p:last-child {{ margin-bottom: 0; }}
  /* GPT 回复靠左，宽版优雅排版 */
  .assistant-turn {{ justify-content: flex-start; align-items: flex-start; gap: 14px; }}
  .gpt-avatar {{
    width: 30px;
    height: 30px;
    border-radius: 50%;
    background: var(--accent);
    color: #fff;
    display: flex;
    align-items: center;
    justify-content: center;
    font-size: 15px;
    flex-shrink: 0;
    margin-top: 2px;
  }}
  .assistant-body {{ flex: 1; min-width: 0; word-break: break-word; }}
  .assistant-body > :first-child {{ margin-top: 0; }}
  h1, h2, h3, h4 {{ margin: 20px 0 10px; line-height: 1.4; font-weight: 600; }}
  h1 {{ font-size: 1.45em; }}
  h2 {{ font-size: 1.25em; }}
  h3 {{ font-size: 1.1em; }}
  p {{ margin: 0 0 12px; }}
  ul, ol {{ margin: 0 0 14px; padding-left: 22px; }}
  li {{ margin: 5px 0; }}
  blockquote {{
    margin: 12px 0;
    padding: 8px 14px;
    border-left: 3px solid var(--accent);
    background: var(--card-bg);
    border-radius: 0 8px 8px 0;
    color: var(--text-muted);
  }}
  .md-hr {{ border: none; border-top: 1px solid var(--border); margin: 18px 0; }}
  .inline-code {{
    background: var(--inline-code);
    padding: 2px 6px;
    border-radius: 5px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 0.88em;
  }}
  .code-block {{
    margin: 14px 0;
    border-radius: 10px;
    overflow: hidden;
    background: var(--code-bg);
    border: 1px solid var(--border);
  }}
  .code-header {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding: 7px 14px;
    background: var(--code-header);
    color: #94a3b8;
    font-size: 12px;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  }}
  .copy-btn {{
    background: transparent;
    border: 1px solid #475569;
    color: #cbd5e1;
    border-radius: 5px;
    padding: 2px 8px;
    font-size: 11.5px;
    cursor: pointer;
  }}
  .copy-btn:hover {{ background: #334155; color: #fff; }}
  .code-block pre {{
    margin: 0;
    padding: 14px 16px;
    overflow-x: auto;
    color: #f8fafc;
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 13.5px;
    line-height: 1.55;
  }}
  .table-wrap {{ overflow-x: auto; margin: 14px 0; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 14px; }}
  th, td {{ border: 1px solid var(--border); padding: 8px 12px; text-align: left; }}
  th {{ background: var(--card-bg); font-weight: 600; }}
  /* ChatGPT 富文本卡片样式 */
  .gpt-card {{
    background: var(--card-bg);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 14px 16px;
    margin: 12px 0;
  }}
  .gpt-card .gpt-card {{
    background: transparent;
    border: none;
    padding: 0;
    margin: 4px 0;
  }}
  .gpt-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 12px;
    flex-wrap: wrap;
    padding: 6px 0;
  }}
  .gpt-col {{ display: flex; flex-direction: column; gap: 4px; }}
  .gpt-badge {{
    display: inline-block;
    padding: 2px 10px;
    border-radius: 999px;
    font-size: 12px;
    font-weight: 500;
    background: var(--inline-code);
  }}
  .badge-success {{ background: #dcfce7; color: #166534; }}
  .badge-warning {{ background: #fef3c7; color: #92400e; }}
  .badge-danger, .badge-error {{ background: #fee2e2; color: #991b1b; }}
  .txt-secondary {{ color: var(--text-muted); font-size: 0.92em; }}
  .txt-success {{ color: #16a34a; font-weight: 500; }}
  .txt-warning {{ color: #d97706; font-weight: 500; }}
  .gpt-icon {{ margin-right: 4px; }}
  .img-wrap {{ margin: 12px 0; }}
  .img-wrap img {{
    max-width: 100%;
    max-height: 520px;
    border-radius: 10px;
    border: 1px solid var(--border);
    cursor: zoom-in;
  }}
  a {{ color: #2563eb; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
</style>
</head>
<body>
  <header class="topbar">
    <div class="topbar-left">
      <a class="back-btn" href="{'../../' if html_folder else '../'}index.html">← 全部对话</a>
      <div class="top-title" title="{html.escape(title)}">{html.escape(title)}</div>
    </div>
    <div class="topbar-right">
      <span class="meta-pill">{html.escape(updated)} · {len(messages)} 条</span>
      {f'<a class="back-btn" href="{html.escape(url)}" target="_blank">原链接</a>' if url else ''}
      <button class="theme-btn" onclick="toggleTheme()" id="themeBtn">🌙 深色</button>
    </div>
  </header>
  <main class="chat-container">
    {''.join(chat_blocks)}
  </main>
  <script>
    function applyTheme(t) {{
      document.documentElement.setAttribute('data-theme', t);
      document.getElementById('themeBtn').textContent = t === 'dark' ? '☀️ 浅色' : '🌙 深色';
    }}
    function toggleTheme() {{
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      localStorage.setItem('cgpt_bak_theme', next);
      applyTheme(next);
    }}
    applyTheme(localStorage.getItem('cgpt_bak_theme') || 'light');
    window.addEventListener('DOMContentLoaded', () => {{
      if (window.hljs) {{
        document.querySelectorAll('.code-block pre code').forEach((el) => window.hljs.highlightElement(el));
      }}
      if (window.renderMathInElement) {{
        window.renderMathInElement(document.body, {{
          delimiters: [
            {{ left: '$$', right: '$$', display: true }},
            {{ left: '\\\\[', right: '\\\\]', display: true }},
            {{ left: '\\\\(', right: '\\\\)', display: false }}
          ],
          throwOnError: false,
          ignoredClasses: ['no-katex', 'inline-code']
        }});
      }}
    }});
    function copyCode(btn) {{
      const code = btn.closest('.code-block').querySelector('code').innerText;
      navigator.clipboard.writeText(code).then(() => {{
        btn.textContent = '已复制 ✓';
        setTimeout(() => btn.textContent = '复制代码', 1500);
      }});
    }}
  </script>
</body>
</html>"""


def rebuild_space_index_html(space: SpacePaths, index: dict, target_html: Path | None = None) -> None:
    items = sorted(
        index.values(),
        key=lambda x: x.get("updatedAt") or "",
        reverse=True,
    )
    rows = []
    folders = Counter(item.get("htmlFolder") or "" for item in items)
    project_filter = ""
    if any(folders):
        options = ['<option value="">全部项目与普通会话</option>']
        if folders[""]:
            options.append(f'<option value="/">普通会话（{folders[""]}）</option>')
        for folder in sorted(filter(None, folders), key=str.casefold):
            label = html.escape(folder)
            options.append(f'<option value="{label}">{label}（{folders[folder]}）</option>')
        project_filter = (f'<select id="project" aria-label="按项目筛选" onchange="filterRows()">'
                          f'{"".join(options)}</select>')
    for item in items:
        title = html.escape(item.get("title") or "Untitled")
        proj = html.escape(item.get("project") or "")
        proj_badge = f' <span class="cnt" style="background:#e0f2fe;color:#0369a1;">📁 {proj}</span>' if proj else ""
        updated = html.escape((item.get("updatedAt") or "")[:19].replace("T", " "))
        count = item.get("messageCount", 0)
        base = quote(item.get("baseName", ""), safe="")
        archive = Archive(space.root, str(item.get("id") or ""))
        extra = ""
        if item.get("hasRaw"):
            extra += f' · <a class="act-sub" href="branches/{archive.key}.html">全部分支</a>'
            extra += f' · <a class="act-sub" href="raw/{archive.key}.json">原始 JSON</a>'
        if item.get("hasHistory"):
            extra += f' · <a class="act-sub" href="history/{archive.key}/index.html">历史版本</a>'
        folder = item.get("htmlFolder") or ""
        subdir = quote(folder, safe="") + "/" if folder else ""
        html_rel = f"html/{subdir}{base}.html"
        md_rel = f"markdown/{base}.md"
        rows.append(
            f'<tr data-title="{(title + " " + proj).lower()}" data-folder="{html.escape(folder or "/")}">'
            f'<td><a class="title" href="{html_rel}">{title}</a>{proj_badge}</td>'
            f'<td><span class="cnt">{count} 条</span></td>'
            f'<td class="date">{updated}</td>'
            f'<td><a class="act" href="{html_rel}">打开对话</a> · '
            f'<a class="act-sub" href="{md_rel}" target="_blank">Markdown</a>{extra}</td>'
            f"</tr>"
        )

    asset_count = sum(1 for p in space.assets_dir.iterdir() if p.is_file()) if space.assets_dir.is_dir() else 0
    ws_icon = "🏠" if space.workspace_id == "personal" else "🏢"
    scope_bar = ""
    if not space.is_legacy:
        scope_bar = (
            f'<div class="scope-bar">'
            f'<a class="portal-link" href="../../index.html">← 全部账号与空间</a>'
            f'<span class="scope-pill">👤 {html.escape(space.account_label)}</span>'
            f'<span class="scope-pill ws">{ws_icon} {html.escape(space.workspace_label)}</span>'
            f"</div>"
        )
    elif target_html == LEGACY_INDEX_HTML:
        scope_bar = (
            '<div class="scope-bar">'
            '<a class="portal-link" href="index.html">← 全部账号与空间</a>'
            '<span class="scope-pill">📦 历史旧版备份（打开原账号空间后自动迁移归位）</span>'
            "</div>"
        )
    page_title = (
        f"{html.escape(space.account_label)} · {html.escape(space.workspace_label)} - ChatGPT 本地备份库（共 {len(items)} 个对话）"
        if not space.is_legacy
        else f"ChatGPT 本地备份库（共 {len(items)} 个对话）"
    )
    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>{page_title}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", sans-serif; background: #f9fafb; color: #0d0d0d; max-width: 980px; margin: 0 auto; padding: 32px 20px; }}
  .scope-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-bottom: 14px; }}
  .portal-link {{ display: inline-flex; align-items: center; padding: 5px 11px; border-radius: 8px; border: 1px solid #e5e7eb; background: #fff; color: #374151; font-size: 13px; text-decoration: none; }}
  .portal-link:hover {{ border-color: #10a37f; color: #10a37f; }}
  .scope-pill {{ background: #eef2ff; color: #3730a3; padding: 4px 10px; border-radius: 999px; font-size: 12.5px; font-weight: 500; }}
  .scope-pill.ws {{ background: #ecfdf5; color: #047857; }}
  h1 {{ font-size: 22px; margin: 0 0 6px; }}
  .meta {{ color: #6b7280; font-size: 13px; margin-bottom: 18px; }}
  #search {{ width: 100%; box-sizing: border-box; padding: 11px 16px; font-size: 14.5px; border: 1px solid #e5e7eb; border-radius: 12px; margin-bottom: 18px; background: #fff; outline: none; }}
  #search:focus {{ border-color: #10a37f; box-shadow: 0 0 0 3px rgba(16,163,127,0.12); }}
  .filters {{ display:flex; gap:10px; flex-wrap:wrap; margin-bottom:18px; }}
  .filters #search {{ flex:1 1 240px; margin:0; }}
  #project {{ max-width:100%; border:1px solid #e5e7eb; border-radius:12px; padding:10px; background:white; font:inherit; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff; border-radius: 14px; overflow: hidden; border: 1px solid #e5e7eb; }}
  th, td {{ padding: 13px 16px; border-bottom: 1px solid #f3f4f6; text-align: left; font-size: 14px; }}
  th {{ background: #f9fafb; font-weight: 600; color: #6b7280; font-size: 12.5px; }}
  tr:hover {{ background: #f9fafb; }}
  a {{ color: #0d0d0d; text-decoration: none; }}
  a.title {{ font-weight: 500; }}
  a.title:hover {{ color: #10a37f; }}
  a.act {{ color: #10a37f; font-weight: 500; }}
  a.act-sub {{ color: #6b7280; font-size: 13px; }}
  .cnt {{ background: #f3f4f6; color: #4b5563; padding: 2px 8px; border-radius: 999px; font-size: 12px; }}
  .date {{ color: #6b7280; font-size: 13px; white-space: nowrap; }}
</style>
</head>
<body>
  {scope_bar}
  <h1>✦ ChatGPT 本地离线备份库</h1>
  <div class="meta">已备份对话：<b>{len(items)}</b> 个 ｜ 已缓存图片/附件：<b>{asset_count}</b> 个 ｜ 最近更新：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</div>
  <p><a class="act" href="http://{HOST}:{PORT}/search#scope={quote(space.scope_key, safe='')}">全文与语义搜索（需启动本机服务）</a>
  {' · <a class="act-sub" href="附件校验报告.md">附件校验报告</a>' if (space.root / '附件校验报告.md').is_file() else ''}</p>
  <div class="filters">{project_filter}
    <input id="search" type="search" aria-label="搜索标题或项目" placeholder="搜索标题或项目…" oninput="filterRows()" />
  </div>
  <table>
    <thead><tr><th>对话标题</th><th>消息数</th><th>更新时间</th><th>操作</th></tr></thead>
    <tbody id="tbody">{''.join(rows)}</tbody>
  </table>
  <script>
    function filterRows() {{
      const q = document.getElementById('search').value.trim().toLowerCase();
      const folder = document.getElementById('project')?.value;
      document.querySelectorAll('#tbody tr').forEach(tr => {{
        const match = (!folder || folder === tr.dataset.folder) && tr.dataset.title.includes(q);
        tr.style.display = match ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""
    dest = target_html or space.index_html
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_suffix(".html.tmp")
    temp.write_text(page, encoding="utf-8")
    temp.replace(dest)


def rebuild_root_portal_html() -> None:
    """在 backups/index.html 生成多账号、多空间总览导航页。"""
    registry = load_spaces_registry()
    valid_spaces = []
    for meta in registry.values():
        rel_dir = str(meta.get("relDir") or "").strip()
        if not rel_dir:
            continue
        sp_root = BACKUP_DIR / rel_dir
        if not _is_within_backup_dir(sp_root) or not sp_root.is_dir():
            continue
        idx = load_index_at(sp_root / ".index.json")
        assets_dir = sp_root / "assets"
        asset_cnt = sum(1 for p in assets_dir.iterdir() if p.is_file()) if assets_dir.is_dir() else 0
        valid_spaces.append({
            **meta,
            "conversations": len(idx),
            "assets": asset_cnt,
        })

    legacy_exists = has_legacy_root()
    if not valid_spaces:
        if legacy_exists:
            sp = legacy_space()
            rebuild_space_index_html(sp, load_index(sp), target_html=ROOT_INDEX_HTML)
        return

    # 若仍有未归位的历史旧版根目录备份，保留独立入口 legacy-index.html，确保绝不丢失访问
    legacy_section = ""
    legacy_convs = 0
    legacy_assets = 0
    if legacy_exists:
        lsp = legacy_space()
        lidx = load_index(lsp)
        legacy_convs = len(lidx)
        legacy_assets = sum(1 for p in LEGACY_ASSETS_DIR.iterdir() if p.is_file()) if LEGACY_ASSETS_DIR.is_dir() else 0
        rebuild_space_index_html(lsp, lidx, target_html=LEGACY_INDEX_HTML)
        legacy_section = f"""
  <section class="acc-group">
    <div class="acc-head">📦 待归位的历史备份 <span class="acc-sub">（打开原账号/空间后自动迁移归入对应目录）</span></div>
    <div class="cards">
      <a class="card legacy" href="legacy-index.html">
        <div class="card-top"><span class="ws-name">📂 原根目录备份</span><span class="badge">待迁移</span></div>
        <div class="card-stats"><b>{legacy_convs}</b> 个对话 · <b>{legacy_assets}</b> 个附件</div>
      </a>
    </div>
  </section>"""
    elif LEGACY_INDEX_HTML.exists():
        LEGACY_INDEX_HTML.unlink(missing_ok=True)

    grouped: dict[str, list[dict]] = {}
    for sp in valid_spaces:
        acc_key = str(sp.get("accountLabel") or sp.get("accountId") or "default")
        grouped.setdefault(acc_key, []).append(sp)

    total_convs = sum(s["conversations"] for s in valid_spaces) + legacy_convs
    total_assets = sum(s["assets"] for s in valid_spaces) + legacy_assets

    sections = []
    for acc_label in sorted(grouped.keys()):
        spaces = sorted(
            grouped[acc_label],
            key=lambda s: (0 if s.get("workspaceId") == "personal" else 1, -(s.get("conversations") or 0), s.get("workspaceLabel") or ""),
        )
        cards = []
        for s in spaces:
            is_personal = s.get("workspaceId") == "personal"
            icon = "🏠" if is_personal else "🏢"
            ws_label = html.escape(str(s.get("workspaceLabel") or ("个人空间" if is_personal else "工作空间")))
            rel_href = "/".join(quote(part) for part in str(s["relDir"]).split("/")) + "/index.html"
            updated = html.escape(str(s.get("updatedAt") or "")[:19].replace("T", " "))
            badge = "个人" if is_personal else "空间"
            cards.append(
                f'<a class="card" href="{rel_href}">'
                f'  <div class="card-top"><span class="ws-name">{icon} {ws_label}</span><span class="badge">{badge}</span></div>'
                f'  <div class="card-stats"><b>{s["conversations"]}</b> 个对话 · <b>{s["assets"]}</b> 个附件</div>'
                f'  <div class="card-meta">目录：{html.escape(str(s["relDir"]))}<br/>更新：{updated}</div>'
                f"</a>"
            )
        sections.append(
            f'<section class="acc-group">'
            f'  <div class="acc-head">👤 {html.escape(acc_label)} <span class="acc-sub">{len(spaces)} 个空间</span></div>'
            f'  <div class="cards">{"".join(cards)}</div>'
            f"</section>"
        )

    portal = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ChatGPT 多账号/多空间本地备份库（共 {total_convs} 个对话）</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", sans-serif; background: #f9fafb; color: #0d0d0d; max-width: 980px; margin: 0 auto; padding: 36px 20px; }}
  h1 {{ font-size: 24px; margin: 0 0 8px; }}
  .meta {{ color: #6b7280; font-size: 13.5px; margin-bottom: 26px; }}
  .acc-group {{ margin-bottom: 28px; }}
  .acc-head {{ font-size: 16px; font-weight: 600; color: #111827; margin-bottom: 12px; display: flex; align-items: center; gap: 8px; }}
  .acc-sub {{ font-size: 12.5px; font-weight: 400; color: #6b7280; }}
  .cards {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(270px, 1fr)); gap: 14px; }}
  .card {{ display: block; text-decoration: none; color: inherit; background: #fff; border: 1px solid #e5e7eb; border-radius: 14px; padding: 16px 18px; transition: border-color .18s, box-shadow .18s, transform .18s; }}
  .card:hover {{ border-color: #10a37f; box-shadow: 0 6px 20px rgba(16, 163, 127, 0.1); transform: translateY(-1px); }}
  .card.legacy {{ background: #fffbeb; border-color: #fde68a; }}
  .card-top {{ display: flex; align-items: center; justify-content: space-between; gap: 8px; margin-bottom: 10px; }}
  .ws-name {{ font-size: 15px; font-weight: 600; color: #111827; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }}
  .badge {{ background: #ecfdf5; color: #047857; font-size: 11.5px; padding: 2px 8px; border-radius: 999px; flex-shrink: 0; }}
  .card.legacy .badge {{ background: #fef3c7; color: #92400e; }}
  .card-stats {{ font-size: 14px; color: #374151; margin-bottom: 8px; }}
  .card-meta {{ font-size: 12px; color: #6b7280; line-height: 1.5; word-break: break-all; }}
</style>
</head>
<body>
  <h1>✦ ChatGPT 多账号 / 多空间本地离线备份库</h1>
  <div class="meta">共 <b>{len(grouped)}</b> 个账号 · <b>{len(valid_spaces)}</b> 个空间 · <b>{total_convs}</b> 个对话 · <b>{total_assets}</b> 个图片/附件 ｜ 更新时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</div>
  <p><a style="color:#057662" href="http://{HOST}:{PORT}/search">跨空间全文与语义搜索（需启动本机服务）</a></p>
  {''.join(sections)}
  {legacy_section}
</body>
</html>
"""
    temp = ROOT_INDEX_HTML.with_suffix(".html.tmp")
    temp.write_text(portal, encoding="utf-8")
    temp.replace(ROOT_INDEX_HTML)


def _merge_move_dir(src: Path, dst: Path, conflicts: Path) -> None:
    if not src.exists():
        return
    if not dst.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return
    for item in list(src.iterdir()):
        target = dst / item.name
        if not target.exists():
            shutil.move(str(item), str(target))
        elif item.is_dir() and target.is_dir():
            _merge_move_dir(item, target, conflicts / item.name)
        elif item.is_file() and target.is_file() and filecmp.cmp(item, target, shallow=False):
            item.unlink(missing_ok=True)
        else:
            conflicts.mkdir(parents=True, exist_ok=True)
            shutil.move(str(item), str(conflicts / item.name))
    try:
        src.rmdir()
    except OSError:
        pass


def try_claim_legacy_root(space: SpacePaths, sample_ids: list[str]) -> dict:
    """当旧版根目录 backups/ 存在历史对话，且当前账号/空间的会话 ID 命中其中任意一条时，自动平滑迁移至该空间子目录。"""
    if space.is_legacy or not sample_ids:
        return {"migrated": False, "count": 0, "legacyPending": has_legacy_root()}
    with CONVERSATION_WRITE_LOCK:
        if not has_legacy_root():
            return {"migrated": False, "count": 0, "legacyPending": False}
        legacy_idx = load_index_at(LEGACY_INDEX_JSON)
        if not legacy_idx and LEGACY_JSON_DIR.is_dir():
            for jf in LEGACY_JSON_DIR.glob("*.json"):
                try:
                    d = json.loads(jf.read_text(encoding="utf-8"))
                    if d.get("id"):
                        legacy_idx[d["id"]] = {"id": d["id"], "baseName": jf.stem}
                except Exception:
                    continue
        matched = any(str(cid) in legacy_idx for cid in sample_ids if cid)
        if not matched:
            return {"migrated": False, "count": 0, "legacyPending": True}

        space.root.mkdir(parents=True, exist_ok=True)
        current_idx = load_index(space)
        conflicts = space.root / "migration-conflicts" / uuid4().hex
        # Never let overlapping legacy conversations replace or masquerade as the current view.
        for cid in legacy_idx.keys() & current_idx.keys():
            base = legacy_idx[cid].get("baseName")
            if base and Path(base).name == base:
                for folder, suffix in (("json", ".json"), ("markdown", ".md"), ("html", ".html")):
                    older = BACKUP_DIR / folder / (base + suffix)
                    if folder == "html":
                        older = html_path(legacy_space(), base, legacy_idx[cid].get("htmlFolder") or "")
                    if older.is_file():
                        (conflicts / folder).mkdir(parents=True, exist_ok=True)
                        shutil.move(str(older), str(conflicts / folder / older.name))
            old = Archive(BACKUP_DIR, cid)
            for older in (old.raw, old.branches):
                if older.is_file():
                    (conflicts / older.parent.name).mkdir(parents=True, exist_ok=True)
                    shutil.move(str(older), str(conflicts / older.parent.name / older.name))
        for sub_name in ("html", "markdown", "json", "assets", "raw", "branches", "history"):
            _merge_move_dir(BACKUP_DIR / sub_name, space.root / sub_name, conflicts / sub_name)
        ensure_space_dirs(space)
        backup_assets.move_records(legacy_space(), space, list(legacy_idx), None)

        for cid in legacy_idx.keys() & current_idx.keys():
            merged_archive = Archive(space.root, cid)
            if merged_archive.history.is_dir():
                merged_archive.rebuild_history(current_idx[cid])
                current_idx[cid]["hasHistory"] = True
        merged = dict(legacy_idx)
        merged.update(current_idx)
        save_index(space, merged)
        LEGACY_INDEX_JSON.unlink(missing_ok=True)
        LEGACY_INDEX_HTML.unlink(missing_ok=True)

        organize_project_html(space)
        merged = load_index(space)
        _persist_space_metadata(space, merged)
        rebuild_space_index_html(space, merged)
        rebuild_root_portal_html()
        return {"migrated": True, "count": len(legacy_idx), "legacyPending": False, "relDir": space.rel_dir}


def _collect_doc_asset_filenames(doc: dict, amap: dict) -> set[str]:
    names: set[str] = set()
    for msg in asset_messages(doc):
        for asset in msg.get("assets") or []:
            fname = asset.get("filename") or ""
            key = asset.get("keyId") or ""
            if fname and not fname.startswith("__ASSET__"):
                names.add(Path(fname).name)
            elif key and key in amap:
                names.add(amap[key])
        text = msg.get("content") or ""
        for m in re.finditer(r"\.\./assets/([^\s)\"'>]+)", text):
            names.add(Path(m.group(1)).name)
        for m in re.finditer(r"__ASSET__([a-z0-9]+)__", text):
            if m.group(1) in amap:
                names.add(amap[m.group(1)])
    return names


def _historical_assets(space, cid, amap):
    names = set()
    for doc in Archive(space.root, cid).history.glob("*/conversation.json"):
        try:
            names.update(_collect_doc_asset_filenames(json.loads(doc.read_text(encoding="utf-8")), amap))
        except (OSError, ValueError):
            continue
    return names


def reclaim_conversations_from_sibling_spaces(dst_space: SpacePaths, conversation_ids: list[str]) -> dict:
    """
    将同一账号下历史混存于其他空间（例如升级前混入单目录的旧备份）的指定会话及其附件，
    无损拆分迁移到它们真正所属的目标空间，避免重复下载。
    """
    if dst_space.is_legacy or not conversation_ids:
        return {"moved": 0, "assetsMoved": 0}
    wanted_all = {str(cid).strip() for cid in conversation_ids if cid}
    if not wanted_all:
        return {"moved": 0, "assetsMoved": 0}

    with CONVERSATION_WRITE_LOCK:
        registry = load_spaces_registry()
        dst_idx = load_index(dst_space) if dst_space.index_json.exists() else {}
        needed = wanted_all - set(dst_idx.keys())
        if not needed:
            return {"moved": 0, "assetsMoved": 0}

        total_moved = 0
        total_assets_moved = 0
        dst_dirty = False

        for sc_key, meta in list(registry.items()):
            if sc_key == dst_space.scope_key:
                continue
            if str(meta.get("accountId") or "").lower() != dst_space.account_id.lower():
                continue
            rel_dir = str(meta.get("relDir") or "").strip()
            if not rel_dir:
                continue
            src_root = BACKUP_DIR / rel_dir
            if not _is_within_backup_dir(src_root) or not src_root.is_dir():
                continue
            src_space = SpacePaths(
                root=src_root,
                rel_dir=rel_dir,
                scope_key=sc_key,
                account_id=str(meta.get("accountId") or dst_space.account_id),
                account_label=str(meta.get("accountLabel") or dst_space.account_label),
                workspace_id=str(meta.get("workspaceId") or ""),
                workspace_label=str(meta.get("workspaceLabel") or ""),
                is_legacy=False,
            )
            src_idx = load_index(src_space)
            hit_ids = [cid for cid in list(needed) if cid in src_idx]
            if not hit_ids:
                continue

            ensure_space_dirs(dst_space)
            src_amap = get_asset_map(src_space)
            moved_assets: set[str] = set()

            for cid in hit_ids:
                entry = src_idx.pop(cid)
                moved_assets.update(_historical_assets(src_space, cid, src_amap))
                base = str(entry.get("baseName") or "")
                if base and Path(base).name == base:
                    src_json = src_space.json_dir / f"{base}.json"
                    if src_json.is_file():
                        try:
                            doc = json.loads(src_json.read_text(encoding="utf-8"))
                            moved_assets.update(_collect_doc_asset_filenames(doc, src_amap))
                        except Exception:
                            pass
                    subdir = entry.get("htmlFolder") or ""
                    src_page = html_path(src_space, base, subdir)
                    dst_page = html_path(dst_space, base, subdir)
                    if src_page.is_file():
                        dst_page.parent.mkdir(exist_ok=True)
                        if not dst_page.exists():
                            shutil.move(str(src_page), str(dst_page))
                        if dst_page.is_file() and (not src_page.exists() or filecmp.cmp(src_page, dst_page, shallow=False)):
                            _remove_old_page(src_space, src_page)
                    for src_sub, dst_sub, ext in (
                        (src_space.json_dir, dst_space.json_dir, ".json"),
                        (src_space.md_dir, dst_space.md_dir, ".md"),
                    ):
                        sfile = src_sub / f"{base}{ext}"
                        dfile = dst_sub / f"{base}{ext}"
                        if sfile.is_file():
                            if dfile.exists():
                                sfile.unlink(missing_ok=True)
                            else:
                                shutil.move(str(sfile), str(dfile))
                archive = Archive(src_space.root, cid)
                dest = Archive(dst_space.root, cid)
                for source, target in ((archive.raw, dest.raw), (archive.branches, dest.branches),
                                       (archive.history, dest.history)):
                    if source.exists() and not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(source), str(target))
                dst_idx[cid] = entry
                needed.discard(cid)
                total_moved += 1
                dst_dirty = True

            # 计算源空间剩余对话仍引用的附件，避免误删共享附件
            if moved_assets and src_space.assets_dir.is_dir():
                still_used: set[str] = set()
                for rem_cid, rem_entry in src_idx.items():
                    still_used.update(_historical_assets(src_space, rem_cid, src_amap))
                    rbase = str(rem_entry.get("baseName") or "")
                    rjson = src_space.json_dir / f"{rbase}.json"
                    if rbase and rjson.is_file():
                        try:
                            rdoc = json.loads(rjson.read_text(encoding="utf-8"))
                            still_used.update(_collect_doc_asset_filenames(rdoc, src_amap))
                        except Exception:
                            pass
                for fname in moved_assets:
                    s_asset = src_space.assets_dir / fname
                    d_asset = dst_space.assets_dir / fname
                    if not s_asset.is_file():
                        continue
                    if not d_asset.exists():
                        if fname in still_used:
                            shutil.copy2(str(s_asset), str(d_asset))
                        else:
                            shutil.move(str(s_asset), str(d_asset))
                        total_assets_moved += 1
                    elif fname not in still_used and filecmp.cmp(s_asset, d_asset, shallow=False):
                        s_asset.unlink(missing_ok=True)

            backup_assets.move_records(src_space, dst_space, hit_ids, moved_assets)
            save_index(src_space, src_idx)
            _persist_space_metadata(src_space, src_idx)
            rebuild_space_index_html(src_space, src_idx)

        if dst_dirty:
            save_index(dst_space, dst_idx)
            organize_project_html(dst_space)
            dst_idx = load_index(dst_space)
            _persist_space_metadata(dst_space, dst_idx)
            rebuild_space_index_html(dst_space, dst_idx)
            rebuild_root_portal_html()

        return {"moved": total_moved, "assetsMoved": total_assets_moved, "relDir": dst_space.rel_dir}


def asset_messages(doc):
    return [*(doc.get("messages") or []), {"assets": doc.get("branchAssets") or []}]


def resolve_message_assets(messages, amap):
    changed = False
    for message in messages:
        text = message.get("content") or ""
        resolved = resolve_asset_placeholders(text, amap)
        if resolved != text:
            message["content"] = resolved
            changed = True
        for asset in message.get("assets") or []:
            key = asset.get("keyId")
            if key in amap and asset.get("filename") == f"__ASSET__{key}__":
                asset["filename"] = amap[key]
                changed = True
    return changed


def project_fields(source, previous=None):
    """Absence from a partial listing is not evidence that a chat left its project."""
    if source.get("projectRemoved") is True:
        return "", ""
    previous = previous or {}
    name = str(source.get("project") or "").strip()
    pid = str(source.get("projectId") or "").strip()
    old_name = str(previous.get("project") or "").strip()
    old_pid = str(previous.get("projectId") or "").strip()
    if not name and not (pid and old_pid and pid != old_pid):
        name = old_name
    if not pid and name == old_name:
        pid = old_pid
    return name, pid


def _folder_key(name):
    # Finder commonly treats case and canonical Unicode equivalents as the same path.
    return unicodedata.normalize("NFC", name).casefold()


def _safe_folder(name):
    return (isinstance(name, str) and not name.startswith(".") and
            not re.search(r'[\\/:*?"<>|\x00-\x1f]', name) and name == name.strip(" ."))


class ProjectFolders:
    """Allocate one readable, stable directory per distinct project in a workspace."""

    def __init__(self, space, index):
        self.root = space.html_dir
        self.used = {}
        self.assigned = {}
        for entry in index.values():
            folder = entry.get("htmlFolder")
            if folder and _safe_folder(folder):
                self._reserve(folder, project_fields(entry))

    def _reserve(self, folder, owner):
        key = _folder_key(folder)
        other = self.used.get(key)
        if other and other != owner and not (owner[1] and other[1] == owner[1]):
            # Adopt the name-only folder from pre-6.6.2 backups on the first ID match.
            if other[0] != owner[0] or (other[1] and owner[1]):
                return False
        if not other or owner[1]:
            self.used[key] = owner
        self.assigned[owner] = folder
        return True

    def choose(self, name, pid):
        if not name and not pid:
            return ""
        owner = (name, pid)
        stem = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", name or pid)[:48].strip(" .") or "未命名项目"
        if re.fullmatch(r"(?i:con|prn|aux|nul|com\d|lpt\d)(?:\..*)?", stem):
            stem = "_" + stem
        first = self.assigned.get(owner, stem)
        for number in range(100):
            if number:
                tag = hashlib.sha256(f"{pid or name}:{number}".encode()).hexdigest()[:8]
                folder = f"{stem}_{tag}"
            else:
                folder = first
            directory = self.root / folder
            if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
                continue
            if self._reserve(folder, owner):
                return folder
        raise ValueError("找不到可用的项目目录")


def html_path(space, base, folder=""):
    if not base or Path(base).name != base or not _safe_folder(folder):
        raise ValueError("无效的会话页面路径")
    parent = space.html_dir / folder
    if space.html_dir.is_symlink() or parent.is_symlink():
        raise ValueError("项目目录不能是符号链接")
    return parent / (base + ".html")


def _remove_old_page(space, path):
    path.unlink(missing_ok=True)
    if path.parent != space.html_dir:
        try:
            path.parent.rmdir()  # Only remove an empty project folder.
        except OSError:
            pass


def _recover_view_index(space):
    """Recover display metadata when an older ZIP omitted the hidden index."""
    index = {}
    for path in sorted(space.json_dir.glob("*.json")):
        if path.is_symlink():
            continue
        try:
            doc = json.loads(path.read_bytes())
            cid = doc["id"]
            if not isinstance(cid, str) or not cid or not isinstance(doc.get("messages"), list):
                continue
            archive = Archive(space.root, cid)
            index[cid] = {key: doc.get(key) for key in
                          ("id", "title", "project", "projectId", "updatedAt", "remoteUpdateTime")}
            index[cid].update(baseName=path.stem, messageCount=len(doc["messages"]),
                              hasRaw=archive.raw.is_file() and archive.branches.is_file(),
                              hasHistory=(archive.history / "index.html").is_file())
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return index


def organize_project_html(space: SpacePaths, *, renamed=None):
    """Update only locally derived HTML and its index. Keep the flat pages until publication."""
    with CONVERSATION_WRITE_LOCK:
        recovered = not space.index_json.exists()
        index = _recover_view_index(space) if recovered else load_index(space)
        if not index:
            return 0
        folders = ProjectFolders(space, index)
        obsolete = []
        changed = 0
        for cid, entry in index.items():
            if renamed and entry.get("projectId") != renamed[0]:
                continue
            base = entry.get("baseName")
            if not base or Path(base).name != base:
                continue
            try:
                prior = entry.get("htmlFolder") or ""
                source = html_path(space, base, prior)
                name, pid = project_fields(entry)
                new_label = renamed[1] if renamed else name
                doc = None
                if "htmlFolder" not in entry and not name and not pid:
                    # Some legacy indices contain only the conversation ID and filename.
                    doc = json.loads((space.json_dir / (base + ".json")).read_bytes())
                    if doc.get("id") != cid:
                        continue
                    name, pid = project_fields(doc)
                    new_label = name
                folder = folders.choose(new_label, pid)
                if name == new_label and entry.get("htmlFolder") == folder and source.is_file():
                    continue
                dest = html_path(space, base, folder)
                if prior != folder or not dest.is_file() or name != new_label:
                    if doc is None:
                        doc = json.loads((space.json_dir / (base + ".json")).read_bytes())
                    if doc.get("id") != cid or not isinstance(doc.get("messages"), list):
                        continue
                    page = render_chatgpt_html(doc, doc["messages"], folder)
                    if dest.exists():
                        if dest.is_symlink() or (source.is_file() and not source.samefile(dest)
                                                and dest.read_bytes() != page.encode()):
                            raise ValueError("目标目录已有同名文件，保留原页面")
                    else:
                        atomic_write(dest, page)
                    if name != new_label:
                        # Only the label in the searchable copy changes. Never edit the raw response.
                        doc["project"] = new_label
                        atomic_write(space.json_dir / (base + ".json"),
                                     json.dumps(doc, ensure_ascii=False, indent=2))
                    if source.is_file() and not source.samefile(dest):
                        obsolete.append(source)
                entry.update(project=new_label, projectId=pid, htmlFolder=folder)
                changed += 1
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
                print(f"[项目整理] 跳过会话 {cid}，原文件保留：{exc}")
        if changed or recovered:
            save_index(space, index)
        if changed or recovered or not space.index_html.is_file():
            target = LEGACY_INDEX_HTML if space.is_legacy and load_spaces_registry() else None
            rebuild_space_index_html(space, index, target_html=target)
        for path in obsolete:
            _remove_old_page(space, path)
        return changed


def write_exports(space: SpacePaths, base, doc, html_folder=""):
    ensure_space_dirs(space)
    messages = doc["messages"]
    page = html_path(space, base, html_folder)
    page.parent.mkdir(exist_ok=True)
    # JSON 最后提交，若视图写到一半中断，下一次回填可用原 JSON 重试。
    for path, data in (
        (space.md_dir / f"{base}.md", render_markdown(doc, messages)),
        (page, render_chatgpt_html(doc, messages, html_folder)),
        (space.json_dir / f"{base}.json", json.dumps(doc, ensure_ascii=False, indent=2)),
    ):
        atomic_write(path, data)


def write_conversation_files(space: SpacePaths, body: dict, index: dict, incoming=False):
    ensure_space_dirs(space)
    cid = str(body.get("id") or "").strip()
    title = str(body.get("title") or "Untitled").strip()
    updated_at = str(body.get("updatedAt") or datetime.now().isoformat())
    date_str = updated_at[:10] if re.fullmatch(r"\d{4}-\d\d-\d\d", updated_at[:10]) else "unknown-date"
    short_id = file_key(cid)[:8]
    base_name = f"{date_str}_{sanitize_filename(title)}_{short_id}"

    old_meta = index.get(cid)
    old_base = (old_meta or {}).get("baseName")
    name, pid = project_fields(body, old_meta)
    if pid and not str(body.get("project") or "").strip():
        name = next((row["project"] for row in index.values()
                     if row.get("projectId") == pid and row.get("project")), name)
    folder = ProjectFolders(space, index).choose(name, pid) if name or pid else ""
    if old_base and Path(old_base).name != old_base:
        raise ValueError("无效的历史记录路径")
    if any(k != cid and v.get("baseName") == base_name for k, v in index.items()):
        base_name = f"{date_str}_{sanitize_filename(title, 32)}_{file_key(cid)}"

    amap = get_asset_map(space)
    raw_messages = body.get("messages") or []
    resolve_message_assets(asset_messages(body), amap)
    clean_messages = filter_messages(raw_messages)

    conv_json = {k: v for k, v in body.items()
                 if k not in ("markdown", "html", "scope", "rawConversation", "projectRemoved", "htmlFolder")}
    if name or "project" in conv_json:
        conv_json["project"] = name
    if pid or "projectId" in conv_json:
        conv_json["projectId"] = pid
    conv_json.update(id=cid, title=title)
    conv_json["messages"] = clean_messages
    conv_json["messageCount"] = len(clean_messages)
    archive = Archive(space.root, cid)
    # Only incoming writes create snapshots. Local asset repairs and re-rendering
    # cannot replace the original response or create spurious versions.
    exports = (space.md_dir / f"{base_name}.md", html_path(space, base_name, folder),
               space.json_dir / f"{base_name}.json")
    with archive.transaction(*exports) if incoming else nullcontext():
        if incoming:
            previous = space.json_dir / f"{old_base}.json" if old_base else None
            changed = archive.update(previous, conv_json, body.get("rawConversation"), amap=amap)
            if (not changed and old_base == base_name and old_meta.get("htmlFolder") == folder
                    and all(path.is_file() for path in exports)):
                return None
        write_exports(space, base_name, conv_json, folder)
        index[cid] = {
            "id": cid,
            "title": title,
            "project": name,
            "projectId": pid,
            "htmlFolder": folder,
            "baseName": base_name,
            "updatedAt": updated_at,
            "remoteUpdateTime": body.get("remoteUpdateTime"),
            "messageCount": len(clean_messages),
            "hasRaw": archive.raw.is_file() and archive.branches.is_file(),
            "hasHistory": (archive.history / "index.html").is_file(),
        }
        if incoming:
            index[cid]["writeRevision"] = uuid4().hex
            save_index(space, index)
        elif old_meta and "writeRevision" in old_meta:
            index[cid]["writeRevision"] = old_meta["writeRevision"]
    return base_name


def timestamp_us(value):
    """将秒、毫秒和 ISO 时间转换为 UTC 微秒，供写入时判断先后。"""
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    text = str(value).strip()
    try:
        number = Decimal(text)
    except InvalidOperation:
        number = None
    if number is not None:
        if not number.is_finite() or abs(number) > Decimal("1e16"):
            return None
        scale = 1000000 if abs(number) < Decimal("1e11") else 1000
        return int(number * scale)
    try:
        text = re.sub(r"(\d{2}:\d{2}:\d{2})\.(\d+)",
                      lambda m: m[1] + "." + m[2][:6].ljust(6, "0"), text)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1000000 + delta.microseconds


def commit_conversation(space: SpacePaths, body, cid):
    with CONVERSATION_WRITE_LOCK:
        # 若该会话命中未迁移的历史根目录备份，先平滑归位再写入
        if not space.is_legacy and has_legacy_root():
            try_claim_legacy_root(space, [cid])
        ensure_space_dirs(space)
        index = load_index(space)
        existing = index.get(cid, {})
        stored = timestamp_us(existing.get("remoteUpdateTime"))
        incoming = timestamp_us(body.get("remoteUpdateTime"))
        # 同一毫秒或无时间的并发写入，也要确认读取后的磁盘版本没有变化。
        concurrent = ("expectedWriteRevision" in body and
                      body["expectedWriteRevision"] != existing.get("writeRevision"))
        body.pop("expectedWriteRevision", None)
        older = stored is not None and (incoming is None or incoming < stored)
        if older or (concurrent and (incoming is None or stored is None or incoming <= stored)):
            return {"ok": True, "written": False}

        base = write_conversation_files(space, body, index, incoming=True)
        if base is None:
            return {"ok": True, "written": False, "unchanged": True, "writeRevision": existing.get("writeRevision")}
        name, pid = project_fields(index[cid])
        if name and pid and any(row.get("projectId") == pid and row.get("project") != name
                                for row in index.values()):
            organize_project_html(space, renamed=(pid, name))
            index = load_index(space)
        _persist_space_metadata(space, index)
        rebuild_space_index_html(space, index)
        rebuild_root_portal_html()
        old_base = existing.get("baseName")
        old_folder = existing.get("htmlFolder") or ""
        folder = index[cid]["htmlFolder"]
        if old_base and (old_base != base or old_folder != folder):
            old_page = html_path(space, old_base, old_folder)
            new_page = html_path(space, base, folder)
            if not old_page.exists() or not old_page.samefile(new_page):
                _remove_old_page(space, old_page)
        if old_base and old_base != base and not any(v.get("baseName") == old_base for v in index.values()):
            for folder, ext in ((space.md_dir, ".md"), (space.json_dir, ".json")):
                (folder / f"{old_base}{ext}").unlink(missing_ok=True)
        return {"ok": True, "written": True, "baseName": base, "writeRevision": index[cid]["writeRevision"], "relDir": space.rel_dir}


def local_attachment_operation(space: SpacePaths, ids, requested=None):
    references = {}
    completed = []
    rewritten = 0
    with CONVERSATION_WRITE_LOCK:
        index = load_index(space)
        amap = get_asset_map(space) if requested is None else {}
        for cid in index if ids is None else dict.fromkeys(ids):
            base = index.get(cid, {}).get("baseName")
            if not base or Path(base).name != base:
                continue
            try:
                doc = json.loads((space.json_dir / f"{base}.json").read_text(encoding="utf-8"))
                if doc.get("id") != cid:
                    continue
                messages = asset_messages(doc)
                if requested is not None:
                    recorded = {a.get("keyId") for m in messages for a in m.get("assets", [])}
                    recorded.update(k for m in messages for k in re.findall(r"__ASSET__([a-z0-9]+)__", m.get("content", "")))
                    references[cid] = [k for k in requested[cid] if k in recorded]
                else:
                    if resolve_message_assets(messages, amap):
                        write_exports(space, base, doc, index[cid].get("htmlFolder") or "")
                        rewritten += 1
                    archive = Archive(space.root, cid)
                    if archive.raw.is_file() and amap:
                        try:
                            raw_data = validate_raw(archive.raw.read_text(encoding="utf-8"), cid)
                            atomic_write(archive.branches, render_branches(raw_data, str(doc.get("title") or "Untitled"), amap=amap))
                        except (OSError, ValueError):
                            pass
                    completed.append(cid)
            except (OSError, ValueError, KeyError):
                continue  # 缺失或未成功写入的会话不确认，保留待补任务。
    return {"ok": True, "completed": completed, "references": references, "rerendered": rewritten}


def rerender_all_existing(space: SpacePaths) -> int:
    """将指定空间硬盘里已有的全部 JSON 对话用新版 ChatGPT 样式与过滤规则重新渲染一遍。"""
    ensure_space_dirs(space)
    index = load_index(space)
    count = 0
    for jf in sorted(space.json_dir.glob("*.json")):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if data.get("id"):
                write_conversation_files(space, data, index)
                count += 1
        except Exception:
            continue
    save_index(space, index)
    _persist_space_metadata(space, index)
    rebuild_space_index_html(space, index)
    rebuild_root_portal_html()
    return count


class BackupHandler(BaseHTTPRequestHandler):
    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-CGPT-Account, X-CGPT-Account-Label, X-CGPT-Workspace, X-CGPT-Workspace-Label",
        )

    def _extract_scope(self, query: dict, body: dict | None = None) -> dict:
        scope = {}
        body_scope = body.get("scope") if isinstance(body, dict) and isinstance(body.get("scope"), dict) else {}
        for key, header_name in (
            ("account", "X-CGPT-Account"),
            ("accountLabel", "X-CGPT-Account-Label"),
            ("workspace", "X-CGPT-Workspace"),
            ("workspaceLabel", "X-CGPT-Workspace-Label"),
        ):
            val = (
                body_scope.get(key)
                or (query.get(key, [""])[0] if query.get(key) else "")
                or self.headers.get(header_name, "")
            )
            if val:
                scope[key] = str(val).strip()
        return scope

    def _send_json(self, code: int, payload: dict, *, local_page=False) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        if local_page:
            self.send_header("Cache-Control", "no-store")
        else:
            self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.end_headers()

    def do_GET(self) -> None:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        parsed = urlsplit(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)
        scope_dict = self._extract_scope(query)

        if route == "/search":
            page = Path(__file__).with_name("backup_search.html").read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(page)
            return

        if route.startswith("/view/"):
            rel_raw = unquote(route[len("/view/"):])
            if not rel_raw or "\x00" in rel_raw or rel_raw.startswith(("/", "\\")):
                self._send_json(400, {"ok": False, "error": "Invalid path"}, local_page=True)
                return
            rel_path = Path(rel_raw)
            if any(part in ("", ".", "..") or part.startswith(".") for part in rel_path.parts):
                self._send_json(403, {"ok": False, "error": "Forbidden path"}, local_page=True)
                return
            target = BACKUP_DIR / rel_path
            cur = BACKUP_DIR
            for part in rel_path.parts:
                cur = cur / part
                if cur.is_symlink():
                    self._send_json(403, {"ok": False, "error": "Symlink not allowed"}, local_page=True)
                    return
            if not _is_within_backup_dir(target) or not target.is_file():
                self._send_json(404, {"ok": False, "error": "File not found"}, local_page=True)
                return
            ext = target.suffix.lower()
            if ext not in VIEW_ALLOWED_EXTS:
                self._send_json(403, {"ok": False, "error": "Unsupported file type"}, local_page=True)
                return
            ctype, _ = mimetypes.guess_type(target.name)
            if ext == ".md":
                ctype = "text/plain; charset=utf-8"
            elif ext == ".html":
                ctype = "text/html; charset=utf-8"
            elif ext == ".json":
                ctype = "application/json; charset=utf-8"
            elif not ctype:
                ctype = "application/octet-stream"
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if "assets" in rel_path.parts or ext == ".svg":
                self.send_header("Content-Security-Policy", "default-src 'none'; sandbox")
            self.end_headers()
            self.wfile.write(data)
            return

        if route == "/health":
            space = resolve_space(scope_dict, create=False)
            index = load_index(space)
            assets = sum(1 for p in space.assets_dir.iterdir() if p.is_file()) if space.assets_dir.is_dir() else 0
            registry = load_spaces_registry()
            total_convs = sum(int(s.get("conversations") or 0) for s in registry.values())
            if has_legacy_root():
                total_convs += len(load_index_at(LEGACY_INDEX_JSON))
            self._send_json(
                200,
                {
                    "ok": True,
                    "backupDir": str(space.root),
                    "rootBackupDir": str(BACKUP_DIR),
                    "relDir": space.rel_dir,
                    "account": space.account_label,
                    "workspace": space.workspace_label,
                    "version": SERVER_VERSION,
                    "conversations": len(index),
                    "assets": assets,
                    "totalSpaces": len(registry),
                    "totalConversations": max(total_convs, len(index)),
                    "legacyPending": has_legacy_root(),
                },
            )
            return

        if route == "/spaces":
            registry = load_spaces_registry()
            self._send_json(
                200,
                {
                    "ok": True,
                    "rootBackupDir": str(BACKUP_DIR),
                    "legacyPending": has_legacy_root(),
                    "spaces": list(registry.values()),
                },
            )
            return

        if route == "/status":
            space = resolve_space(scope_dict, create=False)
            index = load_index(space)
            check_raw = query.get("checkRaw") == ["1"]
            def has_raw(cid, meta):
                if not check_raw:
                    return bool(meta.get("hasRaw"))
                archive = Archive(space.root, cid)
                return archive.raw.is_file() and archive.branches.is_file()

            conv_status = {
                cid: {
                    "remoteUpdateTime": meta.get("remoteUpdateTime"),
                    "project": meta.get("project") or "",
                    "projectId": meta.get("projectId") or "",
                    "writeRevision": meta.get("writeRevision"),
                    "hasRaw": has_raw(cid, meta),
                }
                for cid, meta in index.items()
            }
            amap = get_asset_map(space)
            self._send_json(
                200,
                {
                    "ok": True,
                    "relDir": space.rel_dir,
                    "account": space.account_label,
                    "workspace": space.workspace_label,
                    "legacyPending": has_legacy_root(),
                    "conversations": conv_status,
                    "rawArchive": True,
                    "assetFiles": list(amap.values()),
                    "assetMap": amap,
                },
            )
            return

        if route == "/chatgpt_backup.user.js":
            base_dir = Path(__file__).resolve().parent
            script = base_dir / "chatgpt_backup.user.js"
            if not script.exists():
                script = base_dir / "chatgpt_backup_v4.user.js"
            data = script.read_bytes()
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "text/javascript; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        if route == "/rerender":
            space = resolve_space(scope_dict, create=False)
            organize_project_html(space)
            n = local_attachment_operation(space, None)["rerendered"]
            self._send_json(200, {"ok": True, "rerendered": n})
            return

        if route == "/export-zip":
            export_all = query.get("all", [""])[0] in ("1", "true") or not scope_dict
            if export_all:
                target_dir = BACKUP_DIR
                zip_tag = "ALL"
            else:
                space = resolve_space(scope_dict, create=False)
                target_dir = space.root if space.root.exists() else BACKUP_DIR
                zip_tag = sanitize_filename(f"{space.account_id}_{space.workspace_label}", 48)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                with CONVERSATION_WRITE_LOCK:
                    for p in target_dir.rglob("*"):
                        relative = p.relative_to(target_dir)
                        if any(part.startswith(".") for part in relative.parts[:-1]):
                            continue
                        if (p.is_file() and not p.is_symlink() and not p.name.endswith(".tmp") and
                                (not p.name.startswith(".") or p.name in {".index.json", ".scope.json", ".spaces.json"})):
                            zf.write(p, relative)
            data = buf.getvalue()
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
            filename = f"ChatGPT_Backup_{zip_tag}_{ts}.zip"
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/zip")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="ChatGPT_LocalBackup_{ts}.zip"; filename*=UTF-8\'\'{quote(filename)}',
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json(404, {"ok": False, "error": "Not Found"})

    def do_POST(self) -> None:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        parsed = urlsplit(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)

        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0 or length > 50 * 1024 * 1024:
            self._send_json(400, {"ok": False, "error": "Invalid body size"})
            return

        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception as e:
            self._send_json(400, {"ok": False, "error": f"Invalid JSON: {e}"})
            return

        if not isinstance(body, dict):
            self._send_json(400, {"ok": False, "error": "Expected a JSON object"})
            return

        scope_dict = self._extract_scope(query, body)

        if route == "/search":
            # The local reading page does not need the userscript's cross-origin permissions.
            try:
                action = body.get("action")
                scope = body.get("scopeKey") or None
                if action == "spaces":
                    result = {"spaces": SEARCH_ENGINE.spaces(), "model": os.getenv("CGPT_EMBED_MODEL", "")}
                elif action == "query":
                    rows = SEARCH_ENGINE.search(body.get("query"), mode=body.get("mode", "fulltext"),
                                                scope=scope, limit=body.get("limit", 50))
                    result = {"results": rows}
                elif action == "read" and scope:
                    result = SEARCH_ENGINE.read_conversation(body.get("id"), scope, offset=body.get("offset", 0))
                else:
                    raise ValueError("未知的搜索操作或缺少空间")
                self._send_json(200, {"ok": True, **result}, local_page=True)
            except (ValueError, TypeError, OSError) as exc:
                self._send_json(400, {"ok": False, "error": str(exc)}, local_page=True)
            return

        if route == "/claim-legacy":
            sample_ids = body.get("sampleIds")
            if not isinstance(sample_ids, list):
                self._send_json(400, {"ok": False, "error": "Invalid sampleIds"})
                return
            space = resolve_space(scope_dict, create=False)
            result = try_claim_legacy_root(space, [str(x) for x in sample_ids if x])
            self._send_json(200, {"ok": True, **result})
            return

        if route == "/reclaim-conversations":
            cids = body.get("conversationIds")
            if not isinstance(cids, list):
                self._send_json(400, {"ok": False, "error": "Invalid conversationIds"})
                return
            space = resolve_space(scope_dict, create=False)
            result = reclaim_conversations_from_sibling_spaces(space, [str(x) for x in cids if x])
            self._send_json(200, {"ok": True, **result})
            return

        if route in ("/rerender", "/asset-references"):
            requested = body.get("conversations") if route == "/asset-references" else None
            ids = body.get("conversationIds") if route == "/rerender" else requested
            valid = isinstance(ids, list if route == "/rerender" else dict) and all(isinstance(i, str) for i in ids)
            if requested is not None:
                valid = valid and all(isinstance(keys, list) and all(isinstance(k, str) for k in keys) for keys in requested.values())
            if not valid:
                self._send_json(400, {"ok": False, "error": "Invalid conversation IDs"})
                return
            space = resolve_space(scope_dict, create=False)
            self._send_json(200, local_attachment_operation(space, ids, requested))
            return

        if route in ("/asset", "/asset-failures", "/verify-assets"):
            try:
                with CONVERSATION_WRITE_LOCK:
                    space = resolve_space(scope_dict, create=True)
                    if route == "/asset":
                        result = backup_assets.store_asset(space, body)
                    elif route == "/asset-failures":
                        first_report = not (space.root / backup_assets.REPORT).exists()
                        result = backup_assets.record_failures(space, body)
                        if first_report:
                            rebuild_space_index_html(space, load_index(space))
                    else:
                        result = backup_assets.verify_assets(space)
                        rebuild_space_index_html(space, load_index(space))
                        if space.is_legacy:
                            rebuild_root_portal_html()
                    _persist_space_metadata(space)
                self._send_json(200, result)
            except (ValueError, OSError) as exc:
                self._send_json(400 if isinstance(exc, ValueError) else 500, {"ok": False, "error": str(exc)})
            return

        if route == "/conversation":
            cid = str(body.get("id") or "").strip()
            if not cid:
                self._send_json(400, {"ok": False, "error": "Missing id"})
                return
            space = resolve_space(scope_dict, create=True)
            try:
                self._send_json(200, commit_conversation(space, body, cid))
            except (ValueError, OSError) as exc:
                self._send_json(400 if isinstance(exc, ValueError) else 500, {"ok": False, "error": str(exc)})
            return

        self._send_json(404, {"ok": False, "error": "Not Found"})

    def log_message(self, format: str, *args) -> None:
        pass


def prepare_backup_library() -> None:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    registry = {**discover_spaces_on_disk(), **load_spaces_registry()}
    if registry:
        save_spaces_registry(registry)
        for key, info in registry.items():
            rel = info.get("relDir") or ""
            root = BACKUP_DIR / rel
            if not rel or not _is_within_backup_dir(root) or not root.is_dir():
                continue
            space = SpacePaths(root, rel, key, info.get("accountId", ""), info.get("accountLabel") or "",
                               info.get("workspaceId", ""), info.get("workspaceLabel") or "")
            organize_project_html(space)
            try:
                existing_html = space.index_html.read_text(encoding="utf-8") if space.index_html.is_file() else ""
                if "/search#scope=" not in existing_html:
                    rebuild_space_index_html(space, load_index(space))
            except OSError:
                pass
    if has_legacy_root():
        organize_project_html(legacy_space())
    if registry:
        rebuild_root_portal_html()


def main() -> None:
    prepare_backup_library()
    server = ThreadingHTTPServer((HOST, PORT), BackupHandler)
    print(f"[ChatGPT 本地备份服务 v{SERVER_VERSION}] 已启动 -> http://{HOST}:{PORT}")
    print(f"[ChatGPT 本地备份服务 v{SERVER_VERSION}] 备份根目录 -> {BACKUP_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[ChatGPT 本地备份服务] 已停止")


if __name__ == "__main__":
    main()
