"""Zero-dependency local SQLite FTS5 knowledge vault (`~/.agy-bili/vault.db`).

Automatically indexes read Bilibili videos, subtitles, tags, multi-part outlines, favorites, and
dynamics/articles for millisecond offline recall (`bili_list(source="vault", query="...")`) and
cross-video viewpoint comparison (`sort="compare"`), without re-fetching or re-feeding entire
transcripts into the AI context window.

Features zero-dep anti-zero-recall FTS5 (strict AND -> relaxed BM25 OR fallback) plus an optional
pure-Python RRF hook for local embeddings (`fastembed` / Ollama) when explicitly enabled.

Disable anytime with `AGY_BILI_VAULT=0`.
"""

from __future__ import annotations

import importlib.util
import json
import math
import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agy_bili.url_utils import format_timestamp, parse_timestamp

_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")
_SAFE_ASR_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}\.json$")
_SAFE_SLUG_RE = re.compile(r"[^\w\u4e00-\u9fff-]+")
_FORBIDDEN_ARCHIVE_NAMES = frozenset(
    {"login-state.json", "pending-qr.json", "anon-fp.json", "wbi-cache.json", ".env"}
)
_STOP_CJK = frozenset(
    {
        "的",
        "了",
        "和",
        "与",
        "或",
        "是",
        "在",
        "有",
        "什么",
        "怎么",
        "如何",
        "区别",
        "以及",
        "关于",
        "哪个",
        "哪些",
        "一下",
        "视频",
        "讲过",
        "看过",
    }
)


def is_vault_enabled() -> bool:
    raw = (os.environ.get("AGY_BILI_VAULT") or "1").strip().lower()
    return raw not in ("0", "false", "off", "no")


def _build_search_tokens(text: str) -> str:
    """Generate space-delimited tokens + CJK bigrams so SQLite FTS5 unicode61 recalls Chinese cleanly."""
    if not text:
        return ""
    tokens: list[str] = []
    for match in _WORD_RE.finditer(text):
        tok = match.group(0)
        if "\u4e00" <= tok[0] <= "\u9fff":
            n = len(tok)
            if n == 1:
                tokens.append(tok)
            else:
                tokens.extend(tok[i : i + 2] for i in range(n - 1))
        else:
            tokens.append(tok.lower())
    return " ".join(tokens)


def _query_terms(query: str, *, max_terms: int = 12) -> list[str]:
    """Extract deduplicated search tokens while trimming low-signal Chinese filler particles."""
    cleaned = query.strip()
    for filler in _STOP_CJK:
        if len(filler) >= 2 and filler in cleaned and len(cleaned) > len(filler) + 2:
            cleaned = cleaned.replace(filler, " ")
    toks = _build_search_tokens(cleaned).split()
    if not toks:
        toks = _build_search_tokens(query).split()
    uniq: list[str] = []
    for t in toks:
        if t in _STOP_CJK and len(toks) > 2:
            continue
        if t not in uniq:
            uniq.append(t)
        if len(uniq) >= max_terms:
            break
    return uniq


def _fts_query_from_user_text(query: str, *, operator: str = "AND") -> str:
    uniq = _query_terms(query, max_terms=12)
    if not uniq:
        return ""
    op = " OR " if operator.upper() == "OR" else " AND "
    return op.join(f'"{t}"' for t in uniq)


def _extract_matching_lines(
    body_text: str,
    query: str,
    *,
    max_hits: int = 3,
    max_chars: int = 180,
) -> list[dict[str, str]]:
    """Extract compact snippets matching `query`, prioritizing timestamped cues with highest token overlap."""
    q = query.strip()
    if not q or not body_text:
        return []
    q_low = q.lower()
    raw_parts = [t for t in re.split(r"[\s,，。？！?!、/|]+", q_low) if t]
    # Also include 2-char CJK bigrams for conversational Chinese queries
    token_terms = _query_terms(q, max_terms=10)
    match_terms = list(dict.fromkeys(raw_parts + token_terms))

    scored_timed: list[tuple[int, int, dict[str, str]]] = []
    scored_plain: list[tuple[int, int, dict[str, str]]] = []

    for idx, line in enumerate(body_text.splitlines()):
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        score = 0
        if q_low in low:
            score += 100
        elif len(raw_parts) > 1 and all(t in low for t in raw_parts):
            score += 60
        else:
            hits_cnt = sum(1 for t in match_terms if len(t) >= 2 and t in low)
            if hits_cnt == 0 and len(q_low) == 1 and q_low in low:
                hits_cnt = 1
            if hits_cnt == 0:
                continue
            score += hits_cnt * 10

        ts = ""
        snippet = s
        if s.startswith("[") and "]" in s[:12]:
            close = s.index("]")
            ts = s[1:close]
            snippet = s[close + 1 :].strip()
        if len(snippet) > max_chars:
            snippet = snippet[: max_chars - 1].rstrip() + "…"
        entry = {"time": ts, "snippet": snippet}
        if ts and ":" in ts:
            scored_timed.append((score, -idx, entry))
        else:
            scored_plain.append((score, -idx, entry))

    scored_timed.sort(key=lambda x: (x[0], x[1]), reverse=True)
    scored_plain.sort(key=lambda x: (x[0], x[1]), reverse=True)
    out = [e for _, _, e in scored_timed[:max_hits]]
    if len(out) < max_hits:
        out.extend(e for _, _, e in scored_plain[: max_hits - len(out)])
    return out


