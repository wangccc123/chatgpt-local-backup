#!/usr/bin/env python3
"""
ChatGPT 本地实时备份接收服务（仅监听 127.0.0.1，完全本地离线运行，零第三方依赖）
- 自动将油猴脚本推送的对话、图片和附件写入本地文件夹
- 自动过滤 GPT 思考/检索过程与内部引用标记
- 将 ChatGPT 卡片组件 (<box>/<row>/<badge> 等) 与 Markdown 渲染为仿 ChatGPT 左右对话的高颜值离线网页
"""

import base64
import html
import io
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from uuid import uuid4

HOST = "127.0.0.1"
PORT = int(os.environ.get("CGPT_BACKUP_PORT", "18765"))
BACKUP_DIR = Path(
    os.environ.get(
        "CGPT_BACKUP_DIR",
        str(Path(__file__).resolve().parent / "backups"),
    )
).expanduser()

HTML_DIR = BACKUP_DIR / "html"
MD_DIR = BACKUP_DIR / "markdown"
JSON_DIR = BACKUP_DIR / "json"
ASSETS_DIR = BACKUP_DIR / "assets"
INDEX_JSON = BACKUP_DIR / ".index.json"
INDEX_HTML = BACKUP_DIR / "index.html"
CONVERSATION_WRITE_LOCK = Lock()


def ensure_dirs() -> None:
    for d in (BACKUP_DIR, HTML_DIR, MD_DIR, JSON_DIR, ASSETS_DIR):
        d.mkdir(parents=True, exist_ok=True)


