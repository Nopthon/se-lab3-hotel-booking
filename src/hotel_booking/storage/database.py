"""SQLite database management, schema initialization, and concurrency locking."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
import sqlite3
import threading

SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        phone TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL,
        store_id INTEGER NULL REFERENCES stores(id),
        display_name TEXT NOT NULL,
        active_token TEXT NULL,
        last_active_at TEXT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS stores (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        code TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        city TEXT NOT NULL,
        address TEXT NOT NULL,
        total_rooms INTEGER NOT NULL CHECK(total_rooms >= 0),
        contact_phone TEXT NOT NULL,
        is_operating INTEGER NOT NULL DEFAULT 1
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS room_types (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_id INTEGER NOT NULL REFERENCES stores(id),
        code TEXT NOT NULL,
        name TEXT NOT NULL,
        bed_type TEXT NOT NULL,
        max_guests INTEGER NOT NULL CHECK(max_guests > 0),
        base_room_count INTEGER NOT NULL CHECK(base_room_count > 0),
        base_price TEXT NOT NULL,
        cancel_rule TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        UNIQUE(store_id, name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS daily_inventories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_type_id INTEGER NOT NULL REFERENCES room_types(id),
        biz_date TEXT NOT NULL,
        available_count INTEGER NOT NULL CHECK(available_count >= 0),
        maintenance_count INTEGER NOT NULL DEFAULT 0 CHECK(maintenance_count >= 0),
        price TEXT NOT NULL,
        is_halted INTEGER NOT NULL DEFAULT 0,
        version INTEGER NOT NULL DEFAULT 1,
        UNIQUE(room_type_id, biz_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS booking_orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_no TEXT NOT NULL UNIQUE,
        request_id TEXT NOT NULL UNIQUE,
        guest_id INTEGER NOT NULL REFERENCES users(id),
        store_id INTEGER NOT NULL REFERENCES stores(id),
        room_type_id INTEGER NOT NULL REFERENCES room_types(id),
        check_in_date TEXT NOT NULL,
        check_out_date TEXT NOT NULL,
        room_qty INTEGER NOT NULL CHECK(room_qty > 0),
        guest_count INTEGER NOT NULL CHECK(guest_count > 0),
        unit_price_snapshot TEXT NOT NULL,
        total_amount TEXT NOT NULL,
        deducted_amount TEXT NOT NULL DEFAULT '0.00',
        status TEXT NOT NULL,
        confirm_deadline TEXT NOT NULL,
        room_number TEXT NOT NULL DEFAULT '',
        checked_in_at TEXT NULL,
        checked_out_at TEXT NULL,
        created_at TEXT NOT NULL,
        CHECK(check_in_date < check_out_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_night_allocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        order_id INTEGER NOT NULL REFERENCES booking_orders(id) ON DELETE CASCADE,
        room_type_id INTEGER NOT NULL REFERENCES room_types(id),
        biz_date TEXT NOT NULL,
        rooms_occupied INTEGER NOT NULL CHECK(rooms_occupied > 0),
        nightly_price_snapshot TEXT NOT NULL,
        UNIQUE(order_id, biz_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS price_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        room_type_id INTEGER NOT NULL REFERENCES room_types(id),
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        old_price TEXT NOT NULL,
        new_price TEXT NOT NULL,
        change_ratio TEXT NOT NULL,
        status TEXT NOT NULL,
        applicant_id INTEGER NOT NULL REFERENCES users(id),
        reviewer_id INTEGER NULL REFERENCES users(id),
        reviewed_at TEXT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ota_todos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_id INTEGER NOT NULL REFERENCES stores(id),
        room_type_id INTEGER NOT NULL REFERENCES room_types(id),
        start_date TEXT NOT NULL,
        end_date TEXT NOT NULL,
        channel TEXT NOT NULL DEFAULT 'OTA人工渠道',
        is_checked INTEGER NOT NULL DEFAULT 0,
        checked_by INTEGER NULL REFERENCES users(id),
        checked_at TEXT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        operator_id INTEGER NULL,
        operator_role TEXT NOT NULL,
        operated_at TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        action_type TEXT NOT NULL,
        before_value TEXT NOT NULL,
        after_value TEXT NOT NULL,
        is_success INTEGER NOT NULL,
        fail_reason TEXT NOT NULL DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_inventory_rt_date ON daily_inventories(room_type_id, biz_date)",
    "CREATE INDEX IF NOT EXISTS idx_orders_store_status ON booking_orders(store_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_orders_guest ON booking_orders(guest_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_alloc_order ON order_night_allocations(order_id, biz_date)",
    "CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_logs(operated_at, operator_id)",
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_update
    BEFORE UPDATE ON audit_logs
    BEGIN
        SELECT RAISE(ABORT, 'audit_logs is append-only');
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS trg_audit_logs_no_delete
    BEFORE DELETE ON audit_logs
    BEGIN
        SELECT RAISE(ABORT, 'audit_logs is append-only');
    END
    """,
)


