"""AuthGateway and IdempotencyFilter enforcing REQ-001, REQ-002, and REQ-011."""

from datetime import datetime, timedelta
import hashlib
import hmac
import secrets
import sqlite3

from hotel_booking.exceptions import (
    AuthenticationError,
    ConflictError,
    HotelSystemError,
    PermissionDeniedError,
    SessionExpiredError,
    ValidationError,
)
from hotel_booking.models import User, UserRole
from hotel_booking.storage.database import Database, format_dt, parse_dt

SESSION_TIMEOUT_MINUTES = 30
PBKDF2_ITERATIONS = 100_000


def mask_phone(phone: str) -> str:
    """Mask middle four digits of a phone number for UI and export outputs (REQ-011)."""
    cleaned = phone.strip()
    if len(cleaned) == 11:
        return f"{cleaned[:3]}****{cleaned[7:]}"
    if len(cleaned) <= 4:
        return "*" * len(cleaned)
    prefix_len = max(1, (len(cleaned) - 4) // 2)
    suffix_len = max(1, len(cleaned) - prefix_len - 4)
    return f"{cleaned[:prefix_len]}****{cleaned[-suffix_len:]}"


class PasswordHasher:
    """Irreversible salted PBKDF2-HMAC-SHA256 password hashing helper."""

    @staticmethod
    def hash_password(plain_password: str) -> str:
        """Hash plaintext password with a 16-byte random salt."""
        if not plain_password:
            raise ValidationError("Password cannot be empty.", field="password")
        salt = secrets.token_hex(16)
        digest = hashlib.pbkdf2_hmac(
            "sha256",
            plain_password.encode("utf-8"),
            salt.encode("utf-8"),
            PBKDF2_ITERATIONS,
        ).hex()
        return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt}${digest}"

    @staticmethod
    def verify_password(plain_password: str, stored_hash: str) -> bool:
        """Verify plaintext password using constant-time digest comparison."""
        parts = stored_hash.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        try:
            iterations = int(parts[1])
        except ValueError:
            return False
        salt = parts[2]
        expected_digest = parts[3]
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            plain_password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        ).hex()
        return hmac.compare_digest(candidate, expected_digest)


def _row_to_user(row: sqlite3.Row) -> User:
    """Convert a SQLite users row into a User entity."""
    return User(
        id=int(row["id"]),
        phone=str(row["phone"]),
        password_hash=str(row["password_hash"]),
        role=UserRole(row["role"]),
        store_id=int(row["store_id"]) if row["store_id"] is not None else None,
        display_name=str(row["display_name"]),
        active_token=row["active_token"],
        last_active_at=parse_dt(row["last_active_at"]),
    )


