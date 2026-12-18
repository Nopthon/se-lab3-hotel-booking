"""Store and room-type master data maintenance (REQ-013, REQ-018)."""

from datetime import date, datetime
from decimal import Decimal
import sqlite3

from hotel_booking.auth import AuthGateway, mask_phone
from hotel_booking.exceptions import (
    ConflictError,
    HotelSystemError,
    ResourceNotFoundError,
    ValidationError,
)
from hotel_booking.models import (
    CancelRule,
    OrderStatus,
    RoomType,
    Store,
    User,
    UserRole,
    quantize_money,
)
from hotel_booking.services.audit_report import ReportAuditService
from hotel_booking.storage.database import Database, iter_dates


def _row_to_store(row: sqlite3.Row) -> Store:
    """Convert a SQLite stores row into a Store dataclass."""
    return Store(
        id=int(row["id"]),
        code=str(row["code"]),
        name=str(row["name"]),
        city=str(row["city"]),
        address=str(row["address"]),
        total_rooms=int(row["total_rooms"]),
        contact_phone=str(row["contact_phone"]),
        is_operating=bool(row["is_operating"]),
    )


def _row_to_room_type(row: sqlite3.Row) -> RoomType:
    """Convert a SQLite room_types row into a RoomType dataclass."""
    return RoomType(
        id=int(row["id"]),
        store_id=int(row["store_id"]),
        code=str(row["code"]),
        name=str(row["name"]),
        bed_type=str(row["bed_type"]),
        max_guests=int(row["max_guests"]),
        base_room_count=int(row["base_room_count"]),
        base_price=quantize_money(row["base_price"]),
        cancel_rule=CancelRule(row["cancel_rule"]),
        is_active=bool(row["is_active"]),
    )


