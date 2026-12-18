"""Daily inventory, rate approval (>20%), halt validation, and OTA todos."""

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
    ApprovalStatus,
    DailyInventory,
    OrderStatus,
    OtaTodo,
    PriceApproval,
    User,
    UserRole,
    quantize_money,
)
from hotel_booking.services.audit_report import ReportAuditService
from hotel_booking.storage.database import Database, format_dt, iter_inclusive_dates, parse_dt

MAX_DIRECT_RATE_CHANGE_RATIO = Decimal("0.20")


def _row_to_inventory(row: sqlite3.Row) -> DailyInventory:
    """Convert daily_inventories row into a DailyInventory entity."""
    return DailyInventory(
        id=int(row["id"]),
        room_type_id=int(row["room_type_id"]),
        biz_date=date.fromisoformat(str(row["biz_date"])),
        available_count=int(row["available_count"]),
        maintenance_count=int(row["maintenance_count"]),
        price=quantize_money(row["price"]),
        is_halted=bool(row["is_halted"]),
        version=int(row["version"]),
    )


def _row_to_approval(row: sqlite3.Row) -> PriceApproval:
    """Convert price_approvals row into a PriceApproval entity."""
    return PriceApproval(
        id=int(row["id"]),
        room_type_id=int(row["room_type_id"]),
        start_date=date.fromisoformat(str(row["start_date"])),
        end_date=date.fromisoformat(str(row["end_date"])),
        old_price=quantize_money(row["old_price"]),
        new_price=quantize_money(row["new_price"]),
        change_ratio=Decimal(str(row["change_ratio"])),
        status=ApprovalStatus(row["status"]),
        applicant_id=int(row["applicant_id"]),
        reviewer_id=int(row["reviewer_id"]) if row["reviewer_id"] is not None else None,
        reviewed_at=parse_dt(row["reviewed_at"]),
        created_at=parse_dt(row["created_at"]),
    )


def _row_to_ota_todo(row: sqlite3.Row) -> OtaTodo:
    """Convert ota_todos row into an OtaTodo entity."""
    return OtaTodo(
        id=int(row["id"]),
        store_id=int(row["store_id"]),
        room_type_id=int(row["room_type_id"]),
        start_date=date.fromisoformat(str(row["start_date"])),
        end_date=date.fromisoformat(str(row["end_date"])),
        channel=str(row["channel"]),
        is_checked=bool(row["is_checked"]),
        checked_by=int(row["checked_by"]) if row["checked_by"] is not None else None,
        checked_at=parse_dt(row["checked_at"]),
    )


