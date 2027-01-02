# backend/app/utils/database.py

import asyncio
import shutil
import sqlite3
import threading
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Dict, Optional, Any, Tuple
from tenacity import (
    retry,
    wait_exponential,
    stop_after_attempt,
    retry_if_exception_type,
    RetryError,
)
from contextlib import asynccontextmanager, contextmanager

from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import NullPool
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
# Removed pymongo top-level imports
from app.models.alerts import Alert  # Import the Alert model
from app.models.base import Base
# Import ORM models so their tables register on Base.metadata; create_all in
# _initialize_sqlite_database creates the ones the raw schema doesn't cover.
from app.models.analytics import PredictionLogModel  # noqa: F401
from app.models.user_profile import UserProfileModel  # noqa: F401
from app.models.route_history import RouteHistoryModel  # noqa: F401
from app.models.proactive_suggestion_feedback_log import ProactiveSuggestionFeedbackLog  # noqa: F401
import json  # Import json for serializing details
import math


# Attempt to import TrafficMonitor from where it's planned to be

from app.utils.config import ConfigError

logger = logging.getLogger(__name__)


def _parse_json_extra(raw: Any) -> Optional[Dict[str, Any]]:
    """Parse a feed_metrics `extra` column (JSON TEXT) back to a dict."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (str, bytes)) and raw:
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else None
        except (ValueError, TypeError):
            return None


# sqlite3.DatabaseError messages meaning the FILE itself is corrupt (as opposed
# to e.g. "no such table"). Mid-run corruption self-heals on these.
_CORRUPT_HINTS = ("not a database", "malformed", "disk image is corrupt")


def _is_corruption_error(exc: Optional[BaseException]) -> bool:
    # None (no caller error -- e.g. the empty-DB self-heal path) is not a
    # corruption error; widening the type keeps the definitive-signature
    # check total without a call-site guard.
    return exc is not None and isinstance(exc, sqlite3.DatabaseError) and any(
        h in str(exc).lower() for h in _CORRUPT_HINTS
    )


# Cross-process schema-DDL lock (Redis SET NX). Every DatabaseManager process
# (main, DB writer, each inference worker, the prune thread) used to run
# CREATE TABLE / ALTER concurrently on the same file -- that race corrupted
# vehicle.db ~30s into the Nov-12 Kaggle run. The first constructor to grab
# the lock owns all DDL; the rest skip it.
_SCHEMA_LOCK_KEY = "r1:sqlite_schema_init_lock"
_SCHEMA_LOCK_TTL = 120

# A valid SQLite file with ZERO tables is the residue of a failed mid-run
# recovery (quarantine moved the corrupt file aside, then CREATE hit a
# transient mount error and left an empty file). quick_check says "ok", so
# nothing downstream notices and every write fails with "no such table" for
# the rest of the run (Dec-15: 29 minutes of exactly that). The probe treats
# this as a broken state and re-inits it -- but only once the file is older
# than this, so a genuinely fresh boot (schema lock owner mid-init) is never
# quarantined out from under the lock owner.
_EMPTY_DB_SELF_HEAL_MIN_AGE = 60.0

# Register SQLite adapters for numpy types to prevent them from being stored as blobs
def _register_sqlite_adapters():
    try:
        import numpy as np
        def adapt_numpy_float32(np_float32): return float(np_float32)
        def adapt_numpy_float64(np_float64): return float(np_float64)
        def adapt_numpy_int32(np_int32): return int(np_int32)
        def adapt_numpy_int64(np_int64): return int(np_int64)

        sqlite3.register_adapter(np.float32, adapt_numpy_float32)
        sqlite3.register_adapter(np.float64, adapt_numpy_float64)
        sqlite3.register_adapter(np.int32, adapt_numpy_int32)
        sqlite3.register_adapter(np.int64, adapt_numpy_int64)
        logger.debug("Registered SQLite adapters for numpy types.")
    except ImportError:
        pass

_register_sqlite_adapters()

class DatabaseError(Exception):
    """Custom exception for database operation errors."""

    pass


# --- DatabaseManager (Merged and Corrected) ---
class DatabaseManager:
    def __init__(self, config: Dict):
        self.sqlite_db_path: Optional[Path] = None
        self.timescale_url: Optional[str] = None
        self.mongo_uri: Optional[str] = None
        self.mongo_db_name: Optional[str] = None
        self.raw_traffic_collection_name: str = (
            "raw_traffic_data"  # Default, can be from config
        )
        self.mongo_client: Any = None
        self.mongo_db: Any = None
        self.async_engine = None  # Corrected attribute name
        self.async_session_factory = None  # Corrected attribute name
        self.timescale_engine = None
        self.timescale_session_factory = None

        # Initialize database connections
        self._init_from_config(config)
        self.lock = threading.Lock()
        # Journal mode is decided once per process (see _detect_journal_mode).
        # _journal_forced latches the WAL->DELETE header flip so that a mount
        # which keeps failing AFTER the flip triggers corruption recovery
        # instead of retrying forever.
        self._journal_mode: Optional[str] = None
        self._journal_forced = False
        self._last_quick_check = 0.0
        # Planning-tier rollup bucket (seconds) for prune-time aggregation;
        # declared on DatabaseConfig so it survives pydantic validation.
        self.rollup_bucket_seconds = int(
            (config.get("database", {}) or {}).get("rollup_bucket_seconds", 900)
            or 900
        )
        # NOTE: database.rotation_interval_minutes is NOT stored here -- the
        # database writer process reads it from the config dict directly
        # (database_writer.py). A self.rotation_interval_minutes attribute
        # lived here with zero readers (grep-verified 2027-01-02) and was
        # removed; do not re-add it.

        # Initialize databases
        if self.sqlite_db_path:
            self._initialize_sqlite_database()

        if self.timescale_url:
            self._initialize_timescale_database()

        if self.mongo_uri and self.mongo_db_name:
            self._initialize_mongodb()

        # Async SQLAlchemy setup (only if sqlite_db_path is valid)
        if self.sqlite_db_path:
            self._configure_sqlite_async_engine(Path(self.sqlite_db_path))
        else:
            logger.warning(
                "SQLite path not configured. Async SQLAlchemy engine not created."
            )

    @staticmethod
    def _sync_mode_for_journal(mode: str) -> str:
        """Choose crash-safe PRAGMA synchronous for the active journal mode.

        In WAL mode NORMAL is safe against corruption (only risking the last
        commit on power loss). In rollback-journal (DELETE) mode, NORMAL is NOT
        crash-safe on write reordering / transient I/O errors (e.g. /kaggle
        overlayfs); FULL ensures the rollback journal is synced before DB pages
        are modified.
        """
        return "NORMAL" if (mode or "").lower() == "wal" else "FULL"

    def _configure_sqlite_async_engine(self, path: Path) -> None:
        """Create/recreate the async SQLAlchemy engine with matching pragmas.

        Without a connect listener, aiosqlite connections bypass
        _get_sqlite_connection()'s journal_mode, busy_timeout, and synchronous
        settings and use SQLite defaults (5s timeout, uncoordinated journal
        mode).

        NullPool: every checkout opens a fresh connection at the CURRENT path
        inode. A pooled connection created before a mid-run DB rotation /
        corruption-recovery swap would otherwise keep writing into the stale
        (orphaned) inode -- silent data loss that never errors. Connection
        setup on file SQLite is cheap and async writes are batched, so the
        per-checkout cost is negligible next to the correctness win.
        """
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{path}",
            connect_args={"timeout": 10.0},
            poolclass=NullPool,
        )
        db_mgr = self

        @event.listens_for(engine.sync_engine, "connect")
        def _on_sqlite_connect(dbapi_conn, _connection_record):
            mode = db_mgr._journal_mode or db_mgr._detect_journal_mode(path)
            sync_mode = db_mgr._sync_mode_for_journal(mode)
            cur = dbapi_conn.cursor()
            try:
                cur.execute(f"PRAGMA journal_mode={mode};")
            except Exception:
                if (mode or "").lower() == "wal":
                    try:
                        cur.execute("PRAGMA journal_mode=DELETE;")
                        sync_mode = "FULL"
                    except Exception:
                        pass
            try:
                cur.execute("PRAGMA busy_timeout=10000;")
                cur.execute(f"PRAGMA synchronous={sync_mode};")
            except Exception:
                pass
            finally:
                cur.close()

        self.async_engine = engine
        self.async_session_factory = sessionmaker(
            self.async_engine, class_=AsyncSession, expire_on_commit=False
        )

    @asynccontextmanager
    async def transaction(self):
        """Context manager for database transactions (Async SQLAlchemy)."""
        if not self.async_session_factory:
            raise DatabaseError("Async session factory not initialized.")
            
        async with self.async_session_factory() as session:
            try:
                yield session
                await session.commit()
            except Exception as e:
                await session.rollback()
                logger.error(f"Transaction rolled back: {e}")
                raise
            finally:
                await session.close()

    def _init_from_config(self, config: Dict[str, Any]):
        """Initialize database path and MongoDB URI from configuration."""
        try:
            db_config = config.get("database", {})
            self.sqlite_db_path_str = db_config.get("db_path", "data/vehicle_data.db")

            path_obj = Path(self.sqlite_db_path_str)
            if not path_obj.is_absolute():
                # Correctly resolve project root: up 4 levels from backend/app/utils/database.py is project root
                project_root = Path(__file__).resolve().parent.parent.parent.parent
                
                # Check if the path starts with 'backend/' or 'data/' and adjust accordingly
                # If we are in /home/user/R1v0.1/backend/app/utils/database.py, project_root is R1v0.1
                path_obj = project_root / self.sqlite_db_path_str

            configured_path = path_obj.resolve()

            # Live-vs-durable split: /kaggle/working (overlayfs) corrupts a live
            # SQLite file mid-run (Dec-21: three full wipes in 66 minutes even
            # with rotation + DELETE journal). /tmp/route_one corrupted AGAIN on
            # the Jan-1 run (3 quarantines in 47.7 min, file lifetimes 7.5 and
            # 11.5 min), so the live DB now prefers /dev/shm (tmpfs, RAM-backed
            # -- the SHM frame pool already proves it survives this write load)
            # and falls back to /tmp. Validated snapshots are mirrored back to
            # the configured db_path, which becomes the cross-session durable
            # copy. Config `database.live_db_path` overrides the auto-detection;
            # pointing it at db_path disables the split.
            live_raw = (db_config.get("live_db_path") or "").strip()
            if live_raw:
                live_path = Path(live_raw)
                if not live_path.is_absolute():
                    live_path = Path(__file__).resolve().parent.parent.parent.parent / live_path
                live_path = live_path.resolve()
            elif self._is_corruption_prone_path(configured_path):
                live_path = self._pick_live_db_dir(configured_path.name)
            else:
                live_path = configured_path

            self._durable_db_path: Optional[Path] = (
                configured_path if live_path != configured_path else None
            )
            self.sqlite_db_path = live_path

            if not self.sqlite_db_path.parent.exists():
                try:
                    self.sqlite_db_path.parent.mkdir(parents=True, exist_ok=True)
                    logger.info(
                        f"Created database directory: {self.sqlite_db_path.parent}"
                    )
                except OSError as e:
                    raise ConfigError(
                        f"Failed to create database directory {self.sqlite_db_path.parent}: {e}"
                    ) from e

            if self._durable_db_path is not None:
                try:
                    self._durable_db_path.parent.mkdir(parents=True, exist_ok=True)
                except OSError as e:
                    logger.warning(
                        f"Could not create durable DB directory "
                        f"{self._durable_db_path.parent}: {e}"
                    )

            logger.info(f"SQLite database path configured to: {self.sqlite_db_path}")
            if self._durable_db_path is not None:
                logger.info(
                    f"SQLite durable mirror configured to: {self._durable_db_path} "
                    "(live DB kept off the corruption-prone mount)"
                )

            timescale_config = config.get("timescaledb", {})
            if timescale_config.get("enabled", False):
                self.timescale_url = timescale_config.get("url", "postgresql+asyncpg://postgres:password@localhost:5432/traffic_hub")
                logger.info("TimescaleDB (PostgreSQL) configured.")
            else:
                self.timescale_url = None

            mongo_config = config.get("mongodb") or {}
            if mongo_config.get("enabled", False) and mongo_config.get("uri") and mongo_config.get("database_name"):
                self.mongo_uri = mongo_config["uri"]
                
                # Auto-adjust if in Docker and uri points to localhost
                import os
                is_colab = "COLAB_RELEASE_TAG" in os.environ
                if Path("/.dockerenv").exists() and "localhost" in self.mongo_uri and not is_colab:
                    logger.info("Docker environment detected (non-Colab). Adjusting MongoDB URI from localhost to mongodb service name.")
                    self.mongo_uri = self.mongo_uri.replace("localhost", "mongodb")

                self.mongo_db_name = mongo_config["database_name"]
                self.raw_traffic_collection_name = mongo_config.get(
                    "raw_traffic_collection", "raw_traffic_data"
                )
                logger.info(
                    f"MongoDB configured: URI='{self.mongo_uri}', DB='{self.mongo_db_name}'"
                )
            else:
                logger.info(
                    "MongoDB not fully configured (URI or database_name missing). MongoDB will not be used."
                )
                self.mongo_uri = None
                self.mongo_db_name = None

        except ConfigError as e:
            raise e
        except KeyError as e:
            logger.error(f"Missing expected key in database configuration: {e}")
            raise ConfigError(f"Database configuration missing key: {e}") from e
        except Exception as e:
            logger.error(
                f"Failed to initialize database configuration paths: {e}", exc_info=True
            )
            raise ValueError(f"Invalid database configuration: {e}") from e

    @asynccontextmanager
    async def get_session(self):
        """Get an async database session."""
        if not self.async_session_factory:
            raise DatabaseError(
                "Async session factory not initialized. Check SQLite configuration."
            )
        session: AsyncSession = self.async_session_factory()
        try:
            yield session
            await session.commit()
        except Exception as e:
            await session.rollback()
            logger.error(f"Async session error: {e}", exc_info=True)
            raise DatabaseError(f"Async session failed: {e}") from e
        finally:
            await session.close()

    @contextmanager
    def get_session_sync(self) -> Any:
        """Get a synchronous database session (for SQLite)."""
        if not self.sqlite_db_path:
            raise DatabaseError("SQLite database path not configured.")
        from sqlalchemy.orm import (
            Session as SyncSession,
            sessionmaker as sync_sessionmaker,
        )
        from sqlalchemy import create_engine as create_sync_engine

        engine = create_sync_engine(f"sqlite:///{self.sqlite_db_path}")
        SessionLocal = sync_sessionmaker(autocommit=False, autoflush=False, bind=engine)
        session: SyncSession = SessionLocal()
        try:
            yield session
            session.commit()
        except Exception as e:
            session.rollback()
            logger.error(f"Sync session error: {e}", exc_info=True)
            raise DatabaseError(f"Sync session failed: {e}") from e
        finally:
            session.close()

    def _initialize_timescale_database(self):
        """Initializes the TimescaleDB (PostgreSQL) engine and creates hypertables."""
        logger.info("Initializing TimescaleDB...")
        try:
            self.timescale_engine = create_async_engine(self.timescale_url)
            self.timescale_session_factory = sessionmaker(
                self.timescale_engine, class_=AsyncSession, expire_on_commit=False
            )
            # Create hypertables (synchronously for schema setup)
            asyncio.create_task(self._create_timescale_hypertables())
        except Exception as e:
            logger.error(f"Failed to initialize TimescaleDB: {e}")

    async def _create_timescale_hypertables(self):
        """Sets up the schema and hypertables in TimescaleDB."""
        # We use a raw connection for TimescaleDB specific commands
        try:
            async with self.timescale_engine.begin() as conn:
                # 1. Create standard table if not exists
                # Note: We use TIMESTAMPTZ for TimescaleDB
                await conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS vehicle_tracks (
                        feed_id TEXT NOT NULL,
                        track_id TEXT NOT NULL,
                        timestamp TIMESTAMPTZ NOT NULL,
                        global_vehicle_id TEXT,
                        class_id INTEGER,
                        confidence FLOAT,
                        center_x FLOAT,
                        center_y FLOAT,
                        speed FLOAT,
                        lane INTEGER,
                        direction TEXT,
                        license_plate TEXT
                    );
                """))
                
                # 2. Convert to hypertable (this will fail if already a hypertable, so we check)
                try:
                    await conn.execute(text("SELECT create_hypertable('vehicle_tracks', 'timestamp', if_not_exists => TRUE);"))
                    logger.info("TimescaleDB 'vehicle_tracks' hypertable verified/created.")
                except Exception as e:
                    # 'already a hypertable' is fine
                    pass

                # 3. Create location_metrics table
                await conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS location_metrics (
                        location_id TEXT NOT NULL,
                        timestamp TIMESTAMPTZ NOT NULL,
                        vehicle_count INTEGER,
                        average_speed FLOAT,
                        congestion_score FLOAT,
                        latitude FLOAT,
                        longitude FLOAT,
                        extra TEXT
                    );
                """))

                # 4. Convert to hypertable
                try:
                    await conn.execute(text("SELECT create_hypertable('location_metrics', 'timestamp', if_not_exists => TRUE);"))
                    logger.info("TimescaleDB 'location_metrics' hypertable verified/created.")
                except Exception:
                    pass

                # 5. Create feed_metrics table (dual-written by
                # save_feed_metrics_batch -- previously missing here, so the
                # Timescale branch of every feed_metrics write failed silently
                # and only SQLite ever held the rows).
                await conn.execute(text("""
                    CREATE TABLE IF NOT EXISTS feed_metrics (
                        feed_id TEXT NOT NULL,
                        timestamp TIMESTAMPTZ NOT NULL,
                        vehicles_count INTEGER,
                        lanes_count INTEGER,
                        avg_speed FLOAT,
                        congestion_level FLOAT,
                        latitude FLOAT,
                        longitude FLOAT,
                        anomalies TEXT,
                        extra TEXT
                    );
                """))
                try:
                    await conn.execute(text("SELECT create_hypertable('feed_metrics', 'timestamp', if_not_exists => TRUE);"))
                    logger.info("TimescaleDB 'feed_metrics' hypertable verified/created.")
                except Exception:
                    pass

        except Exception as e:
            logger.error(f"Error creating TimescaleDB hypertables: {e}")

    @staticmethod
    def _raise_if_db_file_corrupt(path: Path):
        """Cheap file-level corruption check: a valid SQLite db always starts
        with the 16-byte magic header. Catches a garbage main file even when a
        hot -wal would otherwise mask it at the SQL level (WAL replay can
        present a valid view while the main file is scribbled on)."""
        try:
            if path.stat().st_size < 100:
                return  # 0-byte / not-yet-created file is a valid empty db
            with open(path, "rb") as f:
                magic = f.read(16)
        except OSError:
            return
        if magic != b"SQLite format 3\x00":
            raise sqlite3.DatabaseError("file is not a database")

    @staticmethod
    def _force_rollback_journal(path: Path) -> bool:
        """Flip a WAL-mode db header to rollback-journal (DELETE) mode in place.

        On mounts that can't serve the WAL -shm mmap (Kaggle's
        /kaggle/working returns 'disk I/O error'), every open of a WAL-flagged
        file fails -- even reads, and even PRAGMA journal_mode=DELETE can't
        switch because the switch itself needs the sidecars. The journal mode
        lives in header bytes 18-19 (2 = WAL, 1 = rollback). Setting them to 1
        and removing -wal/-shm makes the file usable in DELETE mode, which
        needs no mmap (snapshots write fine on the same mount). Any hot-WAL
        frames are discarded, which is fine: the file was unreadable anyway.
        """
        try:
            if path.stat().st_size < 100:
                return False
            with open(path, "r+b") as f:
                header = f.read(100)
                if len(header) < 100 or header[:16] != b"SQLite format 3\x00":
                    return False
                if header[18] != 2 and header[19] != 2:
                    return False  # not WAL-flagged; nothing to do
                f.seek(18)
                f.write(bytes([1, 1]))
                f.flush()
                os.fsync(f.fileno())
            for suffix in ("-wal", "-shm"):
                side = path.with_name(path.name + suffix)
                try:
                    side.unlink()
                except OSError:
                    pass
            logger.error(
                f"Flipped {path.name} header from WAL to rollback-journal (DELETE) "
                "and removed -wal/-shm: mount cannot serve the WAL shared-memory file."
            )
            return True
        except OSError:
            return False

    def _detect_journal_mode(self, path: Path) -> str:
        """Decide WAL vs DELETE once per process, from the on-disk header flag,
        and cache the result in self._journal_mode.

        WAL needs a working -shm mmap; on mounts that can't serve it (Kaggle's
        /kaggle/working, where multi-process opens fail with "disk I/O error")
        every WAL operation fails. A WAL-flagged header (bytes 18-19 == 2) on
        such a mount is flipped to DELETE here; once the header says DELETE no
        process re-attempts WAL, so the header is never rewritten mid-run while
        other processes hold the file open.
        """
        def header_flag():
            try:
                if path.stat().st_size < 100:
                    return None
                with open(path, "rb") as f:
                    f.seek(18)
                    return f.read(2)
            except OSError:
                return None

        flag = header_flag()
        if str(path).startswith("/kaggle") or self._durable_db_path is not None:
            # Kaggle's /kaggle/working cannot serve the WAL -shm mmap; never
            # run WAL there. A durable-mirrored live DB (/tmp) shares the same
            # constraint: avoid the first-run WAL fault entirely instead of
            # waiting for a disk I/O error to trigger the fallback.
            mode = "delete"
            if flag == b"\x02\x02" and self._force_rollback_journal(path):
                self._journal_forced = True
        elif flag == b"\x01\x01":
            mode = "delete"
        else:
            mode = "wal"
        if mode != "wal" and not getattr(self, "_wal_warned", False):
            logger.warning(
                f"Running SQLite without WAL on {self.sqlite_db_path} "
                "(mount cannot serve the WAL -shm mmap); journal_mode=DELETE."
            )
            self._wal_warned = True
        self._journal_mode = mode
        return mode

    def _recover_corrupt_db_and_connect(self, original_error=None):
        """Return a healthy connection after quarantine+recreate of a corrupt
        file. If another process already recreated a healthy file at the path,
        connect to it instead of quarantining the fresh file. Returns None on
        failure. Always DELETE mode: recovery only happens on mounts where WAL
        is broken.

        original_error is the caller's liveness-probe exception, if any.
        FILE-LEVEL corruption signatures (_is_corruption_error) are NOT
        second-guessed by a healthy re-probe: Dec-20 01:50 had the probe say
        "database disk image is malformed", the re-probe say ok, and the file
        get accepted -- only to be quarantined 10 minutes later, losing the
        intervening writes. Ambiguous/transient errors (disk I/O, readonly)
        keep the accept-on-healthy-re-probe behavior."""
        if not self.sqlite_db_path:
            return None
        path = Path(self.sqlite_db_path)
        self._journal_mode = "delete"
        self._journal_forced = True
        try:
            probe = sqlite3.connect(str(path), timeout=10.0)
            healthy = False
            try:
                probe.execute("PRAGMA journal_mode=DELETE;")
                qc = probe.execute("PRAGMA quick_check(1);").fetchone()
                healthy = bool(qc and qc[0] == "ok")
            except sqlite3.Error:
                healthy = False
            if healthy and not _is_corruption_error(original_error):
                # The caller's liveness probe just failed on this file, but
                # the recovery re-probe says it is healthy AND the caller's
                # error is not a file-level corruption signature (transient
                # mount error: disk I/O, readonly, ...). Keep the file. Log
                # loudly: Dec-19 16:14 hit exactly this path (quick_check
                # caught an invalid page, the re-probe passed, and the DB ran
                # 19 more minutes on the partially corrupt file until it
                # broke again at 16:33).
                logger.warning(
                    f"SQLite DB {self.sqlite_db_path}: connect-time liveness "
                    "probe FAILED but the recovery re-probe reports healthy -- "
                    "accepting the file WITHOUT quarantine. If corruption was "
                    "real but page-local it may progress; watch for a later "
                    "quarantine of this file."
                )
                probe.row_factory = sqlite3.Row
                probe.execute("PRAGMA busy_timeout=10000;")
                probe.execute("PRAGMA synchronous=FULL;")
                return probe
            if healthy:
                # Definitive file-level corruption signature but a healthy
                # re-probe: the two disagree, and the signature wins.
                # Dec-20 01:50: probe said "database disk image is
                # malformed", re-probe said ok, the file was accepted --
                # quarantined 10 min later anyway, and the writes in
                # between were lost. Quarantine without a second opinion.
                logger.warning(
                    f"SQLite DB {self.sqlite_db_path}: liveness probe "
                    "reported file-level corruption "
                    f"({original_error}); recovery re-probe says healthy but "
                    "the re-probe is NOT trusted for definitive corruption "
                    "signatures -- quarantining anyway."
                )
            probe.close()
        except sqlite3.Error:
            pass
        if not self._recover_corrupt_db():
            return None
        try:
            conn = sqlite3.connect(str(path), timeout=10.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA busy_timeout=10000;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute("SELECT name FROM sqlite_master LIMIT 1;").fetchone()
            return conn
        except sqlite3.Error:
            return None

    def rotate_database(self) -> bool:
        """Periodic DB maintenance that never swaps the live inode.

        The previous implementation VACUUM-INTO'd the live file and called
        os.replace to swap it in. That silently dropped writes: other processes
        write directly (IncidentManager.create_incident does not go through the
        writer queue), so any row committed between the VACUUM snapshot and
        os.replace vanished from the new file — incidents disappeared and
        their escalation/evidence endpoints 404'd. Instead:
          * with a durable mirror configured: refresh it via the SQLite backup
            API (consistent snapshot, live file and inode untouched);
          * without one: VACUUM the live file in place (exclusive lock for the
            duration; concurrent writers wait on busy_timeout).
        Called between write batches in the database writer process.
        """
        if not self.sqlite_db_path:
            return False
        path = Path(self.sqlite_db_path)
        if not path.exists():
            return False
        if self._durable_db_path is not None:
            if not self._write_durable_snapshot():
                logger.warning("DB durable snapshot refresh failed; previous snapshot kept.")
                return False
            logger.info(f"Durable DB snapshot refreshed at {self._durable_db_path}.")
            return True
        try:
            conn = sqlite3.connect(str(path), timeout=10.0)
            try:
                conn.execute("PRAGMA busy_timeout=10000;")
                conn.execute("VACUUM;")
            finally:
                conn.close()
            logger.info("SQLite DB compacted in place (VACUUM, no inode swap).")
            return True
        except sqlite3.Error as e:
            logger.warning(f"DB in-place VACUUM failed (live DB untouched): {e}")
            return False

    def _get_sqlite_connection(self) -> sqlite3.Connection:
        if not self.sqlite_db_path:
            raise DatabaseError("SQLite database path not configured.")
        path = Path(self.sqlite_db_path)
        # Transient mount errors (e.g. "disk I/O error" from the -shm mmap on
        # Kaggle's /kaggle/working) are retried here; only the LAST attempt is
        # raised, as the original OperationalError, so callers' retry
        # decorators (tenacity on OperationalError) and the DB writer's
        # circuit-breaker see the real error type.
        for attempt in range(3):
            conn = None
            try:
                conn = sqlite3.connect(str(self.sqlite_db_path), timeout=10.0)
                conn.row_factory = sqlite3.Row
                # Journal mode decided once per process from the on-disk header
                # flag (see _detect_journal_mode). WAL needs a working -shm
                # mmap, which fails with "disk I/O error" on mounts like
                # /kaggle/working; DELETE (rollback journal) needs no shm.
                mode = self._journal_mode or self._detect_journal_mode(path)
                try:
                    conn.execute(f"PRAGMA journal_mode={mode};")
                except sqlite3.Error:
                    if (mode or "").lower() == "wal":
                        # Mount turned out not to serve WAL after all; try
                        # rollback-journal via PRAGMA, then via raw header flip
                        # as a last resort (raw file I/O works when SQLite's
                        # own PRAGMA needs the -shm mmap it can't serve).
                        try:
                            conn.execute("PRAGMA journal_mode=DELETE;")
                            mode = "delete"
                        except sqlite3.Error:
                            if self._force_rollback_journal(path):
                                self._journal_forced = True
                                self._journal_mode = "delete"
                                mode = "delete"
                            else:
                                # Neither PRAGMA nor raw flip worked; proceed
                                # with DELETE as a best guess so synchronous=FULL
                                # is chosen below. SQLite will use whatever the
                                # header says; write-level retries handle the rest.
                                mode = "delete"
                try:
                    conn.execute("PRAGMA busy_timeout=10000;")
                    conn.execute(f"PRAGMA synchronous={self._sync_mode_for_journal(mode)};")
                except sqlite3.Error:
                    pass
                # Liveness probe: file header magic + schema read + quick_check
                # (rate-limited to once per 30s per process -- quick_check is a
                # full scan and must not run on every write batch). Catches a
                # corrupt file at CONNECT time so mid-run corruption self-heals
                # here instead of failing every write for the rest of the run
                # (Nov-12/Nov-14 Kaggle behavior: hundreds of ERROR lines from
                # one corrupt vehicle.db).
                try:
                    self._raise_if_db_file_corrupt(path)
                    conn.execute("SELECT name FROM sqlite_master LIMIT 1;").fetchone()
                    now = time.time()
                    if now - self._last_quick_check > 30.0:
                        qc = conn.execute("PRAGMA quick_check(1);").fetchone()
                        self._last_quick_check = now
                        if qc is not None and qc[0] != "ok":
                            raise sqlite3.DatabaseError(f"malformed (quick_check: {qc[0]})")
                    # Failed-recovery residue: valid file (quick_check: ok) but
                    # zero tables. quick_check can never catch this, so nothing
                    # else will -- every write just fails "no such table" until
                    # something re-inits. Age-gated so a fresh boot's lock-owner
                    # mid-init is left alone; repaired under the schema lock.
                    if conn.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0] == 0:
                        age = self._db_file_age_seconds(path)
                        if age > _EMPTY_DB_SELF_HEAL_MIN_AGE:
                            if conn is not None:
                                conn.close()
                                conn = None
                            logger.error(
                                f"SQLite DB {self.sqlite_db_path} passed the liveness "
                                f"probe but has no tables (age {age:.0f}s > "
                                f"{_EMPTY_DB_SELF_HEAL_MIN_AGE:.0f}s): failed-recovery "
                                "residue detected at connect time."
                            )
                            if self._self_heal_empty_db():
                                conn = self._recover_corrupt_db_and_connect()
                                if conn is not None:
                                    return conn
                            if attempt < 2:
                                time.sleep(0.25 * (attempt + 1))
                                continue
                            raise DatabaseError(
                                "DB has no schema and self-heal did not succeed"
                            )
                except sqlite3.DatabaseError as e:
                    if conn is not None:
                        conn.close()
                        conn = None
                    is_disk_io = (
                        isinstance(e, sqlite3.OperationalError)
                        and "disk i/o" in str(e).lower()
                    )
                    if _is_corruption_error(e) or (is_disk_io and self._journal_forced):
                        # Corrupt file -- or the mount still fails the probe
                        # AFTER the WAL->DELETE flip, i.e. the file is not
                        # usable on this mount. Quarantine and recreate once;
                        # re-enqueued writer items then succeed on the fresh DB
                        # instead of failing forever.
                        logger.error(
                            f"SQLite DB {self.sqlite_db_path} failed liveness probe ({e}); "
                            "quarantining and recreating a fresh database."
                        )
                        # Pass the probe error so definitive file-level
                        # corruption signatures are not second-guessed by
                        # the recovery re-probe (Dec-20 01:50 finding).
                        conn = self._recover_corrupt_db_and_connect(e)
                        if conn is None:
                            raise DatabaseError(f"DB corrupt and recovery failed: {e}") from e
                        return conn
                    if (
                        is_disk_io
                        and not self._journal_forced
                        and self._force_rollback_journal(path)
                    ):
                        # mount can't serve the WAL -shm: header flipped to
                        # rollback-journal, sidecars removed -- retry now
                        self._journal_forced = True
                        self._journal_mode = "delete"
                        continue
                    if attempt < 2:
                        time.sleep(0.25 * (attempt + 1))
                        continue
                    raise
                return conn
            except sqlite3.OperationalError:
                # transient (disk I/O on the mount / locked): retry, and on
                # the last attempt re-raise UNWRAPPED so tenacity decorators
                # keyed on OperationalError still fire
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                if attempt < 2:
                    time.sleep(0.25 * (attempt + 1))
                    continue
                raise
            except sqlite3.Error as e:
                if conn is not None:
                    try:
                        conn.close()
                    except sqlite3.Error:
                        pass
                logger.error(
                    f"Failed to connect to DB {self.sqlite_db_path}: {e}", exc_info=True
                )
                raise DatabaseError(f"DB connect fail: {e}") from e

    def _quarantine_corrupt_db(self, force: bool = False):
        """If the SQLite file exists but is not a healthy database, move it
        aside so schema init recreates a fresh one.

        Kaggle's /kaggle/working persists between sessions and vehicle.db is
        NOT in git (gitignored), so a run SIGKILLed mid-write leaves a corrupt
        file behind and every later run fails every write with 'file is not a
        database' / 'database disk image is malformed' (~30k ERROR lines per
        run, all ReID/incident/metrics persistence lost). quick_check catches
        both; the corrupt file and its -wal/-shm sidecars are quarantined,
        not deleted. force=True skips quick_check -- needed mid-run, where a
        hot -wal can mask a garbage main file from quick_check (WAL replay
        presents a valid view) even though the file-level header is bad.
        """
        path = Path(self.sqlite_db_path)
        if not path.exists():
            return
        if not force:
            try:
                conn = sqlite3.connect(str(path), timeout=5.0)
                try:
                    row = conn.execute("PRAGMA quick_check;").fetchone()
                    if row and row[0] == "ok":
                        return
                    raise sqlite3.DatabaseError(f"quick_check reported: {row[0] if row else 'no rows'}")
                finally:
                    conn.close()
            except sqlite3.OperationalError:
                # Transient (locked / disk I/O during probe) -- not corruption;
                # don't quarantine a healthy live DB.
                return
            except sqlite3.DatabaseError:
                pass  # fall through to quarantine below
        stamp = int(time.time())
        quarantine = path.with_name(f"{path.name}.corrupt-{stamp}")
        try:
            path.rename(quarantine)
            # -journal is the rollback-journal sidecar (DELETE mode, the
            # Kaggle mount's mode); a stale journal left next to the fresh
            # file gets replayed (or rejected) against the new DB on next
            # connect, so it goes with the corrupt file.
            for suffix in ("-journal", "-wal", "-shm"):
                side = path.with_name(path.name + suffix)
                if side.exists():
                    side.rename(side.with_name(side.name + f".corrupt-{stamp}"))
            logger.error(
                f"SQLite DB {path} quarantined to {quarantine.name} -- "
                "a fresh database will be created."
            )
        except OSError as qe:
            logger.error(f"Could not quarantine corrupt DB {path}: {qe}")

    @staticmethod
    def _is_corruption_prone_path(path: Path) -> bool:
        """True for paths under /kaggle (overlayfs/FUSE mount) where SQLite
        files repeatedly corrupt mid-run while processes are writing them."""
        try:
            parts = {p.lower() for p in Path(path).parts}
        except (TypeError, ValueError):
            return False
        return "kaggle" in parts

    # Minimum free space on the tmpfs holding the live DB. /dev/shm also
    # hosts the SHM frame pool (shm_pool_size x shm_frame_size), so the
    # check is a floor, not a reservation: if the pool has already eaten
    # the tmpfs, the live DB falls back to /tmp rather than failing boot.
    _LIVE_DB_MIN_FREE_BYTES = 512 * 1024 * 1024

    @classmethod
    def _pick_live_db_dir(cls, db_name: str) -> Path:
        """Choose the live-DB FILE path on a corruption-prone mount.

        Prefers /dev/shm/route_one (tmpfs, RAM-backed -- no journaling
        filesystem to corrupt, and the frame pool proves it survives this
        write load); falls back to /tmp/route_one when /dev/shm is missing,
        unwritable, or below _LIVE_DB_MIN_FREE_BYTES free. The durable
        mirror (configured db_path) is the cross-session copy either way,
        so a tmpfs eviction costs at most one rotation interval of rows.
        Logs the verdict so the next run's boot lines say WHERE the live
        DB actually landed and why.
        """
        candidates = (Path("/dev/shm/route_one"), Path("/tmp/route_one"))
        for cand in candidates:
            try:
                cand.mkdir(parents=True, exist_ok=True)
                probe = cand / f".live_db_write_test.{os.getpid()}"
                probe.write_bytes(b"x")
                probe.unlink()
            except OSError as e:
                logger.warning(
                    f"Live DB candidate {cand} unusable ({e}); trying next."
                )
                continue
            try:
                free = shutil.disk_usage(str(cand)).free
            except OSError:
                free = -1
            if cand == candidates[0] and free < cls._LIVE_DB_MIN_FREE_BYTES:
                logger.warning(
                    f"/dev/shm has only {free / (1024 * 1024):.0f} MiB free "
                    f"(< {cls._LIVE_DB_MIN_FREE_BYTES // (1024 * 1024)} MiB "
                    "floor; SHM frame pool may have consumed it); live DB "
                    "falls back to /tmp/route_one."
                )
                continue
            logger.info(
                f"Live DB directory: {cand} "
                f"(tmpfs free: {free / (1024 * 1024):.0f} MiB)"
            )
            # MUST return the FILE path (cand / db_name), not the directory:
            # the caller assigns it to sqlite_db_path and hands it straight
            # to sqlite3.connect(). Jan-2 01:44 boot crash: returning the
            # bare directory made connect() fail with "unable to open
            # database file" and took the whole backend down at lifespan.
            return cand / db_name
        # Neither candidate worked (no /tmp?): last resort is the configured
        # parent -- corrupt-prone, but a running DB beats no DB.
        logger.error(
            "No writable live-DB candidate directory found; falling through "
            "to /tmp/route_one anyway."
        )
        return candidates[1] / db_name

    @staticmethod
    def _db_file_is_healthy(path: Path) -> bool:
        """Header magic + quick_check + at least one table. False for
        missing/corrupt/empty. The magic check runs first because a hot -wal
        can hide a scribbled main file from quick_check (WAL replay presents a
        valid view)."""
        try:
            DatabaseManager._raise_if_db_file_corrupt(path)
        except sqlite3.Error:
            return False
        try:
            conn = sqlite3.connect(str(path), timeout=5.0)
        except sqlite3.Error:
            return False
        try:
            n = conn.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
            ).fetchone()[0]
            qc = conn.execute("PRAGMA quick_check(1);").fetchone()
            return n > 0 and qc is not None and qc[0] == "ok"
        except sqlite3.Error:
            return False
        finally:
            try:
                conn.close()
            except sqlite3.Error:
                pass

    def _restore_from_durable_if_needed(self) -> bool:
        """Restore the live DB from the durable mirror when the live file is
        missing or unusable. A healthy live file always wins: processes inside
        a running session are writing to it, while the mirror is a snapshot
        refreshed on rotation/shutdown."""
        if not self._durable_db_path or not self.sqlite_db_path:
            return False
        live = Path(self.sqlite_db_path)
        durable = Path(self._durable_db_path)
        if not durable.exists():
            return False
        if live.exists():
            if self._db_file_is_healthy(live):
                return False
            # Corrupt/empty live file: move it aside before dropping the mirror
            # copy in (keeps the corrupt file for forensics, as usual).
            self._quarantine_corrupt_db(force=True)
            if live.exists():
                return False  # quarantine failed; don't clobber a live file
        if not self._db_file_is_healthy(durable):
            logger.warning(
                f"Durable DB snapshot {durable} is missing or failed validation; "
                "cannot restore live DB from it."
            )
            return False
        tmp = live.with_name(f"{live.name}.restoring.{os.getpid()}.{time.time_ns()}")
        try:
            live.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(str(durable), str(tmp))
            os.replace(str(tmp), str(live))
            # Stale sidecars must not sit next to the restored file.
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    live.with_name(live.name + suffix).unlink()
                except OSError:
                    pass
            logger.info(
                f"Restored SQLite DB {live} from durable snapshot {durable}."
            )
            return True
        except OSError as e:
            logger.error(f"Failed to restore SQLite DB from durable snapshot: {e}")
            return False
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _write_durable_snapshot(self) -> bool:
        """Refresh the durable mirror from the live DB without swapping the
        live inode (SQLite's backup API produces a consistent snapshot while
        other processes keep writing to the live file)."""
        if self._durable_db_path is None:
            return True
        if not self.sqlite_db_path:
            return False
        live = Path(self.sqlite_db_path)
        durable = Path(self._durable_db_path)
        if not live.exists():
            return False
        tmp = durable.with_name(f"{durable.name}.snapshot.{os.getpid()}.{time.time_ns()}")
        try:
            durable.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(str(live), timeout=10.0)
            try:
                dst = sqlite3.connect(str(tmp), timeout=10.0)
                try:
                    src.backup(dst)
                    dst.execute("PRAGMA journal_mode=DELETE;")
                    n_tables = dst.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0]
                    qc = dst.execute("PRAGMA quick_check(1);").fetchone()
                finally:
                    dst.close()
            finally:
                src.close()
            if n_tables <= 0 or qc is None or qc[0] != "ok":
                logger.error(
                    f"Durable DB snapshot failed validation (tables={n_tables}, "
                    f"quick_check={qc[0] if qc else 'none'}); keeping previous snapshot."
                )
                return False
            os.replace(str(tmp), str(durable))
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    durable.with_name(durable.name + suffix).unlink()
                except OSError:
                    pass
            return True
        except sqlite3.Error as e:
            logger.warning(f"Durable DB snapshot failed: {e}")
            return False
        except OSError as e:
            logger.warning(f"Durable DB snapshot swap failed: {e}")
            return False
        finally:
            try:
                tmp.unlink()
            except OSError:
                pass

    def _try_acquire_schema_lock(self) -> bool:
        """Cross-process guard so only ONE process ever runs schema DDL.

        Every DatabaseManager (DB writer, each inference worker, the prune
        thread) used to run CREATE TABLE / ALTER concurrently on the same
        file -- that race corrupted vehicle.db ~30s into the Nov-12 Kaggle
        run. Redis SET NX makes the first constructor the sole DDL owner; all
        others skip. If Redis is unreachable, fall back to unlocked DDL
        (pre-fix behavior) so a missing Redis never blocks boot.
        """
        try:
            from app.utils.redis_client import get_redis_client
            r = get_redis_client(decode_responses=True)
            return bool(r.set(_SCHEMA_LOCK_KEY, f"pid={os.getpid()}", nx=True, ex=_SCHEMA_LOCK_TTL))
        except Exception as e:
            logger.warning(f"Schema-init lock unavailable ({e}); proceeding without it.")
            return True

    def _release_schema_lock(self):
        try:
            from app.utils.redis_client import get_redis_client
            get_redis_client(decode_responses=True).delete(_SCHEMA_LOCK_KEY)
        except Exception:
            pass

    def _recover_corrupt_db(self) -> bool:
        """Mid-run self-heal: quarantine the corrupt file, recreate fresh schema.

        Called when a connection liveness probe hits 'file is not a database' /
        'malformed'. Returns True when a fresh valid DB now exists at
        sqlite_db_path. Coordinates recreation under the schema lock (and builds
        on a PID-unique temp file before atomic os.replace) so concurrent
        processes never observe a half-initialized or empty DB at the live path.
        """
        if not self.sqlite_db_path:
            return False
        path = Path(self.sqlite_db_path)
        locked = self._try_acquire_schema_lock()
        if not locked:
            # Another process holds recovery; give it a brief window to finish
            # replacing the file and accept it if healthy with tables.
            # Every exit here is a recovery VERDICT and must be logged: the
            # Jan-1 13:36 event left two definitive-signature probe failures
            # and zero decision lines -- these silent accepts are exactly
            # where a torn-read false positive (or a real quarantine) becomes
            # invisible in the log.
            for _ in range(10):
                time.sleep(0.2)
                if path.exists():
                    try:
                        probe = sqlite3.connect(str(path), timeout=5.0)
                        try:
                            n = probe.execute(
                                "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                            ).fetchone()[0]
                            qc = probe.execute("PRAGMA quick_check(1);").fetchone()
                        finally:
                            probe.close()
                        if n > 0 and qc is not None and qc[0] == "ok":
                            logger.info(
                                f"Recovery verdict: ACCEPT (lock-holder) -- "
                                f"{path} was recreated healthy by the process "
                                f"holding the schema lock ({n} tables, "
                                "quick_check ok); accepting without quarantine."
                            )
                            self._configure_sqlite_async_engine(path)
                            return True
                    except sqlite3.Error:
                        pass
            logger.warning(
                f"Recovery verdict: REJECT (lock-holder) -- no healthy DB "
                f"appeared at {path} within 2s while another process held the "
                "schema lock."
            )
            return False
        try:
            # Re-check in case another process already finished recreating it.
            if path.exists():
                try:
                    probe = sqlite3.connect(str(path), timeout=5.0)
                    try:
                        n = probe.execute(
                            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                        ).fetchone()[0]
                        qc = probe.execute("PRAGMA quick_check(1);").fetchone()
                    finally:
                        probe.close()
                    if n > 0 and qc is not None and qc[0] == "ok":
                        logger.info(
                            f"Recovery verdict: ACCEPT (re-check) -- {path} "
                            f"is already healthy ({n} tables, quick_check ok); "
                            "another process finished recreating it first."
                        )
                        self._configure_sqlite_async_engine(path)
                        return True
                except sqlite3.Error:
                    pass
            # Quarantine UNDER the lock. The Dec-19 run had two processes
            # quarantine the same file 1ms apart (rename race -- same target
            # name, one silently lost) and then BOTH recreate: the last
            # os.replace wins with a different schema (18 vs 21 tables
            # logged 24ms apart) and batches land in the gap ("no such
            # table"). Under the lock, a file that vanished means the
            # winner already moved it -- _quarantine_corrupt_db no-ops on
            # a missing path, and the re-check above accepted its healthy
            # file before we ever get here.
            # force=True: the caller's liveness probe already proved the
            # file is corrupt at the file level (header magic), which
            # quick_check alone can miss when a hot -wal masks the main
            # file.
            self._quarantine_corrupt_db(force=True)
            if path.exists():
                logger.error(
                    f"Recovery verdict: REJECT -- quarantine of {path} did "
                    "not remove the file; surfacing the original error."
                )
                return False  # quarantine failed; surface the original error
            # Prefer the durable mirror over an empty schema: a corrupted live
            # file used to wipe every incident/evidence/ReID row. The mirror is
            # the last validated snapshot, so recovery now restores data
            # instead of starting from zero.
            if self._restore_from_durable_if_needed():
                logger.info(
                    f"Recovery verdict: RESTORE -- live DB {path} restored "
                    "from the durable mirror (quarantined corrupt file kept "
                    "for forensics)."
                )
                try:
                    self._configure_sqlite_async_engine(path)
                except Exception as e:
                    logger.warning(
                        f"Could not recreate async engine after durable restore: {e}"
                    )
                return True
            restored = self._create_fresh_schema_with_retry(path)
            if not restored:
                logger.error(
                    f"Recovery verdict: REJECT -- no healthy DB at {path} "
                    "after quarantine + 3 fresh-schema attempts."
                )
            return restored
        finally:
            self._release_schema_lock()

    def _create_fresh_schema_with_retry(self, path: Path) -> bool:
        """Create the schema on a fresh temp file and atomically replace ``path``.

        A single CREATE attempt directly at ``path`` can hit a transient mount
        error ("disk I/O error" on Kaggle's /kaggle/working, Dec-15 run) and
        leave behind a VALID BUT EMPTY file: quick_check then says "ok", nothing
        re-triggers recovery, and every write fails "no such table" for the
        rest of the run. Building in a PID-unique sibling temp file, verifying
        both ``n_tables > 0`` and ``quick_check == ok``, and then swapping in
        with ``os.replace`` prevents concurrent processes from ever seeing a
        partial or empty database at the live path.
        """
        for attempt in range(1, 4):
            tmp_path = path.with_name(
                f"{path.name}.recreating.{os.getpid()}.{time.time_ns()}"
            )
            n_tables = 0
            try:
                conn = sqlite3.connect(str(tmp_path), timeout=10.0)
                try:
                    conn.execute("PRAGMA journal_mode=DELETE;")
                    conn.execute("PRAGMA busy_timeout=10000;")
                    conn.execute("PRAGMA synchronous=FULL;")
                    cursor = conn.cursor()
                    self._create_sqlite_tables(cursor)
                    self._migrate_sqlite_database(cursor)
                    conn.commit()
                    # ORM tables join the SAME temp file BEFORE validation, so
                    # the logged table count is the FINAL schema and
                    # quick_check covers it too. (Dec-19: the count was taken
                    # pre-create_all, and two processes recovering
                    # concurrently logged 18 vs 21 tables for the same
                    # recovery -- indistinguishable from a schema race in the
                    # logs even after the temp-file design landed.)
                    orm_engine = create_engine(f"sqlite:///{tmp_path}")
                    try:
                        Base.metadata.create_all(orm_engine)
                    finally:
                        orm_engine.dispose()
                    n_tables = conn.execute(
                        "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                    ).fetchone()[0]
                    qc = conn.execute("PRAGMA quick_check(1);").fetchone()
                    if qc is None or qc[0] != "ok":
                        raise sqlite3.DatabaseError(
                            f"recreated temp DB failed quick_check: {qc[0] if qc else 'none'}"
                        )
                finally:
                    conn.close()
                if n_tables > 0:
                    os.replace(str(tmp_path), str(path))
                    # Re-point this process's async engine at the new file so
                    # pooled connections stop writing into a stale inode.
                    try:
                        self._configure_sqlite_async_engine(path)
                    except Exception as e:
                        logger.warning(
                            f"Could not recreate async engine after recovery: {e}"
                        )
                    logger.error(
                        f"Fresh SQLite DB created at {path} after mid-run "
                        f"corruption recovery ({n_tables} tables, "
                        f"attempt {attempt}/3)."
                    )
                    return True
                logger.error(
                    f"Schema creation left an EMPTY db at {tmp_path} "
                    f"(attempt {attempt}/3); discarding and retrying."
                )
            except Exception as e:
                logger.error(
                    f"Mid-run corruption recovery attempt {attempt}/3 failed: {e}",
                    exc_info=True,
                )
            # Discard the partial temp file so the next attempt starts clean.
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    tmp_path.with_name(tmp_path.name + suffix).unlink()
                except OSError:
                    pass
            if attempt < 3:
                time.sleep(0.5 * attempt)
        return False

    def _db_file_age_seconds(self, path: Path) -> float:
        try:
            return max(0.0, time.time() - path.stat().st_mtime)
        except OSError:
            return 0.0

    def _self_heal_empty_db(self) -> bool:
        """Repair a valid-but-tableless db (failed-recovery residue).

        Takes the schema lock so exactly one process repairs; re-checks
        emptiness under the lock (another process may have just fixed it) and
        never quarantines a file that already has a schema. Returns True when
        this process performed the repair.
        """
        if not self.sqlite_db_path:
            return False
        if not self._try_acquire_schema_lock():
            logger.info(
                "Self-heal verdict: DEFER -- another process owns the "
                "empty-DB repair (schema lock held)."
            )
            return False  # another process owns the repair
        try:
            path = Path(self.sqlite_db_path)
            if path.exists():
                try:
                    probe = sqlite3.connect(str(path), timeout=5.0)
                    try:
                        n = probe.execute(
                            "SELECT COUNT(*) FROM sqlite_master WHERE type='table'"
                        ).fetchone()[0]
                    finally:
                        probe.close()
                    if n > 0:
                        logger.info(
                            f"Self-heal verdict: ACCEPT -- {path} already has "
                            f"{n} tables; repaired while we waited for the lock."
                        )
                        return False  # repaired while we waited for the lock
                except sqlite3.Error:
                    return False
            logger.error(
                f"SQLite DB {self.sqlite_db_path} is valid but has NO tables "
                "(failed mid-run recovery residue); quarantining and recreating "
                "the schema."
            )
            self._quarantine_corrupt_db(force=True)
            if path.exists():
                return False  # quarantine failed
            return self._create_fresh_schema_with_retry(path)
        finally:
            self._release_schema_lock()

    def _initialize_sqlite_database(self):
        if not self.sqlite_db_path:
            logger.error("Cannot initialize SQLite DB: path not set.")
            return
        # Restore and schema DDL both run under the schema lock: a worker that
        # restored from the durable mirror outside the lock could os.replace()
        # the snapshot over the live file AFTER the lock owner had already
        # started migrating/writing it. Processes that lose the lock wait for
        # the owner to leave a healthy live file instead of touching it.
        if not self._try_acquire_schema_lock():
            path = Path(self.sqlite_db_path)
            for _ in range(150):
                if self._db_file_is_healthy(path):
                    return
                time.sleep(0.2)
            logger.warning(
                "SQLite schema-init lock held by another process; live DB "
                f"{path} is not healthy yet after 30s; skipping DDL."
            )
            return
        try:
            self._restore_from_durable_if_needed()
            self._quarantine_corrupt_db()
            # Decide the journal mode at boot under the schema lock, before any
            # worker process opens the file: on mounts that can't serve the
            # WAL -shm (Kaggle /kaggle/working) the header is flipped to DELETE
            # here, so no later process ever attempts WAL on the broken mount.
            self._detect_journal_mode(Path(self.sqlite_db_path))
            logger.info(f"Initializing SQLite DB schema at {self.sqlite_db_path}...")
            try:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    self._create_sqlite_tables(cursor)
                    self._migrate_sqlite_database(cursor)
                    conn.commit()
                # Create ORM-model tables (user_profiles, route_history,
                # proactive_suggestion_feedback_log, prediction_logs) that the raw
                # statements above don't cover. create_all is checkfirst, so
                # existing tables (e.g. a narrow prediction_logs) are left alone;
                # _migrate_sqlite_database backfills their columns.
                orm_engine = create_engine(f"sqlite:///{self.sqlite_db_path}")
                try:
                    Base.metadata.create_all(orm_engine)
                finally:
                    orm_engine.dispose()
                logger.info("SQLite DB schema initialization check complete.")

                # Auto-prune on startup
                self.prune_old_data()

            except (sqlite3.Error, DatabaseError) as e:
                logger.error(f"DB init error: {e}", exc_info=True)
                raise DatabaseError(f"DB schema init fail: {e}") from e
        finally:
            self._release_schema_lock()

    def _migrate_sqlite_database(self, cursor: sqlite3.Cursor):
        """Adds missing columns to existing tables if they don't exist."""
        # Check vehicle_tracks columns
        cursor.execute("PRAGMA table_info(vehicle_tracks)")
        columns = [row[1] for row in cursor.fetchall()]
        
        required_columns = [
            ("car_model", "TEXT"),
            ("car_model_confidence", "REAL"),
            ("car_color", "TEXT"),
            ("appearance_id", "TEXT"),
            ("reid_gallery", "BLOB")
        ]
        
        for col_name, col_type in required_columns:
            if col_name not in columns:
                logger.info(f"Adding missing column '{col_name}' to vehicle_tracks table.")
                try:
                    cursor.execute(f"ALTER TABLE vehicle_tracks ADD COLUMN {col_name} {col_type}")
                except sqlite3.Error as e:
                    logger.error(f"Failed to add column {col_name}: {e}")

        # Alerts table shipped narrow (no geo/ack columns) while the code reads
        # and writes the wide schema. Backfill existing databases in place.
        cursor.execute("PRAGMA table_info(alerts)")
        alert_columns = [row[1] for row in cursor.fetchall()]

        required_alert_columns = [
            ("latitude", "REAL"),
            ("longitude", "REAL"),
            ("acknowledged_by", "TEXT"),
            ("acknowledged_at", "REAL"),
            ("source_component", "TEXT"),
            ("tags", "TEXT"),
        ]

        for col_name, col_type in required_alert_columns:
            if col_name not in alert_columns:
                logger.info(f"Adding missing column '{col_name}' to alerts table.")
                try:
                    cursor.execute(f"ALTER TABLE alerts ADD COLUMN {col_name} {col_type}")
                except sqlite3.Error as e:
                    logger.error(f"Failed to add column {col_name}: {e}")

        # incidents shipped without acknowledged_at; escalation state read the
        # key, never found it, and could never report ACKED. Backfill it so
        # IncidentManager.update_status can persist the real acknowledge time.
        cursor.execute("PRAGMA table_info(incidents)")
        incident_columns = [row[1] for row in cursor.fetchall()]
        if "acknowledged_at" not in incident_columns:
            logger.info("Adding missing column 'acknowledged_at' to incidents table.")
            try:
                cursor.execute("ALTER TABLE incidents ADD COLUMN acknowledged_at REAL")
            except sqlite3.Error as e:
                logger.error(f"Failed to add column acknowledged_at: {e}")

        # prediction_logs shipped without the outcome-verification columns
        # while PredictionLogModel and update_prediction_log read/write them.
        cursor.execute("PRAGMA table_info(prediction_logs)")
        pl_columns = [row[1] for row in cursor.fetchall()]

        required_pl_columns = [
            ("actual_outcome_type", "TEXT"),
            ("actual_outcome_details", "TEXT"),
            ("verified_at", "TEXT"),
        ]

        for col_name, col_type in required_pl_columns:
            if col_name not in pl_columns:
                logger.info(f"Adding missing column '{col_name}' to prediction_logs table.")
                try:
                    cursor.execute(f"ALTER TABLE prediction_logs ADD COLUMN {col_name} {col_type}")
                except sqlite3.Error as e:
                    logger.error(f"Failed to add column {col_name}: {e}")

    def _create_sqlite_tables(self, cursor: sqlite3.Cursor):
        # ... (This method remains unchanged)
        cursor.execute("""CREATE TABLE IF NOT EXISTS vehicle_tracks (
                feed_id TEXT NOT NULL, track_id INTEGER NOT NULL, timestamp REAL NOT NULL, 
                global_vehicle_id TEXT, class_id INTEGER, confidence REAL,
                bbox_x1 REAL, bbox_y1 REAL, bbox_x2 REAL, bbox_y2 REAL, center_x REAL, center_y REAL, speed REAL,
                acceleration REAL, lane INTEGER, direction REAL, license_plate TEXT, ocr_confidence REAL, 
                car_model TEXT, car_model_confidence REAL, car_color TEXT, flags TEXT,
                PRIMARY KEY (feed_id, track_id, timestamp))""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_vt_timestamp ON vehicle_tracks(timestamp DESC);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_vt_global_id ON vehicle_tracks(global_vehicle_id);"
        )
        cursor.execute("""CREATE TABLE IF NOT EXISTS identified_vehicles (
                license_plate TEXT PRIMARY KEY,
                appearance_id TEXT,
                vehicle_type TEXT,
                make TEXT,
                model TEXT,
                color TEXT,
                first_seen REAL,
                last_seen REAL,
                total_detections INTEGER DEFAULT 1,
                reid_gallery BLOB,
                flags TEXT)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_iv_appearance ON identified_vehicles(appearance_id);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_iv_last_seen ON identified_vehicles(last_seen DESC);"
        )
        # AUDIT FIX (2026-08-24): prediction_logs was written by
        # record_prediction_log/update_prediction_log but never created in this
        # schema — every write failed with "no such table", killing the
        # scheduler's logging + accuracy feedback loop on fresh DBs.
        cursor.execute("""CREATE TABLE IF NOT EXISTS prediction_logs (
                id TEXT PRIMARY KEY,
                prediction_made_at TEXT,
                location_name TEXT,
                location_latitude REAL,
                location_longitude REAL,
                predicted_event_start_time TEXT,
                predicted_event_end_time TEXT,
                prediction_type TEXT,
                predicted_value TEXT,
                source_of_prediction TEXT,
                outcome_verified INTEGER DEFAULT 0,
                actual_outcome_type TEXT,
                actual_outcome_details TEXT,
                verified_at TEXT)"""
        )
        cursor.execute("""CREATE TABLE IF NOT EXISTS processed_videos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                stream_id TEXT NOT NULL,
                file_path TEXT NOT NULL,
                start_time TEXT NOT NULL,
                end_time TEXT NOT NULL,
                duration REAL NOT NULL)"""
        )
        cursor.execute("""CREATE TABLE IF NOT EXISTS reid_identities (
                global_id TEXT PRIMARY KEY,
                embeddings BLOB, -- Serialized numpy array
                metadata TEXT,   -- JSON metadata
                last_seen REAL NOT NULL
        )""")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_reid_last_seen ON reid_identities(last_seen DESC);")
        cursor.execute("""CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL, -- Store as Unix timestamp (float)
                severity TEXT NOT NULL CHECK(severity IN ('INFO', 'WARNING', 'CRITICAL', 'ERROR')),
                feed_id TEXT, -- Allow NULL for system alerts
                message TEXT NOT NULL, details TEXT, acknowledged INTEGER DEFAULT 0 NOT NULL CHECK(acknowledged IN (0, 1)),
                latitude REAL, longitude REAL, acknowledged_by TEXT, acknowledged_at REAL,
                source_component TEXT, tags TEXT)""")
        
        cursor.execute("""CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY,
                feed_id TEXT,
                type TEXT NOT NULL,
                severity TEXT NOT NULL,
                description TEXT,
                status TEXT NOT NULL,
                timestamp REAL NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                latitude REAL,
                longitude REAL,
                snapshot_path TEXT,
                assigned_to TEXT,
                resolution_notes TEXT,
                acknowledged_at REAL
        )""")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_incidents_timestamp ON incidents(timestamp DESC);")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_incidents_status ON incidents(status);")
        
        cursor.execute("""CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT,
                action TEXT NOT NULL,
                resource_type TEXT,
                resource_id TEXT,
                details TEXT,
                ip_address TEXT,
                timestamp REAL NOT NULL
        )""")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_audit_timestamp ON audit_log(timestamp DESC);")

        cursor.execute("""CREATE TABLE IF NOT EXISTS feed_metrics (
                feed_id TEXT NOT NULL,
                timestamp REAL NOT NULL,
                vehicles_count INTEGER,
                lanes_count INTEGER,
                avg_speed REAL,
                congestion_level REAL,
                latitude REAL,
                longitude REAL,
                anomalies TEXT,
                extra TEXT,
                PRIMARY KEY (feed_id, timestamp)
        )""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_fm_timestamp ON feed_metrics(timestamp DESC);"
        )

        # --- Data-expansion tables (2026-12) ---
        # location_metrics: the AnalyticsService 100-row flush target. SQLite-
        # only before 2026-12 (Timescale-only schema), which made the flush a
        # silent no-op on the Kaggle deploy. epoch-float timestamps, matching
        # every other SQLite table here.
        cursor.execute("""CREATE TABLE IF NOT EXISTS location_metrics (
                location_id TEXT NOT NULL,
                timestamp REAL NOT NULL,
                vehicle_count INTEGER,
                average_speed REAL,
                congestion_score REAL,
                latitude REAL,
                longitude REAL,
                extra TEXT,
                PRIMARY KEY (location_id, timestamp))""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_lm_timestamp ON location_metrics(timestamp DESC);"
        )

        # track_summaries: one row per expired track, written by CoreModule's
        # on_track_expired hook. Behavioral analytics without re-scanning
        # per-frame vehicle_tracks rows. PK is the (feed, track) pair; a
        # re-fire of the same track (cap-cull + expiry) is idempotent.
        cursor.execute("""CREATE TABLE IF NOT EXISTS track_summaries (
                feed_id TEXT NOT NULL,
                track_id TEXT NOT NULL,
                global_vehicle_id TEXT,
                class_id INTEGER,
                class_name TEXT,
                hits INTEGER,
                duration_seconds REAL,
                last_seen REAL NOT NULL,
                last_speed REAL,
                lane INTEGER,
                occluded INTEGER DEFAULT 0,
                license_plate TEXT,
                PRIMARY KEY (feed_id, track_id))""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ts_last_seen ON track_summaries(last_seen DESC);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ts_global_id ON track_summaries(global_vehicle_id);"
        )

        # safety_events: the RAW safety stream (stopped / wrong-way), one row
        # per emitted alert. The incidents table is debounced + rate-limited,
        # so most events never became incidents; without this table the raw
        # signal (needed for per-1000-vehicle rates and hotspot ranking) died
        # in the logs.
        cursor.execute("""CREATE TABLE IF NOT EXISTS safety_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                feed_id TEXT,
                subtype TEXT,
                severity TEXT,
                vehicle_id TEXT,
                description TEXT,
                meta TEXT,
                incident_id TEXT,
                incident_created INTEGER DEFAULT 0)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_se_timestamp ON safety_events(timestamp DESC);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_se_subtype ON safety_events(subtype);"
        )

        # feed_health: periodic operational snapshots (status / fps / error /
        # slot). Feed uptime and failure history were live-only before.
        cursor.execute("""CREATE TABLE IF NOT EXISTS feed_health (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                feed_id TEXT,
                status TEXT,
                fps REAL,
                error TEXT,
                slot INTEGER)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_fh_timestamp ON feed_health(timestamp DESC);"
        )

        # movements: one row per completed turning movement (left/right/
        # through/u_turn), classified at track expiry by CoreModule from
        # the observed centroid path (capability-review play 5.1). This
        # is the datamart tier turning-movement counts live in; the
        # per-feed aggregate also rides feed_metrics.extra for the live
        # dashboard.
        cursor.execute("""CREATE TABLE IF NOT EXISTS movements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                feed_id TEXT,
                track_id TEXT,
                global_vehicle_id TEXT,
                class_id INTEGER,
                class_name TEXT,
                movement TEXT,
                turn_deg REAL,
                from_lane INTEGER,
                to_lane INTEGER,
                chord_px REAL,
                path_px REAL,
                samples INTEGER,
                directness REAL,
                duration_s REAL)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_mv_timestamp ON movements(timestamp DESC);"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_mv_feed_movement ON movements(feed_id, movement);"
        )

        # metrics_rollups: the planning tier that survives the 7-day raw
        # prune. One row per (15-min bucket, feed), written by
        # rollup_expired_metrics immediately before prune_old_data deletes
        # the raw rows, so hourly/daily/seasonal history outlives the raw
        # window (capability-review Tier 2, item 8). movements/safety JSON
        # ride along as that bucket's turn-ratio and event counts.
        cursor.execute("""CREATE TABLE IF NOT EXISTS metrics_rollups (
                bucket_ts INTEGER NOT NULL,
                feed_id TEXT NOT NULL,
                samples INTEGER DEFAULT 0,
                vehicles_avg REAL,
                speed_avg REAL,
                congestion_avg REAL,
                per_lane TEXT,
                per_class TEXT,
                vru TEXT,
                movements TEXT,
                safety TEXT,
                PRIMARY KEY (bucket_ts, feed_id))""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_mr_ts ON metrics_rollups(bucket_ts DESC);"
        )

        # negative_samples: the hard-negative mining manifest (model
        # improvement loop). One row per captured frame: WHERE it is,
        # how unsure the detector was, and the band detections that
        # triggered capture. The image itself is written by the inference
        # worker under negative_mining.output_dir (gitignored data/);
        # this table is the labeling queue's index. Raw pixels, unprivacy-
        # masked by design -- internal training corpus, operator opt-in.
        cursor.execute("""CREATE TABLE IF NOT EXISTS negative_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                feed_id TEXT,
                frame_index INTEGER,
                image_path TEXT,
                n_band_detections INTEGER DEFAULT 0,
                n_detections INTEGER DEFAULT 0,
                band_conf_min REAL,
                band_conf_max REAL,
                meta TEXT)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_ns_feed_ts ON negative_samples(feed_id, timestamp DESC);"
        )

        # weather_observations: one row per fresh WeatherService fetch per
        # location (cache misses only, TTL-bounded). Enables weather-vs-
        # congestion correlation; weather was previously never stored.
        cursor.execute("""CREATE TABLE IF NOT EXISTS weather_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp REAL NOT NULL,
                latitude REAL,
                longitude REAL,
                temperature_c REAL,
                conditions TEXT,
                wind_speed_ms REAL,
                precip_probability REAL,
                provider TEXT,
                raw TEXT)""")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_wo_geo_ts ON weather_observations(latitude, longitude, timestamp DESC);"
        )

        # ... and other table creation statements ...
        logger.debug("SQLite DB table creation check finished.")

    def _initialize_mongodb(self):
        """Initializes the MongoDB connection with a retry mechanism."""
        if not self.mongo_uri or not self.mongo_db_name:
            logger.info(
                "MongoDB URI or database name not configured. Skipping MongoDB initialization."
            )
            return

        logger.warning("pymongo module is disabled. MongoDB features will not be initialized.")
        self.mongo_client = None
        self.mongo_db = None

    def rollup_expired_metrics(self, retention_days: int = 7,
                               bucket_seconds: int = 900) -> int:
        """Aggregate raw rows ABOUT to be pruned into metrics_rollups.

        Runs immediately before prune_old_data's deletes (the prune worker
        calls this first): feed_metrics rows older than the raw cutoff are
        aggregated per (bucket, feed) -- vehicles/speed/congestion means,
        per-lane and per-class means, the bucket's movement counts and
        safety-event counts -- and INSERT OR REPLACE'd into the rollups
        table, so history survives the raw delete. The rollup and the raw
        window never overlap by construction (rollup rows only cover rows
        the prune is about to delete), which keeps the read side's merge
        double-count-free.

        Returns the number of rollup rows written. Never raises: a
        rollup failure must not block the prune.
        """
        from app.utils.rollups import (
            build_metrics_rollup_rows, build_movement_rollup, build_safety_rollup,
        )
        cutoff = time.time() - (max(1, int(retention_days)) * 24 * 3600)
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute("SELECT * FROM feed_metrics WHERE timestamp < ?",
                                   (cutoff,))
                    raw_rows = []
                    for r in cursor.fetchall():
                        d = dict(r)
                        extra = d.get("extra")
                        if isinstance(extra, str) and extra:
                            try:
                                d["extra"] = json.loads(extra)
                            except ValueError:
                                d["extra"] = None
                        raw_rows.append(d)
                    cursor.execute("SELECT * FROM movements WHERE timestamp < ?",
                                   (cutoff,))
                    mv_rows = [dict(r) for r in cursor.fetchall()]
                    cursor.execute("SELECT * FROM safety_events WHERE timestamp < ?",
                                   (cutoff,))
                    se_rows = [dict(r) for r in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Rollup read of expired rows failed: {e}")
            return 0
        if not raw_rows and not mv_rows and not se_rows:
            return 0

        rollup_rows = build_metrics_rollup_rows(raw_rows, bucket_seconds)
        mv_counts = build_movement_rollup(mv_rows, bucket_seconds)
        se_counts = build_safety_rollup(se_rows, bucket_seconds)
        # Seed rollup entries for feeds that only have movements/safety in
        # the expired window (a metrics-less bucket still carries counts).
        merged: Dict[Tuple[int, str], Dict[str, Any]] = {}
        for r in rollup_rows:
            merged[(r["bucket_ts"], r["feed_id"])] = r
        for key, counts in mv_counts.items():
            entry = merged.setdefault(key, {
                "bucket_ts": key[0], "feed_id": key[1], "samples": 0,
                "vehicles_avg": None, "speed_avg": None, "congestion_avg": None,
                "per_lane": {}, "per_class": {}, "movements": {},
            })
            for mv_k, mv_v in counts.items():
                entry["movements"][mv_k] = entry["movements"].get(mv_k, 0) + mv_v
        for key, counts in se_counts.items():
            entry = merged.setdefault(key, {
                "bucket_ts": key[0], "feed_id": key[1], "samples": 0,
                "vehicles_avg": None, "speed_avg": None, "congestion_avg": None,
                "per_lane": {}, "per_class": {}, "movements": {},
            })
            entry["safety"] = dict(counts)

        sql = """INSERT OR REPLACE INTO metrics_rollups (
            bucket_ts, feed_id, samples, vehicles_avg, speed_avg,
            congestion_avg, per_lane, per_class, vru, movements, safety
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?)"""
        params = []
        for r in merged.values():
            params.append((
                int(r["bucket_ts"]), str(r["feed_id"]), int(r.get("samples") or 0),
                r.get("vehicles_avg"), r.get("speed_avg"), r.get("congestion_avg"),
                json.dumps(r.get("per_lane") or {}),
                json.dumps(r.get("per_class") or {}),
                json.dumps(r.get("vru") or {}),
                json.dumps(r.get("movements") or {}),
                json.dumps(r.get("safety") or {}),
            ))
        if not params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, params)
                    conn.commit()
            logger.info(
                f"Rolled up {len(params)} expired bucket rows into metrics_rollups "
                f"(retention={retention_days}d, bucket={bucket_seconds}s): "
                f"{len(raw_rows)} metrics / {len(mv_rows)} movements / {len(se_rows)} safety rows preserved"
            )
            return len(params)
        except Exception as e:
            logger.error(f"Failed to write metrics_rollups: {e}")
            return 0

    def prune_old_data(self, retention_days: int = 7,
                       bucket_seconds: Optional[int] = None) -> int:
        """Prunes time-series tables older than the specified number of days.

        vehicle_tracks (original) plus the 2026-12 expansion tables
        (location_metrics, track_summaries, safety_events, feed_health,
        weather_observations, movements) so a long-running box cannot grow
        them without bound. Each DELETE is independent: a failure on one
        table is logged and the rest still run. The expiring rows are first
        aggregated into metrics_rollups (rollup_expired_metrics), so the
        count/speed/turn-movement history outlives the raw window; without
        that call the 7-day delete would also erase every planning series.
        """
        cutoff_time = time.time() - (retention_days * 24 * 3600)
        rollup_rows = self.rollup_expired_metrics(
            retention_days=retention_days,
            bucket_seconds=bucket_seconds or self.rollup_bucket_seconds,
        )
        prune_targets = [
            ("vehicle_tracks", "timestamp"),
            ("location_metrics", "timestamp"),
            ("track_summaries", "last_seen"),
            ("negative_samples", "timestamp"),
            ("movements", "timestamp"),
            ("safety_events", "timestamp"),
            ("feed_health", "timestamp"),
            ("weather_observations", "timestamp"),
            ("feed_metrics", "timestamp"),
        ]
        total_deleted = 0
        for table, column in prune_targets:
            try:
                with self.lock:
                    with self._get_sqlite_connection() as conn:
                        cursor = conn.cursor()
                        cursor.execute(
                            f"DELETE FROM {table} WHERE {column} < ?",
                            (cutoff_time,),
                        )
                        deleted_count = cursor.rowcount or 0
                        conn.commit()
                total_deleted += deleted_count
                if deleted_count > 0:
                    logger.info(
                        f"Pruned {deleted_count} old records from {table} "
                        f"(older than {retention_days} days)."
                    )
            except Exception as e:
                logger.error(f"Error pruning {table}: {e}")
        if rollup_rows:
            logger.info(
                f"Prune cycle preserved {rollup_rows} 15-min bucket rows in "
                "metrics_rollups before deleting expired raw rows."
            )
        return total_deleted

    # --- Incident Management ---
    
    async def create_incident(self, incident_data: Dict) -> bool:
        """Creates a new incident record."""
        sql = """
        INSERT INTO incidents (
            id, feed_id, type, severity, description, status, timestamp, 
            created_at, updated_at, latitude, longitude, snapshot_path
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        try:
            params = (
                incident_data["id"],
                incident_data.get("feed_id"),
                incident_data["type"],
                incident_data["severity"],
                incident_data["description"],
                incident_data["status"],
                incident_data["timestamp"],
                incident_data["created_at"].isoformat(),
                incident_data["updated_at"].isoformat(),
                incident_data.get("latitude"),
                incident_data.get("longitude"),
                incident_data.get("snapshot_path")
            )
            await asyncio.to_thread(self._execute_write, sql, params)
            return True
        except Exception as e:
            logger.error(f"Error creating incident: {e}")
            return False

    async def update_incident(self, incident_id: str, updates: Dict) -> bool:
        """Updates an existing incident."""
        if not updates:
            return True
            
        set_clauses = []
        params = []
        
        for key, value in updates.items():
            set_clauses.append(f"{key} = ?")
            params.append(value)
            
        params.append(incident_id)
        sql = f"UPDATE incidents SET {', '.join(set_clauses)} WHERE id = ?"
        
        try:
            await asyncio.to_thread(self._execute_write, sql, tuple(params))
            return True
        except Exception as e:
            logger.error(f"Error updating incident {incident_id}: {e}")
            return False

    async def get_incidents(self, limit: int = 100, offset: int = 0, filters: Dict = None) -> List[Dict]:
        """Retrieves a list of incidents with optional filtering."""
        base_query = "SELECT * FROM incidents WHERE 1=1"
        params = []
        
        if filters:
            if filters.get("status"):
                base_query += " AND status = ?"
                params.append(filters["status"])
            if filters.get("severity"):
                base_query += " AND severity = ?"
                params.append(filters["severity"])
            if filters.get("type"):
                base_query += " AND type = ?"
                params.append(filters["type"])
                
        query = f"{base_query} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        
        try:
            return await asyncio.to_thread(self._execute_query, query, tuple(params))
        except Exception as e:
            logger.error(f"Error getting incidents: {e}")
            return []

    async def save_processed_video_metadata(self, entry) -> bool:
        """Persist a ProcessedVideo row after a recording finishes.

        AUDIT FIX (2026-08-24): video_processor.stop_recording called this method
        but it never existed — the AttributeError was swallowed and recording
        metadata was silently lost every time.
        """
        sql = """
        INSERT INTO processed_videos (stream_id, file_path, start_time, end_time, duration)
        VALUES (?, ?, ?, ?, ?)
        """
        try:
            await asyncio.to_thread(
                self._execute_write,
                sql,
                (
                    entry.stream_id,
                    entry.file_path,
                    entry.start_time.isoformat() if hasattr(entry.start_time, "isoformat") else str(entry.start_time),
                    entry.end_time.isoformat() if hasattr(entry.end_time, "isoformat") else str(entry.end_time),
                    float(entry.duration),
                ),
            )
            return True
        except Exception as e:
            logger.error(f"Error saving processed video metadata: {e}")
            return False

    async def get_processed_videos(self, stream_id: Optional[str] = None, limit: int = 100, offset: int = 0) -> List[Dict]:
        """Retrieve processed-video metadata rows (newest first)."""
        query = "SELECT * FROM processed_videos"
        params: List = []
        if stream_id:
            query += " WHERE stream_id = ?"
            params.append(stream_id)
        query += " ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        try:
            return await asyncio.to_thread(self._execute_query, query, tuple(params))
        except Exception as e:
            logger.error(f"Error getting processed videos: {e}")
            return []

    async def get_incident_by_id(self, incident_id: str) -> Optional[Dict]:
        query = "SELECT * FROM incidents WHERE id = ?"
        try:
            results = await asyncio.to_thread(self._execute_query, query, (incident_id,))
            return results[0] if results else None
        except Exception as e:
            logger.error(f"Error getting incident {incident_id}: {e}")
            return None

    async def get_incidents_by_ids(self, incident_ids: List[str]) -> List[Dict]:
        """Fetch many incidents in one query (bulk escalation polling)."""
        if not incident_ids:
            return []
        placeholders = ",".join("?" for _ in incident_ids)
        query = f"SELECT * FROM incidents WHERE id IN ({placeholders})"
        try:
            return await asyncio.to_thread(
                self._execute_query, query, tuple(incident_ids)
            )
        except Exception as e:
            logger.error(f"Error getting incidents by ids: {e}")
            return []

    def _validate_query(self, query: str, params: tuple):
        """Validates query for potential SQL injection risks."""
        unsafe_keywords = ['DROP ', 'TRUNCATE ', 'DELETE FROM', 'ALTER TABLE']
        upper_query = query.upper()
        if any(keyword in upper_query for keyword in unsafe_keywords):
            if not params:
                logger.error(f"Potentially unsafe query without parameters: {query}")
                raise ValueError("Unsafe query detected: potentially destructive command without parameters")

    def _execute_write(self, sql: str, params: tuple):
        """Helper for synchronous write operations."""
        self._validate_query(sql, params)
        with self.lock:
            with self._get_sqlite_connection() as conn:
                conn.execute(sql, params)
                conn.commit()

    db_write_retry_decorator = retry(
        wait=wait_exponential(multiplier=0.2, min=0.2, max=3),
        stop=stop_after_attempt(4),
        retry=retry_if_exception_type(sqlite3.OperationalError),
    )

    @db_write_retry_decorator
    def save_vehicle_data_batch(self, vehicle_data_list: List[Dict]) -> int:
        """Saves a batch of vehicle tracking data in a single transaction."""
        if not vehicle_data_list:
            return 0
        
        sql = """INSERT OR REPLACE INTO vehicle_tracks (
            feed_id, track_id, timestamp, global_vehicle_id, class_id, confidence,
            bbox_x1, bbox_y1, bbox_x2, bbox_y2, center_x, center_y,
            speed, acceleration, lane, direction, license_plate, ocr_confidence, 
            car_model, car_model_confidence, car_color, flags
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        
        batch_params = []
        for vd in vehicle_data_list:
            bbox = vd.get("bbox", [None] * 4)
            center = vd.get("centroid") or vd.get("center") or [None] * 2
            flags_val = vd.get("flags", "")
            if isinstance(flags_val, (set, list)):
                flags_str = ",".join(sorted(list(flags_val)))
            else:
                flags_str = str(flags_val)

            params = (
                vd.get("feed_id", "unknown"),
                vd.get("track_id") or vd.get("vehicle_id"),
                vd.get("timestamp", time.time()),
                vd.get("global_vehicle_id"),
                vd.get("class_id"),
                vd.get("confidence"),
                bbox[0], bbox[1], bbox[2], bbox[3],
                center[0], center[1],
                vd.get("speed"),
                vd.get("acceleration"),
                vd.get("lane"),
                vd.get("direction"),
                vd.get("license_plate"),
                vd.get("ocr_confidence"),
                vd.get("car_model"),
                vd.get("car_model_confidence"),
                vd.get("car_color"),
                flags_str,
            )
            batch_params.append(params)

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            
            # --- DUAL WRITE TO TIMESCALEDB ---
            if self.timescale_engine:
                asyncio.create_task(self._save_to_timescale_batch(vehicle_data_list))
                
            return len(batch_params)
        except Exception as e:
            logger.error(f"DB batch save failed: {e}")
            if isinstance(e, sqlite3.OperationalError):
                raise
            return 0

    async def _save_to_timescale_batch(self, vehicle_data_list: List[Dict]):
        """Asynchronously saves a batch of data to TimescaleDB."""
        if not self.timescale_engine:
            return

        sql = text("""
            INSERT INTO vehicle_tracks (
                feed_id, track_id, timestamp, global_vehicle_id, class_id, 
                confidence, center_x, center_y, speed, lane, direction, license_plate
            ) VALUES (
                :feed_id, :track_id, :timestamp, :global_vehicle_id, :class_id,
                :confidence, :center_x, :center_y, :speed, :lane, :direction, :license_plate
            )
        """)
        
        try:
            async with self.timescale_engine.begin() as conn:
                params = []
                for vd in vehicle_data_list:
                    center = vd.get("centroid") or vd.get("center") or [None, None]
                    ts = datetime.fromtimestamp(vd.get("timestamp", time.time()), tz=timezone.utc)
                    
                    params.append({
                        "feed_id": vd.get("feed_id", "unknown"),
                        "track_id": str(vd.get("track_id") or vd.get("vehicle_id")),
                        "timestamp": ts,
                        "global_vehicle_id": vd.get("global_vehicle_id"),
                        "class_id": vd.get("class_id"),
                        "confidence": vd.get("confidence"),
                        "center_x": center[0],
                        "center_y": center[1],
                        "speed": vd.get("speed"),
                        "lane": vd.get("lane"),
                        "direction": vd.get("direction"),
                        "license_plate": vd.get("license_plate")
                    })
                
                await conn.execute(sql, params)
        except Exception as e:
            logger.error(f"TimescaleDB batch save failed: {e}")

    async def save_location_metrics_batch(self, metrics_list: List[Dict]) -> int:
        """Saves a batch of aggregated location metrics.

        Writes SQLite ALWAYS (the deployment default) and dual-writes
        TimescaleDB when one is configured. This method used to early-return
        unless a TimescaleDB engine existed, so on the Kaggle/SQLite deploy
        the analytics service computed a location row every frame, logged
        "Flushed N metrics to database", and silently discarded every one --
        no durable congestion history existed anywhere. The `extra` JSON
        (lane_occupancy / queue_lengths, computed by the analytics buffer
        but previously dropped even on the Timescale path) is persisted too.
        """
        if not metrics_list:
            return 0

        sql = """INSERT OR REPLACE INTO location_metrics (
            location_id, timestamp, vehicle_count, average_speed,
            congestion_score, latitude, longitude, extra
        ) VALUES (?,?,?,?,?,?,?,?)"""

        rows = []
        for m in metrics_list:
            if not isinstance(m, dict):
                continue
            ts = m.get("timestamp")
            if isinstance(ts, datetime):
                ts_epoch = ts.timestamp()
            elif isinstance(ts, (int, float)) and not isinstance(ts, bool):
                ts_epoch = float(ts)
            else:
                try:
                    ts_epoch = datetime.fromisoformat(
                        str(ts).replace("Z", "+00:00")
                    ).timestamp()
                except ValueError:
                    ts_epoch = time.time()
            extra = m.get("extra_data")
            if isinstance(extra, (list, dict)):
                extra = json.dumps(extra, default=float)
            rows.append((
                m.get("id"),
                ts_epoch,
                m.get("vehicle_count"),
                m.get("average_speed"),
                m.get("congestion_score"),
                m.get("latitude"),
                m.get("longitude"),
                extra,
            ))

        written = 0
        if rows:
            try:
                with self.lock:
                    with self._get_sqlite_connection() as conn:
                        conn.executemany(sql, rows)
                        conn.commit()
                written = len(rows)
            except Exception as e:
                logger.error(f"SQLite location_metrics batch save failed: {e}")

        if self.timescale_engine:
            ts_sql = text("""
                INSERT INTO location_metrics (
                    location_id, timestamp, vehicle_count, average_speed,
                    congestion_score, latitude, longitude, extra
                ) VALUES (
                    :location_id, :timestamp, :vehicle_count, :average_speed,
                    :congestion_score, :latitude, :longitude, :extra
                )
            """)
            try:
                async with self.timescale_engine.begin() as conn:
                    params = []
                    for m in metrics_list:
                        if not isinstance(m, dict):
                            continue
                        ts = m.get("timestamp")
                        if isinstance(ts, datetime):
                            pass
                        elif isinstance(ts, (int, float)) and not isinstance(ts, bool):
                            ts = datetime.fromtimestamp(ts, tz=timezone.utc)
                        elif isinstance(ts, str):
                            try:
                                ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                            except ValueError:
                                ts = datetime.now(timezone.utc)
                        else:
                            ts = datetime.now(timezone.utc)
                        extra = m.get("extra_data")
                        if isinstance(extra, (list, dict)):
                            extra = json.dumps(extra, default=float)
                        params.append({
                            "location_id": m.get("id"),
                            "timestamp": ts,
                            "vehicle_count": m.get("vehicle_count"),
                            "average_speed": m.get("average_speed"),
                            "congestion_score": m.get("congestion_score"),
                            "latitude": m.get("latitude"),
                            "longitude": m.get("longitude"),
                            "extra": extra,
                        })
                    await conn.execute(ts_sql, params)
                    logger.info(f"Saved {len(params)} location metrics to TimescaleDB.")
            except Exception as e:
                logger.error(f"Failed to save location metrics to TimescaleDB: {e}")

        return written

    async def get_location_metrics(self, location_id: str, hours: int = 24) -> List[Dict]:
        """Retrieves historical location metrics.

        TimescaleDB first when configured; SQLite fallback (rows are stored
        with epoch-float timestamps like every other SQLite table here, and
        returned as UTC datetimes so callers' isoformat() keeps working).
        """
        if self.timescale_engine:
            start_time = datetime.now(timezone.utc) - timedelta(hours=hours)
            sql = text("""
                SELECT * FROM location_metrics
                WHERE location_id = :location_id
                AND timestamp >= :start_time
                ORDER BY timestamp ASC
            """)
            try:
                async with self.timescale_engine.connect() as conn:
                    result = await conn.execute(sql, {"location_id": location_id, "start_time": start_time})
                    return [dict(row._mapping) for row in result]
            except Exception as e:
                logger.error(f"Failed to query location metrics from TimescaleDB: {e}")
                return []

        if not self.sqlite_db_path:
            return []

        start_ts = time.time() - (hours * 3600)
        sql = """SELECT location_id, timestamp, vehicle_count, average_speed,
                 congestion_score, latitude, longitude, extra
                 FROM location_metrics
                 WHERE location_id = ? AND timestamp >= ?
                 ORDER BY timestamp ASC"""
        try:
            results = []
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, (location_id, start_ts))
                    rows = cursor.fetchall()
            for row in rows:
                ts = row["timestamp"]
                extra = row["extra"]
                if isinstance(extra, str) and extra:
                    try:
                        extra = json.loads(extra)
                    except ValueError:
                        extra = None
                results.append({
                    "location_id": row["location_id"],
                    "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc)
                    if isinstance(ts, (int, float)) else ts,
                    "vehicle_count": row["vehicle_count"],
                    "average_speed": row["average_speed"],
                    "congestion_score": row["congestion_score"],
                    "latitude": row["latitude"],
                    "longitude": row["longitude"],
                    "extra": extra if isinstance(extra, dict) else None,
                })
            return results
        except Exception as e:
            logger.error(f"SQLite location_metrics query failed: {e}")
            return []

    async def get_history_stats(self, feed_id: str, hours: int = 24) -> List[Dict]:
        """
        Retrieves historical statistics (vehicle count, speed).
        Tries TimescaleDB 'location_metrics' first.
        Falls back to aggregating 'vehicle_tracks' in SQLite.
        """
        # 1. Try TimescaleDB (if configured and data exists)
        if self.timescale_engine:
            try:
                metrics = await self.get_location_metrics(feed_id, hours)
                if metrics:
                    return metrics
            except Exception as e:
                logger.warning(f"TimescaleDB history fetch failed, falling back to SQLite: {e}")

        # 2. Fallback to SQLite Aggregation
        if not self.sqlite_db_path:
             return []

        # Calculate start timestamp
        start_ts = time.time() - (hours * 3600)
        
        sql = """
            SELECT 
                cast(timestamp / 3600 as int) * 3600 as time_bucket, -- Group by hour
                count(distinct track_id) as vehicle_count,
                avg(speed) as average_speed
            FROM vehicle_tracks
            WHERE feed_id = ? AND timestamp >= ?
            GROUP BY time_bucket
            ORDER BY time_bucket ASC
        """
        
        try:
            results = []
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, (feed_id, start_ts))
                    rows = cursor.fetchall()
                    
                    for row in rows:
                        # Row keys depend on row_factory, usually case-insensitive or index
                        # Using numeric indices is safer if row_factory varies
                        ts = row[0]
                        count = row[1]
                        speed = row[2] if row[2] is not None else 0.0
                        
                        results.append({
                            "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc),
                            "vehicle_count": count,
                            "average_speed": speed,
                            "congestion_score": 0.0 # Not easily calculable from raw tracks
                        })
            return results
        except Exception as e:
            logger.error(f"SQLite aggregation failed: {e}")
            return []

    async def get_feed_metrics_range(self, feed_id: str, start_ts: float, end_ts: float) -> List[Dict]:
        """
        Per-frame feed_metrics rows for a feed within [start_ts, end_ts] (epoch
        seconds). Powers the /analyze/* endpoints. TimescaleDB first (if
        configured), SQLite fallback. Rows: {timestamp(datetime), vehicle_count,
        average_speed, congestion_score, extra(dict|None)}.
        """
        if self.timescale_engine and self.timescale_session_factory:
            try:
                async with self.timescale_session_factory() as session:
                    res = await session.execute(text("""
                        SELECT timestamp, vehicles_count, avg_speed, congestion_level, extra
                        FROM feed_metrics
                        WHERE feed_id = :feed_id
                          AND timestamp >= to_timestamp(:start_ts)
                          AND timestamp <= to_timestamp(:end_ts)
                        ORDER BY timestamp ASC
                    """), {"feed_id": feed_id, "start_ts": start_ts, "end_ts": end_ts})
                    rows = [dict(r._mapping) for r in res.fetchall()]
                if rows:
                    return [
                        {
                            "timestamp": r.get("timestamp"),
                            "vehicle_count": r.get("vehicles_count"),
                            "average_speed": r.get("avg_speed"),
                            "congestion_score": r.get("congestion_level"),
                            "extra": _parse_json_extra(r.get("extra")),
                        }
                        for r in rows
                    ]
            except Exception as e:
                logger.warning(f"TimescaleDB feed_metrics range fetch failed, falling back to SQLite: {e}")

        if not self.sqlite_db_path:
            return []

        sql = """
            SELECT timestamp, vehicles_count, avg_speed, congestion_level, extra
            FROM feed_metrics
            WHERE feed_id = ? AND timestamp >= ? AND timestamp <= ?
            ORDER BY timestamp ASC
        """
        try:
            results = []
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, (feed_id, start_ts, end_ts))
                    rows = cursor.fetchall()
                    for row in rows:
                        ts = row[0]
                        results.append({
                            "timestamp": datetime.fromtimestamp(ts, tz=timezone.utc) if isinstance(ts, (int, float)) else ts,
                            "vehicle_count": row[1],
                            "average_speed": row[2],
                            "congestion_score": row[3],
                            "extra": _parse_json_extra(row[4]),
                        })
            return results
        except Exception as e:
            logger.error(f"SQLite feed_metrics range failed: {e}")
            return []

    @db_write_retry_decorator
    def save_vehicle_data(self, vd: Dict) -> bool:
        # ... (This method remains unchanged)
        sql = """INSERT OR REPLACE INTO vehicle_tracks (
            feed_id,track_id,timestamp,class_id,confidence,bbox_x1,bbox_y1,bbox_x2,bbox_y2,center_x,center_y,
            speed,acceleration,lane,direction,license_plate,ocr_confidence, car_model, car_model_confidence, car_color, flags
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        try:
            bbox = vd.get("bbox", [None] * 4)
            center = vd.get("center", [None] * 2)
            flags_str = ",".join(sorted(list(vd.get("flags", set()))))
            params = (
                vd.get("feed_id", "unknown"),
                vd.get("track_id"),
                vd.get("timestamp", time.time()),
                vd.get("class_id"),
                vd.get("confidence"),
                bbox[0],
                bbox[1],
                bbox[2],
                bbox[3],
                center[0],
                center[1],
                vd.get("speed"),
                vd.get("acceleration"),
                vd.get("lane"),
                vd.get("direction"),
                vd.get("license_plate"),
                vd.get("ocr_confidence"),
                vd.get("car_model"),
                vd.get("car_model_confidence"),
                vd.get("car_color"),
                flags_str,
            )
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.execute(sql, params)
            return True
        except RetryError as e:
            logger.error(
                f"DB save_vehicle_data failed retries: {e}. TrackID: {vd.get('track_id')}"
            )
            return False
        except sqlite3.Error as e:
            logger.error(
                f"DB error saving vehicle: {e} - TrackID: {vd.get('track_id')}",
                exc_info=True,
            )
            if isinstance(e, sqlite3.OperationalError):
                raise  # Re-raise to be caught by tenacity
            else:
                raise DatabaseError(f"Failed save vehicle: {e}") from e

    @db_write_retry_decorator
    def upsert_identified_vehicles_batch(self, vehicles_list: List[Dict]) -> int:
        """Upserts a batch of vehicle identification records based on license plate."""
        if not vehicles_list:
            return 0

        sql = """
        INSERT INTO identified_vehicles (
            license_plate, appearance_id, vehicle_type, make, model, color, 
            first_seen, last_seen, reid_gallery, flags, total_detections
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(license_plate) DO UPDATE SET
            appearance_id = COALESCE(excluded.appearance_id, identified_vehicles.appearance_id),
            vehicle_type = COALESCE(excluded.vehicle_type, identified_vehicles.vehicle_type),
            make = COALESCE(excluded.make, identified_vehicles.make),
            model = COALESCE(excluded.model, identified_vehicles.model),
            color = COALESCE(excluded.color, identified_vehicles.color),
            reid_gallery = COALESCE(excluded.reid_gallery, identified_vehicles.reid_gallery),
            last_seen = excluded.last_seen,
            total_detections = identified_vehicles.total_detections + 1,
            flags = COALESCE(excluded.flags, identified_vehicles.flags)
        """
        
        batch_params = []
        for vd in vehicles_list:
            lp = vd.get("license_plate")
            if not lp or lp == "Unknown":
                continue
                
            gallery_blob = None
            gallery = vd.get("embedding_gallery")
            if gallery:
                try:
                    import numpy as np
                    gallery_blob = np.array(gallery, dtype=np.float32).tobytes()
                except Exception as e:
                    logger.warning(f"Failed to serialize ReID gallery for {lp}: {e}")

            now = vd.get("timestamp", time.time())
            params = (
                lp,
                vd.get("appearance_id") or vd.get("global_vehicle_id"),
                vd.get("vehicle_type"),
                vd.get("make"),
                vd.get("model"),
                vd.get("color"),
                now, # first_seen
                now, # last_seen
                gallery_blob,
                vd.get("flags")
            )
            batch_params.append(params)

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Error batch upserting identified vehicles: {e}")
            raise DatabaseError(f"Batch upsert failed: {e}") from e

    @db_write_retry_decorator
    def upsert_identified_vehicle(self, vehicle_data: Dict) -> bool:
        """Upserts a vehicle identification record based on license plate."""
        sql = """
        INSERT INTO identified_vehicles (
            license_plate, appearance_id, vehicle_type, make, model, color, 
            first_seen, last_seen, reid_gallery, flags, total_detections
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(license_plate) DO UPDATE SET
            appearance_id = COALESCE(excluded.appearance_id, identified_vehicles.appearance_id),
            vehicle_type = COALESCE(excluded.vehicle_type, identified_vehicles.vehicle_type),
            make = COALESCE(excluded.make, identified_vehicles.make),
            model = COALESCE(excluded.model, identified_vehicles.model),
            color = COALESCE(excluded.color, identified_vehicles.color),
            reid_gallery = COALESCE(excluded.reid_gallery, identified_vehicles.reid_gallery),
            last_seen = excluded.last_seen,
            total_detections = identified_vehicles.total_detections + 1,
            flags = COALESCE(excluded.flags, identified_vehicles.flags)
        """
        try:
            lp = vehicle_data.get("license_plate")
            if not lp or lp == "Unknown":
                return False
                
            gallery_blob = None
            gallery = vehicle_data.get("embedding_gallery")
            if gallery:
                try:
                    import numpy as np
                    gallery_blob = np.array(gallery, dtype=np.float32).tobytes()
                except Exception as e:
                    logger.warning(f"Failed to serialize ReID gallery for {lp}: {e}")

            now = vehicle_data.get("timestamp", time.time())
            params = (
                lp,
                vehicle_data.get("appearance_id") or vehicle_data.get("global_vehicle_id"),
                vehicle_data.get("vehicle_type"),
                vehicle_data.get("make"),
                vehicle_data.get("model"),
                vehicle_data.get("color"),
                now, # first_seen
                now, # last_seen
                gallery_blob,
                vehicle_data.get("flags")
            )
            
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.execute(sql, params)
            return True
        except Exception as e:
            logger.error(f"Error upserting identified vehicle {vehicle_data.get('license_plate')}: {e}")
            return False

    def insert_negative_samples_batch(self, rows: List[Dict]) -> int:
        """Append hard-negative sample manifest rows (model improvement
        loop). Append-only: each row is one captured frame's index entry
        (image written to disk by the worker). Malformed rows (no
        feed_id/frame_index) are skipped, never raising."""
        if not rows:
            return 0
        sql = """INSERT INTO negative_samples (
            timestamp, feed_id, frame_index, image_path, n_band_detections,
            n_detections, band_conf_min, band_conf_max, meta
        ) VALUES (?,?,?,?,?,?,?,?,?)"""
        batch_params = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("feed_id") or r.get("frame_index") is None:
                continue
            try:
                frame_index = int(r.get("frame_index"))
            except (TypeError, ValueError):
                continue
            meta = r.get("meta")
            try:
                n_band = int(r.get("n_band_detections") or 0)
                n_total = int(r.get("n_detections") or 0)
            except (TypeError, ValueError):
                n_band = n_total = 0
            batch_params.append((
                r.get("timestamp", time.time()),
                str(r.get("feed_id")),
                frame_index,
                r.get("image_path"),
                n_band,
                n_total,
                r.get("band_conf_min"),
                r.get("band_conf_max"),
                json.dumps(meta) if isinstance(meta, dict) else (meta if isinstance(meta, str) else None),
            ))
        if not batch_params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to insert negative samples batch: {e}")
            raise DatabaseError(f"insert_negative_samples_batch failed: {e}")

    def get_negative_samples(self, feed_id: Optional[str] = None, hours: int = 24,
                             limit: int = 200) -> List[Dict]:
        """Recent hard-negative samples (the labeling queue), newest first.
        Degrades to [] on error, never raises -- the labeling UI reads this."""
        cutoff = time.time() - (max(1, int(hours)) * 3600)
        where = ["timestamp >= ?"]
        params: List[Any] = [cutoff]
        if feed_id:
            where.append("feed_id = ?")
            params.append(str(feed_id))
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT timestamp, feed_id, frame_index, image_path, "
                        "n_band_detections, n_detections, band_conf_min, band_conf_max, meta "
                        "FROM negative_samples WHERE " + " AND ".join(where) +
                        " ORDER BY timestamp DESC LIMIT ?",
                        tuple(params) + (int(limit),),
                    )
                    rows = cursor.fetchall()
        except Exception as e:
            logger.error(f"SQLite negative samples query failed: {e}")
            return []
        out = []
        for r in rows:
            meta = r[8]
            if isinstance(meta, str) and meta:
                try:
                    meta = json.loads(meta)
                except ValueError:
                    pass
            out.append({
                "timestamp": r[0], "feed_id": r[1], "frame_index": r[2],
                "image_path": r[3], "n_band_detections": r[4],
                "n_detections": r[5], "band_conf_min": r[6],
                "band_conf_max": r[7], "meta": meta,
            })
        return out

    def save_movements_batch(self, rows: List[Dict]) -> int:
        """Insert completed turning-movement rows (CoreModule expiry hook).

        Append-only: one row per classified track expiry (a track is
        classified once, then its path is stripped). Timestamp defaults
        to the track's last_seen so the movement's position on the clock
        matches the track_summaries row for the same vehicle.
        """
        if not rows:
            return 0
        sql = """INSERT INTO movements (
            timestamp, feed_id, track_id, global_vehicle_id, class_id,
            class_name, movement, turn_deg, from_lane, to_lane,
            chord_px, path_px, samples, directness, duration_s
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"""
        batch_params = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("feed_id") or not r.get("track_id"):
                continue
            if r.get("movement") not in ("through", "left", "right", "u_turn"):
                continue
            batch_params.append((
                r.get("timestamp", r.get("last_seen", time.time())),
                r.get("feed_id"),
                str(r.get("track_id")),
                str(r.get("global_vehicle_id") or "") or None,
                r.get("class_id"),
                r.get("class_name"),
                r.get("movement"),
                r.get("turn_deg"),
                r.get("from_lane"),
                r.get("to_lane"),
                r.get("chord_px"),
                r.get("path_px"),
                r.get("samples"),
                r.get("directness"),
                r.get("duration_s"),
            ))
        if not batch_params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to save movements batch: {e}")
            raise DatabaseError(f"save_movements_batch failed: {e}")

    @db_write_retry_decorator
    def save_reid_identity(self, global_id: str, embeddings: Any, metadata: Dict, last_seen: float) -> bool:
        """Saves a ReID identity with its gallery of embeddings."""
        sql = """
        INSERT INTO reid_identities (global_id, embeddings, metadata, last_seen)
        VALUES (?, ?, ?, ?)
        ON CONFLICT(global_id) DO UPDATE SET
            embeddings = excluded.embeddings,
            metadata = excluded.metadata,
            last_seen = excluded.last_seen
        """
        try:
            import numpy as np
            if isinstance(embeddings, np.ndarray):
                # Always persist float32: readers decode with np.frombuffer
                # float32, so raw fp16 bytes would look like half-sized dims.
                emb_bytes = embeddings.astype(np.float32, copy=False).tobytes()
            elif isinstance(embeddings, (list, tuple)):
                emb_bytes = np.array(embeddings, dtype=np.float32).tobytes()
            else:
                emb_bytes = bytes(embeddings)
                
            params = (
                global_id,
                emb_bytes,
                json.dumps(metadata),
                last_seen
            )
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.execute(sql, params)
            return True
        except Exception as e:
            logger.error(f"Error saving ReID identity {global_id}: {e}")
            return False

    def prune_reid_identities(self, keep: int = 5000, max_age_seconds: float = 14400.0) -> int:
        """Prune the reid_identities table to the gallery bound.

        Deletes rows older than max_age_seconds, then caps the table to the
        `keep` most-recently-seen rows so the DB mirrors the in-memory
        gallery's TTL + max_gallery_size eviction instead of growing
        unbounded (reads already LIMIT, but the table itself never shrank).
        SQLite path only -- reid_identities is created/read/written solely
        via _get_sqlite_connection in this codebase.
        """
        now = time.time()
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "DELETE FROM reid_identities WHERE last_seen < ?",
                        (now - float(max_age_seconds),),
                    )
                    deleted = cursor.rowcount or 0
                    cursor.execute(
                        "DELETE FROM reid_identities WHERE global_id NOT IN "
                        "(SELECT global_id FROM reid_identities ORDER BY last_seen DESC LIMIT ?)",
                        (int(keep),),
                    )
                    deleted += cursor.rowcount or 0
                    conn.commit()
            if deleted:
                logger.info(
                    f"Pruned {deleted} reid_identities rows (keep={keep}, max_age_seconds={max_age_seconds})."
                )
            return deleted
        except Exception as e:
            logger.error(f"Error pruning reid_identities: {e}")
            return 0

    def get_recent_reid_identities(self, limit: int = 1000) -> List[Dict]:
        """Retrieves recent ReID identities for warm start."""
        sql = "SELECT * FROM reid_identities ORDER BY last_seen DESC LIMIT ?"
        try:
            results = []
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, (limit,))
                    rows = cursor.fetchall()
                    for row in rows:
                        results.append({
                            "global_id": row["global_id"],
                            "embeddings": row["embeddings"], # bytes
                            "metadata": json.loads(row["metadata"]) if row["metadata"] else {},
                            "last_seen": row["last_seen"]
                        })
            return results
        except Exception as e:
            logger.error(f"Error getting recent ReID identities: {e}")
            return []

    async def get_reid_identity(self, global_id: str) -> Optional[Dict]:
        """Retrieves a specific ReID identity by global_id."""
        sql = "SELECT * FROM reid_identities WHERE global_id = ?"
        try:
            results = await asyncio.to_thread(self._execute_query, sql, (global_id,))
            if results:
                row = results[0]
                return {
                    "global_id": row["global_id"],
                    "embeddings": row["embeddings"], # bytes
                    "metadata": json.loads(row["metadata"]) if row["metadata"] else {},
                    "last_seen": row["last_seen"]
                }
            return None
        except Exception as e:
            logger.error(f"Error getting ReID identity {global_id}: {e}")
            return None

    async def save_alert(self, alert: Alert):
        """
        Saves an Alert object to the SQLite database.
        """
        logger.info(f"Saving alert with severity {alert.severity} to database.")
        sql = """INSERT INTO alerts (timestamp, severity, feed_id, message, latitude, longitude, details, acknowledged, acknowledged_by, acknowledged_at, source_component, tags)
                 VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""

        try:
            # Convert timestamp to Unix timestamp (float)
            timestamp_float = alert.timestamp.timestamp() if alert.timestamp else None
            acknowledged_at_float = alert.acknowledged_at.timestamp() if alert.acknowledged_at else None

            # Serialize details and tags to JSON strings
            details_json = json.dumps(alert.details) if alert.details is not None else None
            tags_json = json.dumps(alert.tags) if alert.tags is not None else None

            params = (
                timestamp_float,
                alert.severity.value, # Use the enum value
                alert.feed_id,
                alert.message,
                alert.latitude,
                alert.longitude,
                details_json,
                int(alert.acknowledged), # Convert boolean to integer
                alert.acknowledged_by,
                acknowledged_at_float,
                alert.source_component,
                tags_json,
            )
            log_id = await asyncio.to_thread(self._execute_save_alert, sql, params)
            logger.info(f"Alert saved successfully with log_id: {log_id}")
            return log_id
        except Exception as e:
            logger.error(f"Error saving alert to database: {e}", exc_info=True)
            raise DatabaseError(f"Failed to save alert: {e}") from e

    def insert_alerts_batch(self, alert_data_list: list) -> int:
        """Synchronously inserts a batch of alert dicts into the alerts table.
        
        Each dict should have keys: timestamp, severity, feed_id, message, details.
        Missing keys are filled with safe defaults.
        """
        if not alert_data_list:
            return 0

        sql = """INSERT INTO alerts (timestamp, severity, feed_id, message, details, acknowledged)
                 VALUES (?, ?, ?, ?, ?, 0)"""

        batch_params = []
        for alert in alert_data_list:
            if not isinstance(alert, dict):
                logger.warning(f"Skipping non-dict alert data: {type(alert).__name__}")
                continue
            batch_params.append((
                alert.get("timestamp", time.time()),
                alert.get("severity", "WARNING"),
                alert.get("feed_id"),
                alert.get("message", "No message"),
                alert.get("details"),
            ))

        if not batch_params:
            return 0

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            logger.debug(f"Batch inserted {len(batch_params)} alerts.")
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to batch insert alerts: {e}", exc_info=True)
            raise DatabaseError(f"Batch alert insert failed: {e}") from e

    def save_feed_metrics_batch(self, metrics_list: List[Dict]) -> int:
        """Saves a batch of feed metrics to the database.
        
        Each dict should have: feed_id, timestamp, and optional metrics fields.
        """
        if not metrics_list:
            return 0
        
        sql = """INSERT OR REPLACE INTO feed_metrics (
            feed_id, timestamp, vehicles_count, lanes_count, avg_speed,
            congestion_level, latitude, longitude, anomalies, extra
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        
        batch_params = []
        import json
        for m in metrics_list:
            if not isinstance(m, dict):
                logger.warning(f"Skipping non-dict feed_metrics data: {type(m).__name__}")
                continue
            anomalies = m.get("anomalies")
            if isinstance(anomalies, (list, dict)):
                # default=float: anomaly payloads may carry numpy scalars
                # (np.float32 centroids etc.) that plain dumps() rejects.
                anomalies = json.dumps(anomalies, default=float)
            extra = m.get("extra")
            if isinstance(extra, (list, dict)):
                extra = json.dumps(extra, default=float)
            
            params = (
                m.get("feed_id", "unknown"),
                m.get("timestamp", time.time()),
                m.get("vehicles_count"),
                m.get("lanes_count"),
                m.get("avg_speed"),
                m.get("congestion_level"),
                m.get("latitude"),
                m.get("longitude"),
                anomalies,
                extra,
            )
            batch_params.append(params)
        
        if not batch_params:
            return 0
        
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            
            if self.timescale_engine:
                asyncio.create_task(self._save_feed_metrics_to_timescale_batch(metrics_list))
            
            logger.debug(f"Batch inserted {len(batch_params)} feed metrics.")
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to batch insert feed_metrics: {e}", exc_info=True)
            raise DatabaseError(f"Batch feed_metrics insert failed: {e}") from e

    async def _save_feed_metrics_to_timescale_batch(self, metrics_list: List[Dict]):
        """Asynchronously saves a batch of feed metrics to TimescaleDB."""
        if not self.timescale_engine:
            return
        
        try:
            from sqlalchemy import text
            import json
            
            async with self.timescale_session_factory() as session:
                for m in metrics_list:
                    anomalies = m.get("anomalies")
                    if isinstance(anomalies, (list, dict)):
                        anomalies = json.dumps(anomalies, default=float)
                    extra = m.get("extra")
                    if isinstance(extra, (list, dict)):
                        extra = json.dumps(extra, default=float)
                    
                    sql = text("""
                        INSERT INTO feed_metrics (
                            feed_id, timestamp, vehicles_count, lanes_count, avg_speed,
                            congestion_level, latitude, longitude, anomalies, extra
                        ) VALUES (
                            :feed_id, :timestamp, :vehicles_count, :lanes_count, :avg_speed,
                            :congestion_level, :latitude, :longitude, :anomalies, :extra
                        )
                        ON CONFLICT (feed_id, timestamp) DO UPDATE SET
                            vehicles_count = EXCLUDED.vehicles_count,
                            lanes_count = EXCLUDED.lanes_count,
                            avg_speed = EXCLUDED.avg_speed,
                            congestion_level = EXCLUDED.congestion_level,
                            latitude = EXCLUDED.latitude,
                            longitude = EXCLUDED.longitude,
                            anomalies = EXCLUDED.anomalies,
                            extra = EXCLUDED.extra
                    """)
                    await session.execute(sql, {
                        "feed_id": m.get("feed_id", "unknown"),
                        "timestamp": m.get("timestamp", time.time()),
                        "vehicles_count": m.get("vehicles_count"),
                        "lanes_count": m.get("lanes_count"),
                        "avg_speed": m.get("avg_speed"),
                        "congestion_level": m.get("congestion_level"),
                        "latitude": m.get("latitude"),
                        "longitude": m.get("longitude"),
                        "anomalies": anomalies,
                        "extra": extra,
                    })
                await session.commit()
        except Exception as e:
            logger.error(f"TimescaleDB feed_metrics batch save failed: {e}")

    # ... (all your other synchronous and asynchronous database methods like get_alerts_filtered,
    #      save_alert, acknowledge_alert, get_raw_traffic_data_mongo, etc., remain here unchanged)

    async def get_alerts_filtered(
        self, filters: Dict, limit: int = 100, offset: int = 0
    ) -> List[Dict]:
        try:
            return await asyncio.to_thread(
                self._execute_get_alerts_filtered, filters, limit, offset
            )
        except sqlite3.Error as e:
            logger.error(f"DB error get_alerts_filtered: {e}", exc_info=True)
            return []
        except Exception as e:
            logger.error(
                f"Unexpected error in get_alerts_filtered via thread: {e}",
                exc_info=True,
            )
            raise DatabaseError(f"Failed to get alerts: {e}") from e
            return []

    def _execute_get_alerts_filtered(
        self, filters: Dict, limit: int, offset: int
    ) -> List[Dict]:
        # ... (implementation unchanged)
        base_q = "SELECT id, timestamp, severity, feed_id, message, latitude, longitude, details, acknowledged, acknowledged_by, acknowledged_at, source_component, tags FROM alerts WHERE 1=1"
        params = []
        conds = []
        if filters.get("acknowledged") is not None:
            conds.append("acknowledged = ?")
            params.append(1 if filters["acknowledged"] else 0)
        # Add other filters based on your needs, similar to below
        if filters.get("severity_in") is not None and isinstance(filters["severity_in"], list):
             placeholders = ','.join('?' * len(filters["severity_in"]))
             conds.append(f"severity IN ({placeholders})")
             params.extend(filters["severity_in"])
        # The alerts router passes severity / feed_id / search — honor them
        # (they were silently ignored, so the list endpoint never filtered).
        if filters.get("severity"):
            conds.append("severity = ?")
            params.append(filters["severity"])
        if filters.get("feed_id") is not None:
            conds.append("feed_id = ?")
            params.append(filters["feed_id"])
        if filters.get("search") and isinstance(filters["search"], str) and filters["search"].strip():
            conds.append("message LIKE ?")
            params.append(f"%{filters['search'].strip()}%")

        if filters.get("latitude") is not None and filters.get("longitude") is not None and filters.get("radius_km") is not None:
             # This is a very simplified bounding box approach; not a true radius
             # For simplicity, assuming filters['radius_km'] is used to create a bounding box            
             delta_lat = filters["radius_km"] / 111.0 # Approx degrees per km latitude
             delta_lon = filters["radius_km"] / (111.0 * abs(math.cos(math.radians(filters["latitude"])))) # Approx degrees per km longitude
             min_lat = filters["latitude"] - delta_lat
             max_lat = filters["latitude"] + delta_lat
             min_lon = filters["longitude"] - delta_lon
             max_lon = filters["longitude"] + delta_lon
             conds.append("(latitude BETWEEN ? AND ?) AND (longitude BETWEEN ? AND ?)")
             params.extend([min_lat, max_lat, min_lon, max_lon])
        # ... other filters
        if conds:
            base_q += " AND " + " AND ".join(conds)
        query = f"{base_q} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        with self._get_sqlite_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            return [dict(row) for row in cursor.fetchall()]

    def _execute_count_alerts_filtered(self, filters: Dict) -> int:
        # Restored method: the alerts router (GET /api/v1/alerts) and the
        # analytics KPI badge both call count_alerts_filtered; it was lost in
        # a refactor, so every call raised AttributeError and the router
        # turned it into a 500 ("Failed to retrieve alerts").
        # Column names come only from this fixed allowlist; all values are
        # parameterized.
        base_q = "SELECT COUNT(*) FROM alerts WHERE 1=1"
        params = []
        conds = []
        allowed_exact_match = {"feed_id"}
        if filters.get("acknowledged") is not None:
            conds.append("acknowledged = ?")
            params.append(1 if filters["acknowledged"] else 0)
        if filters.get("severity"):
            conds.append("severity = ?")
            params.append(filters["severity"])
        if filters.get("severity_in") and isinstance(filters["severity_in"], list) and len(filters["severity_in"]) > 0:
            placeholders = ", ".join("?" for _ in filters["severity_in"])
            conds.append(f"severity IN ({placeholders})")
            params.extend(filters["severity_in"])
        for k, v in filters.items():
            if k in allowed_exact_match and v is not None:
                conds.append(f"{k} = ?")
                params.append(v)
            elif k == "search" and isinstance(v, str) and v.strip():
                conds.append("message LIKE ?")
                params.append(f"%{v.strip()}%")
            elif k == "start_time" and isinstance(v, (int, float)):
                conds.append("timestamp >= ?")
                params.append(v)
            elif k == "end_time" and isinstance(v, (int, float)):
                conds.append("timestamp <= ?")
                params.append(v)
        if conds:
            base_q += " AND " + " AND ".join(conds)
        with self._get_sqlite_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(base_q, params)
            row = cursor.fetchone()
            return row[0] if row else 0

    async def count_alerts_filtered(self, filters: Dict) -> int:
        # Counts feed pagination totals and KPI badges — a DB error here
        # must degrade to 0, never raise into a 500.
        try:
            return await asyncio.to_thread(self._execute_count_alerts_filtered, filters)
        except sqlite3.Error as e:
            logger.error(f"DB error count_alerts_filtered: {e}", exc_info=True)
            return 0
        except Exception as e:
            logger.error(f"Unexpected error in count_alerts_filtered via thread: {e}", exc_info=True)
            return 0

    def _execute_save_alert(self, sql: str, params: tuple):
        """Synchronous execution of saving an alert."""
        self._validate_query(sql, params)
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, params)
                    conn.commit()
        except sqlite3.Error as e:
            logger.error(f"SQLite error during _execute_save_alert: {e}", exc_info=True)
            raise
        except Exception as e:
            logger.error(f"Error during _execute_save_alert: {e}", exc_info=True)
            raise

    def _execute_acknowledge_alert(self, alert_id: int, acknowledge: bool) -> bool:
        """Synchronous UPDATE of an alert's acknowledgement state. Returns True if the row exists."""
        acknowledged_at = time.time() if acknowledge else None
        sql = "UPDATE alerts SET acknowledged = ?, acknowledged_at = ? WHERE id = ?"
        params = (1 if acknowledge else 0, acknowledged_at, alert_id)
        self._validate_query(sql, params)
        with self.lock:
            with self._get_sqlite_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(sql, params)
                conn.commit()
                return cursor.rowcount > 0

    async def acknowledge_alert(self, alert_id: int, acknowledge: bool) -> bool:
        """Sets an alert's acknowledgement state. Returns False when the id is unknown."""
        try:
            return await asyncio.to_thread(self._execute_acknowledge_alert, alert_id, acknowledge)
        except Exception as e:
            logger.error(f"Error acknowledging alert {alert_id}: {e}", exc_info=True)
            return False

    def _execute_get_alert_by_id(self, alert_id: int) -> Optional[Dict]:
        sql = "SELECT id, timestamp, severity, feed_id, message, latitude, longitude, details, acknowledged, acknowledged_by, acknowledged_at, source_component, tags FROM alerts WHERE id = ?"
        self._validate_query(sql, (alert_id,))
        with self._get_sqlite_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, (alert_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    async def get_alert_by_id(self, alert_id: int) -> Optional[Dict]:
        """Fetches a single alert row by id, or None when unknown."""
        try:
            return await asyncio.to_thread(self._execute_get_alert_by_id, alert_id)
        except Exception as e:
            logger.error(f"Error fetching alert {alert_id}: {e}", exc_info=True)
            return None

    def _execute_delete_alert(self, alert_id: int) -> bool:
        sql = "DELETE FROM alerts WHERE id = ?"
        self._validate_query(sql, (alert_id,))
        with self.lock:
            with self._get_sqlite_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(sql, (alert_id,))
                conn.commit()
                return cursor.rowcount > 0

    async def delete_alert(self, alert_id: int) -> bool:
        """Deletes an alert by id. Returns False when the id is unknown."""
        try:
            return await asyncio.to_thread(self._execute_delete_alert, alert_id)
        except Exception as e:
            logger.error(f"Error deleting alert {alert_id}: {e}", exc_info=True)
            return False

    async def get_vehicle_tracks(self, limit: int = 500, offset: int = 0, filters: Dict = None) -> List[Dict]:
        """Returns raw vehicle tracking data with optional filtering."""
        base_query = "SELECT * FROM vehicle_tracks WHERE 1=1"
        params = []
        
        if filters:
            if filters.get("feed_id"):
                base_query += " AND feed_id = ?"
                params.append(filters["feed_id"])
            if filters.get("license_plate"):
                base_query += " AND license_plate = ?"
                params.append(filters["license_plate"])
            if filters.get("class_id"):
                base_query += " AND class_id = ?"
                params.append(filters["class_id"])
            if filters.get("start_time"):
                base_query += " AND timestamp >= ?"
                params.append(filters["start_time"])
            if filters.get("end_time"):
                base_query += " AND timestamp <= ?"
                params.append(filters["end_time"])

        query = f"{base_query} ORDER BY timestamp DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])

        try:
            return await asyncio.to_thread(self._execute_query, query, tuple(params))
        except Exception as e:
            logger.error(f"Error querying vehicle tracks: {e}")
            return []

    async def get_identified_vehicles(self, limit: int = 100, offset: int = 0, filters: Dict = None) -> List[Dict]:
        """Returns a list of identified vehicles with optional filtering."""
        base_query = "SELECT * FROM identified_vehicles WHERE 1=1"
        params = []
        
        if filters:
            if filters.get("make"):
                base_query += " AND make = ?"
                params.append(filters["make"])
            if filters.get("model"):
                base_query += " AND model = ?"
                params.append(filters["model"])
            if filters.get("vehicle_type"):
                base_query += " AND vehicle_type = ?"
                params.append(filters["vehicle_type"])
        
        query = f"{base_query} ORDER BY last_seen DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        
        try:
            return await asyncio.to_thread(self._execute_query, query, tuple(params))
        except Exception as e:
            logger.error(f"Error querying identified vehicles: {e}")
            return []

    async def get_vehicle_by_plate(self, license_plate: str) -> Optional[Dict]:
        """Returns a single vehicle record by license plate."""
        query = "SELECT * FROM identified_vehicles WHERE license_plate = ?"
        try:
            results = await asyncio.to_thread(self._execute_query, query, (license_plate,))
            return results[0] if results else None
        except Exception as e:
            logger.error(f"Error querying vehicle by plate {license_plate}: {e}")
            return None

    async def get_vehicle_global_history(self, global_id: str) -> List[Dict]:
        """Returns the history of a vehicle across all feeds using its global ID."""
        query = """
        SELECT feed_id, track_id, timestamp, class_id, confidence, speed, lane, direction, license_plate, car_model
        FROM vehicle_tracks 
        WHERE global_vehicle_id = ?
        ORDER BY timestamp ASC
        """
        try:
            return await asyncio.to_thread(self._execute_query, query, (global_id,))
        except Exception as e:
            logger.error(f"Error querying vehicle global history {global_id}: {e}")
            return []

    async def list_global_vehicles(self, limit: int = 100) -> List[Dict]:
        """Returns a list of unique global vehicle IDs seen recently."""
        query = """
        SELECT global_vehicle_id, MAX(timestamp) as last_seen, COUNT(DISTINCT feed_id) as feeds_count
        FROM vehicle_tracks
        WHERE global_vehicle_id IS NOT NULL
        GROUP BY global_vehicle_id
        ORDER BY last_seen DESC
        LIMIT ?
        """
        try:
            return await asyncio.to_thread(self._execute_query, query, (limit,))
        except Exception as e:
            logger.error(f"Error listing global vehicles: {e}")
            return []

    async def record_prediction_log(self, log_data: Dict) -> Optional[str]:
        """Records a new prediction log entry."""
        import uuid
        log_id = str(uuid.uuid4())
        sql = """
        INSERT INTO prediction_logs (
            id, prediction_made_at, location_name, location_latitude, location_longitude,
            predicted_event_start_time, predicted_event_end_time, prediction_type,
            predicted_value, source_of_prediction, outcome_verified
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        """
        try:
            params = (
                log_id,
                datetime.now(timezone.utc).isoformat(),
                log_data.get("location_name"),
                log_data["location_latitude"],
                log_data["location_longitude"],
                log_data["predicted_event_start_time"].isoformat(),
                log_data["predicted_event_end_time"].isoformat(),
                log_data["prediction_type"],
                json.dumps(log_data["predicted_value"]),
                log_data["source_of_prediction"]
            )
            await asyncio.to_thread(self._execute_write, sql, params)
            return log_id
        except Exception as e:
            logger.error(f"Error recording prediction log: {e}")
            return None

    async def update_prediction_log(self, log_id: str, updates: Dict) -> bool:
        """Updates an existing prediction log entry (e.g. with outcomes)."""
        if not updates:
            return True
        
        set_clauses = []
        params = []
        for key, value in updates.items():
            set_clauses.append(f"{key} = ?")
            if isinstance(value, (dict, list)):
                params.append(json.dumps(value))
            elif isinstance(value, datetime):
                params.append(value.isoformat())
            else:
                params.append(value)
        
        params.append(log_id)
        sql = f"UPDATE prediction_logs SET {', '.join(set_clauses)} WHERE id = ?"
        
        try:
            await asyncio.to_thread(self._execute_write, sql, tuple(params))
            return True
        except Exception as e:
            logger.error(f"Error updating prediction log {log_id}: {e}")
            return False

    def _execute_query(self, query: str, params: tuple) -> List[Dict]:
        """Helper for synchronous query execution with numeric sanitization."""
        self._validate_query(query, params)
        import struct
        with self._get_sqlite_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()
            results = []
            for row in rows:
                d = dict(row)
                # Sanitize: Convert any bytes to numbers if they seem to be blobs from numpy
                # This is necessary for legacy data stored before adapters were registered.
                for k, v in d.items():
                    if isinstance(v, bytes):
                        # Heuristic: try to parse as float/int based on length
                        try:
                            if len(v) == 8: # double (REAL in SQLite)
                                d[k] = struct.unpack('d', v)[0]
                            elif len(v) == 4: # float or int
                                # Try int for specific columns, float for others
                                if k in ['class_id', 'track_id', 'lane', 'frame_index']:
                                    d[k] = struct.unpack('i', v)[0]
                                else:
                                    d[k] = struct.unpack('f', v)[0]
                        except Exception as e:
                            logger.warning(f"Failed to sanitize binary blob in column {k}: {e}")
                results.append(d)
            return results

    async def get_pool_stats(self) -> Dict[str, Any]:
        """Returns statistics about the database connection pools."""
        stats = {
            "sqlite": {"size": 0, "checked_in": 0, "checked_out": 0, "overflow": 0},
            "timescale": {"size": 0, "checked_in": 0, "checked_out": 0, "overflow": 0}
        }
        
        if self.async_engine:
            pool = self.async_engine.pool
            stats["sqlite"] = {
                "size": pool.size(),
                "checked_in": pool.checkedin(),
                "checked_out": pool.checkedout(),
                "overflow": pool.overflow() if hasattr(pool, 'overflow') else 0
            }
            
        if self.timescale_engine:
            pool = self.timescale_engine.pool
            stats["timescale"] = {
                "size": pool.size(),
                "checked_in": pool.checkedin(),
                "checked_out": pool.checkedout(),
                "overflow": pool.overflow() if hasattr(pool, 'overflow') else 0
            }
            
        return stats

    async def close(self):
        logger.info("DatabaseManager close called.")
        # Final durable snapshot before tearing down: bounds how much of this
        # session survives to the next one (rotation also refreshes it).
        try:
            if self._durable_db_path is not None:
                self._write_durable_snapshot()
        except Exception as e:
            logger.warning(f"Durable DB snapshot on close failed: {e}")
        if self.async_engine:
            try:
                await self.async_engine.dispose()
                logger.info("Async SQLAlchemy engine disposed.")
            except Exception as e:
                logger.error(
                    f"Error disposing async SQLAlchemy engine: {e}", exc_info=True
                )
            finally:
                self.async_engine = None
                self.async_session_factory = None

        # AUDIT FIX (2026-08-24): the Timescale engine was never disposed at
        # shutdown — its Postgres connection pool leaked on every restart.
        if getattr(self, "timescale_engine", None):
            try:
                await self.timescale_engine.dispose()
                logger.info("Timescale engine disposed.")
            except Exception as e:
                logger.error(
                    f"Error disposing Timescale engine: {e}", exc_info=True
                )
            finally:
                self.timescale_engine = None

        if self.mongo_client:
            try:
                self.mongo_client.close()
                logger.info("MongoDB client connection closed.")
            except Exception as e:
                logger.error(f"Error closing MongoDB client: {e}", exc_info=True)
            finally:
                self.mongo_client = None
                self.mongo_db = None
        else:
            logger.info("MongoDB client was not initialized or already closed.")

    # --- Data-expansion writes (2026-12) ---

    @db_write_retry_decorator
    def save_track_summaries_batch(self, summaries: List[Dict]) -> int:
        """Upserts per-track lifecycle summaries (CoreModule on_track_expired).

        Idempotent on (feed_id, track_id): a re-fired expiry (timeout cull +
        cap cull) replaces the row instead of duplicating it.
        """
        if not summaries:
            return 0
        sql = """INSERT OR REPLACE INTO track_summaries (
            feed_id, track_id, global_vehicle_id, class_id, class_name,
            hits, duration_seconds, last_seen, last_speed, lane, occluded,
            license_plate
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)"""
        batch_params = []
        for s in summaries:
            if not isinstance(s, dict) or not s.get("feed_id") or not s.get("track_id"):
                continue
            batch_params.append((
                s.get("feed_id"),
                str(s.get("track_id")),
                str(s.get("global_vehicle_id") or "") or None,
                s.get("class_id"),
                s.get("class_name"),
                s.get("hits"),
                s.get("duration_seconds"),
                s.get("last_seen", time.time()),
                s.get("last_speed"),
                s.get("lane"),
                1 if s.get("occluded") else 0,
                s.get("license_plate"),
            ))
        if not batch_params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to save track summaries batch: {e}")
            raise DatabaseError(f"Track summary save failed: {e}") from e

    def insert_safety_events_batch(self, events: List[Dict]) -> int:
        """Inserts raw safety-alert events (stopped / wrong-way).

        One row per emitted SafetyMonitor alert. The incidents path is
        debounced, so this table is the only place the full event stream
        survives. A failed insert must never break incident creation, so
        this never raises: callers see 0 on failure.
        """
        if not events:
            return 0
        sql = """INSERT INTO safety_events (
            timestamp, feed_id, subtype, severity, vehicle_id, description,
            meta, incident_id, incident_created
        ) VALUES (?,?,?,?,?,?,?,?,?)"""
        batch_params = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            meta = ev.get("meta")
            if isinstance(meta, (dict, list)):
                meta = json.dumps(meta, default=float)
            batch_params.append((
                ev.get("timestamp", time.time()),
                ev.get("feed_id"),
                ev.get("subtype"),
                ev.get("severity"),
                str(ev.get("vehicle_id")) if ev.get("vehicle_id") is not None else None,
                ev.get("description"),
                meta,
                ev.get("incident_id"),
                1 if ev.get("incident_created") else 0,
            ))
        if not batch_params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to insert safety events: {e}")
            return 0

    def insert_feed_health_batch(self, rows: List[Dict]) -> int:
        """Inserts periodic feed-health snapshots (status / fps / error / slot)."""
        if not rows:
            return 0
        sql = """INSERT INTO feed_health (
            timestamp, feed_id, status, fps, error, slot
        ) VALUES (?,?,?,?,?,?)"""
        batch_params = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("feed_id"):
                continue
            batch_params.append((
                r.get("timestamp", time.time()),
                r.get("feed_id"),
                r.get("status"),
                r.get("fps"),
                r.get("error"),
                r.get("slot"),
            ))
        if not batch_params:
            return 0
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.executemany(sql, batch_params)
                    conn.commit()
            return len(batch_params)
        except Exception as e:
            logger.error(f"Failed to insert feed health rows: {e}")
            return 0

    def insert_weather_observation(self, obs: Dict) -> bool:
        """Appends one weather observation (fresh fetches only)."""
        if not isinstance(obs, dict) or obs.get("latitude") is None or obs.get("longitude") is None:
            return False
        raw = obs.get("raw")
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw, default=float)
        sql = """INSERT INTO weather_observations (
            timestamp, latitude, longitude, temperature_c, conditions,
            wind_speed_ms, precip_probability, provider, raw
        ) VALUES (?,?,?,?,?,?,?,?,?)"""
        params = (
            obs.get("timestamp", time.time()),
            obs.get("latitude"),
            obs.get("longitude"),
            obs.get("temperature_c"),
            obs.get("conditions"),
            obs.get("wind_speed_ms"),
            obs.get("precip_probability"),
            obs.get("provider"),
            raw,
        )
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    conn.execute(sql, params)
                    conn.commit()
            return True
        except Exception as e:
            logger.error(f"Failed to insert weather observation: {e}")
            return False

    def get_track_summaries(
        self, feed_id: Optional[str] = None, hours: int = 24, limit: int = 500
    ) -> List[Dict]:
        """Recent track summaries, newest first (optional per-feed filter)."""
        sql = """SELECT feed_id, track_id, global_vehicle_id, class_id, class_name,
                 hits, duration_seconds, last_seen, last_speed, lane, occluded,
                 license_plate
                 FROM track_summaries WHERE last_seen >= ?"""
        params: List = [time.time() - hours * 3600]
        if feed_id:
            sql += " AND feed_id = ?"
            params.append(feed_id)
        sql += " ORDER BY last_seen DESC LIMIT ?"
        params.append(limit)
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, tuple(params))
                    return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to read track summaries: {e}")
            return []

    def get_vehicle_journeys(self, hours: int = 24, min_legs: int = 2) -> List[Dict]:
        """Cross-feed journeys reconstructed from vehicle_tracks + ReID.

        vehicle_tracks already persists global_vehicle_id per frame, so a
        journey needs no new producer: legs are (feed, first_seen, last_seen,
        samples) grouped per identity. A journey is returned only when the
        identity appears on >= min_legs feeds in the window, ordered by
        first_seen -- that ordering is what makes the travel-time estimates
        in get_travel_times meaningful.
        """
        start_ts = time.time() - hours * 3600
        sql = """SELECT global_vehicle_id, feed_id,
                 MIN(timestamp) AS first_seen, MAX(timestamp) AS last_seen,
                 COUNT(*) AS samples
                 FROM vehicle_tracks
                 WHERE timestamp >= ? AND global_vehicle_id IS NOT NULL
                   AND global_vehicle_id != ''
                 GROUP BY global_vehicle_id, feed_id
                 ORDER BY global_vehicle_id, first_seen"""
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, (start_ts,))
                    rows = cursor.fetchall()
        except Exception as e:
            logger.error(f"Failed to read vehicle journeys: {e}")
            return []
        journeys: Dict[str, List[Dict]] = {}
        for row in rows:
            journeys.setdefault(row["global_vehicle_id"], []).append({
                "feed_id": row["feed_id"],
                "first_seen": row["first_seen"],
                "last_seen": row["last_seen"],
                "samples": row["samples"],
            })
        result = []
        for global_id, legs in journeys.items():
            if len(legs) < min_legs:
                continue
            legs.sort(key=lambda leg: leg["first_seen"])
            result.append({"global_vehicle_id": global_id, "legs": legs})
        result.sort(key=lambda j: j["legs"][0]["first_seen"], reverse=True)
        return result

    def get_movement_summary(self, feed_id: Optional[str] = None,
                             hours: int = 24) -> Dict[str, Any]:
        """Turning-movement aggregate over the retained window (default 24h,
        matching movements' 7-day prune). Feeds the /analyze/movements
        read path and the planning datamart tier.

        Returns:
            total                    movements classified in the window
            by_movement              {through|left|right|u_turn: n}
            by_lane_transition       {"<from>-><to>": n} over known lanes
            by_class                 {class_name: n}
            first_seen / last_seen   window bounds actually covered
            provenance               how these were derived (pixel-space
                                     trajectory classification, lane bands)
        """
        cutoff = time.time() - (max(1, int(hours)) * 3600)
        where = ["timestamp >= ?"]
        params: List[Any] = [cutoff]
        if feed_id:
            where.append("feed_id = ?")
            params.append(str(feed_id))
        wsql = " WHERE " + " AND ".join(where)

        def _counts(rows) -> Dict[str, int]:
            out: Dict[str, int] = {}
            for r in rows:
                k = r[0] if r[0] is not None else "unknown"
                out[str(k)] = out.get(str(k), 0) + (r[1] or 0)
            return out

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        f"SELECT COUNT(*) FROM movements{wsql}", tuple(params))
                    total = cursor.fetchone()[0] or 0
                    cursor.execute(
                        f"SELECT movement, COUNT(*) FROM movements{wsql} "
                        "GROUP BY movement", tuple(params))
                    by_movement = _counts(cursor.fetchall())
                    cursor.execute(
                        f"SELECT from_lane || '->' || to_lane, COUNT(*) "
                        f"FROM movements{wsql} "
                        "AND from_lane IS NOT NULL AND to_lane IS NOT NULL "
                        "GROUP BY from_lane, to_lane",
                        tuple(params),
                    )
                    by_lane = _counts(cursor.fetchall())
                    cursor.execute(
                        f"SELECT class_name, COUNT(*) FROM movements{wsql} "
                        "GROUP BY class_name", tuple(params))
                    by_class = _counts(cursor.fetchall())
                    cursor.execute(
                        f"SELECT MIN(timestamp), MAX(timestamp) "
                        f"FROM movements{wsql}", tuple(params))
                    row = cursor.fetchone()
        except Exception as e:
            logger.error(f"SQLite movement summary query failed: {e}")
            return {
                "total": 0, "by_movement": {}, "by_lane_transition": {},
                "by_class": {}, "first_seen": None, "last_seen": None,
                "provenance": {
                    "method": "unavailable",
                    "classifier": "app/services/movements.py (trajectory classify at track expiry)",
                    "geometry": "pixel-space centroid path; lane bands positional, no CV lane model",
                    "confidence": "direction-only metric: defensible on uncalibrated feeds "
                                  "unlike speeds, but band-derived lanes carry the usual "
                                  "positional-band caveat",
                },
            }
        return {
            "total": total,
            "by_movement": by_movement,
            "by_lane_transition": by_lane,
            "by_class": by_class,
            "first_seen": row[0] if row else None,
            "last_seen": row[1] if row else None,
            "hours": int(hours),
            "feed_id": str(feed_id) if feed_id else None,
            "provenance": {
                "method": "trajectory_classification",
                "classifier": "app/services/movements.py (turn angle between first/last heading)",
                "geometry": "pixel-space centroid path; lane bands positional, no CV lane model",
                "confidence": "direction-only metric: defensible on uncalibrated feeds "
                              "unlike speeds, but band-derived lanes carry the usual "
                              "positional-band caveat",
            },
        }

    def get_count_matrix(self, feed_id: Optional[str] = None, hours: int = 24,
                         bucket_minutes: int = 15,
                         retention_days: int = 7) -> Dict[str, Any]:
        """TMAS-style planning count matrix over the retained history.

        Merges the two tiers: raw feed_metrics for the recent window and
        metrics_rollups for everything past the raw retention, so a
        30-day query returns 30 days (the raw-only path dies at 7). The
        tiers never overlap by construction (rollups only hold rows the
        prune already deleted), and merge_planning_series enforces the
        split on read too. Degrades to an empty matrix on error, never
        raises -- a planning read must not 500 a dashboard.
        """
        from app.utils.rollups import merge_planning_series, bucket_start
        bucket_seconds = max(60, int(bucket_minutes) * 60)
        now = time.time()
        start = now - (max(1, int(hours)) * 3600)
        raw_cutoff = now - (max(1, int(retention_days)) * 24 * 3600)

        where_raw = ["timestamp >= ?"]
        params: List[Any] = [max(start, raw_cutoff)]
        where_roll = ["bucket_ts >= ?", "bucket_ts < ?"]
        roll_params: List[Any] = [bucket_start(start, bucket_seconds), raw_cutoff]
        if feed_id:
            where_raw.append("feed_id = ?")
            params.append(str(feed_id))
            where_roll.append("feed_id = ?")
            roll_params.append(str(feed_id))

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        "SELECT * FROM feed_metrics WHERE "
                        + " AND ".join(where_raw)
                        + " ORDER BY timestamp ASC", tuple(params))
                    raw_rows = [dict(r) for r in cursor.fetchall()]
                    cursor.execute(
                        "SELECT * FROM metrics_rollups WHERE "
                        + " AND ".join(where_roll)
                        + " ORDER BY bucket_ts ASC", tuple(roll_params))
                    rollup_rows = []
                    for r in cursor.fetchall():
                        d = dict(r)
                        for k in ("per_lane", "per_class", "movements", "safety"):
                            if isinstance(d.get(k), str) and d[k]:
                                try:
                                    d[k] = json.loads(d[k])
                                except ValueError:
                                    d[k] = None
                        rollup_rows.append(d)
        except Exception as e:
            logger.error(f"SQLite count matrix query failed: {e}")
            return {
                "hours": int(hours), "bucket_minutes": int(bucket_minutes),
                "feed_id": str(feed_id) if feed_id else None,
                "buckets": [], "movement_totals": {},
                "provenance": {
                    "method": "metrics_rollups + feed_metrics merge",
                    "confidence": "unknown (query failed)",
                },
            }

        series = merge_planning_series(raw_rows, rollup_rows, bucket_seconds)
        movement_totals: Dict[str, int] = {}
        for row in series:
            for mv_k, mv_v in (row.get("movements") or {}).items():
                movement_totals[mv_k] = movement_totals.get(mv_k, 0) + int(mv_v or 0)
        return {
            "hours": int(hours),
            "bucket_minutes": int(bucket_minutes),
            "feed_id": str(feed_id) if feed_id else None,
            "buckets": series,
            "movement_totals": movement_totals,
            "provenance": {
                "method": "metrics_rollups + feed_metrics merge",
                "geometry": "pixel-space metrics; per-lane from positional bands",
                "confidence": "means over instantaneous per-frame metrics "
                              "(not passage counts); movement counts are exact "
                              "classified-track totals",
            },
        }

    def get_vru_conflict_summary(self, feed_id: Optional[str] = None,
                                 hours: int = 24) -> Dict[str, Any]:
        """VRU near-miss conflict summary (Vision-Zero tier read path).

        Aggregates the raw safety_events stream (subtype=vru_near_miss,
        written by AnalyticsService with per-pair cooldown): totals,
        per-feed, per-VRU-class, the TTC severity split, and the
        worst-conflict vehicles. Conflict rate is exposure-normalized
        against mean VRU counts from feed_metrics.extra's "vru" block in
        the same window (raw rows only -- recent window; the rollup tier
        does not carry VRU counts yet, noted in provenance). Degrades to
        the empty shape on error, never raises.
        """
        from app.utils.safety_rates import (
            conflict_rate_row, exposure_from_metrics, conflicts_per_exposure,
        )
        from app.utils.rollups import exposure_from_series, bucket_start
        now = time.time()
        now_start = now - (max(1, int(hours)) * 3600)
        raw_cutoff = now - (7 * 24 * 3600)   # matches the raw retention window
        cutoff = now_start
        where = ["subtype = ?", "timestamp >= ?"]
        params: List[Any] = ["vru_near_miss", cutoff]
        if feed_id:
            where.append("feed_id = ?")
            params.append(str(feed_id))
        wsql = " WHERE " + " AND ".join(where)

        def _counts(rows) -> Dict[str, int]:
            out: Dict[str, int] = {}
            for r in rows:
                k = r[0] if r[0] is not None else "unknown"
                out[str(k)] = out.get(str(k), 0) + (r[1] or 0)
            return out

        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        f"SELECT COUNT(*) FROM safety_events{wsql}", tuple(params))
                    total = cursor.fetchone()[0] or 0
                    cursor.execute(
                        f"SELECT feed_id, COUNT(*) FROM safety_events{wsql} "
                        "GROUP BY feed_id", tuple(params))
                    by_feed = _counts(cursor.fetchall())
                    cursor.execute(
                        f"SELECT severity, COUNT(*) FROM safety_events{wsql} "
                        "GROUP BY severity", tuple(params))
                    by_severity = _counts(cursor.fetchall())
                    cursor.execute(
                        f"SELECT vehicle_id, COUNT(*) FROM safety_events{wsql} "
                        "GROUP BY vehicle_id ORDER BY COUNT(*) DESC LIMIT 10",
                        tuple(params))
                    top = [{"vehicle_id": r[0], "conflicts": r[1] or 0}
                           for r in cursor.fetchall()]
                    cursor.execute(
                        f"SELECT meta FROM safety_events{wsql}", tuple(params))
                    metas = []
                    for r in cursor.fetchall():
                        m = r[0]
                        if isinstance(m, str) and m:
                            try:
                                metas.append(json.loads(m))
                            except ValueError:
                                continue
            by_class: Dict[str, int] = {}
            for m in metas:
                k = m.get("vru_class") or "unknown"
                by_class[k] = by_class.get(k, 0) + 1
            ttc_samples = [float(m["ttc_sec"]) for m in metas
                           if isinstance(m.get("ttc_sec"), (int, float))
                           and not isinstance(m.get("ttc_sec"), bool)
                           and m["ttc_sec"] == m["ttc_sec"]]
            mean_ttc = round(sum(ttc_samples) / len(ttc_samples), 2) if ttc_samples else None
        except Exception as e:
            logger.error(f"SQLite VRU conflict summary failed: {e}")
            return {
                "hours": int(hours), "feed_id": str(feed_id) if feed_id else None,
                "total": 0, "by_feed": {}, "by_vru_class": {},
                "by_severity": {}, "top_conflicts": [],
                "mean_ttc_sec": None,
                "conflict_rate": {"conflicts": 0, "exposure_mean_vru": None,
                                  "exposure_samples": 0,
                                  "conflicts_per_1000_exposure": None},
                "provenance": {"method": "unavailable",
                               "confidence": f"query failed: {e}"},
            }

        # Exposure: mean VRU counts from the recent raw feed_metrics window.
        exposure_rows = []
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    # Exposure is per-FEED (same entity as the conflict
                    # counts above): a per-feed conflict rate must divide by
                    # that feed's VRU counts, not the whole network's.
                    exp_where = ["timestamp >= ?"]
                    exp_params: List[Any] = [now_start]
                    if feed_id:
                        exp_where.append("feed_id = ?")
                        exp_params.append(str(feed_id))
                    cursor.execute(
                        "SELECT extra FROM feed_metrics WHERE "
                        + " AND ".join(exp_where), tuple(exp_params))
                    for r in cursor.fetchall():
                        x = r[0]
                        if isinstance(x, str) and x:
                            try:
                                d = json.loads(x)
                                if isinstance(d, dict):
                                    exposure_rows.append(d)
                            except ValueError:
                                continue
        except Exception as e:
            logger.warning(f"VRU exposure fetch failed: {e}")
        rate = conflict_rate_row(total, exposure_rows)
        if exposure_from_metrics(exposure_rows) is None:
            rate["exposure_note"] = ("no VRU counts in the retained window; "
                                     "rate unavailable until feeds report with "
                                     "VRU detections")
        # Rollup tier (older than the raw window): conflicts and exposure both
        # survive the prune as bucket aggregates. Counts merge into total/by_feed
        # only (no per-class / per-TTC detail survives the rollup); exposure
        # contributes its per-bucket VRU means to the combined denominator.
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    roll_where = ["bucket_ts >= ?", "bucket_ts < ?"]
                    roll_params: List[Any] = [bucket_start(
                        now_start, 900), raw_cutoff]
                    if feed_id:
                        roll_where.append("feed_id = ?")
                        roll_params.append(str(feed_id))
                    cursor.execute(
                        "SELECT feed_id, bucket_ts, safety, vru FROM metrics_rollups WHERE "
                        + " AND ".join(roll_where), tuple(roll_params))
                    roll_rows = cursor.fetchall()
            rollup_conflicts = 0
            rollup_series = []
            for r in roll_rows:
                try:
                    safety = json.loads(r[2]) if isinstance(r[2], str) and r[2] else {}
                    vru = json.loads(r[3]) if isinstance(r[3], str) and r[3] else {}
                except ValueError:
                    continue
                nm = int((safety or {}).get("vru_near_miss", 0) or 0)
                if nm:
                    rollup_conflicts += nm
                    by_feed[r[0]] = by_feed.get(r[0], 0) + nm
                    total += nm
                if vru:
                    rollup_series.append({"bucket_ts": r[1], "feed_id": r[0], "vru": vru})
            if rollup_conflicts or rollup_series:
                roll_rate = exposure_from_series(rollup_series)
                raw_exp = rate.get("exposure_mean_vru")
                expes = [e for e in (raw_exp, roll_rate.get("exposure_mean_vru"))
                         if e is not None]
                rate["exposure_mean_vru"] = (
                    round(sum(expes) / len(expes), 2) if expes else None)
                rate["exposure_samples"] += roll_rate.get("exposure_buckets", 0)
                rate["rollup_conflicts"] = rollup_conflicts
                rate["rollup_exposure_buckets"] = roll_rate.get("exposure_buckets", 0)
                rate["conflicts_per_1000_exposure"] = conflicts_per_exposure(
                    rate["conflicts"] + rollup_conflicts,
                    rate["exposure_mean_vru"], rate.get("per", 1000))
                rate["exposure_note"] = (
                    "exposure merges mean raw-window VRU counts with rollup-tier "
                    "per-bucket means (mean-of-means); conflicts older than the raw "
                    "window are rollup totals with no per-class detail")
        except Exception as e_roll:
            logger.warning(f"VRU rollup-tier merge failed: {e_roll}")
        return {
            "hours": int(hours),
            "feed_id": str(feed_id) if feed_id else None,
            "total": total,
            "by_feed": by_feed,
            "by_vru_class": by_class,
            "by_severity": by_severity,
            "top_conflicts": top,
            "mean_ttc_sec": mean_ttc,
            "conflict_rate": rate,
            "provenance": {
                "method": "safety_events(subtype=vru_near_miss) + feed_metrics.extra.vru exposure",
                "geometry": "pixel-space kinematics; TTC in px/s units until "
                            "homography calibration (ground TTC on calibrated feeds)",
                "confidence": "medium -- pair TTC/dist are pixel-space; conflicts are "
                              "raw pair events inside the retention window and "
                              "rollup bucket totals past it; exposure merges "
                              "raw-window means with rollup-tier per-bucket "
                              "means (mean-of-means)",
            },
        }

    def get_travel_times(self, hours: int = 24) -> List[Dict]:
        """Aggregated feed-to-feed travel times from reconstructed journeys.

        For each consecutive leg pair (A -> B) of a journey: travel_seconds =
        B.first_seen - A.last_seen (time between disappearing from A and
        appearing on B). Aggregated per (from_feed, to_feed) with count, mean
        and median. A negative gap (B started before A ended -- overlapping
        camera views or an id mismatch) is excluded from the statistics.
        """
        journeys = self.get_vehicle_journeys(hours=hours, min_legs=2)
        pairs: Dict[tuple, List[float]] = {}
        for journey in journeys:
            legs = journey["legs"]
            for prev, nxt in zip(legs, legs[1:]):
                gap = nxt["first_seen"] - prev["last_seen"]
                if gap < 0:
                    continue
                pairs.setdefault((prev["feed_id"], nxt["feed_id"]), []).append(gap)
        results = []
        for (from_feed, to_feed), gaps in sorted(pairs.items()):
            gaps_sorted = sorted(gaps)
            n = len(gaps_sorted)
            median = (
                gaps_sorted[n // 2] if n % 2
                else (gaps_sorted[n // 2 - 1] + gaps_sorted[n // 2]) / 2.0
            )
            results.append({
                "from_feed": from_feed,
                "to_feed": to_feed,
                "samples": n,
                "mean_seconds": round(sum(gaps_sorted) / n, 1),
                "median_seconds": round(median, 1),
                "min_seconds": round(gaps_sorted[0], 1),
                "max_seconds": round(gaps_sorted[-1], 1),
            })
        return results

    def get_safety_event_stats(self, hours: int = 24) -> Dict[str, Any]:
        """Safety-event counts per (feed, subtype) plus events per 1000
        vehicles observed (vehicles summed from feed_metrics in the window).

        This is the rate view the incident table cannot provide: incidents
        are debounced, so raw event volume is the only honest denominator
        for hotspot ranking and before/after treatment comparison.
        """
        start_ts = time.time() - hours * 3600
        stats: Dict[str, Any] = {"hours": hours, "by_feed": {}, "total_events": 0}
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        """SELECT feed_id, subtype, COUNT(*) AS n
                           FROM safety_events WHERE timestamp >= ?
                           GROUP BY feed_id, subtype""",
                        (start_ts,),
                    )
                    event_rows = cursor.fetchall()
                    cursor.execute(
                        """SELECT COALESCE(SUM(vehicles_count), 0) AS total
                           FROM feed_metrics WHERE timestamp >= ?""",
                        (start_ts,),
                    )
                    veh_row = cursor.fetchone()
        except Exception as e:
            logger.error(f"Failed to compute safety event stats: {e}")
            return stats
        vehicles = float(veh_row["total"]) if veh_row else 0.0
        stats["vehicles_observed"] = int(vehicles)
        total = 0
        for row in event_rows:
            feed = row["feed_id"] or "unknown"
            feed_bucket = stats["by_feed"].setdefault(feed, {"events": 0, "subtypes": {}})
            n = int(row["n"])
            feed_bucket["events"] += n
            feed_bucket["subtypes"][row["subtype"] or "unknown"] = n
            total += n
        stats["total_events"] = total
        if vehicles > 0:
            stats["events_per_1000_vehicles"] = round(total / vehicles * 1000.0, 3)
            for feed_bucket in stats["by_feed"].values():
                feed_bucket["events_per_1000_vehicles"] = round(
                    feed_bucket["events"] / vehicles * 1000.0, 3
                )
        return stats

    def get_feed_health_history(
        self, feed_id: Optional[str] = None, hours: int = 24, limit: int = 500
    ) -> List[Dict]:
        """Recent feed-health snapshots, newest first."""
        sql = """SELECT timestamp, feed_id, status, fps, error, slot
                 FROM feed_health WHERE timestamp >= ?"""
        params: List = [time.time() - hours * 3600]
        if feed_id:
            sql += " AND feed_id = ?"
            params.append(feed_id)
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, tuple(params))
                    return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to read feed health history: {e}")
            return []

    def get_weather_observations(
        self,
        latitude: Optional[float] = None,
        longitude: Optional[float] = None,
        hours: int = 24,
        limit: int = 500,
    ) -> List[Dict]:
        """Recent weather observations, newest first (optional geo filter)."""
        sql = """SELECT timestamp, latitude, longitude, temperature_c, conditions,
                 wind_speed_ms, precip_probability, provider
                 FROM weather_observations WHERE timestamp >= ?"""
        params: List = [time.time() - hours * 3600]
        if latitude is not None and longitude is not None:
            sql += " AND ABS(latitude - ?) < 0.01 AND ABS(longitude - ?) < 0.01"
            params.extend([latitude, longitude])
        sql += " ORDER BY timestamp DESC LIMIT ?"
        params.append(limit)
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(sql, tuple(params))
                    return [dict(row) for row in cursor.fetchall()]
        except Exception as e:
            logger.error(f"Failed to read weather observations: {e}")
            return []

    def get_incident_lifecycle_stats(self, hours: int = 24) -> Dict[str, Any]:
        """Incident lifecycle aggregates from the incidents table.

        time-to-last-update seconds = updated_at - timestamp. For acknowledged
        incidents this is an upper bound on acknowledge time (the incidents
        table records acknowledged_at only since the SLA migration, so older
        rows still only have updated_at); it remains the best available MTTR
        proxy without backfilling history.
        """
        start_ts = time.time() - hours * 3600
        stats: Dict[str, Any] = {"hours": hours, "total": 0, "open": 0, "closed": 0}
        try:
            with self.lock:
                with self._get_sqlite_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute(
                        """SELECT status, severity, timestamp, created_at, updated_at
                           FROM incidents WHERE timestamp >= ?""",
                        (start_ts,),
                    )
                    rows = cursor.fetchall()
        except Exception as e:
            logger.error(f"Failed to compute incident lifecycle stats: {e}")
            return stats
        open_statuses = {"NEW", "REPORTED", "ACKNOWLEDGED", "INVESTIGATING"}
        by_severity: Dict[str, int] = {}
        update_seconds: List[float] = []
        for row in rows:
            stats["total"] += 1
            status = row["status"]
            if status in open_statuses:
                stats["open"] += 1
            else:
                stats["closed"] += 1
            sev = row["severity"] or "unknown"
            by_severity[sev] = by_severity.get(sev, 0) + 1
            created = row["created_at"]
            updated = row["updated_at"]
            try:
                delta = _iso_seconds(updated) - _iso_seconds(created)
                if delta >= 0:
                    update_seconds.append(delta)
            except (ValueError, TypeError):
                continue
        stats["by_severity"] = by_severity
        if update_seconds:
            update_seconds.sort()
            n = len(update_seconds)
            stats["mean_seconds_to_last_update"] = round(sum(update_seconds) / n, 1)
            stats["median_seconds_to_last_update"] = round(
                update_seconds[n // 2] if n % 2
                else (update_seconds[n // 2 - 1] + update_seconds[n // 2]) / 2.0, 1
            )
        return stats


def _iso_seconds(value: Any) -> float:
    """Epoch seconds for ISO strings or epoch numbers (incidents timestamps)."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
