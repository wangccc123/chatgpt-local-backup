"""Standalone offline viewer for the visible branches of a ChatGPT conversation."""

import base64
import hashlib
import html
import json
import re
from pathlib import Path


_TOOL_IMAGE_GEN = re.compile(
    r"^(?:dalle|image_gen|imagegen|python|python_user_visible|code_interpreter|t2i)(?:[./]|$)",
    re.I,
)


def _obj(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _hash_str(text: str) -> str:
    """Match chatgpt_backup.user.js hashStr (32-bit unsigned DJB2 XOR in base36)."""
    h = 5381
    for ch in text:
        h = (((h << 5) + h) ^ ord(ch)) & 0xFFFFFFFF
    if h == 0:
        return "0"
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    out = []
    while h:
        h, rem = divmod(h, 36)
        out.append(digits[rem])
    return "".join(reversed(out))


def _pointer_key(pointer: str) -> str:
    if not isinstance(pointer, str):
        return ""
    file_id = re.sub(r"^(?:file-service|sediment|file_service)://", "", pointer.strip(), flags=re.I)
    if not file_id or file_id.startswith("http") or "://" in file_id:
        return ""
    return _hash_str("file:" + file_id)


def _resolve_media(amap, key_id: str, label: str, is_image: bool):
    if not isinstance(amap, dict) or not key_id:
        return None
    fname = amap.get(key_id)
    if not isinstance(fname, str) or not fname or Path(fname).name != fname or fname.startswith("."):
        return None
    return {"file": fname, "name": (label or fname)[:120], "image": bool(is_image)}


def _tool_image_message(msg, amap=None):
    """Extract only generated images from image/chart tool nodes. Never expose tool text or prompts."""
    meta = _obj(msg.get("metadata"))
    if meta.get("command") == "context_stuff":
        return None
    content = _obj(msg.get("content"))
    ct = content.get("content_type")
    author_name = str(_obj(msg.get("author")).get("name") or "")
    parts = _list(content.get("parts"))
    has_img_ptr = ct == "multimodal_text" and any(
        isinstance(p, dict) and isinstance(p.get("asset_pointer"), str)
        and (p.get("content_type") == "image_asset_pointer" or bool(p.get("width")))
        for p in parts
    )
    if not (_TOOL_IMAGE_GEN.match(author_name) or has_img_ptr):
        return None

    media = []
    placeholders = []
    seen = set()

    def add_ptr(pointer, label):
        key = _pointer_key(pointer)
        if key and key in seen:
            return
        if key:
            seen.add(key)
        resolved = _resolve_media(amap, key, label, True)
        if resolved:
            media.append(resolved)
        else:
            placeholders.append(f"〔{label}〕")

    if ct == "multimodal_text":
        for p in parts:
            if isinstance(p, dict) and isinstance(p.get("asset_pointer"), str) and (
                p.get("content_type") == "image_asset_pointer" or bool(p.get("width"))
            ):
                add_ptr(p["asset_pointer"], "生成图片")
    elif ct == "execution_output":
        for em in _list(_obj(meta.get("aggregate_result")).get("messages")):
            em = _obj(em)
            if em.get("message_type") == "image" and isinstance(em.get("image_url"), str):
                add_ptr(em["image_url"], "生成图表")

    for att in _list(meta.get("attachments")):
        att = _obj(att)
        if isinstance(att.get("id"), str) and str(att.get("mime_type") or "").lower().startswith("image/"):
            add_ptr(att["id"], str(att.get("name") or "生成图片"))

    if not media and not placeholders:
        return None
    item = {"role": "assistant", "text": "\n".join(placeholders)}
    if media:
        item["media"] = media
    return item


def _visible_message(message, amap=None):
    """Keep only reader-facing fields. Never embed raw nodes or metadata in HTML."""
    msg = _obj(message)
    role = _obj(msg.get("author")).get("role")
    meta = _obj(msg.get("metadata"))
    content = _obj(msg.get("content"))
    for source in (msg, meta):
        if any(source.get(key) for key in (
            "is_visually_hidden_from_conversation", "is_thinking_preamble_message",
            "is_reasoning", "is_thinking", "is_hidden",
        )):
            return None
    if role == "tool":
        return _tool_image_message(msg, amap)
    if role not in ("user", "assistant") or msg.get("recipient") not in (None, "", "all"):
        return None
    for source in (msg, meta):
        if source.get("channel") not in (None, "", "final"):
            return None
    if content.get("content_type") not in (None, "text", "multimodal_text", "audio_transcription"):
        return None

    parts = []
    media = []
    seen_media = set()

    def attach_media(pointer, label, is_image):
        key = _pointer_key(pointer)
        if not key or key in seen_media:
            return False
        resolved = _resolve_media(amap, key, label, is_image)
        if resolved:
            seen_media.add(key)
            media.append(resolved)
            return True
        return False

    fallback = _obj(meta.get("model_dil_v2")).get("fallbackMarkdown")
    if role == "assistant" and isinstance(fallback, str) and fallback.strip():
        parts.append(fallback)
    else:
        for part in _list(content.get("parts")):
            if isinstance(part, str):
                parts.append(part)
                continue
            data = _obj(part)
            kind = data.get("content_type") or data.get("type")
            if kind in ("text", "audio_transcription") and isinstance(data.get("text"), str):
                parts.append(data["text"])
            elif kind == "image_asset_pointer" or (isinstance(data.get("asset_pointer"), str) and data.get("width")):
                if not attach_media(data.get("asset_pointer"), "图片", True):
                    parts.append("〔图片〕")
        if not parts and isinstance(content.get("text"), str):
            parts.append(content["text"])
    for item in _list(meta.get("attachments")):
        att = _obj(item)
        name = att.get("name")
        is_img = str(att.get("mime_type") or "").lower().startswith("image/")
        if isinstance(att.get("id"), str) and attach_media(att["id"], name if isinstance(name, str) else "附件", is_img):
            continue
        if isinstance(name, str) and name.strip():
            parts.append(f"〔附件 · {name}〕")
    text = "\n".join(parts).strip()
    if not text and not media:
        return None
    out = {"role": role, "text": text}
    if media:
        out["media"] = media
    return out


def _branch_data(raw, amap=None):
    """Flatten parent-first, reattaching visible nodes past hidden intermediates.

    Iterative walks visit each node once, even with reversed input or malformed
    cycles. Every parent index in the output is strictly less than its child's.
    """
    mapping = _obj(raw.get("mapping"))
    parents = {}
    for key, node in mapping.items():
        node = _obj(node)
        if "parent" in node:
            parents[key] = node["parent"] if isinstance(node["parent"], str) else None
        for child in _list(node.get("children")):
            if isinstance(child, str) and child in mapping:
                parents.setdefault(child, key)

    nodes = []
    visible = {}
    children = {}
    for key in mapping:
        if key in visible:
            continue
        chain, seen = [], set()
        while key in mapping and key not in visible and key not in seen:
            seen.add(key)
            chain.append(key)
            key = parents.get(key)
        parent = visible.get(key, -1)
        for key in reversed(chain):
            item = _visible_message(_obj(mapping[key]).get("message"), amap)
            if item:
                item["parent"] = parent
                children.setdefault(parent, []).append(len(nodes))
                parent = len(nodes)
                nodes.append(item)
            visible[key] = parent

    for siblings in children.values():
        if len(siblings) < 2:
            continue
        roles = {nodes[i]["role"] for i in siblings}
        label = "分支"
        if len(roles) == 1:
            label = "编辑提问" if "user" in roles else "重新生成"
        for position, index in enumerate(siblings, 1):
            nodes[index]["variant"] = f"{label} {position}/{len(siblings)}"

    current = raw.get("current_node")
    current = visible.get(current, -1) if isinstance(current, str) else -1
    # A conversation may be saved while pointing to an earlier, non-leaf node.
    ends = [i for i in range(len(nodes)) if i not in children or i == current]
    return {"nodes": nodes, "ends": ends, "current": current}


_STYLE = """
:root{color-scheme:light dark;--bg:#fff;--ink:#172320;--low:#5b6966;--line:#dce5e2;--bubble:#f1f5f4;--accent:#006b54;--code-bg:#0f172a;--code-hd:#1e293b;--inline:#eef2f1}
@media(prefers-color-scheme:dark){
  :root{--bg:#181b1b;--ink:#eef3f2;--low:#aab8b5;--line:#36423f;--bubble:#26302e;--accent:#74dcba;--code-bg:#0b1016;--code-hd:#18202c;--inline:#26302e}
}
*{box-sizing:border-box}
body{margin:0 auto;padding:0 18px 22vh;max-width:840px;color:var(--ink);background:var(--bg);
  font:16px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif}
header{padding:28px 0 12px}
a{color:var(--accent);text-underline-offset:4px}
h1{line-height:1.4;font-size:clamp(22px,4vw,30px);margin:18px 0 8px;overflow-wrap:anywhere}
header p,#status,noscript{font-size:14px;color:var(--low);margin:0}
nav{position:sticky;top:0;background:var(--bg);padding:10px 0;border-bottom:1px solid var(--line);z-index:10}
.controls{display:flex;gap:8px;margin-bottom:6px}
select,button{font:inherit;font-size:15px;color:var(--ink);background:var(--bg);border:1px solid var(--line);
  border-radius:9px;padding:8px;cursor:pointer}
select{min-width:0;flex:1;text-overflow:ellipsis}
button{min-width:40px}
button:disabled{color:var(--low);opacity:.6;cursor:default}
:enabled:hover,:focus-visible{border-color:var(--accent)}
article{margin:26px 0;scroll-margin-top:122px}
h2{font-size:14px;margin:0 0 6px;color:var(--low)}
h2 span{margin-left:12px;color:var(--accent)}
.text{white-space:pre-wrap;overflow-wrap:anywhere}
.text p{margin:0 0 10px}
.text p:last-child{margin-bottom:0}
.text h3,.text h4{margin:14px 0 6px;line-height:1.4}
.text h3{font-size:1.15em}
.text h4{font-size:1.03em}
.text code.ic{background:var(--inline);padding:2px 6px;border-radius:5px;font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:.88em}
.code-box{margin:12px 0;border-radius:10px;overflow:hidden;border:1px solid var(--line);background:var(--code-bg);text-align:left}
.code-hd{display:flex;justify-content:space-between;align-items:center;padding:6px 12px;background:var(--code-hd);color:#94a3b8;font:12px ui-monospace,SFMono-Regular,Menlo,monospace}
.code-hd button{font-size:11.5px;padding:2px 8px;border-radius:5px;border:1px solid #475569;background:transparent;color:#cbd5e1;min-width:auto}
.code-hd button:hover{background:#334155;color:#fff}
.code-box pre{margin:0;padding:12px 14px;overflow-x:auto;color:#f8fafc;font:13.5px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace}
.media-list{display:flex;flex-wrap:wrap;gap:10px;margin-top:10px}
.user .media-list{justify-content:flex-end}
.media-list a.img-link{display:inline-block;line-height:0}
.media-list img{max-width:min(100%,460px);max-height:420px;border-radius:10px;border:1px solid var(--line);cursor:zoom-in}
.media-list a.file-pill{display:inline-flex;align-items:center;gap:6px;padding:6px 12px;border-radius:9px;border:1px solid var(--line);background:var(--bubble);font-size:13.5px;text-decoration:none}
.user{text-align:right}
.user .text{display:inline-block;text-align:start;max-width:90%;background:var(--bubble);padding:10px 16px;border-radius:18px}
@media(max-width:500px){.controls{flex-wrap:wrap}select{flex-basis:100%}article{scroll-margin-top:172px}}
@media print{nav,header a{display:none}body{padding-bottom:0}article{margin:12px 0}}
"""

_SCRIPT = r"""
'use strict';
const byId = id => document.getElementById(id);
const parsed = JSON.parse(byId('data').textContent);
const {nodes, ends, current} = parsed;
const assetsPrefix = parsed.assetsPrefix || '../assets/';
const menu = byId('branches'), statusLine = byId('status'), feed = byId('feed');
const original = ends.indexOf(current);
const previews = nodes.map(() => -1);
nodes.forEach((node, i) => {
  previews[i] = node.variant ? i : (previews[node.parent] ?? -1);
});
const choices = document.createDocumentFragment();
ends.forEach((end, i) => {
  const sample = nodes[previews[end]] || nodes[end];
  const rawPreview = sample.text || (sample.media && sample.media.length ? '〔图片/附件〕' : '');
  const preview = Array.from(rawPreview.slice(0, 80)).slice(0, 36).join('').replace(/\s+/g, ' ');
  const label = ['分支 ' + (i+1), i === original ? '备份时选中' : '', sample.variant, preview];
  choices.append(new Option(label.filter(Boolean).join(' · '), String(i)));
});
menu.append(choices);

function appendInline(target, line) {
  const re = /`([^`\n]+)`|\*\*([^*\n]+)\*\*/g;
  let last = 0, m;
  while ((m = re.exec(line)) !== null) {
    if (m.index > last) target.append(document.createTextNode(line.slice(last, m.index)));
    if (m[1] !== undefined) {
      const c = document.createElement('code');
      c.className = 'ic';
      c.textContent = m[1];
      target.append(c);
    } else if (m[2] !== undefined) {
      const b = document.createElement('strong');
      b.textContent = m[2];
      target.append(b);
    }
    last = m.index + m[0].length;
  }
  if (last < line.length) target.append(document.createTextNode(line.slice(last)));
}

function renderRichText(container, text) {
  if (!text) return;
  const fenceRe = /```([^\n`]*)\n([\s\S]*?)```/g;
  let last = 0, m;
  const appendPlain = chunk => {
    const lines = chunk.split('\n');
    lines.forEach((line, idx) => {
      const hm = line.match(/^(#{1,4})\s+(.+)$/);
      if (hm) {
        const h = document.createElement(hm[1].length <= 2 ? 'h3' : 'h4');
        appendInline(h, hm[2]);
        container.append(h);
      } else {
        if (idx > 0 && lines[idx - 1].match(/^#{1,4}\s+/) === null) {
          container.append(document.createElement('br'));
        }
        appendInline(container, line);
      }
    });
  };
  while ((m = fenceRe.exec(text)) !== null) {
    if (m.index > last) appendPlain(text.slice(last, m.index));
    const box = document.createElement('div');
    box.className = 'code-box';
    const hd = document.createElement('div');
    hd.className = 'code-hd';
    const lang = document.createElement('span');
    lang.textContent = (m[1] || 'code').trim();
    const copy = document.createElement('button');
    copy.type = 'button';
    copy.textContent = '复制';
    const codeText = m[2];
    copy.onclick = () => {
      navigator.clipboard?.writeText(codeText).then(() => {
        copy.textContent = '已复制 ✓';
        setTimeout(() => { copy.textContent = '复制'; }, 1400);
      });
    };
    hd.append(lang, copy);
    const pre = document.createElement('pre');
    const code = document.createElement('code');
    code.textContent = codeText;
    pre.append(code);
    box.append(hd, pre);
    container.append(box);
    last = m.index + m[0].length;
  }
  if (last < text.length) appendPlain(text.slice(last));
}

function renderMedia(items) {
  if (!Array.isArray(items) || !items.length) return null;
  const wrap = document.createElement('div');
  wrap.className = 'media-list';
  for (const item of items) {
    if (!item || typeof item.file !== 'string') continue;
    const url = assetsPrefix + encodeURIComponent(item.file);
    if (item.image) {
      const a = document.createElement('a');
      a.className = 'img-link';
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener';
      const el = document.createElement('img');
      el.src = url;
      el.alt = item.name || 'image';
      el.loading = 'lazy';
      a.append(el);
      wrap.append(a);
    } else {
      const a = document.createElement('a');
      a.className = 'file-pill';
      a.href = url;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = '📎 ' + (item.name || item.file);
      wrap.append(a);
    }
  }
  return wrap.childNodes.length ? wrap : null;
}

let previous = [];
function show(i) {
  if (i < 0 || i >= ends.length) return;
  menu.selectedIndex = i;
  byId('prev').disabled = i === 0;
  byId('next').disabled = i === ends.length - 1;
  byId('original').disabled = i === original;
  const path = [];
  for (let j = ends[i]; j >= 0; j = nodes[j].parent) path.push(j);
  path.reverse();
  const forks = path.filter(j => nodes[j].variant).length;
  statusLine.textContent = '分支 ' + (i+1) + ' / ' + ends.length + '　' + path.length +
    ' 条消息　' + forks + ' 处分叉' + (i === original ? '　备份时选中' : '');
  const fragment = document.createDocumentFragment();
  let firstChange;
  path.forEach((j, k) => {
    const node = nodes[j], block = document.createElement('article');
    block.className = node.role;
    const name = document.createElement('h2');
    name.textContent = node.role === 'user' ? '你' : 'ChatGPT';
    if (node.variant) {
      const marker = document.createElement('span');
      marker.textContent = node.variant;
      name.append(marker);
    }
    block.append(name);
    if (node.text) {
      const content = document.createElement('div');
      content.className = 'text';
      content.dir = 'auto';
      renderRichText(content, node.text);
      block.append(content);
    }
    const mediaEl = renderMedia(node.media);
    if (mediaEl) block.append(mediaEl);
    fragment.append(block);
    if (!firstChange && j !== previous[k]) firstChange = block;
  });
  feed.replaceChildren(fragment);
  if (previous.length) (firstChange || feed.lastElementChild).scrollIntoView({block:'start'});
  previous = path;
}
byId('original').hidden = original < 0;
menu.onchange = () => show(menu.selectedIndex);
byId('prev').onclick = () => show(menu.selectedIndex - 1);
byId('next').onclick = () => show(menu.selectedIndex + 1);
byId('original').onclick = () => show(original);
if (ends.length) show(Math.max(0, original));
else {
  byId('controls').hidden = true;
  statusLine.textContent = '这份备份中没有可展示的消息。';
}
"""


def render_branches(raw: dict, title: str, amap: dict = None, assets_prefix: str = "../assets/") -> str:
    """Generate a self-contained file. Only the fixed viewer script can execute."""
    payload = _branch_data(_obj(raw), amap=amap)
    if assets_prefix != "../assets/":
        payload["assetsPrefix"] = assets_prefix
    data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data = data.replace("<", r"\u003c").replace(">", r"\u003e").replace("&", r"\u0026")
    heading = html.escape(title or "未命名对话")
    digest = base64.b64encode(hashlib.sha256(_SCRIPT.encode()).digest()).decode("ascii")
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-{digest}'; style-src 'unsafe-inline'; img-src 'self' data:; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{heading} · 会话分支</title>
<style>{_STYLE}</style></head>
<body>
<header><a href="../index.html">← 空间目录</a>
<h1>{heading}</h1>
<p>切换分支可跳到第一处不同的消息。编辑提问和重新生成的标记按分叉位置推断。已落盘的图片和附件可直接查看。</p></header>
<nav aria-label="会话分支">
<div id="controls"><div class="controls">
<select id="branches" aria-label="选择会话分支"></select>
<button id="prev" aria-label="上一分支">←</button>
<button id="next" aria-label="下一分支">→</button>
<button id="original">回到备份时的分支</button>
</div></div>
<div role="status" id="status"></div>
</nav>
<main id="feed"></main>
<noscript>请在浏览器中启用 JavaScript 以查看分支。</noscript>
<script id="data" type="application/json">{data}</script>
<script>{_SCRIPT}</script>
</body></html>"""