def _cosine_sim(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def fuse_rrf(
    primary_ids: list[str],
    secondary_ids: list[str],
    *,
    k: int = 60,
) -> list[str]:
    """Reciprocal Rank Fusion merging FTS5 BM25 ranks with optional local semantic vector ranks."""
    scores: dict[str, float] = {}
    for rank, doc_id in enumerate(primary_ids, start=1):
        scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    for rank, doc_id in enumerate(secondary_ids, start=1):
        scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    return [doc_id for doc_id, _ in sorted(scores.items(), key=lambda kv: kv[1], reverse=True)]


def detect_local_embedder() -> dict[str, Any]:
    """Probe optional zero-cloud local embedding backends without importing heavy packages."""
    has_fastembed = importlib.util.find_spec("fastembed") is not None
    ollama_model = (os.environ.get("AGY_BILI_OLLAMA_EMBED_MODEL") or "").strip()
    if has_fastembed:
        backend = "fastembed"
    elif ollama_model:
        backend = f"ollama:{ollama_model}"
    else:
        backend = "none"
    return {
        "available": backend != "none",
        "backend": backend,
        "fastembed": has_fastembed,
        "ollama_model": ollama_model,
    }


def _embed_text_optional(text: str) -> tuple[str, list[float]] | None:
    """Compute a local embedding only when `fastembed` or Ollama embed model is explicitly installed."""
    snippet = (text or "").strip()[:1500]
    if not snippet:
        return None
    if importlib.util.find_spec("fastembed") is not None:
        try:
            from fastembed import TextEmbedding  # type: ignore[import-not-found]

            model_name = (os.environ.get("AGY_BILI_EMBED_MODEL") or "BAAI/bge-small-zh-v1.5").strip()
            embedder = TextEmbedding(model_name=model_name)
            vec = next(iter(embedder.embed([snippet])))
            return model_name, [float(x) for x in vec]
        except Exception:
            return None

    ollama_model = (os.environ.get("AGY_BILI_OLLAMA_EMBED_MODEL") or "").strip()
    if ollama_model:
        try:
            import urllib.request

            host = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
            req = urllib.request.Request(
                f"{host}/api/embeddings",
                data=json.dumps({"model": ollama_model, "prompt": snippet}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                emb = data.get("embedding")
                if isinstance(emb, list) and emb:
                    return f"ollama:{ollama_model}", [float(x) for x in emb]
        except Exception:
            return None
    return None


def _jump_url_with_time(base_url: str, ts_text: str) -> str:
    if not base_url or not ts_text or ":" not in ts_text:
        return base_url
    try:
        sec = max(0, int(round(parse_timestamp(ts_text))))
    except Exception:
        return base_url
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}t={sec}"


class KnowledgeVault:
    """Local SQLite FTS5 store for read Bilibili videos, dynamics, articles, favorites, and series."""

    def __init__(self, data_dir: Path) -> None:
        self.db_path = data_dir / "vault.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialized = False

    @contextmanager
    def _connect(self, *, _skip_init: bool = False) -> Iterator[sqlite3.Connection]:
        if not _skip_init and not self._initialized:
            self._init_db()
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA temp_store=MEMORY")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect(_skip_init=True) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    doc_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    author TEXT NOT NULL DEFAULT '',
                    url TEXT NOT NULL DEFAULT '',
                    pubdate TEXT NOT NULL DEFAULT '',
                    duration TEXT NOT NULL DEFAULT '',
                    tags TEXT NOT NULL DEFAULT '',
                    body_text TEXT NOT NULL DEFAULT '',
                    updated_at REAL NOT NULL
                );
                CREATE VIRTUAL TABLE IF NOT EXISTS documents_fts USING fts5(
                    doc_id UNINDEXED,
                    title_tok,
                    author_tok,
                    body_tok,
                    tokenize='unicode61'
                );
                CREATE TABLE IF NOT EXISTS doc_vectors (
                    doc_id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    dim INTEGER NOT NULL,
                    vec_json TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            # Seamless migration for pre-v0.9.0 vault.db files lacking `tags`
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(documents)").fetchall()}
            if "tags" not in cols:
                conn.execute("ALTER TABLE documents ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
        self._initialized = True

    def upsert_document(
        self,
        *,
        doc_id: str,
        kind: str,
        title: str,
        author: str = "",
        url: str = "",
        pubdate: str = "",
        duration: str = "",
        tags: list[str] | str | None = None,
        body_text: str = "",
    ) -> None:
        if not is_vault_enabled() or not doc_id:
            return
        now = time.time()
        if isinstance(tags, list):
            clean_tags = [str(t).strip() for t in tags if str(t).strip()][:8]
            tags_str = ",".join(dict.fromkeys(clean_tags))
        else:
            tags_str = str(tags or "").strip()

        title_tok = _build_search_tokens(f"{title} {tags_str.replace(',', ' ')}")
        author_tok = _build_search_tokens(author)
        body_tok = _build_search_tokens(body_text[:120000])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO documents(doc_id, kind, title, author, url, pubdate, duration, tags, body_text, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    kind=excluded.kind,
                    title=excluded.title,
                    author=excluded.author,
                    url=excluded.url,
                    pubdate=excluded.pubdate,
                    duration=excluded.duration,
                    tags=excluded.tags,
                    body_text=excluded.body_text,
                    updated_at=excluded.updated_at
                """,
                (doc_id, kind, title, author, url, pubdate, duration, tags_str, body_text[:120000], now),
            )
            conn.execute("DELETE FROM documents_fts WHERE doc_id = ?", (doc_id,))
            conn.execute(
                "INSERT INTO documents_fts(doc_id, title_tok, author_tok, body_tok) VALUES (?, ?, ?, ?)",
                (doc_id, title_tok, author_tok, body_tok),
            )

    def upsert_vector(self, doc_id: str, model: str, vector: list[float]) -> None:
        """Persist an optional local semantic embedding vector for `doc_id`."""
        if not doc_id or not vector:
            return
        now = time.time()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO doc_vectors(doc_id, model, dim, vec_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    model=excluded.model,
                    dim=excluded.dim,
                    vec_json=excluded.vec_json,
                    updated_at=excluded.updated_at
                """,
                (doc_id, model, len(vector), json.dumps(vector, separators=(",", ":")), now),
            )

    def index_video_bundle(self, bundle: dict[str, Any]) -> None:
        bvid = str(bundle.get("bvid") or "")
        if not bvid:
            return
        part = int(bundle.get("part") or 1)
        doc_id = f"video:{bvid}:p{part}"
        lines: list[str] = []
        if bundle.get("desc"):
            lines.append(str(bundle["desc"]))
        ai_sum = bundle.get("ai_summary") or {}
        if ai_sum.get("summary"):
            lines.append(str(ai_sum["summary"]))
        for ch in bundle.get("chapters") or []:
            lines.append(f"[{ch.get('time', '')}] {ch.get('title', '')}")
        for c in bundle.get("cues") or []:
            lines.append(f"[{format_timestamp(float(c.get('start') or 0))}] {c.get('text', '')}")
        title = str(bundle.get("title") or bvid)
        if int(bundle.get("total_parts") or 1) > 1 and bundle.get("part_title"):
            title = f"{title} (P{part} {bundle['part_title']})"
        self.upsert_document(
            doc_id=doc_id,
            kind="video",
            title=title,
            author=str(bundle.get("uploader") or ""),
            url=str(bundle.get("url") or f"https://www.bilibili.com/video/{bvid}/?p={part}"),
            pubdate=str(bundle.get("pubdate") or ""),
            duration=str(bundle.get("duration_text") or ""),
            tags=bundle.get("tags") or [],
            body_text="\n".join(lines),
        )

    def index_post(self, post: dict[str, Any]) -> None:
        pid = str(post.get("post_id") or "")
        ctype = str(post.get("content_type") or "opus")
        if not pid:
            return
        self.upsert_document(
            doc_id=f"{ctype}:{pid}",
            kind=ctype,
            title=str(post.get("title") or post.get("content", "")[:48] or pid),
            author=str(post.get("author") or ""),
            url=str(post.get("url") or ""),
            pubdate=str(post.get("pubdate") or ""),
            tags=post.get("tags") or [],
            body_text=str(post.get("content") or ""),
        )

    def index_fav_items(self, folder_title: str, items: list[dict[str, Any]]) -> int:
        """Index favorite folder video metadata locally so saved backlog is searchable offline."""
        count = 0
        for item in items:
            bvid = str(item.get("bvid") or "")
            if not bvid:
                continue
            doc_id = f"fav:{bvid}"
            self.upsert_document(
                doc_id=doc_id,
                kind="fav",
                title=str(item.get("title") or bvid),
                author=str(item.get("uploader") or ""),
                url=str(item.get("url") or f"https://www.bilibili.com/video/{bvid}/"),
                duration=str(item.get("duration") or ""),
                tags=[folder_title] if folder_title else [],
                body_text=f"[收藏夹:{folder_title}] {item.get('title', '')} {item.get('uploader', '')}",
            )
            count += 1
        return count

    def _semantic_rank_ids(
        self,
        conn: sqlite3.Connection,
        query: str,
        *,
        limit: int = 12,
        query_vector: list[float] | None = None,
    ) -> tuple[list[str], bool]:
        """Rank stored vectors by cosine similarity if local embeddings are available."""
        vec_rows = conn.execute("SELECT doc_id, model, vec_json FROM doc_vectors").fetchall()
        if not vec_rows:
            return [], False
        qvec = query_vector
        if qvec is None:
            emb = _embed_text_optional(query)
            if emb is None:
                return [], False
            _, qvec = emb

        scored: list[tuple[float, str]] = []
        for row in vec_rows:
            try:
                dvec = json.loads(row["vec_json"])
                sim = _cosine_sim(qvec, dvec)
                if sim > 0.2:
                    scored.append((sim, str(row["doc_id"])))
            except Exception:
                continue
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [doc_id for _, doc_id in scored[:limit]], True

    def _query_rows(
        self,
        conn: sqlite3.Connection,
        q: str,
        *,
        lim: int,
        kind: str | None = None,
        author: str | None = None,
        semantic: bool = False,
        query_vector: list[float] | None = None,
    ) -> tuple[list[sqlite3.Row], str]:
        """Run strict AND FTS5 -> relaxed OR BM25 fallback -> LIKE fallback (+ optional semantic RRF)."""
        filter_sql = ""
        filter_params: list[Any] = []
        if kind and kind.strip().lower() not in ("", "all"):
            filter_sql += " AND d.kind = ?"
            filter_params.append(kind.strip().lower())
        if author and author.strip():
            filter_sql += " AND d.author LIKE ?"
            filter_params.append(f"%{author.strip()}%")

        rows_by_id: dict[str, sqlite3.Row] = {}
        fts_order: list[str] = []
        match_mode = "fts5_and"

        # 1. Strict AND FTS5 (highest precision)
        fts_and = _fts_query_from_user_text(q, operator="AND")
        if fts_and:
            try:
                strict_rows = conn.execute(
                    f"""
                    SELECT d.doc_id, d.kind, d.title, d.author, d.url, d.pubdate, d.duration, d.tags, d.body_text
                    FROM documents_fts f
                    JOIN documents d ON d.doc_id = f.doc_id
                    WHERE documents_fts MATCH ? {filter_sql}
                    ORDER BY bm25(documents_fts, 4.0, 2.0, 1.0)
                    LIMIT ?
                    """,
                    (fts_and, *filter_params, lim),
                ).fetchall()
                for r in strict_rows:
                    did = str(r["doc_id"])
                    rows_by_id[did] = r
                    fts_order.append(did)
            except sqlite3.OperationalError:
                pass

        # 2. Anti-zero-recall relaxed OR BM25 fallback for multi-term / conversational queries
        if len(fts_order) < min(3, lim):
            fts_or = _fts_query_from_user_text(q, operator="OR")
            if fts_or and fts_or != fts_and:
                try:
                    or_rows = conn.execute(
                        f"""
                        SELECT d.doc_id, d.kind, d.title, d.author, d.url, d.pubdate, d.duration, d.tags, d.body_text
                        FROM documents_fts f
                        JOIN documents d ON d.doc_id = f.doc_id
                        WHERE documents_fts MATCH ? {filter_sql}
                        ORDER BY bm25(documents_fts, 4.0, 2.0, 1.0)
                        LIMIT ?
                        """,
                        (fts_or, *filter_params, lim),
                    ).fetchall()
                    if or_rows and not fts_order:
                        match_mode = "fts5_relaxed_or"
                    for r in or_rows:
                        did = str(r["doc_id"])
                        if did not in rows_by_id:
                            rows_by_id[did] = r
                            fts_order.append(did)
                except sqlite3.OperationalError:
                    pass

        # 3. Substring LIKE fallback if FTS returned nothing
        if not fts_order:
            match_mode = "substring"
            like = f"%{q}%"
            like_rows = conn.execute(
                f"""
                SELECT d.doc_id, d.kind, d.title, d.author, d.url, d.pubdate, d.duration, d.tags, d.body_text
                FROM documents d
                WHERE (d.title LIKE ? OR d.author LIKE ? OR d.tags LIKE ? OR d.body_text LIKE ?) {filter_sql}
                ORDER BY d.updated_at DESC
                LIMIT ?
                """,
                (like, like, like, like, *filter_params, lim),
            ).fetchall()
            for r in like_rows:
                did = str(r["doc_id"])
                rows_by_id[did] = r
                fts_order.append(did)

        # 4. Optional local semantic RRF merge when explicitly requested
        if semantic or query_vector is not None:
            sem_ids, sem_used = self._semantic_rank_ids(conn, q, limit=lim, query_vector=query_vector)
            if sem_used and sem_ids:
                missing = [did for did in sem_ids if did not in rows_by_id]
                if missing:
                    placeholders = ",".join("?" for _ in missing)
                    extra_rows = conn.execute(
                        f"SELECT doc_id, kind, title, author, url, pubdate, duration, tags, body_text "
                        f"FROM documents WHERE doc_id IN ({placeholders})",
                        tuple(missing),
                    ).fetchall()
                    for r in extra_rows:
                        rows_by_id[str(r["doc_id"])] = r
                fused_ids = fuse_rrf(fts_order, sem_ids)
                match_mode = "hybrid_rrf"
                return [rows_by_id[did] for did in fused_ids if did in rows_by_id][:lim], match_mode

        return [rows_by_id[did] for did in fts_order[:lim] if did in rows_by_id], match_mode

    @staticmethod
    def _split_tags(raw: str | None) -> list[str]:
        return [t.strip() for t in str(raw or "").split(",") if t.strip()]

    def search(
        self,
        query: str | None = None,
        *,
        limit: int = 8,
        kind: str | None = None,
        author: str | None = None,
        semantic: bool = False,
        query_vector: list[float] | None = None,
    ) -> dict[str, Any]:
        """Search local vault with anti-zero-recall FTS5 BM25 (returns compact Top-K hits only)."""
        lim = max(1, min(int(limit), 20))
        q = (query or "").strip()

        with self._connect() as conn:
            total_docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            if not q:
                where = "WHERE 1=1"
                params: list[Any] = []
                if kind and kind.strip().lower() not in ("", "all"):
                    where += " AND kind = ?"
                    params.append(kind.strip().lower())
                if author and author.strip():
                    where += " AND author LIKE ?"
                    params.append(f"%{author.strip()}%")
                rows = conn.execute(
                    f"SELECT doc_id, kind, title, author, url, pubdate, duration, tags, updated_at "
                    f"FROM documents {where} ORDER BY updated_at DESC LIMIT ?",
                    (*params, lim),
                ).fetchall()
                return {
                    "source": "vault",
                    "query": "",
                    "total_indexed": total_docs,
                    "returned_count": len(rows),
                    "results": [
                        {
                            "doc_id": r["doc_id"],
                            "kind": r["kind"],
                            "title": r["title"],
                            "author": r["author"],
                            "url": r["url"],
                            "pubdate": r["pubdate"],
                            "duration": r["duration"],
                            "tags": self._split_tags(r["tags"]),
                        }
                        for r in rows
                    ],
                }

            rows, match_mode = self._query_rows(
                conn,
                q,
                lim=lim,
                kind=kind,
                author=author,
                semantic=semantic,
                query_vector=query_vector,
            )

            results: list[dict[str, Any]] = []
            for r in rows:
                hits = _extract_matching_lines(r["body_text"], q, max_hits=3, max_chars=180)
                results.append(
                    {
                        "doc_id": r["doc_id"],
                        "kind": r["kind"],
                        "title": r["title"],
                        "author": r["author"],
                        "url": r["url"],
                        "pubdate": r["pubdate"],
                        "duration": r["duration"],
                        "tags": self._split_tags(r["tags"]),
                        "hits": hits,
                    }
                )

            return {
                "source": "vault",
                "query": q,
                "match_mode": match_mode,
                "total_indexed": total_docs,
                "returned_count": len(results),
                "results": results,
            }

    def compare(
        self,
        query: str,
        *,
        limit: int = 6,
        semantic: bool = False,
        query_vector: list[float] | None = None,
    ) -> dict[str, Any]:
        """Aggregate matching moments across multiple watched videos/authors for side-by-side comparison."""
        q = (query or "").strip()
        if not q:
            raise ValueError("Cross-video comparison requires a non-empty `query`.")
        lim = max(2, min(int(limit), 12))

        with self._connect() as conn:
            total_docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            rows, match_mode = self._query_rows(
                conn,
                q,
                lim=min(lim * 2, 20),
                semantic=semantic,
                query_vector=query_vector,
            )

        # Diversify across distinct authors/videos first, sorted chronologically when comparing evolution
        seen_authors: dict[str, int] = {}
        picked_rows: list[sqlite3.Row] = []
        overflow_rows: list[sqlite3.Row] = []
        for r in rows:
            auth = str(r["author"] or "unknown")
            if seen_authors.get(auth, 0) < 2 and len(picked_rows) < lim:
                seen_authors[auth] = seen_authors.get(auth, 0) + 1
                picked_rows.append(r)
            else:
                overflow_rows.append(r)
        while len(picked_rows) < lim and overflow_rows:
            picked_rows.append(overflow_rows.pop(0))

        entries: list[dict[str, Any]] = []
        authors: list[str] = []
        for r in picked_rows:
            auth = str(r["author"] or "")
            if auth and auth not in authors:
                authors.append(auth)
            base_url = str(r["url"] or "")
            hits = _extract_matching_lines(r["body_text"], q, max_hits=3, max_chars=150)
            points = [
                {
                    "time": h["time"],
                    "jump_url": _jump_url_with_time(base_url, h["time"]),
                    "snippet": h["snippet"],
                }
                for h in hits
            ]
            entries.append(
                {
                    "doc_id": r["doc_id"],
                    "kind": r["kind"],
                    "title": r["title"],
                    "author": auth,
                    "pubdate": r["pubdate"],
                    "duration": r["duration"],
                    "url": base_url,
                    "tags": self._split_tags(r["tags"]),
                    "points": points,
                }
            )

        return {
            "source": "vault_compare",
            "query": q,
            "match_mode": match_mode,
            "total_indexed": total_docs,
            "matched_videos": len(entries),
            "distinct_authors": len(authors),
            "authors": authors,
            "entries": entries,
        }

    def browse(
        self,
        *,
        kind: str | None = None,
        author: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """Return filtered vault documents plus kind/author facet counts for the Second Brain board."""
        res = self.search(None, limit=limit, kind=kind, author=author)
        with self._connect() as conn:
            kind_rows = conn.execute(
                "SELECT kind, COUNT(*) AS cnt FROM documents GROUP BY kind ORDER BY cnt DESC"
            ).fetchall()
            author_rows = conn.execute(
                "SELECT author, COUNT(*) AS cnt FROM documents WHERE author != '' "
                "GROUP BY author ORDER BY cnt DESC LIMIT 12"
            ).fetchall()
        res["facets"] = {
            "kinds": {str(r["kind"]): int(r["cnt"]) for r in kind_rows},
            "authors": [{"name": str(r["author"]), "count": int(r["cnt"])} for r in author_rows],
        }
        return res

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            vec_count = int(conn.execute("SELECT COUNT(*) FROM doc_vectors").fetchone()[0])
        size_kb = round(self.db_path.stat().st_size / 1024.0, 1) if self.db_path.is_file() else 0.0
        return {
            "enabled": is_vault_enabled(),
            "documents": total,
            "vectors": vec_count,
            "size_kb": size_kb,
            "path": str(self.db_path),
        }

    def clear(self) -> dict[str, Any]:
        with self._connect() as conn:
            before = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            conn.execute("DELETE FROM documents")
            conn.execute("DELETE FROM documents_fts")
            conn.execute("DELETE FROM doc_vectors")
        return {"cleared": True, "removed_documents": before}

    def export_archive(
        self,
        dest: Path,
        *,
        fmt: str = "auto",
        asr_cache_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Export vault documents, vectors, and permanent ASR transcripts (strictly zero credentials)."""
        import datetime
        import zipfile

        norm_fmt = (fmt or "auto").strip().lower()
        if norm_fmt == "auto":
            suf = dest.suffix.lower()
            if suf == ".zip":
                norm_fmt = "zip"
            elif suf == ".json":
                norm_fmt = "json"
            else:
                norm_fmt = "md" if not suf else "zip"
        if norm_fmt not in ("zip", "json", "md"):
            raise ValueError(f"Unsupported vault export format: {fmt!r}. Use 'zip', 'json', or 'md'.")

        with self._connect() as conn:
            doc_rows = conn.execute(
                "SELECT doc_id, kind, title, author, url, pubdate, duration, tags, body_text, updated_at "
                "FROM documents ORDER BY updated_at DESC"
            ).fetchall()
            vec_rows = conn.execute(
                "SELECT doc_id, model, dim, vec_json, updated_at FROM doc_vectors ORDER BY updated_at DESC"
            ).fetchall()

        docs = [dict(r) for r in doc_rows]
        vecs = [dict(r) for r in vec_rows]
        asr_map: dict[str, dict[str, Any]] = {}
        if asr_cache_dir and asr_cache_dir.is_dir():
            for p in sorted(asr_cache_dir.glob("*.json")):
                if p.name in _FORBIDDEN_ARCHIVE_NAMES or not _SAFE_ASR_NAME_RE.match(p.name):
                    continue
                try:
                    payload = json.loads(p.read_text(encoding="utf-8"))
                    if isinstance(payload, dict) and isinstance(payload.get("cues"), list):
                        asr_map[p.name] = payload
                except Exception:
                    continue

        exported_at = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        manifest = {
            "schema": "agy-bili-vault-v1",
            "exported_at": exported_at,
            "credentials_included": False,
            "document_count": len(docs),
            "vector_count": len(vecs),
            "asr_cache_count": len(asr_map),
        }

        if norm_fmt == "md":
            out_dir = dest.with_suffix("") if dest.suffix.lower() in (".md", ".zip", ".json") else dest
            out_dir.mkdir(parents=True, exist_ok=True)
            index_lines = [
                "---",
                'title: "AGY Bili 本地第二大脑知识库归档"',
                f"exported_at: {exported_at}",
                f"documents: {len(docs)}",
                f"asr_transcripts: {len(asr_map)}",
                "---",
                "",
                "# AGY Bili 第二大脑知识库总索引",
                "",
                f"- **导出时间**：{exported_at} · **收录总数**：{len(docs)}篇 · **永久ASR转写稿**：{len(asr_map)}条（零登录凭证，安全可同步）",
                "",
                "| 序号 | 类型 | 标题 | UP主/作者 | 时长 | 笔记链接 |",
                "| :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
            total_bytes = 0
            for idx, d in enumerate(docs, start=1):
                slug = _SAFE_SLUG_RE.sub("_", str(d["title"] or d["doc_id"])).strip("_")[:42] or f"doc_{idx}"
                fname = f"{idx:03d}_{slug}.md"
                t_esc = str(d["title"] or "").replace('"', "'")
                tags_list = self._split_tags(d.get("tags"))
                note_lines = [
                    "---",
                    f'title: "{t_esc}"',
                    f"doc_id: {d['doc_id']}",
                    f"kind: {d['kind']}",
                    f'author: "{str(d["author"] or "").replace(chr(34), chr(39))}"',
                    f"pubdate: {d['pubdate']}",
                    f"duration: {d['duration']}",
                    f"url: {d['url']}",
                    f"tags: [{', '.join(tags_list)}]",
                    "---",
                    "",
                    f"# {d['title']}",
                    "",
                    f"- **来源类型**：`{d['kind']}` · **作者**：{d['author'] or '未知'} · **时长**：{d['duration'] or '-'}",
                    f"- **原链接**：{d['url']}",
                    "",
                    "## 索引正文与时间轴",
                    "",
                    str(d.get("body_text") or "（无正文）"),
                    "",
                ]
                f_path = out_dir / fname
                f_path.write_text("\n".join(note_lines), encoding="utf-8")
                total_bytes += f_path.stat().st_size
                index_lines.append(
                    f"| {idx:03d} | {d['kind']} | {str(d['title']).replace('|', '/')} | "
                    f"{str(d['author'] or '-').replace('|', '/')} | {d['duration'] or '-'} | [[{fname[:-3]}]] |"
                )
            index_lines.append("")
            idx_path = out_dir / "00_知识库总索引.md"
            idx_path.write_text("\n".join(index_lines), encoding="utf-8")
            total_bytes += idx_path.stat().st_size
            return {
                "ok": True,
                "format": "md",
                "path": str(out_dir),
                "index_file": str(idx_path),
                "documents": len(docs),
                "vectors": len(vecs),
                "asr_files": len(asr_map),
                "bytes": total_bytes,
            }

        out_file = dest if dest.suffix.lower() == f".{norm_fmt}" else dest.with_suffix(f".{norm_fmt}")
        out_file.parent.mkdir(parents=True, exist_ok=True)

        if norm_fmt == "json":
            bundle_json = json.dumps(
                {
                    "manifest": manifest,
                    "documents": docs,
                    "vectors": vecs,
                    "asr_cache": asr_map,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            )
            out_file.write_text(bundle_json, encoding="utf-8")
        else:
            with zipfile.ZipFile(out_file, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
                docs_jsonl = "\n".join(
                    json.dumps(d, ensure_ascii=False, separators=(",", ":")) for d in docs
                )
                zf.writestr("documents.jsonl", docs_jsonl)
                if vecs:
                    vecs_jsonl = "\n".join(
                        json.dumps(v, ensure_ascii=False, separators=(",", ":")) for v in vecs
                    )
                    zf.writestr("vectors.jsonl", vecs_jsonl)
                for fname, payload in asr_map.items():
                    zf.writestr(
                        f"asr_cache/{fname}",
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    )

        return {
            "ok": True,
            "format": norm_fmt,
            "path": str(out_file),
            "documents": len(docs),
            "vectors": len(vecs),
            "asr_files": len(asr_map),
            "bytes": out_file.stat().st_size,
        }

    def import_archive(
        self,
        src: Path,
        *,
        asr_cache_dir: Path | None = None,
    ) -> dict[str, Any]:
        """Idempotently merge a `.zip` or `.json` portable vault archive (rejects ZipSlip & credential files)."""
        import zipfile

        if not src.is_file():
            raise FileNotFoundError(f"Vault archive not found: {src}")

        docs: list[dict[str, Any]] = []
        vecs: list[dict[str, Any]] = []
        asr_map: dict[str, dict[str, Any]] = {}

        if src.suffix.lower() == ".zip" or zipfile.is_zipfile(src):
            with zipfile.ZipFile(src, "r") as zf:
                for member in zf.namelist():
                    norm_m = member.replace("\\", "/")
                    parts = [p for p in norm_m.split("/") if p]
                    if (
                        norm_m.startswith("/")
                        or ".." in parts
                        or any(p in _FORBIDDEN_ARCHIVE_NAMES for p in parts)
                    ):
                        raise ValueError(f"Unsafe or forbidden archive entry rejected: {member!r}")

                if "manifest.json" not in zf.namelist():
                    raise ValueError("Invalid vault archive: missing manifest.json")
                manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                if not str(manifest.get("schema") or "").startswith("agy-bili-vault-"):
                    raise ValueError(f"Unsupported vault archive schema: {manifest.get('schema')!r}")

                if "documents.jsonl" in zf.namelist():
                    for line in zf.read("documents.jsonl").decode("utf-8").splitlines():
                        if line.strip():
                            docs.append(json.loads(line))
                if "vectors.jsonl" in zf.namelist():
                    for line in zf.read("vectors.jsonl").decode("utf-8").splitlines():
                        if line.strip():
                            vecs.append(json.loads(line))
                for member in zf.namelist():
                    norm_m = member.replace("\\", "/")
                    if norm_m.startswith("asr_cache/") and not norm_m.endswith("/"):
                        fname = norm_m.split("/", 1)[1]
                        if "/" in fname or not _SAFE_ASR_NAME_RE.match(fname):
                            raise ValueError(f"Invalid ASR cache filename in archive: {member!r}")
                        asr_map[fname] = json.loads(zf.read(member).decode("utf-8"))
        else:
            raw = json.loads(src.read_text(encoding="utf-8"))
            manifest = raw.get("manifest") or {}
            if not str(manifest.get("schema") or "").startswith("agy-bili-vault-"):
                raise ValueError(f"Unsupported vault JSON schema: {manifest.get('schema')!r}")
            docs = list(raw.get("documents") or [])
            vecs = list(raw.get("vectors") or [])
            for fname, payload in (raw.get("asr_cache") or {}).items():
                if not _SAFE_ASR_NAME_RE.match(str(fname)) or fname in _FORBIDDEN_ARCHIVE_NAMES:
                    raise ValueError(f"Invalid ASR cache key in JSON archive: {fname!r}")
                if isinstance(payload, dict):
                    asr_map[str(fname)] = payload

        imported_docs = 0
        skipped_older = 0
        imported_vecs = 0
        with self._connect() as conn:
            existing_ts = {
                str(r["doc_id"]): float(r["updated_at"] or 0.0)
                for r in conn.execute("SELECT doc_id, updated_at FROM documents").fetchall()
            }
            for d in docs:
                did = str(d.get("doc_id") or "").strip()
                if not did:
                    continue
                inc_ts = float(d.get("updated_at") or time.time())
                if did in existing_ts and existing_ts[did] > inc_ts:
                    skipped_older += 1
                    continue
                title = str(d.get("title") or did)
                author = str(d.get("author") or "")
                tags_str = str(d.get("tags") or "")
                body = str(d.get("body_text") or "")[:120000]
                conn.execute(
                    """
                    INSERT INTO documents(doc_id, kind, title, author, url, pubdate, duration, tags, body_text, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(doc_id) DO UPDATE SET
                        kind=excluded.kind,
                        title=excluded.title,
                        author=excluded.author,
                        url=excluded.url,
                        pubdate=excluded.pubdate,
                        duration=excluded.duration,
                        tags=excluded.tags,
                        body_text=excluded.body_text,
                        updated_at=excluded.updated_at
                    """,
                    (
                        did,
                        str(d.get("kind") or "video"),
                        title,
                        author,
                        str(d.get("url") or ""),
                        str(d.get("pubdate") or ""),
                        str(d.get("duration") or ""),
                        tags_str,
                        body,
                        inc_ts,
                    ),
                )
                conn.execute("DELETE FROM documents_fts WHERE doc_id = ?", (did,))
                conn.execute(
                    "INSERT INTO documents_fts(doc_id, title_tok, author_tok, body_tok) VALUES (?, ?, ?, ?)",
                    (
                        did,
                        _build_search_tokens(f"{title} {tags_str.replace(',', ' ')}"),
                        _build_search_tokens(author),
                        _build_search_tokens(body),
                    ),
                )
                existing_ts[did] = inc_ts
                imported_docs += 1

            for v in vecs:
                did = str(v.get("doc_id") or "").strip()
                vec_json = str(v.get("vec_json") or "").strip()
                if not did or not vec_json:
                    continue
                conn.execute(
                    """
                    INSERT INTO doc_vectors(doc_id, model, dim, vec_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(doc_id) DO UPDATE SET
                        model=excluded.model,
                        dim=excluded.dim,
                        vec_json=excluded.vec_json,
                        updated_at=excluded.updated_at
                    """,
                    (
                        did,
                        str(v.get("model") or "local"),
                        int(v.get("dim") or 0),
                        vec_json,
                        float(v.get("updated_at") or time.time()),
                    ),
                )
                imported_vecs += 1

            total_after = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])

        imported_asr = 0
        if asr_cache_dir and asr_map:
            asr_cache_dir.mkdir(parents=True, exist_ok=True)
            for fname, payload in asr_map.items():
                target_p = asr_cache_dir / fname
                inc_saved = float(payload.get("saved_at") or 0.0)
                if target_p.is_file():
                    try:
                        cur = json.loads(target_p.read_text(encoding="utf-8"))
                        if float(cur.get("saved_at") or 0.0) > inc_saved:
                            continue
                    except Exception:
                        pass
                target_p.write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                imported_asr += 1

        return {
            "ok": True,
            "imported_documents": imported_docs,
            "skipped_older": skipped_older,
            "imported_vectors": imported_vecs,
            "imported_asr_files": imported_asr,
            "total_indexed": total_after,
        }