class AuthGateway:
    """Handles account creation, login kickout, 30-minute idle timeout, and role checks."""

    def __init__(self, db: Database) -> None:
        self.db = db

    def create_user(
        self,
        phone: str,
        password: str,
        role: UserRole,
        display_name: str,
        store_id: int | None = None,
    ) -> User:
        """Register a user while enforcing store binding on store-scoped staff roles."""
        cleaned_phone = phone.strip()
        if not cleaned_phone:
            raise ValidationError("Phone number is required.", field="phone")
        if role in (UserRole.FRONT_DESK, UserRole.STORE_MANAGER) and store_id is None:
            raise ValidationError(
                f"Role {role.value} must be bound to a store.",
                field="store_id",
            )
        password_hash = PasswordHasher.hash_password(password)
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM users WHERE phone = ?",
                (cleaned_phone,),
            ).fetchone()
            if existing is not None:
                raise ConflictError(f"Phone '{mask_phone(cleaned_phone)}' already exists.")
            cursor = conn.execute(
                """
                INSERT INTO users (phone, password_hash, role, store_id, display_name)
                VALUES (?, ?, ?, ?, ?)
                """,
                (cleaned_phone, password_hash, role.value, store_id, display_name.strip()),
            )
            user_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise HotelSystemError("Failed to reload newly created user record.")
        return _row_to_user(row)

    def get_user(self, user_id: int) -> User | None:
        """Fetch user record by primary key."""
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return _row_to_user(row) if row is not None else None

    def get_user_by_phone(self, phone: str) -> User | None:
        """Fetch user record by raw phone number."""
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE phone = ?", (phone.strip(),)).fetchone()
        return _row_to_user(row) if row is not None else None

    def login(
        self,
        phone: str,
        password: str,
        now: datetime | None = None,
    ) -> tuple[str, User]:
        """Authenticate credentials and issue a single-session token (kicks prior login)."""
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE phone = ?",
                (phone.strip(),),
            ).fetchone()
            if row is None or not PasswordHasher.verify_password(password, row["password_hash"]):
                raise AuthenticationError("Invalid phone number or password.")
            token = secrets.token_urlsafe(24)
            conn.execute(
                "UPDATE users SET active_token = ?, last_active_at = ? WHERE id = ?",
                (token, format_dt(current_time), int(row["id"])),
            )
            refreshed = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (int(row["id"]),),
            ).fetchone()
        if refreshed is None:
            raise AuthenticationError("User record disappeared during login.")
        return token, _row_to_user(refreshed)

    def authenticate(self, token: str, now: datetime | None = None) -> User:
        """Validate token activity and 30-minute idle expiration, then refresh last_active_at."""
        if not token:
            raise AuthenticationError("Session token is required.")
        current_time = now or datetime.now()
        expired = False
        refreshed: sqlite3.Row | None = None
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE active_token = ?",
                (token,),
            ).fetchone()
            if row is None:
                raise AuthenticationError("Invalid or displaced session token.")
            last_active = parse_dt(row["last_active_at"])
            if last_active is not None:
                idle_limit = timedelta(minutes=SESSION_TIMEOUT_MINUTES)
                if current_time - last_active > idle_limit:
                    conn.execute(
                        "UPDATE users SET active_token = NULL WHERE id = ?",
                        (int(row["id"]),),
                    )
                    expired = True
            if not expired:
                conn.execute(
                    "UPDATE users SET last_active_at = ? WHERE id = ?",
                    (format_dt(current_time), int(row["id"])),
                )
                refreshed = conn.execute(
                    "SELECT * FROM users WHERE id = ?",
                    (int(row["id"]),),
                ).fetchone()
        if expired:
            raise SessionExpiredError("Session timed out after 30 minutes of inactivity.")
        if refreshed is None:
            raise AuthenticationError("User record disappeared during authentication.")
        return _row_to_user(refreshed)

    def authorize(
        self,
        actor: User,
        allowed_roles: set[UserRole] | tuple[UserRole, ...],
        target_store_id: int | None = None,
        action: str = "ACCESS",
        target_type: str = "SYSTEM",
        target_id: str = "",
        now: datetime | None = None,
    ) -> None:
        """Enforce role permission and store boundary; audit any 403 violation (REQ-001)."""
        current_time = now or datetime.now()
        reason = ""
        if actor.role not in allowed_roles:
            reason = f"Role {actor.role.value} is not allowed for {action}."
        elif (
            target_store_id is not None
            and actor.role in (UserRole.FRONT_DESK, UserRole.STORE_MANAGER)
            and actor.store_id != target_store_id
        ):
            reason = (
                f"Store boundary violation: user store {actor.store_id} "
                f"cannot access store {target_store_id}."
            )
        if not reason:
            return

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO audit_logs (
                    operator_id, operator_role, operated_at,
                    target_type, target_id, action_type,
                    before_value, after_value, is_success, fail_reason
                ) VALUES (?, ?, ?, ?, ?, ?, '', '', 0, ?)
                """,
                (
                    actor.id,
                    actor.role.value,
                    format_dt(current_time),
                    target_type,
                    target_id or str(target_store_id or ""),
                    action,
                    reason,
                ),
            )
        raise PermissionDeniedError(reason)


class IdempotencyFilter:
    """Validates and deduplicates client submission tokens (REQ-002, REQ-017)."""

    @staticmethod
    def validate_request_id(request_id: str) -> str:
        """Require a non-empty trimmed request identifier for mutating booking calls."""
        cleaned = request_id.strip()
        if not cleaned:
            raise ValidationError("request_id cannot be empty.", field="request_id")
        return cleaned

    @staticmethod
    def find_existing_order_id(conn: sqlite3.Connection, request_id: str) -> int | None:
        """Return existing booking_orders.id when request_id was already processed."""
        row = conn.execute(
            "SELECT id FROM booking_orders WHERE request_id = ?",
            (request_id,),
        ).fetchone()
        return int(row["id"]) if row is not None else None
