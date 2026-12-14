"""Real SQLite connections must serialize migrations after a stale startup read."""

import contextlib
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event

import pytest

from memoratum import db


@contextlib.contextmanager
def migration_database(path, *, timeout=5):
    with contextlib.closing(sqlite3.connect(path, timeout=timeout)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations("
            "version INTEGER PRIMARY KEY, applied_at REAL NOT NULL)"
        )
        yield conn


@pytest.mark.parametrize(
    "sql",
    [
        "CREATE TABLE IF NOT EXISTS race_probe(id INTEGER PRIMARY KEY);",
        (
            "CREATE TABLE IF NOT EXISTS race_probe(id INTEGER PRIMARY KEY);"
            "INSERT INTO race_probe VALUES(1);"
        ),
        (
            "PRAGMA foreign_keys=OFF;"
            "CREATE TABLE IF NOT EXISTS race_probe(id INTEGER PRIMARY KEY);"
            "INSERT INTO race_probe VALUES(1);PRAGMA foreign_keys=ON;"
        ),
    ],
    ids=["version-stamp", "data-side-effect", "foreign-key-migration"],
)
def test_stale_startup_connections_apply_a_migration_once(tmp_path, sql):
    path = tmp_path / "race.db"
    with migration_database(path):
        pass
    ready = Barrier(2)

    def migrate():
        with migration_database(path) as conn:
            observed = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations")
            assert observed.fetchone()[0] == 0
            ready.wait(timeout=5)
            db._apply_migration(conn, 1, sql)
            assert not conn.in_transaction
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(migrate) for _ in range(2)]
        for future in futures:
            future.result(timeout=10)
    with migration_database(path) as conn:
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == [(1,)]
        count = conn.execute("SELECT COUNT(*) FROM race_probe").fetchone()[0]
        assert count == (0 if "INSERT" not in sql else 1)


def test_server_and_worker_connections_start_on_a_fresh_file(tmp_path):
    path = str(tmp_path / "fresh.db")
    ready = Barrier(2)

    def start():
        ready.wait(timeout=5)
        with contextlib.closing(db.connect(path)) as conn:
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            return [
                row[0]
                for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")
            ]

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(start) for _ in range(2)]
        versions = [future.result(timeout=20) for future in futures]
    assert versions == [list(range(1, len(db._MIGRATIONS) + 1))] * 2


def test_foreign_key_migration_failure_rolls_back_and_restores_enforcement(tmp_path):
    with migration_database(tmp_path / "rollback.db") as conn:
        sql = (
            "PRAGMA foreign_keys=OFF;"
            "CREATE TABLE rollback_probe(id INTEGER PRIMARY KEY);"
            "CREATE TABLE rollback_probe(id INTEGER PRIMARY KEY);"
            "PRAGMA foreign_keys=ON;"
        )
        with pytest.raises(sqlite3.OperationalError, match="already exists"):
            db._apply_migration(conn, 1, sql)
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert not conn.in_transaction
        assert conn.execute("SELECT version FROM schema_migrations").fetchall() == []
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name='rollback_probe'").fetchone()
            is None
        )


@pytest.mark.parametrize("foreign_keys", [0, 1])
def test_lock_timeout_preserves_foreign_key_state(tmp_path, foreign_keys):
    path = tmp_path / "locked.db"
    with migration_database(path) as writer, migration_database(path, timeout=0.01) as waiter:
        waiter.execute(f"PRAGMA foreign_keys={foreign_keys}")
        writer.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                db._apply_migration(waiter, 1, "PRAGMA foreign_keys=OFF;CREATE TABLE probe(id);")
            assert waiter.execute("PRAGMA foreign_keys").fetchone()[0] == foreign_keys
            assert not waiter.in_transaction
        finally:
            writer.rollback()


