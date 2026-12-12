"""Disposable FTS5 cache. Store hashed terms, always reload live source rows."""
from contextlib import closing
from hashlib import blake2b
import re
import sqlite3
import time
import unicodedata

from ...schemas import Message
from ...core.context.sharing import eligible


def token(word):
    return blake2b(word.casefold().encode(), digest_size=12).hexdigest()


# Split on script boundaries before parsing identifiers.
HAN = r"[㐀-䶿一-鿿𠀀-𪛟]+"
IDENT = r"[^\W_]+(?:[._-][^\W_]+)*"
STOP = frozenset("a an the is are was were i me my you your do did what how when where why which in of on to for and it that this please remember 之前 现在 什么 怎么 哪里 还记 记得 那个 的是".split())


def words(text):
    for part in re.split(f"({HAN})", unicodedata.normalize("NFKC", text[:8192]).casefold()):
        if re.fullmatch(HAN, part):
            for i in range(len(part) - 1):
                yield part[i:i+2]
        else:
            for word in re.findall(IDENT, part):
                yield word
                if re.search(r"[._-]", word):
                    yield from re.split(r"[._-]", word)


def keywords(terms):
    return tuple(dict.fromkeys(w for term in terms for w in words(term) if w not in STOP))[:32]


def key(msg, word):
    namespace = msg.metadata.get("event_namespace")
    return token(f"{msg.channel!r}/{msg.sender_id!r}/{namespace!r}/{word}")


def exact_key(msg, text):
    # Separate namespace from keyword searches. Live text is checked on every hit.
    return key(msg, "full-message:" + text.strip())


def exact_ids(path, peers, texts, deadline):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.005)) as cache:
        cache.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
        if cache.execute("PRAGMA user_version").fetchone()[0] != 3:
            return []
        terms = " OR ".join(exact_key(peer, text) for peer in peers for text in texts)
        return [row[0] for row in cache.execute(
            "SELECT rowid FROM evidence WHERE evidence MATCH ? AND stamp < ? LIMIT 128",
            (terms, peers[0].timestamp))]


def backfill(source, cache):
    if cache.execute("PRAGMA user_version").fetchone()[0] != 3:
        cache.execute("DROP TABLE IF EXISTS evidence")
        cache.execute("DROP TABLE IF EXISTS progress")
        cache.execute("CREATE VIRTUAL TABLE evidence USING fts5(terms, stamp UNINDEXED)")
        cache.execute("CREATE TABLE progress(id INTEGER PRIMARY KEY, cursor INTEGER)")
        cache.execute("PRAGMA user_version=3")
    cache.execute("INSERT OR IGNORE INTO progress VALUES(1,0)")
    cursor = cache.execute("SELECT cursor FROM progress WHERE id=1").fetchone()[0]
    rows = source.execute("SELECT id,message_json FROM messages WHERE id>? ORDER BY id LIMIT 512",
                          (cursor,)).fetchall()
    batch = []
    for row in rows:
        cursor = row["id"]
        try:
            msg = Message.model_validate_json(row["message_json"])
        except ValueError:
            continue
        if eligible(msg):
            terms = " ".join(key(msg, w) for w in set(words(msg.content or "")))
            if msg.content and len(msg.content) <= 8192:
                terms += " " + exact_key(msg, msg.content)
            batch.append((cursor, terms, msg.timestamp))
    cache.executemany("INSERT INTO evidence(rowid,terms,stamp) VALUES(?,?,?)", batch)
    cache.execute("UPDATE progress SET cursor=? WHERE id=1", (cursor,))
    return len(rows) == 512


def lookup(source, path, current, terms, deadline, lower, upper, limit, excluded):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=.005)) as cache:
        cache.set_progress_handler(lambda: int(time.monotonic() > deadline), 500)
        match = " OR ".join(key(current, t) for t in terms)
        skip = ",".join("?" for _ in excluded)
        ids = [row[0] for row in cache.execute(f"""
            SELECT rowid FROM evidence WHERE evidence MATCH ?
            AND stamp >= ? AND stamp < ? AND stamp <= ? AND rowid NOT IN ({skip})
            ORDER BY rank, stamp DESC, rowid DESC LIMIT ?
        """, (match, lower, upper, current.timestamp, *excluded, limit))]
        cursor = cache.execute("SELECT cursor FROM progress WHERE id=1").fetchone()
    marks = ",".join("?" for _ in ids)
    rows = source.execute(f"SELECT id,message_json FROM messages WHERE id IN ({marks})", ids)
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in ids if i in by_id], cursor[0] if cursor else 0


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
                    backfill(source, cache)
                if cache.execute("SELECT cursor FROM progress WHERE id=1").fetchone()[0] >= end:
                    break
        path.replace(target)
    return end


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Offline rebuild with the Agent stopped")
    parser.add_argument("messages_database")
    print("Indexed through cursor", rebuild(parser.parse_args().messages_database))
