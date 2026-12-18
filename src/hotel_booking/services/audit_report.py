"""Append-only audit logging and operational statistics reports (REQ-008, REQ-009, REQ-022)."""

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3

from hotel_booking.auth import AuthGateway, mask_phone
from hotel_booking.exceptions import (
    HotelSystemError,
    PermissionDeniedError,
    ResourceNotFoundError,
    ValidationError,
)
from hotel_booking.models import (
    AuditLog,
    OrderStatus,
    StoreReport,
    User,
    UserRole,
    quantize_money,
)
from hotel_booking.storage.database import Database, format_dt, iter_inclusive_dates, parse_dt

AUDIT_RETENTION_DAYS = 365


def _row_to_audit_log(row: sqlite3.Row) -> AuditLog:
    """Map an audit_logs SQLite row into an AuditLog dataclass."""
    operated = parse_dt(row["operated_at"])
    if operated is None:
        raise HotelSystemError(f"Audit log {row['id']} has invalid operated_at timestamp.")
    return AuditLog(
        id=int(row["id"]),
        operator_id=int(row["operator_id"]) if row["operator_id"] is not None else None,
        operator_role=str(row["operator_role"]),
        operated_at=operated,
        target_type=str(row["target_type"]),
        target_id=str(row["target_id"]),
        action_type=str(row["action_type"]),
        before_value=str(row["before_value"]),
        after_value=str(row["after_value"]),
        is_success=bool(row["is_success"]),
        fail_reason=str(row["fail_reason"]),
    )


