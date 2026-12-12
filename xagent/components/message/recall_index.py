"""Disposable FTS5 cache. Store hashed terms, always reload live source rows."""
from contextlib import closing
from hashlib import blake2b
import re
import sqlite3
import time

from ...schemas import Message
from ...core.context.sharing import eligible


def token(word):
    return blake2b(word.casefold().encode(), digest_size=12).hexdigest()


def words(text):
    for part in re.findall(r"[a-zA-Z0-9._-]+|[一-鿿]+", text[:8192]):
        if part[0] >= "一":
            for i in range(len(part) - 1):
                yield part[i:i+2]
        else:
            yield part


def backfill(source, cache, deadline):
    cache.execute("CREATE VIRTUAL TABLE IF NOT EXISTS evidence USING fts5(audience, terms)")
    cache.execute("CREATE TABLE IF NOT EXISTS progress(id INTEGER PRIMARY KEY, cursor INTEGER)")
    cache.execute("INSERT OR IGNORE INTO progress VALUES(1,0)")
    cursor = cache.execute("SELECT cursor FROM progress WHERE id=1").fetchone()[0]
    rows = source.execute("SELECT id,message_json FROM messages WHERE id>? ORDER BY id LIMIT 256",
                          (cursor,))
    for row in rows:
        if time.monotonic() >= deadline:
            break
        cursor = row["id"]
        try:
            msg = Message.model_validate_json(row["message_json"])
        except ValueError:
            continue
        if not eligible(msg):
            continue
        audience = token(msg.channel + "\0" + msg.sender_id)
        terms = " ".join(sorted({token(t) for t in words(msg.content or "")}))
        cache.execute("INSERT OR REPLACE INTO evidence(rowid,audience,terms) VALUES(?,?,?)",
                      (cursor, audience, terms))
    cache.execute("UPDATE progress SET cursor=? WHERE id=1", (cursor,))


def lookup(source, path, current, terms, deadline):
    keys = {token(word) for term in terms for word in words(term)}
    if not keys:
        return []
    with closing(sqlite3.connect(path, timeout=.02)) as cache:
        cache.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
        with cache:
            backfill(source, cache, min(deadline, time.monotonic() + .045))
        audience = token(current.channel + "\0" + current.sender_id)
        match = "audience:" + audience + " AND terms:(" + " OR ".join(sorted(keys)) + ")"
        ids = [row[0] for row in cache.execute(
            "SELECT rowid FROM evidence WHERE evidence MATCH ? ORDER BY rowid DESC LIMIT 80", (match,))]
    if not ids:
        return []
    marks = ",".join("?" for _ in ids)
    return source.execute(f"SELECT id,message_json FROM messages WHERE id IN ({marks})", ids).fetchall()


def rebuild(database):
    """Offline maintenance for large histories. Replace only a completed cache."""
    import tempfile
    from pathlib import Path

    source_path = Path(database).resolve(strict=True)
    target = source_path.with_name(source_path.name + ".recall.db")
    with tempfile.TemporaryDirectory(dir=source_path.parent) as tmp:
        path = Path(tmp) / "index.db"
        with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source, \
                closing(sqlite3.connect(path)) as cache:
            source.row_factory = sqlite3.Row
            source.execute("BEGIN")
            end = source.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]
            while True:
                with cache:
                    backfill(source, cache, float("inf"))
                if cache.execute("SELECT cursor FROM progress WHERE id=1").fetchone()[0] >= end:
                    break
        path.replace(target)
    return end


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Offline rebuild with the Agent stopped")
    parser.add_argument("messages_database")
    print("Indexed through cursor", rebuild(parser.parse_args().messages_database))