def test_waiting_old_connection_refuses_a_newer_schema(tmp_path):
    path = tmp_path / "newer.db"
    attempting_transaction = Event()
    with migration_database(path) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO schema_migrations VALUES (?, 0)", (len(db._MIGRATIONS) + 1,))

        def migrate_old_build():
            with migration_database(path) as waiter:
                assert (
                    waiter.execute("SELECT MAX(version) FROM schema_migrations").fetchone()[0]
                    is None
                )
                waiter.set_trace_callback(
                    lambda sql: attempting_transaction.set() if sql.startswith("BEGIN") else None
                )
                with pytest.raises(RuntimeError, match="ahead of"):
                    db._apply_migration(waiter, 1, "CREATE TABLE stale_probe(id);")
                assert not waiter.in_transaction

        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(migrate_old_build)
            assert attempting_transaction.wait(timeout=5)
            writer.commit()
            future.result(timeout=10)
        assert (
            writer.execute("SELECT name FROM sqlite_master WHERE name='stale_probe'").fetchone()
            is None
        )


def test_trigger_bodies_and_quoted_semicolons_remain_one_statement(tmp_path):
    with migration_database(tmp_path / "trigger.db") as conn:
        sql = """
        -- A semicolon in a comment; is not a statement boundary.
        CREATE TABLE source(id INTEGER PRIMARY KEY);
        CREATE TABLE audit(label TEXT);
        CREATE TRIGGER source_insert AFTER INSERT ON source BEGIN
          INSERT INTO audit VALUES ('first; value');
          INSERT INTO audit VALUES ('second');
        END;
        INSERT INTO source VALUES (1);
        -- A final statement need not have a terminating semicolon.
        INSERT INTO audit VALUES ('last; value')
        """
        db._apply_migration(conn, 1, sql)
        assert conn.execute("SELECT label FROM audit").fetchall() == [
            ("first; value",),
            ("second",),
            ("last; value",),
        ]


class ObservedWalConnection(sqlite3.Connection):
    """Observe real SQLite failures without changing their rows or errors."""

    wal_attempts = 0
    release_on_busy = None

    def execute(self, sql, parameters=(), /):
        if sql == "PRAGMA journal_mode=WAL":
            self.wal_attempts += 1
        try:
            return super().execute(sql, parameters)
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY and self.release_on_busy:
                self.release_on_busy.set()
            raise


def test_wal_setup_retries_real_busy_from_a_concurrent_writer(tmp_path):
    path = str(tmp_path / "wal-race.db")
    pending = Event()
    release = Event()

    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE present(id)")

    def first_startup():
        with contextlib.closing(sqlite3.connect(path)) as conn:
            # A RESERVED writer forces an immediate, genuine SQLite BUSY for
            # another connection's WAL transition, before its budget expires.
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT INTO present VALUES (1)")
            pending.set()
            assert release.wait(timeout=5)
            conn.rollback()

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(first_startup)
        assert pending.wait(timeout=5)
        try:
            with contextlib.closing(
                sqlite3.connect(path, timeout=1, factory=ObservedWalConnection)
            ) as conn:
                conn.release_on_busy = release
                db._enable_wal(conn)
                assert conn.wal_attempts >= 2
                assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1000
                assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
                # Finishing setup must let another writer proceed immediately.
                with contextlib.closing(sqlite3.connect(path, timeout=0)) as other:
                    other.execute("BEGIN IMMEDIATE")
                    other.rollback()
        finally:
            release.set()
            first.result(timeout=5)


def test_wal_busy_deadline_is_finite_and_restores_the_configured_timeout(tmp_path):
    path = str(tmp_path / "wal-deadline.db")
    with (
        contextlib.closing(sqlite3.connect(path)) as first,
        contextlib.closing(first.execute("PRAGMA journal_mode=WAL")),
        contextlib.closing(
            sqlite3.connect(path, timeout=0.05, factory=ObservedWalConnection)
        ) as conn,
    ):
        with pytest.raises(sqlite3.OperationalError) as caught:
            db._enable_wal(conn)
        assert caught.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_BUSY
        assert conn.wal_attempts >= 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 50


def test_wal_does_not_retry_readonly_errors(tmp_path):
    path = tmp_path / "readonly.db"
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE present(id)")
    with contextlib.closing(
        sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, factory=ObservedWalConnection)
    ) as conn:
        with pytest.raises(sqlite3.OperationalError) as caught:
            db._enable_wal(conn)
        assert caught.value.sqlite_errorcode & 0xFF == sqlite3.SQLITE_READONLY
        assert conn.wal_attempts == 1
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
