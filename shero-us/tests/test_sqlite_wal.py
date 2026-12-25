"""The SQLite files run in WAL, so a reader never blocks a writer (the POS's
toggles got "database is locked" 500s in the old rollback journal)."""

from __future__ import annotations

import sqlite3

from sqlalchemy import text

from app.db.session import _make_engine


async def test_a_sqlite_file_is_switched_to_wal(tmp_path):
    path = tmp_path / "shop.db"
    engine = _make_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    async with engine.connect() as conn:
        assert (await conn.execute(text("PRAGMA journal_mode"))).scalar() == "wal"
        assert (await conn.execute(text("PRAGMA synchronous"))).scalar() == 1  # NORMAL
    await engine.dispose()
    # Kept in the file itself, for any later connection too.
    with sqlite3.connect(path) as plain:
        assert plain.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


async def test_a_reader_does_not_block_a_writer(tmp_path):
    path = tmp_path / "shop.db"
    engine = _make_engine(f"sqlite+aiosqlite:///{path.as_posix()}")
    async with engine.begin() as conn:
        await conn.execute(text("CREATE TABLE t (n INTEGER)"))
    async with engine.connect() as reader, engine.connect() as writer:
        await reader.execute(text("BEGIN"))
        await reader.execute(text("SELECT * FROM t"))
        await writer.execute(text("INSERT INTO t VALUES (1)"))
        await writer.commit()  # would wait on the reader in the rollback journal
        await reader.rollback()
    await engine.dispose()
