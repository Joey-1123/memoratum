# Concurrent startup migration regression

This measures database initialization, not HTTP readiness or general production
readiness. It uses two real spawned Python processes against each fresh local
SQLite file. The processes wait at a barrier immediately before calling the
public `memoratum.db.connect()`; no database methods, migration results or SQL
errors are mocked. Each successful process checks the complete ordered version
set and that foreign-key enforcement is on.

## Measured result

Python 3.13.3, SQLite 3.53.0, 20 fresh-file trials with two processes per trial:

| Source | Trials with any failed startup | Successful processes |
| --- | ---: | ---: |
| Original `78148a62e13c91ba3454a267d03e85024b4ce36b` | 20 / 20 | 20 / 40 |
| Revised migration runner and bounded WAL setup | 0 / 20 | 40 / 40 |

The original run reported `OperationalError: database is locked`. Separate
controlled two-connection regressions also reproduce the original duplicate
migration stamp and repeated DML: both connections observe version zero before
a barrier releases them into the real migration runner. The revised runner
checks again only after acquiring the write lock, so the migration has one
commit and one side effect.

The revised `src/memoratum/db.py` SHA-256 for this measurement is
`27574352e2d44b98fd7beca616d58d9df07ee9505c643e3274a8aa3c467cac57`.
This is a local regression observation, not a guarantee over every filesystem,
SQLite build, contention pattern or deployment topology.

## Reproduce

From the checkout, using its locked development environment:

```sh
uv run python scripts/check_migration_concurrency.py --runs 20 --workers 2
uv run pytest tests/test_migration_concurrency.py tests/test_migrations.py -q --no-cov
```

The measurement command creates and removes its own temporary databases; it
accepts no existing database path. It prints a JSON record with the runtime,
SQLite version, measured module hash and every process result, and exits
nonzero when any startup fails. For a baseline comparison, point `PYTHONPATH`
at `src/` from an export of the original revision while running the same script.
The output's module path and hash identify which implementation was measured.

The focused tests additionally cover real WAL write-lock contention and bounded
exhaustion, immediate propagation of a read-only SQLite error, transactional
foreign-key rebuild rollback, a newer schema committed while an older startup
waits, and trigger bodies or string literals containing semicolons. The normal
15-second busy timeout is restored after the separate WAL-transition budget.