class StoreRoomService:
    """Manages chain stores and store-level room types with historical inventory preservation."""

    def __init__(
        self,
        db: Database,
        auth: AuthGateway,
        audit: ReportAuditService,
    ) -> None:
        self.db = db
        self.auth = auth
        self.audit = audit

    def create_store(
        self,
        actor: User,
        code: str,
        name: str,
        city: str,
        address: str,
        total_rooms: int,
        contact_phone: str,
        now: datetime | None = None,
    ) -> Store:
        """Create a new operating hotel store (GROUP_ADMIN only)."""
        self.auth.authorize(
            actor,
            {UserRole.GROUP_ADMIN},
            action="CREATE_STORE",
            target_type="STORE",
            now=now,
        )
        if total_rooms < 0:
            raise ValidationError("total_rooms cannot be negative.", field="total_rooms")
        with self.db.write_transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM stores WHERE code = ?",
                (code.strip(),),
            ).fetchone()
            if existing is not None:
                raise ConflictError(f"Store code '{code}' already exists.")
            cursor = conn.execute(
                """
                INSERT INTO stores (
                    code, name, city, address, total_rooms, contact_phone, is_operating
                ) VALUES (?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    code.strip(),
                    name.strip(),
                    city.strip(),
                    address.strip(),
                    total_rooms,
                    contact_phone.strip(),
                ),
            )
            store_id = int(cursor.lastrowid)
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="STORE",
                target_id=str(store_id),
                action_type="CREATE_STORE",
                before_value="",
                after_value=f"code={code}, name={name}, rooms={total_rooms}",
                now=now,
                conn=conn,
            )
            row = conn.execute("SELECT * FROM stores WHERE id = ?", (store_id,)).fetchone()
        if row is None:
            raise HotelSystemError(f"Failed to reload store {store_id}.")
        return _row_to_store(row)

    def list_stores(self, operating_only: bool = False) -> list[Store]:
        """List registered stores ordered by ID."""
        sql = "SELECT * FROM stores"
        if operating_only:
            sql += " WHERE is_operating = 1"
        sql += " ORDER BY id ASC"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql).fetchall()
        return [_row_to_store(row) for row in rows]

    def suspend_store(
        self,
        actor: User,
        store_id: int,
        now: datetime | None = None,
    ) -> Store:
        """Suspend a store only after confirming zero active confirmed/checked-in orders."""
        self.auth.authorize(
            actor,
            {UserRole.GROUP_ADMIN},
            action="SUSPEND_STORE",
            target_type="STORE",
            target_id=str(store_id),
            now=now,
        )
        with self.db.write_transaction() as conn:
            store_row = conn.execute("SELECT * FROM stores WHERE id = ?", (store_id,)).fetchone()
            if store_row is None:
                raise ResourceNotFoundError("Store", store_id)
            active_orders = conn.execute(
                """
                SELECT bo.order_no, u.phone
                FROM booking_orders bo
                JOIN users u ON u.id = bo.guest_id
                WHERE bo.store_id = ?
                  AND bo.status IN (?, ?, ?)
                ORDER BY bo.check_in_date ASC
                """,
                (
                    store_id,
                    OrderStatus.PENDING.value,
                    OrderStatus.CONFIRMED.value,
                    OrderStatus.CHECKED_IN.value,
                ),
            ).fetchall()
            if active_orders:
                conflicts = [
                    f"{row['order_no']} ({mask_phone(str(row['phone']))})"
                    for row in active_orders
                ]
                raise ConflictError(
                    "Store still has unfinished orders and cannot be suspended.",
                    details=conflicts,
                )
            conn.execute("UPDATE stores SET is_operating = 0 WHERE id = ?", (store_id,))
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="STORE",
                target_id=str(store_id),
                action_type="SUSPEND_STORE",
                before_value="is_operating=1",
                after_value="is_operating=0",
                now=now,
                conn=conn,
            )
            updated = conn.execute("SELECT * FROM stores WHERE id = ?", (store_id,)).fetchone()
        if updated is None:
            raise ResourceNotFoundError("Store", store_id)
        return _row_to_store(updated)

    def create_room_type(
        self,
        actor: User,
        store_id: int,
        code: str,
        name: str,
        bed_type: str,
        max_guests: int,
        base_room_count: int,
        base_price: Decimal | str | int | float,
        cancel_rule: CancelRule = CancelRule.FREE_CANCEL,
        calendar_start: date | None = None,
        calendar_days: int = 30,
        now: datetime | None = None,
    ) -> RoomType:
        """Create a store room type and seed initial daily_inventories rows (REQ-013)."""
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="CREATE_ROOM_TYPE",
            target_type="ROOM_TYPE",
            now=now,
        )
        if max_guests <= 0 or base_room_count <= 0:
            raise ValidationError("max_guests and base_room_count must be positive.")
        normalized_price = quantize_money(base_price)
        if normalized_price <= Decimal("0.00"):
            raise ValidationError("base_price must be positive.", field="base_price")

        start_day = calendar_start or (now.date() if now else date.today())
        with self.db.write_transaction() as conn:
            self._validate_room_type_create(conn, store_id, name)
            cursor = conn.execute(
                """
                INSERT INTO room_types (
                    store_id, code, name, bed_type, max_guests,
                    base_room_count, base_price, cancel_rule, is_active
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
                """,
                (
                    store_id,
                    code.strip(),
                    name.strip(),
                    bed_type.strip(),
                    max_guests,
                    base_room_count,
                    str(normalized_price),
                    cancel_rule.value,
                ),
            )
            rt_id = int(cursor.lastrowid)
            self._seed_room_calendar(
                conn, rt_id, start_day, calendar_days, base_room_count, normalized_price
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="ROOM_TYPE",
                target_id=str(rt_id),
                action_type="CREATE_ROOM_TYPE",
                before_value="",
                after_value=(
                    f"store_id={store_id}, name={name}, "
                    f"rooms={base_room_count}, price={normalized_price}"
                ),
                now=now,
                conn=conn,
            )
            row = conn.execute("SELECT * FROM room_types WHERE id = ?", (rt_id,)).fetchone()
        if row is None:
            raise HotelSystemError(f"Failed to reload room type {rt_id}.")
        return _row_to_room_type(row)

    @staticmethod
    def _validate_room_type_create(conn: sqlite3.Connection, store_id: int, name: str) -> None:
        """Verify store exists and room type name is unique within the store."""
        if conn.execute("SELECT id FROM stores WHERE id = ?", (store_id,)).fetchone() is None:
            raise ResourceNotFoundError("Store", store_id)
        duplicate = conn.execute(
            "SELECT id FROM room_types WHERE store_id = ? AND name = ?",
            (store_id, name.strip()),
        ).fetchone()
        if duplicate is not None:
            raise ConflictError(f"Room type '{name}' already exists in store {store_id}.")

    @staticmethod
    def compute_calendar_end_day(start_day: date, calendar_days: int) -> date:
        """Compute exclusive calendar end date with date.max overflow guard (CWE-190)."""
        if calendar_days < 0:
            raise ValidationError("calendar_days cannot be negative.", field="calendar_days")
        target_ordinal = start_day.toordinal() + calendar_days
        if target_ordinal > date.max.toordinal():
            raise ValidationError(
                "Calendar range exceeds maximum supported date (9999-12-31).",
                field="calendar_days",
            )
        return date.fromordinal(target_ordinal)

    @staticmethod
    def _seed_room_calendar(
        conn: sqlite3.Connection,
        room_type_id: int,
        start_day: date,
        calendar_days: int,
        base_room_count: int,
        base_price: Decimal,
    ) -> None:
        """Materialize initial daily_inventories calendar rows for a new room type."""
        if calendar_days <= 0:
            return
        end_day = StoreRoomService.compute_calendar_end_day(start_day, calendar_days)
        for day in iter_dates(start_day, end_day):
            conn.execute(
                """
                INSERT INTO daily_inventories (
                    room_type_id, biz_date, available_count,
                    maintenance_count, price, is_halted, version
                ) VALUES (?, ?, ?, 0, ?, 0, 1)
                """,
                (room_type_id, day.isoformat(), base_room_count, str(base_price)),
            )

    def update_room_type_base_count(
        self,
        actor: User,
        room_type_id: int,
        new_base_room_count: int,
        now: datetime | None = None,
    ) -> RoomType:
        """Update base_room_count for future dates without mutating existing rows."""
        if new_base_room_count <= 0:
            raise ValidationError("new_base_room_count must be positive.", field="base_room_count")
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM room_types WHERE id = ?", (room_type_id,)).fetchone()
        if row is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        store_id = int(row["store_id"])
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="UPDATE_ROOM_TYPE_COUNT",
            target_type="ROOM_TYPE",
            target_id=str(room_type_id),
            now=now,
        )
        old_count = int(row["base_room_count"])
        with self.db.write_transaction() as conn:
            conn.execute(
                "UPDATE room_types SET base_room_count = ? WHERE id = ?",
                (new_base_room_count, room_type_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="ROOM_TYPE",
                target_id=str(room_type_id),
                action_type="UPDATE_BASE_ROOM_COUNT",
                before_value=str(old_count),
                after_value=str(new_base_room_count),
                now=now,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM room_types WHERE id = ?",
                (room_type_id,),
            ).fetchone()
        if updated is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        return _row_to_room_type(updated)

    def deactivate_room_type(
        self,
        actor: User,
        room_type_id: int,
        now: datetime | None = None,
    ) -> RoomType:
        """Deactivate a room type after checking unfinished orders (REQ-013, REQ-018)."""
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM room_types WHERE id = ?", (room_type_id,)).fetchone()
        if row is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        store_id = int(row["store_id"])
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="DEACTIVATE_ROOM_TYPE",
            target_type="ROOM_TYPE",
            target_id=str(room_type_id),
            now=now,
        )
        with self.db.write_transaction() as conn:
            blocking = conn.execute(
                """
                SELECT bo.order_no, u.phone
                FROM booking_orders bo
                JOIN users u ON u.id = bo.guest_id
                WHERE bo.room_type_id = ?
                  AND bo.status IN (?, ?, ?)
                """,
                (
                    room_type_id,
                    OrderStatus.PENDING.value,
                    OrderStatus.CONFIRMED.value,
                    OrderStatus.CHECKED_IN.value,
                ),
            ).fetchall()
            if blocking:
                conflicts = [
                    f"{item['order_no']} ({mask_phone(str(item['phone']))})"
                    for item in blocking
                ]
                raise ConflictError(
                    "Cannot deactivate room type with unfinished orders.",
                    details=conflicts,
                )
            conn.execute("UPDATE room_types SET is_active = 0 WHERE id = ?", (room_type_id,))
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="ROOM_TYPE",
                target_id=str(room_type_id),
                action_type="DEACTIVATE_ROOM_TYPE",
                before_value="is_active=1",
                after_value="is_active=0",
                now=now,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM room_types WHERE id = ?",
                (room_type_id,),
            ).fetchone()
        if updated is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        return _row_to_room_type(updated)

    def list_room_types(self, store_id: int, active_only: bool = True) -> list[RoomType]:
        """List room types configured for a store."""
        sql = "SELECT * FROM room_types WHERE store_id = ?"
        if active_only:
            sql += " AND is_active = 1"
        sql += " ORDER BY id ASC"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, (store_id,)).fetchall()
        return [_row_to_room_type(row) for row in rows]