class InventoryPriceService:
    """Handles store inventory adjustments, >20% price approval, halts, and OTA todos."""

    def __init__(
        self,
        db: Database,
        auth: AuthGateway,
        audit: ReportAuditService,
    ) -> None:
        self.db = db
        self.auth = auth
        self.audit = audit

    def _get_room_type_row(self, conn: sqlite3.Connection, room_type_id: int) -> sqlite3.Row:
        """Fetch room_type row or raise ResourceNotFoundError."""
        row = conn.execute("SELECT * FROM room_types WHERE id = ?", (room_type_id,)).fetchone()
        if row is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        return row

    def ensure_inventory_dates(
        self,
        conn: sqlite3.Connection,
        room_type_id: int,
        dates: list[date],
    ) -> list[DailyInventory]:
        """Materialize missing daily_inventories rows using room_type base values."""
        rt_row = self._get_room_type_row(conn, room_type_id)
        base_count = int(rt_row["base_room_count"])
        base_price = str(quantize_money(rt_row["base_price"]))
        for biz_date in sorted(dates):
            conn.execute(
                """
                INSERT OR IGNORE INTO daily_inventories (
                    room_type_id, biz_date, available_count,
                    maintenance_count, price, is_halted, version
                ) VALUES (?, ?, ?, 0, ?, 0, 1)
                """,
                (room_type_id, biz_date.isoformat(), base_count, base_price),
            )
        placeholders = ",".join("?" for _ in dates)
        rows = conn.execute(
            f"""
            SELECT * FROM daily_inventories
            WHERE room_type_id = ? AND biz_date IN ({placeholders})
            ORDER BY biz_date ASC
            """,
            (room_type_id, *[d.isoformat() for d in sorted(dates)]),
        ).fetchall()
        return [_row_to_inventory(row) for row in rows]

    def get_inventory_grid(
        self,
        room_type_id: int,
        start_date: date,
        end_date: date,
    ) -> list[DailyInventory]:
        """Fetch ordered DailyInventory entries for [start_date, end_date]."""
        if end_date < start_date:
            raise ValidationError("end_date cannot precede start_date.", field="end_date")
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM daily_inventories
                WHERE room_type_id = ? AND biz_date >= ? AND biz_date <= ?
                ORDER BY biz_date ASC
                """,
                (room_type_id, start_date.isoformat(), end_date.isoformat()),
            ).fetchall()
        return [_row_to_inventory(row) for row in rows]

    def adjust_inventory(
        self,
        actor: User,
        room_type_id: int,
        biz_date: date,
        new_available_count: int,
        now: datetime | None = None,
    ) -> DailyInventory:
        """Manually adjust available room count for one date and audit before/after values."""
        if new_available_count < 0:
            raise ValidationError(
                "available_count cannot be negative.",
                field="available_count",
            )
        with self.db.read_connection() as conn:
            rt_row = self._get_room_type_row(conn, room_type_id)
        store_id = int(rt_row["store_id"])
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="ADJUST_INVENTORY",
            target_type="DAILY_INVENTORY",
            target_id=f"{room_type_id}:{biz_date.isoformat()}",
            now=now,
        )
        with self.db.write_transaction() as conn:
            inv_list = self.ensure_inventory_dates(conn, room_type_id, [biz_date])
            inv = inv_list[0]
            before_count = inv.available_count
            conn.execute(
                """
                UPDATE daily_inventories
                SET available_count = ?, version = version + 1
                WHERE id = ?
                """,
                (new_available_count, inv.id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="DAILY_INVENTORY",
                target_id=f"{room_type_id}:{biz_date.isoformat()}",
                action_type="ADJUST_INVENTORY",
                before_value=str(before_count),
                after_value=str(new_available_count),
                now=now,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM daily_inventories WHERE id = ?",
                (inv.id,),
            ).fetchone()
        if updated is None:
            raise ResourceNotFoundError("DailyInventory", inv.id)
        return _row_to_inventory(updated)

    def _create_price_approval(
        self,
        conn: sqlite3.Connection,
        actor: User,
        room_type_id: int,
        start_date: date,
        end_date: date,
        baseline_price: Decimal,
        normalized_price: Decimal,
        max_ratio: Decimal,
        now: datetime,
    ) -> PriceApproval:
        """Persist PENDING price approval for changes >20% without modifying live prices."""
        cursor = conn.execute(
            """
            INSERT INTO price_approvals (
                room_type_id, start_date, end_date, old_price, new_price,
                change_ratio, status, applicant_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                room_type_id,
                start_date.isoformat(),
                end_date.isoformat(),
                str(baseline_price),
                str(normalized_price),
                str(max_ratio.quantize(Decimal("0.0001"))),
                ApprovalStatus.PENDING.value,
                actor.id,
                format_dt(now),
            ),
        )
        approval_id = int(cursor.lastrowid)
        self.audit.write_log(
            operator_id=actor.id,
            operator_role=actor.role.value,
            target_type="PRICE_APPROVAL",
            target_id=str(approval_id),
            action_type="SUBMIT_PRICE_APPROVAL",
            before_value=str(baseline_price),
            after_value=f"{normalized_price} ({start_date}..{end_date})",
            now=now,
            conn=conn,
        )
        app_row = conn.execute(
            "SELECT * FROM price_approvals WHERE id = ?",
            (approval_id,),
        ).fetchone()
        if app_row is None:
            raise HotelSystemError(f"Failed to reload price approval {approval_id}.")
        return _row_to_approval(app_row)

    def batch_update_rate(
        self,
        actor: User,
        room_type_id: int,
        start_date: date,
        end_date: date,
        new_price: Decimal | str | int | float,
        now: datetime | None = None,
    ) -> PriceApproval | list[DailyInventory]:
        """Update nightly rates directly within +-20%, or create a PENDING PriceApproval."""
        if end_date < start_date:
            raise ValidationError("end_date cannot precede start_date.", field="end_date")
        normalized_price = quantize_money(new_price)
        if normalized_price <= Decimal("0.00"):
            raise ValidationError("new_price must be positive.", field="new_price")

        with self.db.read_connection() as conn:
            rt_row = self._get_room_type_row(conn, room_type_id)
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=int(rt_row["store_id"]),
            action="BATCH_UPDATE_RATE",
            target_type="ROOM_TYPE",
            target_id=str(room_type_id),
            now=now,
        )

        target_dates = iter_inclusive_dates(start_date, end_date)
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            inventories = self.ensure_inventory_dates(conn, room_type_id, target_dates)
            baseline_price = inventories[0].price
            max_ratio = max(
                abs(normalized_price - inv.price) / inv.price for inv in inventories
            )
            if max_ratio > MAX_DIRECT_RATE_CHANGE_RATIO:
                return self._create_price_approval(
                    conn,
                    actor,
                    room_type_id,
                    start_date,
                    end_date,
                    baseline_price,
                    normalized_price,
                    max_ratio,
                    current_time,
                )

            for inv in inventories:
                conn.execute(
                    "UPDATE daily_inventories SET price = ?, version = version + 1 WHERE id = ?",
                    (str(normalized_price), inv.id),
                )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="DAILY_INVENTORY",
                target_id=f"{room_type_id}:{start_date}..{end_date}",
                action_type="BATCH_UPDATE_RATE",
                before_value=f"{baseline_price} (max_ratio={max_ratio:.4f})",
                after_value=str(normalized_price),
                now=now,
                conn=conn,
            )
            return self.get_inventory_grid(room_type_id, start_date, end_date)

    def review_price_approval(
        self,
        actor: User,
        approval_id: int,
        approve: bool,
        now: datetime | None = None,
    ) -> PriceApproval:
        """Approve or reject a pending >20% rate adjustment (GROUP_ADMIN only)."""
        self.auth.authorize(
            actor,
            {UserRole.GROUP_ADMIN},
            action="REVIEW_PRICE_APPROVAL",
            target_type="PRICE_APPROVAL",
            target_id=str(approval_id),
            now=now,
        )
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM price_approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
            if row is None:
                raise ResourceNotFoundError("PriceApproval", approval_id)
            approval = _row_to_approval(row)
            if approval.status != ApprovalStatus.PENDING:
                raise ConflictError(f"Approval {approval_id} already {approval.status.value}.")

            new_status = ApprovalStatus.APPROVED if approve else ApprovalStatus.REJECTED
            if approve:
                dates = iter_inclusive_dates(approval.start_date, approval.end_date)
                inventories = self.ensure_inventory_dates(conn, approval.room_type_id, dates)
                for inv in inventories:
                    conn.execute(
                        "UPDATE daily_inventories "
                        "SET price = ?, version = version + 1 WHERE id = ?",
                        (str(approval.new_price), inv.id),
                    )
            conn.execute(
                """
                UPDATE price_approvals
                SET status = ?, reviewer_id = ?, reviewed_at = ?
                WHERE id = ?
                """,
                (new_status.value, actor.id, format_dt(current_time), approval_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="PRICE_APPROVAL",
                target_id=str(approval_id),
                action_type="APPROVE_RATE" if approve else "REJECT_RATE",
                before_value=ApprovalStatus.PENDING.value,
                after_value=f"{new_status.value} price={approval.new_price}",
                now=now,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM price_approvals WHERE id = ?",
                (approval_id,),
            ).fetchone()
        if updated is None:
            raise ResourceNotFoundError("PriceApproval", approval_id)
        return _row_to_approval(updated)

    def list_price_approvals(self, status: ApprovalStatus | None = None) -> list[PriceApproval]:
        """List rate approvals optionally filtered by status."""
        sql = "SELECT * FROM price_approvals"
        params: tuple[object, ...] = ()
        if status is not None:
            sql += " WHERE status = ?"
            params = (status.value,)
        sql += " ORDER BY id DESC"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_approval(row) for row in rows]

    @staticmethod
    def _assert_no_halt_conflicts(
        conn: sqlite3.Connection,
        room_type_id: int,
        date_strings: list[str],
    ) -> None:
        """Raise ConflictError if CONFIRMED orders overlap the halt window (REQ-018)."""
        placeholders = ",".join("?" for _ in date_strings)
        conflicts = conn.execute(
            f"""
            SELECT DISTINCT bo.order_no, u.phone
            FROM booking_orders bo
            JOIN order_night_allocations ona ON ona.order_id = bo.id
            JOIN users u ON u.id = bo.guest_id
            WHERE bo.room_type_id = ?
              AND bo.status = ?
              AND ona.biz_date IN ({placeholders})
            ORDER BY bo.order_no ASC
            """,
            (room_type_id, OrderStatus.CONFIRMED.value, *date_strings),
        ).fetchall()
        if conflicts:
            details = [
                f"{row['order_no']} ({mask_phone(str(row['phone']))})"
                for row in conflicts
            ]
            raise ConflictError(
                "Cannot halt room type while confirmed orders exist on target dates.",
                details=details,
            )

    def toggle_halt(
        self,
        actor: User,
        room_type_id: int,
        start_date: date,
        end_date: date,
        halt: bool,
        now: datetime | None = None,
    ) -> OtaTodo | None:
        """Halt or resume room sales across [start_date, end_date], blocking on CONFIRMED orders."""
        if end_date < start_date:
            raise ValidationError("end_date cannot precede start_date.", field="end_date")
        with self.db.read_connection() as conn:
            rt_row = self._get_room_type_row(conn, room_type_id)
        store_id = int(rt_row["store_id"])
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="TOGGLE_HALT",
            target_type="ROOM_TYPE",
            target_id=str(room_type_id),
            now=now,
        )

        target_dates = iter_inclusive_dates(start_date, end_date)
        date_strings = [d.isoformat() for d in target_dates]
        with self.db.write_transaction() as conn:
            if halt:
                self._assert_no_halt_conflicts(conn, room_type_id, date_strings)

            inventories = self.ensure_inventory_dates(conn, room_type_id, target_dates)
            flag_value = 1 if halt else 0
            for inv in inventories:
                conn.execute(
                    "UPDATE daily_inventories "
                    "SET is_halted = ?, version = version + 1 WHERE id = ?",
                    (flag_value, inv.id),
                )

            todo: OtaTodo | None = None
            if halt:
                cursor = conn.execute(
                    """
                    INSERT INTO ota_todos (
                        store_id, room_type_id, start_date, end_date, channel, is_checked
                    ) VALUES (?, ?, ?, ?, 'OTA人工渠道', 0)
                    """,
                    (store_id, room_type_id, start_date.isoformat(), end_date.isoformat()),
                )
                todo_row = conn.execute(
                    "SELECT * FROM ota_todos WHERE id = ?",
                    (int(cursor.lastrowid),),
                ).fetchone()
                if todo_row is None:
                    raise HotelSystemError("Failed to reload newly created OTA todo.")
                todo = _row_to_ota_todo(todo_row)

            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="ROOM_TYPE",
                target_id=f"{room_type_id}:{start_date}..{end_date}",
                action_type="HALT_ROOM_TYPE" if halt else "RESUME_ROOM_TYPE",
                before_value=f"is_halted={0 if halt else 1}",
                after_value=f"is_halted={flag_value}",
                now=now,
                conn=conn,
            )
            return todo

    def set_maintenance_rooms(
        self,
        actor: User,
        room_type_id: int,
        biz_date: date,
        new_maintenance_count: int,
        now: datetime | None = None,
    ) -> DailyInventory:
        """Update maintenance rooms while preventing negative available inventory (REQ-018)."""
        with self.db.read_connection() as conn:
            rt_row = self._get_room_type_row(conn, room_type_id)
        store_id = int(rt_row["store_id"])
        base_room_count = int(rt_row["base_room_count"])
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="SET_MAINTENANCE",
            target_type="DAILY_INVENTORY",
            target_id=f"{room_type_id}:{biz_date.isoformat()}",
            now=now,
        )
        with self.db.write_transaction() as conn:
            inv = self.ensure_inventory_dates(conn, room_type_id, [biz_date])[0]
            before_val = f"avail={inv.available_count}, maint={inv.maintenance_count}"
            inv.apply_maintenance(new_maintenance_count, base_room_count)
            conn.execute(
                """
                UPDATE daily_inventories
                SET available_count = ?, maintenance_count = ?, version = version + 1
                WHERE id = ?
                """,
                (inv.available_count, inv.maintenance_count, inv.id),
            )
            after_val = f"avail={inv.available_count}, maint={inv.maintenance_count}"
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="DAILY_INVENTORY",
                target_id=f"{room_type_id}:{biz_date.isoformat()}",
                action_type="SET_MAINTENANCE",
                before_value=before_val,
                after_value=after_val,
                now=now,
                conn=conn,
            )
            updated = conn.execute(
                "SELECT * FROM daily_inventories WHERE id = ?",
                (inv.id,),
            ).fetchone()
        if updated is None:
            raise ResourceNotFoundError("DailyInventory", inv.id)
        return _row_to_inventory(updated)

    def list_ota_todos(
        self,
        store_id: int | None = None,
        unchecked_only: bool = False,
    ) -> list[OtaTodo]:
        """List OTA manual closure tasks optionally scoped by store and check status."""
        clauses: list[str] = []
        params: list[object] = []
        if store_id is not None:
            clauses.append("store_id = ?")
            params.append(store_id)
        if unchecked_only:
            clauses.append("is_checked = 0")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM ota_todos {where_sql} ORDER BY id DESC"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_ota_todo(row) for row in rows]

    def check_ota_todo(
        self,
        actor: User,
        todo_id: int,
        now: datetime | None = None,
    ) -> OtaTodo:
        """Mark an OTA manual channel closure task as completed (REQ-012)."""
        with self.db.read_connection() as conn:
            row = conn.execute("SELECT * FROM ota_todos WHERE id = ?", (todo_id,)).fetchone()
        if row is None:
            raise ResourceNotFoundError("OtaTodo", todo_id)
        store_id = int(row["store_id"])
        self.auth.authorize(
            actor,
            {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="CHECK_OTA_TODO",
            target_type="OTA_TODO",
            target_id=str(todo_id),
            now=now,
        )
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE ota_todos
                SET is_checked = 1, checked_by = ?, checked_at = ?
                WHERE id = ?
                """,
                (actor.id, format_dt(current_time), todo_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="OTA_TODO",
                target_id=str(todo_id),
                action_type="CHECK_OTA_TODO",
                before_value="is_checked=0",
                after_value="is_checked=1",
                now=now,
                conn=conn,
            )
            updated = conn.execute("SELECT * FROM ota_todos WHERE id = ?", (todo_id,)).fetchone()
        if updated is None:
            raise ResourceNotFoundError("OtaTodo", todo_id)
        return _row_to_ota_todo(updated)
