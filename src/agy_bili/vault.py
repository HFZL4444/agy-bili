"""Zero-dependency local SQLite FTS5 knowledge vault (`~/.agy-bili/vault.db`).

Automatically indexes read Bilibili videos, subtitles, multi-part outlines, and dynamics/articles
for millisecond offline recall (`bili_list(source="vault", query="...")`) without re-fetching or
re-feeding entire transcripts into the AI context window.

Disable anytime with `AGY_BILI_VAULT=0`.
"""

from __future__ import annotations

import os
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from agy_bili.url_utils import format_timestamp

_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fff]+")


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
        if _CJK_RE.fullmatch(tok):
            if len(tok) == 1:
                tokens.append(tok)
            else:
                for i in range(len(tok) - 1):
                    tokens.append(tok[i : i + 2])
        else:
            tokens.append(tok.lower())
    return " ".join(tokens)


def _fts_query_from_user_text(query: str) -> str:
    toks = _build_search_tokens(query).split()
    if not toks:
        return ""
    # Deduplicate while preserving order, cap terms to avoid huge FTS expressions
    uniq: list[str] = []
    for t in toks:
        if t not in uniq:
            uniq.append(t)
        if len(uniq) >= 12:
            break
    return " AND ".join(f'"{t}"' for t in uniq)


def _extract_matching_lines(body_text: str, query: str, *, max_hits: int = 3, max_chars: int = 180) -> list[dict[str, str]]:
    """Extract compact snippets matching `query`, prioritizing timestamped subtitle cues."""
    q = query.strip()
    if not q or not body_text:
        return []
    q_low = q.lower()
    terms = [t for t in q_low.split() if t]
    timed_hits: list[dict[str, str]] = []
    plain_hits: list[dict[str, str]] = []
    for line in body_text.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if q_low in low or (len(terms) > 1 and all(t in low for t in terms)):
            ts = ""
            snippet = s
            if s.startswith("[") and "]" in s[:12]:
                close = s.index("]")
                ts = s[1:close]
                snippet = s[close + 1 :].strip()
            if len(snippet) > max_chars:
                snippet = snippet[:max_chars] + "..."
            entry = {"time": ts, "snippet": snippet}
            if ts and ":" in ts:
                timed_hits.append(entry)
                if len(timed_hits) >= max_hits:
                    break
            elif len(plain_hits) < max_hits:
                plain_hits.append(entry)
    return (timed_hits + plain_hits)[:max_hits]


class KnowledgeVault:
    """Local SQLite FTS5 store for read Bilibili videos, dynamics, articles, and series."""

    def __init__(self, data_dir: Path) -> None:
        self.db_path = data_dir / "vault.db"
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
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
                """
            )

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
        body_text: str = "",
    ) -> None:
        if not is_vault_enabled() or not doc_id:
            return
        now = time.time()
        title_tok = _build_search_tokens(title)
        author_tok = _build_search_tokens(author)
        body_tok = _build_search_tokens(body_text[:120000])
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO documents(doc_id, kind, title, author, url, pubdate, duration, body_text, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(doc_id) DO UPDATE SET
                    kind=excluded.kind,
                    title=excluded.title,
                    author=excluded.author,
                    url=excluded.url,
                    pubdate=excluded.pubdate,
                    duration=excluded.duration,
                    body_text=excluded.body_text,
                    updated_at=excluded.updated_at
                """,
                (doc_id, kind, title, author, url, pubdate, duration, body_text[:120000], now),
            )
            conn.execute("DELETE FROM documents_fts WHERE doc_id = ?", (doc_id,))
            conn.execute(
                "INSERT INTO documents_fts(doc_id, title_tok, author_tok, body_tok) VALUES (?, ?, ?, ?)",
                (doc_id, title_tok, author_tok, body_tok),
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
                body_text=f"[收藏夹:{folder_title}] {item.get('title', '')} {item.get('uploader', '')}",
            )
            count += 1
        return count

    def search(self, query: str | None = None, *, limit: int = 8) -> dict[str, Any]:
        """Search local vault with FTS5 BM25 (returns compact Top-K hits only, never full dumps)."""
        lim = max(1, min(int(limit), 20))
        q = (query or "").strip()

        with self._connect() as conn:
            total_docs = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            if not q:
                rows = conn.execute(
                    "SELECT doc_id, kind, title, author, url, pubdate, duration, updated_at "
                    "FROM documents ORDER BY updated_at DESC LIMIT ?",
                    (lim,),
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
                        }
                        for r in rows
                    ],
                }

            fts_q = _fts_query_from_user_text(q)
            rows = []
            if fts_q:
                try:
                    rows = conn.execute(
                        """
                        SELECT d.doc_id, d.kind, d.title, d.author, d.url, d.pubdate, d.duration, d.body_text
                        FROM documents_fts f
                        JOIN documents d ON d.doc_id = f.doc_id
                        WHERE documents_fts MATCH ?
                        ORDER BY bm25(documents_fts, 4.0, 2.0, 1.0)
                        LIMIT ?
                        """,
                        (fts_q, lim),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = []

            # Substring fallback if FTS query returned nothing (e.g. partial token / symbols)
            if not rows:
                like = f"%{q}%"
                rows = conn.execute(
                    """
                    SELECT doc_id, kind, title, author, url, pubdate, duration, body_text
                    FROM documents
                    WHERE title LIKE ? OR author LIKE ? OR body_text LIKE ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (like, like, like, lim),
                ).fetchall()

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
                        "duration": r["duration"],
                        "hits": hits,
                    }
                )

            return {
                "source": "vault",
                "query": q,
                "total_indexed": total_docs,
                "returned_count": len(results),
                "results": results,
            }

    def stats(self) -> dict[str, Any]:
        with self._connect() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
        size_kb = round(self.db_path.stat().st_size / 1024.0, 1) if self.db_path.is_file() else 0.0
        return {
            "enabled": is_vault_enabled(),
            "documents": total,
            "size_kb": size_kb,
            "path": str(self.db_path),
        }

    def clear(self) -> dict[str, Any]:
        with self._connect() as conn:
            before = int(conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0])
            conn.execute("DELETE FROM documents")
            conn.execute("DELETE FROM documents_fts")
        return {"cleared": True, "removed_documents": before}