class ReportAuditService:
    """Provides append-only audit trail access and store/group performance metrics."""

    def __init__(self, db: Database, auth: AuthGateway) -> None:
        self.db = db
        self.auth = auth

    def write_log(
        self,
        operator_id: int | None,
        operator_role: str,
        target_type: str,
        target_id: str,
        action_type: str,
        before_value: str,
        after_value: str,
        is_success: bool = True,
        fail_reason: str = "",
        now: datetime | None = None,
        conn: sqlite3.Connection | None = None,
    ) -> int:
        """Append one immutable audit entry inside an active or fresh write transaction."""
        current_time = now or datetime.now()
        params = (
            operator_id,
            operator_role,
            format_dt(current_time),
            target_type,
            target_id,
            action_type,
            before_value,
            after_value,
            1 if is_success else 0,
            fail_reason,
        )
        sql = """
            INSERT INTO audit_logs (
                operator_id, operator_role, operated_at,
                target_type, target_id, action_type,
                before_value, after_value, is_success, fail_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        if conn is not None:
            cursor = conn.execute(sql, params)
            return int(cursor.lastrowid)
        with self.db.write_transaction() as write_conn:
            cursor = write_conn.execute(sql, params)
            return int(cursor.lastrowid)

    def delete_log(
        self,
        actor: User,
        log_id: int,
        now: datetime | None = None,
    ) -> None:
        """Deny all log deletion requests regardless of role and audit the attempt (REQ-008)."""
        self.write_log(
            operator_id=actor.id,
            operator_role=actor.role.value,
            target_type="AUDIT_LOG",
            target_id=str(log_id),
            action_type="DELETE_AUDIT_LOG",
            before_value="",
            after_value="",
            is_success=False,
            fail_reason="Audit logs are append-only and cannot be deleted.",
            now=now,
        )
        raise PermissionDeniedError("Audit logs cannot be deleted by any role.")

    def query_logs(
        self,
        actor: User,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        operator_id: int | None = None,
        target_type: str | None = None,
        page: int = 1,
        page_size: int = 50,
        now: datetime | None = None,
    ) -> list[AuditLog]:
        """Query immutable logs within the 12-month retention window (GROUP_ADMIN only)."""
        self.auth.authorize(
            actor,
            {UserRole.GROUP_ADMIN},
            action="QUERY_AUDIT_LOGS",
            target_type="AUDIT_LOG",
            now=now,
        )
        if page < 1 or page_size < 1:
            raise ValidationError("page and page_size must be positive integers.")
        current_time = now or datetime.now()
        cutoff = current_time - timedelta(days=AUDIT_RETENTION_DAYS)
        effective_start = max(cutoff, start_time) if start_time is not None else cutoff

        clauses = ["operated_at >= ?"]
        params: list[object] = [format_dt(effective_start)]
        if end_time is not None:
            clauses.append("operated_at <= ?")
            params.append(format_dt(end_time))
        if operator_id is not None:
            clauses.append("operator_id = ?")
            params.append(operator_id)
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type.strip())

        where_sql = " AND ".join(clauses)
        offset = (page - 1) * page_size
        params.extend([page_size, offset])
        sql = (
            f"SELECT * FROM audit_logs WHERE {where_sql} "
            "ORDER BY operated_at DESC, id DESC LIMIT ? OFFSET ?"
        )
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [_row_to_audit_log(row) for row in rows]

    @staticmethod
    def _query_sellable_nights(
        conn: sqlite3.Connection,
        store_id: int | None,
        date_strings: list[str],
        placeholders: str,
    ) -> int:
        """Sum available minus maintenance sellable nights over active room types."""
        inv_filter = "AND rt.store_id = ?" if store_id is not None else ""
        inv_params: list[object] = [*date_strings]
        if store_id is not None:
            inv_params.append(store_id)
        inv_rows = conn.execute(
            f"""
            SELECT di.maintenance_count, rt.base_room_count
            FROM daily_inventories di
            JOIN room_types rt ON rt.id = di.room_type_id
            WHERE di.biz_date IN ({placeholders})
              AND rt.is_active = 1
              {inv_filter}
            """,
            tuple(inv_params),
        ).fetchall()
        return sum(
            max(0, int(row["base_room_count"]) - int(row["maintenance_count"]))
            for row in inv_rows
        )

    @staticmethod
    def _query_occupied_and_revenue(
        conn: sqlite3.Connection,
        store_id: int | None,
        date_strings: list[str],
        placeholders: str,
        start_date: date,
        end_date: date,
    ) -> tuple[int, Decimal]:
        """Compute occupied nights and room revenue including NO_SHOW first nights."""
        stay_filter = "AND bo.store_id = ?" if store_id is not None else ""
        stay_rows = conn.execute(
            f"""
            SELECT ona.rooms_occupied, ona.nightly_price_snapshot
            FROM order_night_allocations ona
            JOIN booking_orders bo ON bo.id = ona.order_id
            WHERE ona.biz_date IN ({placeholders})
              AND bo.status IN (?, ?)
              {stay_filter}
            """,
            (
                *date_strings,
                OrderStatus.CHECKED_IN.value,
                OrderStatus.CHECKED_OUT.value,
                *([store_id] if store_id is not None else []),
            ),
        ).fetchall()
        occupied_nights = sum(int(row["rooms_occupied"]) for row in stay_rows)
        room_revenue = sum(
            (
                Decimal(str(row["nightly_price_snapshot"])) * int(row["rooms_occupied"])
                for row in stay_rows
            ),
            start=Decimal("0.00"),
        )
        no_show_params: list[object] = [
            OrderStatus.NO_SHOW.value,
            start_date.isoformat(),
            end_date.isoformat(),
        ]
        if store_id is not None:
            no_show_params.append(store_id)
        no_show_rows = conn.execute(
            f"""
            SELECT bo.room_qty,
                   COALESCE(ona.nightly_price_snapshot, bo.unit_price_snapshot) AS first_night_price
            FROM booking_orders bo
            LEFT JOIN order_night_allocations ona
                   ON ona.order_id = bo.id AND ona.biz_date = bo.check_in_date
            WHERE bo.status = ?
              AND bo.check_in_date >= ?
              AND bo.check_in_date <= ?
              {stay_filter}
            """,
            tuple(no_show_params),
        ).fetchall()
        for row in no_show_rows:
            qty = int(row["room_qty"])
            occupied_nights += qty
            room_revenue += Decimal(str(row["first_night_price"])) * qty
        return occupied_nights, room_revenue

    @staticmethod
    def _query_order_cancel_counts(
        conn: sqlite3.Connection,
        store_id: int | None,
        start_date: date,
        end_date: date,
    ) -> tuple[int, int]:
        """Count total and cancelled orders whose check-in falls inside [start_date, end_date]."""
        stay_filter = "AND bo.store_id = ?" if store_id is not None else ""
        order_params: list[object] = [start_date.isoformat(), end_date.isoformat()]
        if store_id is not None:
            order_params.append(store_id)
        order_rows = conn.execute(
            f"""
            SELECT status
            FROM booking_orders bo
            WHERE bo.check_in_date >= ?
              AND bo.check_in_date <= ?
              {stay_filter}
            """,
            tuple(order_params),
        ).fetchall()
        total_orders = len(order_rows)
        cancelled_orders = sum(
            1 for row in order_rows if row["status"] == OrderStatus.CANCELLED.value
        )
        return total_orders, cancelled_orders

    def _compute_store_metrics(
        self,
        conn: sqlite3.Connection,
        store_id: int | None,
        store_name: str,
        start_date: date,
        end_date: date,
    ) -> StoreReport:
        """Compute occupied nights, sellable nights, rates, and room revenue for [start, end]."""
        if end_date < start_date:
            raise ValidationError("end_date cannot precede start_date.", field="end_date")
        date_strings = [day.isoformat() for day in iter_inclusive_dates(start_date, end_date)]
        placeholders = ",".join("?" for _ in date_strings)

        sellable_nights = self._query_sellable_nights(
            conn, store_id, date_strings, placeholders
        )
        occupied_nights, room_revenue = self._query_occupied_and_revenue(
            conn, store_id, date_strings, placeholders, start_date, end_date
        )
        total_orders, cancelled_orders = self._query_order_cancel_counts(
            conn, store_id, start_date, end_date
        )

        occupancy_rate: Decimal | None = None
        if sellable_nights > 0:
            occupancy_rate = (
                Decimal(occupied_nights) / Decimal(sellable_nights)
            ).quantize(Decimal("0.0001"))

        cancel_rate: Decimal | None = None
        if total_orders > 0:
            cancel_rate = (
                Decimal(cancelled_orders) / Decimal(total_orders)
            ).quantize(Decimal("0.0001"))

        return StoreReport(
            store_id=store_id,
            store_name=store_name,
            start_date=start_date,
            end_date=end_date,
            occupied_nights=occupied_nights,
            sellable_nights=sellable_nights,
            occupancy_rate=occupancy_rate,
            cancelled_orders=cancelled_orders,
            total_orders=total_orders,
            cancel_rate=cancel_rate,
            room_revenue=quantize_money(room_revenue),
        )

    def generate_store_report(
        self,
        actor: User,
        store_id: int,
        start_date: date,
        end_date: date,
        now: datetime | None = None,
    ) -> StoreReport:
        """Generate store-level operational KPI report (store manager own store or group admin)."""
        self.auth.authorize(
            actor,
            {UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="GENERATE_STORE_REPORT",
            target_type="STORE",
            target_id=str(store_id),
            now=now,
        )
        with self.db.read_connection() as conn:
            store = conn.execute("SELECT name FROM stores WHERE id = ?", (store_id,)).fetchone()
            if store is None:
                raise ResourceNotFoundError("Store", store_id)
            return self._compute_store_metrics(
                conn, store_id, str(store["name"]), start_date, end_date
            )

    def generate_group_report(
        self,
        actor: User,
        start_date: date,
        end_date: date,
        now: datetime | None = None,
    ) -> StoreReport:
        """Generate group-wide operational KPI report across all stores (GROUP_ADMIN only)."""
        self.auth.authorize(
            actor,
            {UserRole.GROUP_ADMIN},
            action="GENERATE_GROUP_REPORT",
            target_type="GROUP",
            now=now,
        )
        with self.db.read_connection() as conn:
            return self._compute_store_metrics(conn, None, "全部门店", start_date, end_date)

    def export_report_csv(
        self,
        actor: User,
        output_path: str | Path,
        start_date: date,
        end_date: date,
        store_id: int | None = None,
        now: datetime | None = None,
    ) -> Path:
        """Export metrics summary and phone-masked order detail CSV (REQ-011, REQ-022)."""
        if store_id is None:
            report = self.generate_group_report(actor, start_date, end_date, now=now)
        else:
            report = self.generate_store_report(actor, store_id, start_date, end_date, now=now)

        destination = Path(output_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        query_params: list[object] = [start_date.isoformat(), end_date.isoformat()]
        store_clause = ""
        if store_id is not None:
            store_clause = "AND bo.store_id = ?"
            query_params.append(store_id)

        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT bo.order_no, s.name AS store_name, u.display_name, u.phone,
                       rt.name AS room_type_name, bo.check_in_date, bo.check_out_date,
                       bo.room_qty, bo.total_amount, bo.status
                FROM booking_orders bo
                JOIN stores s ON s.id = bo.store_id
                JOIN users u ON u.id = bo.guest_id
                JOIN room_types rt ON rt.id = bo.room_type_id
                WHERE bo.check_in_date >= ? AND bo.check_in_date <= ? {store_clause}
                ORDER BY bo.check_in_date ASC, bo.order_no ASC
                """,
                tuple(query_params),
            ).fetchall()

        with destination.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                [
                    "统计范围",
                    "开始日期",
                    "结束日期",
                    "已入住间夜",
                    "可售间夜",
                    "入住率",
                    "取消单数",
                    "总单数",
                    "取消率",
                    "房费营收",
                    "口径说明",
                ]
            )
            writer.writerow(
                [
                    report.store_name,
                    report.start_date.isoformat(),
                    report.end_date.isoformat(),
                    report.occupied_nights,
                    report.sellable_nights,
                    f"{report.occupancy_rate:.4f}" if report.occupancy_rate is not None else "NULL",
                    report.cancelled_orders,
                    report.total_orders,
                    f"{report.cancel_rate:.4f}" if report.cancel_rate is not None else "NULL",
                    str(report.room_revenue),
                    report.revenue_note,
                ]
            )
            writer.writerow([])
            writer.writerow(
                [
                    "订单号",
                    "门店",
                    "客人",
                    "脱敏手机号",
                    "房型",
                    "入住日期",
                    "离店日期",
                    "间数",
                    "订单总额",
                    "状态",
                ]
            )
            for row in rows:
                writer.writerow(
                    [
                        row["order_no"],
                        row["store_name"],
                        row["display_name"],
                        mask_phone(str(row["phone"])),
                        row["room_type_name"],
                        row["check_in_date"],
                        row["check_out_date"],
                        row["room_qty"],
                        row["total_amount"],
                        row["status"],
                    ]
                )
        return destination
