"""Read-only search of visible exports. Optional loopback-only Ollama embeddings."""

import http.client
import json
import math
import os
import re
import unicodedata
from array import array
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from threading import RLock


# Seed bilingual concepts. Additional associations come from the local corpus,
# independently for each workspace. No model download or external embedding API.
_CONCEPTS = (
    "备份 存档 归档 备份副本 backup backups archive archived",
    "恢复 还原 找回 恢复数据 restore recovery recover",
    "附件 文件 attachment attachments file files",
    "同步 sync syncing synchronization",
    "检索 搜索 查找 查询 search retrieval lookup",
    "对话 聊天 会话 conversation conversations chat chats",
    "账号 帐号 账户 account accounts",
    "登录 登陆 login signin",
    "照片 图片 图像 相片 photo photos image images picture pictures",
    "文档 文稿 document documents",
    "表格 电子表格 spreadsheet excel",
    "编程 代码 程序 coding programming code",
    "错误 报错 故障 异常 error errors exception failure",
    "解决 修复 排查 调试 fix debug debugging troubleshoot",
    "开发 软件 development software",
    "安装 部署 install installation deploy deployment",
    "数据库 database databases",
    "网络 联网 network internet",
    "人工智能 大模型 ai llm",
    "机器学习 machinelearning ml",
    "翻译 译文 translation translate",
    "写作 创作 写文章 writing write",
    "小说 故事 fiction novel story",
    "摘要 总结 概括 summary summarize",
    "会议 meeting meetings",
    "工作 求职 职业 job career work",
    "简历 履历 resume cv",
    "学习 复习 study studying learning",
    "考试 exam exams",
    "旅游 旅行 出游 出行 行程 旅程 travel trip itinerary vacation",
    "酒店 住宿 宾馆 旅馆 hotel hotels lodging",
    "飞机 航班 机票 flight flights airfare",
    "汽车 车辆 轿车 car cars automobile vehicle",
    "电脑 计算机 computer laptop",
    "手机 电话 移动电话 phone smartphone mobile",
    "费用 价格 成本 花费 价钱 cost price pricing",
    "省钱 节约 折扣 优惠 discount savings",
    "饮食 食物 吃饭 food diet meals",
    "做饭 烹饪 食谱 菜谱 recipe recipes cooking",
    "健身 运动 锻炼 exercise workout fitness",
    "睡觉 睡眠 失眠 sleep insomnia",
    "宠物 pet pets",
    "小狗 狗狗 犬类 dog dogs puppy",
    "小猫 猫咪 猫科 cat cats kitten",
)
_ALIASES = {alias: group.split()[0] for group in _CONCEPTS for alias in group.split()}
_HAN_ALIASES = re.compile("|".join(sorted(
    (x for x in _ALIASES if not x.isascii()), key=len, reverse=True
)))
_TOKENS = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
_STOP = set("what this that your and for can the with how are from you not about please "
            "用户 助手 请问 什么 怎么 如何 一个 一下 可以 我的 这个 需要 帮我 不是 我想".split())


def _normal(text):
    return unicodedata.normalize("NFKC", text).casefold()


def _terms(text):
    """Use overlapping Han bigrams and complete words, plus shared concept tokens."""
    for match in _TOKENS.finditer(text):
        word = match.group()
        if "\u3400" <= word[0] <= "\u9fff":
            for alias in _HAN_ALIASES.findall(word):
                yield "@" + _ALIASES[alias]
            for i in range(len(word) - 1):
                pair = word[i:i + 2]
                if pair not in _STOP:
                    yield pair
        elif word not in _STOP and 1 < len(word) <= 64:
            if word in _ALIASES:
                yield "@" + _ALIASES[word]
            yield word


def _unit(vector):
    norm = math.sqrt(sum(v * v for v in vector.values())) or 1
    return {t: v / norm for t, v in vector.items()}


def _dot(a, b):
    return sum(v * b.get(t, 0) for t, v in a.items())