def iter_dates(start_date: date, end_date_exclusive: date) -> list[date]:
    """Return ordered list of business dates [start_date, end_date_exclusive)."""
    days = (end_date_exclusive - start_date).days
    return [start_date + timedelta(days=offset) for offset in range(max(0, days))]


def iter_inclusive_dates(start_date: date, end_date_inclusive: date) -> list[date]:
    """Return ordered list of business dates [start_date, end_date_inclusive]."""
    days = (end_date_inclusive - start_date).days + 1
    return [start_date + timedelta(days=offset) for offset in range(max(0, days))]


def format_dt(value: datetime | None) -> str | None:
    """Serialize naive or aware datetime to ISO-8601 seconds string."""
    if value is None:
        return None
    return value.replace(microsecond=0).isoformat()


def parse_dt(value: str | None) -> datetime | None:
    """Parse ISO-8601 datetime string back into datetime."""
    if not value:
        return None
    return datetime.fromisoformat(value)


class Database:
    """Thread-safe SQLite manager supporting atomic multi-night booking transactions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._registry_lock = threading.Lock()
        self._local = threading.local()
        self._connections: list[sqlite3.Connection] = []
        self.initialize_schema()

    def _create_connection(self) -> sqlite3.Connection:
        """Open and configure one SQLite connection for the active thread."""
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = NORMAL")
        conn.execute("PRAGMA busy_timeout = 30000")
        with self._registry_lock:
            self._connections.append(conn)
        return conn

    def get_connection(self) -> sqlite3.Connection:
        """Return a thread-local SQLite connection, creating it on first use."""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._create_connection()
            self._local.conn = conn
        return conn

    def initialize_schema(self) -> None:
        """Create tables, indexes, check constraints, and append-only triggers."""
        with self.write_transaction() as conn:
            for statement in SCHEMA_STATEMENTS:
                conn.execute(statement)

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a connection suitable for consistent read queries."""
        yield self.get_connection()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Acquire process write lock and manage an atomic BEGIN IMMEDIATE transaction."""
        with self._write_lock:
            conn = self.get_connection()
            if conn.in_transaction:
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            if conn.in_transaction:
                conn.execute("COMMIT")

    def backup_to(self, target_path: str | Path) -> Path:
        """Copy live database cleanly into target_path using SQLite online backup API."""
        destination = Path(target_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self._write_lock:
            source_conn = self.get_connection()
            dest_conn = sqlite3.connect(str(destination))
            try:
                source_conn.backup(dest_conn)
            finally:
                dest_conn.close()
        return destination

    def close_all(self) -> None:
        """Close all tracked thread-local connections (useful for Windows test cleanup)."""
        with self._registry_lock:
            for conn in self._connections:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            self._connections.clear()
        self._local = threading.local()