def load_index() -> dict:
    try:
        return json.loads(INDEX_JSON.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_index(index: dict) -> None:
    temp = INDEX_JSON.with_suffix(".json.tmp")
    temp.write_text(
        json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    temp.replace(INDEX_JSON)


def sanitize_filename(name: str, max_len: int = 60) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n]+', "_", (name or "Untitled")).strip()
    return (cleaned or "Untitled")[:max_len]


def get_asset_map() -> dict:
    """扫描 assets 目录，构建 keyId -> filename 映射，用于跨页面去重和两阶段回填。"""
    amap = {}
    if ASSETS_DIR.exists():
        for p in ASSETS_DIR.iterdir():
            if p.is_file():
                m = re.search(r"_([a-z0-9]+)\.[a-zA-Z0-9]+$", p.name)
                if m:
                    amap[m.group(1)] = p.name
    return amap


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


def render_chatgpt_html(conv: dict, messages: list) -> str:
    title = conv.get("title") or "Untitled"
    updated = (conv.get("updatedAt") or "")[:19].replace("T", " ")
    url = conv.get("url") or ""

    chat_blocks = []
    for m in messages:
        body_html = md_to_rich_html(m["content"])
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
      <a class="back-btn" href="../index.html">← 全部对话</a>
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


def rebuild_index_html(index: dict) -> None:
    items = sorted(
        index.values(),
        key=lambda x: x.get("updatedAt") or "",
        reverse=True,
    )
    rows = []
    for item in items:
        title = html.escape(item.get("title") or "Untitled")
        proj = html.escape(item.get("project") or "")
        proj_badge = f' <span class="cnt" style="background:#e0f2fe;color:#0369a1;">📁 {proj}</span>' if proj else ""
        updated = html.escape((item.get("updatedAt") or "")[:19].replace("T", " "))
        count = item.get("messageCount", 0)
        base = item.get("baseName", "")
        html_rel = f"html/{base}.html"
        md_rel = f"markdown/{base}.md"
        rows.append(
            f'<tr data-title="{(title + " " + proj).lower()}">'
            f'<td><a class="title" href="{html_rel}">{title}</a>{proj_badge}</td>'
            f'<td><span class="cnt">{count} 条</span></td>'
            f'<td class="date">{updated}</td>'
            f'<td><a class="act" href="{html_rel}">打开对话</a> · '
            f'<a class="act-sub" href="{md_rel}" target="_blank">Markdown</a></td>'
            f"</tr>"
        )

    asset_count = sum(1 for p in ASSETS_DIR.iterdir() if p.is_file())
    page = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>ChatGPT 本地备份库（共 {len(items)} 个对话）</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", "PingFang SC", sans-serif; background: #f9fafb; color: #0d0d0d; max-width: 980px; margin: 0 auto; padding: 32px 20px; }}
  h1 {{ font-size: 22px; margin: 0 0 6px; }}
  .meta {{ color: #6b7280; font-size: 13px; margin-bottom: 18px; }}
  #search {{ width: 100%; box-sizing: border-box; padding: 11px 16px; font-size: 14.5px; border: 1px solid #e5e7eb; border-radius: 12px; margin-bottom: 18px; background: #fff; outline: none; }}
  #search:focus {{ border-color: #10a37f; box-shadow: 0 0 0 3px rgba(16,163,127,0.12); }}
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
  <h1>✦ ChatGPT 本地离线备份库</h1>
  <div class="meta">已备份对话：<b>{len(items)}</b> 个 ｜ 已缓存图片/附件：<b>{asset_count}</b> 个 ｜ 最近更新：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")}</div>
  <input id="search" type="text" placeholder="🔍 输入标题关键词搜索历史对话..." oninput="filterRows(this.value)" />
  <table>
    <thead><tr><th>对话标题</th><th>消息数</th><th>更新时间</th><th>操作</th></tr></thead>
    <tbody id="tbody">{''.join(rows)}</tbody>
  </table>
  <script>
    function filterRows(q) {{
      q = (q || '').trim().toLowerCase();
      document.querySelectorAll('#tbody tr').forEach(tr => {{
        tr.style.display = !q || tr.dataset.title.includes(q) ? '' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""
    INDEX_HTML.write_text(page, encoding="utf-8")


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


def write_exports(base, doc):
    messages = doc["messages"]
    # JSON 最后提交，若视图写到一半中断，下一次回填可用原 JSON 重试。
    for path, data in (
        (MD_DIR / f"{base}.md", render_markdown(doc, messages)),
        (HTML_DIR / f"{base}.html", render_chatgpt_html(doc, messages)),
        (JSON_DIR / f"{base}.json", json.dumps(doc, ensure_ascii=False, indent=2)),
    ):
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(data, encoding="utf-8")
        temp.replace(path)


def write_conversation_files(body: dict, index: dict, skip_identical=False):
    cid = str(body.get("id") or "").strip()
    title = str(body.get("title") or "Untitled").strip()
    updated_at = str(body.get("updatedAt") or datetime.now().isoformat())
    date_str = updated_at[:10] if len(updated_at) >= 10 else "unknown-date"
    short_id = cid[:8]
    base_name = f"{date_str}_{sanitize_filename(title)}_{short_id}"

    old_meta = index.get(cid)
    if old_meta and old_meta.get("baseName") and old_meta["baseName"] != base_name:
        old_base = old_meta["baseName"]
        for folder, ext in ((HTML_DIR, ".html"), (MD_DIR, ".md"), (JSON_DIR, ".json")):
            old_file = folder / f"{old_base}{ext}"
            if old_file.exists():
                old_file.unlink(missing_ok=True)

    amap = get_asset_map()
    raw_messages = body.get("messages") or []
    resolve_message_assets(raw_messages, amap)
    clean_messages = filter_messages(raw_messages)

    conv_json = {k: v for k, v in body.items() if k not in ("markdown", "html")}
    conv_json["messages"] = clean_messages
    conv_json["messageCount"] = len(clean_messages)
    if skip_identical and old_meta and old_meta.get("baseName") == base_name and all(
        (folder / (base_name + suffix)).is_file()
        for folder, suffix in ((JSON_DIR, ".json"), (MD_DIR, ".md"), (HTML_DIR, ".html"))
    ):
        prior = json.loads((JSON_DIR / f"{base_name}.json").read_text(encoding="utf-8"))
        if prior == conv_json:
            return None
    write_exports(base_name, conv_json)

    index[cid] = {
        "id": cid,
        "title": title,
        "project": body.get("project") or (old_meta.get("project") if old_meta else "") or "",
        "baseName": base_name,
        "updatedAt": updated_at,
        "remoteUpdateTime": body.get("remoteUpdateTime"),
        "messageCount": len(clean_messages),
    }
    if old_meta and "writeRevision" in old_meta:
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


def commit_conversation(body, cid):
    with CONVERSATION_WRITE_LOCK:
        index = load_index()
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

        base = write_conversation_files(body, index, skip_identical=True)
        if base is None:
            return {"ok": True, "written": False, "unchanged": True, "writeRevision": existing.get("writeRevision")}
        index[cid]["writeRevision"] = uuid4().hex
        save_index(index)
        rebuild_index_html(index)
        return {"ok": True, "written": True, "baseName": base, "writeRevision": index[cid]["writeRevision"]}


def local_attachment_operation(ids, requested=None):
    references = {}
    completed = []
    rewritten = 0
    with CONVERSATION_WRITE_LOCK:
        index = load_index()
        amap = get_asset_map() if requested is None else {}
        for cid in index if ids is None else dict.fromkeys(ids):
            base = index.get(cid, {}).get("baseName")
            if not base or Path(base).name != base:
                continue
            try:
                doc = json.loads((JSON_DIR / f"{base}.json").read_text(encoding="utf-8"))
                if doc.get("id") != cid:
                    continue
                messages = doc["messages"]
                if requested is not None:
                    recorded = {a.get("keyId") for m in messages for a in m.get("assets", [])}
                    recorded.update(k for m in messages for k in re.findall(r"__ASSET__([a-z0-9]+)__", m.get("content", "")))
                    references[cid] = [k for k in requested[cid] if k in recorded]
                else:
                    if resolve_message_assets(messages, amap):
                        write_exports(base, doc)
                        rewritten += 1
                    completed.append(cid)
            except (OSError, ValueError, KeyError):
                continue  # 缺失或未成功写入的会话不确认，保留待补任务。
    return {"ok": True, "completed": completed, "references": references, "rerendered": rewritten}


def rerender_all_existing() -> int:
    """将硬盘里已有的全部 JSON 对话用新版 ChatGPT 样式与过滤规则重新渲染一遍。"""
    ensure_dirs()
    index = load_index()
    count = 0
    for jf in sorted(JSON_DIR.glob("*.json")):
        try:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if data.get("id"):
                write_conversation_files(data, index)
                count += 1
        except Exception:
            continue
    save_index(index)
    rebuild_index_html(index)
    return count


class BackupHandler(BaseHTTPRequestHandler):
    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")

    def _send_json(self, code: int, payload: dict) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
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
        ensure_dirs()
        if self.path == "/health":
            index = load_index()
            assets = sum(1 for p in ASSETS_DIR.iterdir() if p.is_file())
            self._send_json(
                200,
                {
                    "ok": True,
                    "backupDir": str(BACKUP_DIR),
                    "version": "6.3.4",
                    "conversations": len(index),
                    "assets": assets,
                },
            )
            return

        if self.path == "/status":
            index = load_index()
            conv_status = {
                cid: {
                    "remoteUpdateTime": meta.get("remoteUpdateTime"),
                    "project": meta.get("project") or "",
                    "writeRevision": meta.get("writeRevision"),
                }
                for cid, meta in index.items()
            }
            amap = get_asset_map()
            self._send_json(
                200,
                {
                    "ok": True,
                    "conversations": conv_status,
                    "assetFiles": list(amap.values()),
                    "assetMap": amap,
                },
            )
            return

        if self.path.split("?")[0] == "/chatgpt_backup.user.js":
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

        if self.path == "/rerender":
            n = local_attachment_operation(None)["rerendered"]
            self._send_json(200, {"ok": True, "rerendered": n})
            return

        if self.path.startswith("/export-zip"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for p in BACKUP_DIR.rglob("*"):
                    if p.is_file() and not p.name.startswith("."):
                        zf.write(p, p.relative_to(BACKUP_DIR))
            data = buf.getvalue()
            ts = datetime.now().strftime("%Y-%m-%d_%H-%M")
            filename = f"ChatGPT_LocalBackup_{ts}.zip"
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/zip")
            self.send_header(
                "Content-Disposition", f'attachment; filename="{filename}"'
            )
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return

        self._send_json(404, {"ok": False, "error": "Not Found"})

    def do_POST(self) -> None:
        ensure_dirs()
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
        if self.path in ("/rerender", "/asset-references"):
            requested = body.get("conversations") if self.path == "/asset-references" else None
            ids = body.get("conversationIds") if self.path == "/rerender" else requested
            valid = isinstance(ids, list if self.path == "/rerender" else dict) and all(isinstance(i, str) for i in ids)
            if requested is not None:
                valid = valid and all(isinstance(keys, list) and all(isinstance(k, str) for k in keys) for keys in requested.values())
            if not valid:
                self._send_json(400, {"ok": False, "error": "Invalid conversation IDs"})
                return
            self._send_json(200, local_attachment_operation(ids, requested))
            return

        if self.path == "/asset":
            filename = sanitize_filename(body.get("filename") or "", 120)
            b64 = body.get("base64") or ""
            if not filename or not b64:
                self._send_json(400, {"ok": False, "error": "Missing filename/base64"})
                return
            target = ASSETS_DIR / filename
            if not target.exists():
                try:
                    target.write_bytes(base64.b64decode(b64))
                except Exception as e:
                    self._send_json(500, {"ok": False, "error": str(e)})
                    return
            self._send_json(200, {"ok": True, "filename": filename})
            return

        if self.path == "/conversation":
            cid = str(body.get("id") or "").strip()
            if not cid:
                self._send_json(400, {"ok": False, "error": "Missing id"})
                return

            self._send_json(200, commit_conversation(body, cid))
            return

        self._send_json(404, {"ok": False, "error": "Not Found"})

    def log_message(self, format: str, *args) -> None:
        pass


def main() -> None:
    ensure_dirs()
    if not INDEX_JSON.exists() and any(JSON_DIR.glob("*.json")):
        rerender_all_existing()
    elif not INDEX_HTML.exists():
        rebuild_index_html(load_index())
    server = ThreadingHTTPServer((HOST, PORT), BackupHandler)
    print(f"[ChatGPT 本地备份服务] 已启动 -> http://{HOST}:{PORT}")
    print(f"[ChatGPT 本地备份服务] 备份目录 -> {BACKUP_DIR}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[ChatGPT 本地备份服务] 已停止")


if __name__ == "__main__":
    main()