def _embed(model, texts):
    # HTTPConnection connects directly. Neither environment proxies nor redirects
    # can move a batch to a different host. Never pull models or start Ollama.
    conn = http.client.HTTPConnection("127.0.0.1", 11434, timeout=60)
    try:
        payload = json.dumps({"model": model, "input": texts, "truncate": False},
                             ensure_ascii=False).encode("utf-8")
        conn.request("POST", "/api/embed", payload, {"Content-Type": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError
        rows = json.loads(response.read(8 * 1024 * 1024))["embeddings"]
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise ValueError
        vectors = []
        for row in rows:
            if not isinstance(row, list):
                raise ValueError
            norm = math.sqrt(sum(x * x for x in row))
            if not norm or not math.isfinite(norm):
                raise ValueError
            vectors.append(array("f", (x / norm for x in row)))
        return vectors
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("无法使用本机 Ollama 嵌入服务。请检查服务、模型名称和上下文长度，"
                         "或取消 CGPT_EMBED_MODEL 并重启以使用内置语义搜索。") from exc
    finally:
        conn.close()


@dataclass
class _Doc:
    meta: dict
    text: str
    base: str
    embeddings: list = field(default_factory=list, compare=False)

    @cached_property
    def header(self):
        return _normal(self.meta["title"] + "\n" + self.meta["project"])

    @cached_property
    def body(self):
        return _normal(self.text)

    @cached_property
    def terms(self):
        counts = Counter(_terms(self.body))
        counts.update({t: 4 for t in _terms(self.header)})
        # Bound the per-conversation semantic model. Literal search remains complete.
        return dict(counts.most_common(256))

    def nearest(self, query_vector):
        if any(len(v) != len(query_vector) for v in self.embeddings):
            self.embeddings.clear()
            raise ValueError("本地向量维度不匹配，请确认模型并重启服务")
        score, index = max((sum(x * y for x, y in zip(v, query_vector)), i)
                           for i, v in enumerate(self.embeddings))
        return score, max(0, index - 1) * 1080


def _prepare_embeddings(model, docs):
    """Batch across short conversations. Only cache completed documents on failure."""
    batch = []
    pending = []

    def flush():
        vectors = _embed(model, [text for _, text, _ in batch])
        for (doc, _, last), vector in zip(batch, vectors):
            pending.append(vector)
            if last:
                doc.embeddings = pending.copy()
                pending.clear()
        batch.clear()

    for doc in docs:
        if doc.embeddings:
            continue
        # Keep a header vector and overlapping windows so long threads stay searchable.
        batch.append((doc, doc.header[:1200].strip() or "Untitled", not doc.text))
        if len(batch) == 16:
            flush()
        for i in range(0, len(doc.text), 1080):
            last = i + 1200 >= len(doc.text)
            batch.append((doc, doc.text[i:i + 1200], last))
            if len(batch) == 16:
                flush()
            if last:
                break
    if batch:
        flush()


class _Corpus:
    def __init__(self, files):
        self.files = files
        self.docs = [doc for _, doc in files.values() if doc is not None]

    @cached_property
    def model(self):
        df = Counter(t for doc in self.docs for t in doc.terms)
        idf = {t: 1 + math.log((1 + len(self.docs)) / (1 + n)) for t, n in df.items()}
        vectors = [_unit({t: idf[t] * (1 + math.log(tf)) * (2 if t.startswith("@") else 1)
                          for t, tf in doc.terms.items()}) for doc in self.docs]
        return df, idf, vectors

    def semantic(self, query):
        """Sparse distributional retrieval: query → seed conversations → related terms."""
        df, idf, vectors = self.model
        q = _unit({t: idf[t] * (2 if t.startswith("@") else 1)
                   for t in _terms(query) if t in idf})
        direct = [_dot(q, v) for v in vectors]
        # The centroid of the closest conversations estimates the query's context.
        # Drop singleton terms (no neighbours) and terms common to most of the library.
        context = Counter()
        for i in sorted(range(len(direct)), key=direct.__getitem__, reverse=True)[:5]:
            if not direct[i]:
                break
            for term, weight in vectors[i].items():
                if term not in q and 2 <= df[term] <= max(2, len(self.docs) * 0.6):
                    context[term] += direct[i] * weight
        related = _unit(dict(context.most_common(24)))
        for doc, score, vector in zip(self.docs, direct, vectors):
            neighbour = _dot(related, vector)
            if score or neighbour >= 0.12:
                matches = q if score else related
                term = max(matches, key=lambda t: matches[t] * vector.get(t, 0))
                yield doc, score + 0.25 * neighbour, term


def _object(path):
    try:
        if not path.is_symlink() and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, ValueError, RecursionError):
        pass  # Skip a malformed/interrupted export without losing other results.
    return {}


def _document(path, space):
    data = _object(path)
    messages = data.get("messages")
    if not isinstance(data.get("id"), str) or not data["id"] or not isinstance(messages, list):
        return None
    roles = {"user": "用户", "assistant": "助手"}
    text = "\n\n".join(
        roles[m["role"]] + "：" + m["content"] for m in messages
        if isinstance(m, dict) and isinstance(m.get("role"), str) and m["role"] in roles
        and isinstance(m.get("content"), str)
    )
    meta = {k: str(data.get(k) or "") for k in ("id", "title", "project", "updatedAt")}
    return _Doc({**space, **meta}, text, path.stem)


def _component(name):
    return (isinstance(name, str) and name not in ("", ".", "..")
            and not re.search(r"[/\\:\x00-\x1f]", name))


def _html_path(root, doc, entry):
    """Use only a validated, single project folder. Never take a filename from the index."""
    folder = root / doc.meta["relDir"] / "html"
    filename = doc.base + ".html"
    flat = folder / filename
    if not _component(doc.base) or folder.is_symlink():
        return ""
    indexed = isinstance(entry, dict) and entry.get("baseName") == doc.base
    project = entry.get("htmlFolder") if indexed else None
    if _component(project):
        nested = folder / project / filename
        if not nested.parent.is_symlink() and not nested.is_symlink():
            if nested.is_file() or (not flat.is_symlink() and not flat.exists()):
                return nested.relative_to(root).as_posix()
    if flat.is_symlink():
        return ""
    # Older archives are flat. A copied project archive may lack its hidden
    # index, so only inspect direct children when the flat page is absent.
    if project is None and doc.meta["project"] and not flat.exists() and folder.is_dir():
        matches = []
        for child in folder.iterdir():
            if _component(child.name) and not child.is_symlink() and child.is_dir():
                page = child / filename
                if not page.is_symlink() and page.is_file():
                    matches.append(page)
        if len(matches) == 1:
            return matches[0].relative_to(root).as_posix()
    return flat.relative_to(root).as_posix()


def _snippet(doc, term):
    if isinstance(term, int):
        pos = term
    elif term.startswith("@") and term[1:] in _ALIASES:
        aliases = [a for a, name in _ALIASES.items() if name == term[1:]]
        pos = min((doc.body.index(a) for a in aliases if a in doc.body), default=0)
    else:
        pos = doc.body.find(term)
    start = max(0, pos - 65)
    end = start + 220
    return ("…" if start else "") + doc.text[start:end] + ("…" if end < len(doc.text) else "")


def _integer(n, low, high):
    if type(n) is not int or not low <= n <= high:
        raise ValueError(f"请输入 {low} 到 {high} 之间的整数")


class BackupSearch:
    """A reusable, thread-safe cache. Search never follows paths provided by clients."""

    def __init__(self, root, allowed_scope=None):
        self.root = Path(root).expanduser().resolve()
        self.allowed_scope = allowed_scope
        self._cache = {}
        self._layouts = {}
        self._lock = RLock()
        self._scoring = RLock()
        self.model = os.getenv("CGPT_EMBED_MODEL", "").strip()

    def spaces(self):
        if not self.root.is_dir():
            return []
        spaces = []
        if self.allowed_scope in (None, "__legacy__") and self._has_json(self.root):
            spaces.append({"scopeKey": "__legacy__", "accountLabel": "历史旧版备份",
                           "workspaceLabel": "默认空间", "relDir": ""})
        for acc in sorted(self.root.iterdir()):
            if acc.name.lower() in {"raw", "history", "snapshots", "assets", "json", "html", "markdown", "branches"}:
                continue
            if acc.name.startswith(".") or acc.is_symlink() or not acc.is_dir():
                continue
            for ws in sorted(acc.iterdir()):
                if ws.name.startswith(".") or ws.is_symlink() or not self._has_json(ws):
                    continue
                meta = _object(ws / ".scope.json")
                key = str(meta.get("scopeKey") or
                          f"{meta.get('accountId') or acc.name}::{meta.get('workspaceId') or ws.name}")
                if self.allowed_scope is None or key == self.allowed_scope:
                    spaces.append({"scopeKey": key, "relDir": ws.relative_to(self.root).as_posix(),
                                   "accountLabel": str(meta.get("accountLabel") or acc.name),
                                   "workspaceLabel": str(meta.get("workspaceLabel") or ws.name)})
        return spaces

    @staticmethod
    def _has_json(ws):
        return not (ws / "json").is_symlink() and (ws / "json").is_dir()

    def _load(self, space):
        key = tuple(space.items())
        previous = self._cache.get(key, _Corpus({}))
        files = {}
        for path in (self.root / space["relDir"] / "json").glob("*.json"):
            try:
                if path.name.startswith(".") or path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
            cached = previous.files.get(path)
            files[path] = cached if cached and cached[0] == stamp else (stamp, _document(path, space))
        if files != previous.files:
            self._cache[key] = _Corpus(files)
            return self._cache[key]
        return previous

    def _corpora(self, scope):
        available = self.spaces()
        active = {tuple(s.items()) for s in available}
        self._cache = {k: v for k, v in self._cache.items() if k in active}
        dirs = {s["relDir"] for s in available}
        self._layouts = {k: v for k, v in self._layouts.items() if k in dirs}
        chosen = [s for s in available if scope is None or scope == s["scopeKey"]]
        if scope is not None and len(chosen) != 1:
            raise ValueError("工作空间不存在、标识不唯一或超出允许范围")
        return [self._load(s) for s in chosen]

    def _metadata(self, doc):
        # Layout can change without any edit to the searchable JSON. Refresh
        # only the workspace index, retaining the text and embedding caches.
        rel = doc.meta["relDir"]
        path = self.root / rel / ".index.json"
        with self._lock:
            try:
                stat = path.lstat()
                stamp = (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
            except OSError:
                stamp = None
            if rel not in self._layouts or self._layouts[rel][0] != stamp:
                self._layouts[rel] = (stamp, _object(path) if stamp else {})
            entry = self._layouts[rel][1].get(doc.meta["id"])
            try:
                html = _html_path(self.root, doc, entry)
            except (OSError, ValueError):
                html = ""  # An unreadable HTML view must not hide the searchable text.
            return {**doc.meta, "htmlPath": html}

    def search(self, query, mode="fulltext", scope=None, limit=20):
        if not isinstance(query, str) or not 1 <= len(query.strip()) <= 512:
            raise ValueError("搜索词应为 1 到 512 个字符")
        if mode not in ("fulltext", "semantic"):
            raise ValueError("搜索方式应为 fulltext 或 semantic")
        _integer(limit, 1, 100)
        term = _normal(query.strip())
        hits = []
        with self._lock:
            corpora = self._corpora(scope)
        # Keep the metadata and reading APIs responsive while embedding a library.
        with self._scoring if mode == "semantic" else nullcontext():
            vector = None
            if mode == "semantic" and self.model and any(c.docs for c in corpora):
                if "cloud" in self.model.casefold() or "://" in self.model:
                    raise ValueError("CGPT_EMBED_MODEL 仅允许本地模型")
                vector, = _embed(self.model, [query.strip()])
            for corpus in corpora:
                semantic = {}
                if mode == "semantic":
                    semantic = {id(doc): (score, t) for doc, score, t in corpus.semantic(term)}
                    if vector is not None:
                        _prepare_embeddings(self.model, corpus.docs)
                for doc in corpus.docs:
                    score, matched = semantic.get(id(doc), (0, term))
                    if vector is not None:
                        similarity, position = doc.nearest(vector)
                        if similarity > 0.2:
                            if not score:
                                matched = position
                            score += similarity
                    header = term in doc.header
                    count = doc.body.count(term)
                    if count or header:
                        score += 2 * header + math.log1p(count)
                        matched = term
                    if score:
                        hits.append((score, doc, matched))
        hits.sort(key=lambda h: (h[0], h[1].meta["updatedAt"], h[1].meta["id"]), reverse=True)
        return [{**self._metadata(doc), "score": round(score, 5), "snippet": _snippet(doc, t)}
                for score, doc, t in hits[:limit]]

    def read_conversation(self, id, scope, offset=0, limit=12000):
        if not isinstance(id, str) or not id or not isinstance(scope, str) or not scope:
            raise ValueError("需要对话 ID 和工作空间标识")
        _integer(offset, 0, 2**31 - 1)
        _integer(limit, 1, 50000)
        with self._lock:
            corpus, = self._corpora(scope)
            for doc in corpus.docs:
                if doc.meta["id"] == id:
                    total = len(doc.text)
                    end = offset + limit
                    return {**self._metadata(doc), "text": doc.text[offset:end], "total": total,
                            "nextOffset": end if end < total else None}
        raise ValueError("找不到该对话")
