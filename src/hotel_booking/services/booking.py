"""Room search, atomic multi-night booking, modification, and cancellation."""

from datetime import date, datetime, timedelta
from decimal import Decimal
import sqlite3

from hotel_booking.auth import AuthGateway, IdempotencyFilter, mask_phone
from hotel_booking.exceptions import (
    HotelSystemError,
    InsufficientInventoryError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ResourceNotFoundError,
    ValidationError,
)
from hotel_booking.models import (
    BookingOrder,
    CancelRule,
    OrderNightAllocation,
    OrderStatus,
    RoomSearchResult,
    User,
    UserRole,
    quantize_money,
)
from hotel_booking.services.audit_report import ReportAuditService
from hotel_booking.services.inventory_price import InventoryPriceService
from hotel_booking.storage.database import Database, format_dt, iter_dates, parse_dt

CONFIRM_WINDOW_MINUTES = 30


def row_to_allocation(row: sqlite3.Row) -> OrderNightAllocation:
    """Convert an order_night_allocations row into an OrderNightAllocation object."""
    return OrderNightAllocation(
        id=int(row["id"]),
        order_id=int(row["order_id"]),
        room_type_id=int(row["room_type_id"]),
        biz_date=date.fromisoformat(str(row["biz_date"])),
        rooms_occupied=int(row["rooms_occupied"]),
        nightly_price_snapshot=quantize_money(row["nightly_price_snapshot"]),
    )


def fetch_order(conn: sqlite3.Connection, order_id: int) -> BookingOrder:
    """Load BookingOrder along with its ordered nightly allocations."""
    row = conn.execute("SELECT * FROM booking_orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        raise ResourceNotFoundError("BookingOrder", order_id)
    alloc_rows = conn.execute(
        "SELECT * FROM order_night_allocations WHERE order_id = ? ORDER BY biz_date ASC",
        (order_id,),
    ).fetchall()
    deadline = parse_dt(row["confirm_deadline"])
    if deadline is None:
        raise HotelSystemError(f"Order {order_id} has invalid confirm_deadline.")
    return BookingOrder(
        id=int(row["id"]),
        order_no=str(row["order_no"]),
        request_id=str(row["request_id"]),
        guest_id=int(row["guest_id"]),
        store_id=int(row["store_id"]),
        room_type_id=int(row["room_type_id"]),
        check_in_date=date.fromisoformat(str(row["check_in_date"])),
        check_out_date=date.fromisoformat(str(row["check_out_date"])),
        room_qty=int(row["room_qty"]),
        guest_count=int(row["guest_count"]),
        unit_price_snapshot=quantize_money(row["unit_price_snapshot"]),
        total_amount=quantize_money(row["total_amount"]),
        deducted_amount=quantize_money(row["deducted_amount"]),
        status=OrderStatus(row["status"]),
        confirm_deadline=deadline,
        room_number=str(row["room_number"]),
        checked_in_at=parse_dt(row["checked_in_at"]),
        checked_out_at=parse_dt(row["checked_out_at"]),
        created_at=parse_dt(row["created_at"]),
        allocations=[row_to_allocation(item) for item in alloc_rows],
    )


class BookingService:
    """Implements room search, idempotent atomic booking, rescheduling, and cancellation."""

    def __init__(
        self,
        db: Database,
        auth: AuthGateway,
        audit: ReportAuditService,
        inventory: InventoryPriceService,
    ) -> None:
        self.db = db
        self.auth = auth
        self.audit = audit
        self.inventory = inventory

    @staticmethod
    def _validate_stay_dates(check_in_date: date, check_out_date: date) -> list[date]:
        """Validate stay range and return ordered stay dates."""
        if check_in_date >= check_out_date:
            raise ValidationError(
                "check_out_date must be strictly after check_in_date.",
                field="check_out_date",
            )
        return iter_dates(check_in_date, check_out_date)

    @staticmethod
    def _generate_order_no(conn: sqlite3.Connection, check_in_date: date) -> str:
        """Generate sequential order reference number matching RES-YYYYMMDD-NNNN."""
        prefix = f"RES-{check_in_date.strftime('%Y%m%d')}-"
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM booking_orders WHERE order_no LIKE ?",
            (f"{prefix}%",),
        ).fetchone()
        seq = (int(row["cnt"]) if row is not None else 0) + 1
        candidate = f"{prefix}{seq:04d}"
        while conn.execute(
            "SELECT 1 FROM booking_orders WHERE order_no = ?",
            (candidate,),
        ).fetchone() is not None:
            seq += 1
            candidate = f"{prefix}{seq:04d}"
        return candidate

    def _deduct_nights_in_tx(
        self,
        conn: sqlite3.Connection,
        room_type_id: int,
        stay_dates: list[date],
        room_qty: int,
    ) -> tuple[Decimal, Decimal, list[tuple[date, Decimal]]]:
        """Lock and deduct sorted daily_inventories rows within the active write transaction."""
        inventories = self.inventory.ensure_inventory_dates(conn, room_type_id, stay_dates)
        nightly_breakdown: list[tuple[date, Decimal]] = []
        total_amount = Decimal("0.00")
        for inv in inventories:
            inv.deduct(room_qty)
            conn.execute(
                """
                UPDATE daily_inventories
                SET available_count = ?, version = ?
                WHERE id = ?
                """,
                (inv.available_count, inv.version, inv.id),
            )
            nightly_breakdown.append((inv.biz_date, inv.price))
            total_amount += inv.price * room_qty
        unit_avg = quantize_money(total_amount / Decimal(len(stay_dates) * room_qty))
        return unit_avg, quantize_money(total_amount), nightly_breakdown

    def _release_allocations_in_tx(
        self,
        conn: sqlite3.Connection,
        allocations: list[OrderNightAllocation],
    ) -> None:
        """Return previously occupied rooms back into sorted daily_inventories rows."""
        ordered = sorted(allocations, key=lambda item: item.biz_date)
        for alloc in ordered:
            inv_list = self.inventory.ensure_inventory_dates(
                conn, alloc.room_type_id, [alloc.biz_date]
            )
            inv = inv_list[0]
            inv.release(alloc.rooms_occupied)
            conn.execute(
                """
                UPDATE daily_inventories
                SET available_count = ?, version = ?
                WHERE id = ?
                """,
                (inv.available_count, inv.version, inv.id),
            )

    def _authorize_order_actor(
        self,
        actor: User,
        order: BookingOrder,
        action: str,
        now: datetime | None = None,
    ) -> None:
        """Verify guest ownership or store staff boundary against an order."""
        if actor.role == UserRole.GUEST:
            if actor.id != order.guest_id:
                self.audit.write_log(
                    operator_id=actor.id,
                    operator_role=actor.role.value,
                    target_type="BOOKING_ORDER",
                    target_id=order.order_no,
                    action_type=action,
                    before_value="",
                    after_value="",
                    is_success=False,
                    fail_reason="Guest cannot access another guest's order.",
                    now=now,
                )
                raise PermissionDeniedError("Permission denied for target order.")
            return
        self.auth.authorize(
            actor,
            {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=order.store_id,
            action=action,
            target_type="BOOKING_ORDER",
            target_id=order.order_no,
            now=now,
        )

    @staticmethod
    def _insert_night_allocations(
        conn: sqlite3.Connection,
        order_id: int,
        room_type_id: int,
        room_qty: int,
        nightly: list[tuple[date, Decimal]],
    ) -> None:
        """Persist per-night room occupation snapshots for an order."""
        for night_date, night_price in nightly:
            conn.execute(
                """
                INSERT INTO order_night_allocations (
                    order_id, room_type_id, biz_date, rooms_occupied, nightly_price_snapshot
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (order_id, room_type_id, night_date.isoformat(), room_qty, str(night_price)),
            )

    @staticmethod
    def _build_search_result(
        conn: sqlite3.Connection,
        rt_row: sqlite3.Row,
        stay_dates: list[date],
        date_strings: list[str],
        placeholders: str,
        room_qty: int,
        guest_count: int,
        min_price: Decimal | None,
        max_price: Decimal | None,
    ) -> RoomSearchResult | None:
        """Evaluate room_type availability and pricing for stay_dates."""
        if int(rt_row["max_guests"]) * room_qty < guest_count:
            return None
        inv_rows = conn.execute(
            f"""
            SELECT biz_date, available_count, price, is_halted
            FROM daily_inventories
            WHERE room_type_id = ? AND biz_date IN ({placeholders})
            ORDER BY biz_date ASC
            """,
            (int(rt_row["id"]), *date_strings),
        ).fetchall()
        if len(inv_rows) != len(stay_dates):
            return None
        if any(
            bool(item["is_halted"]) or int(item["available_count"]) < room_qty
            for item in inv_rows
        ):
            return None

        nightly_prices = [
            (
                date.fromisoformat(str(item["biz_date"])),
                quantize_money(item["price"]),
                int(item["available_count"]),
            )
            for item in inv_rows
        ]
        sum_single_room = sum((item[1] for item in nightly_prices), start=Decimal("0.00"))
        avg_price = quantize_money(sum_single_room / Decimal(len(stay_dates)))
        if min_price is not None and avg_price < quantize_money(min_price):
            return None
        if max_price is not None and avg_price > quantize_money(max_price):
            return None

        return RoomSearchResult(
            store_id=int(rt_row["store_id"]),
            store_name=str(rt_row["store_name"]),
            city=str(rt_row["store_city"]),
            room_type_id=int(rt_row["id"]),
            room_type_name=str(rt_row["name"]),
            bed_type=str(rt_row["bed_type"]),
            max_guests=int(rt_row["max_guests"]),
            cancel_rule=CancelRule(rt_row["cancel_rule"]),
            min_available=min(item[2] for item in nightly_prices),
            avg_nightly_price=avg_price,
            total_price=quantize_money(sum_single_room * room_qty),
            nightly_prices=nightly_prices,
        )

    @staticmethod
    def _build_search_clauses(
        city: str | None,
        store_id: int | None,
        room_type_name: str | None,
        free_cancel_only: bool,
    ) -> tuple[str, list[object]]:
        """Assemble WHERE clauses and SQL parameters for room availability filtering."""
        clauses = ["s.is_operating = 1", "rt.is_active = 1"]
        params: list[object] = []
        if city:
            clauses.append("s.city = ?")
            params.append(city.strip())
        if store_id is not None:
            clauses.append("s.id = ?")
            params.append(store_id)
        if room_type_name:
            clauses.append("rt.name LIKE ?")
            params.append(f"%{room_type_name.strip()}%")
        if free_cancel_only:
            clauses.append("rt.cancel_rule = ?")
            params.append(CancelRule.FREE_CANCEL.value)
        return " AND ".join(clauses), params

    def _collect_availability_results(
        self,
        stay_dates: list[date],
        room_qty: int,
        guest_count: int,
        min_price: Decimal | None,
        max_price: Decimal | None,
        where_sql: str,
        params: list[object],
    ) -> list[RoomSearchResult]:
        """Run database lookup and construct sorted search results."""
        date_strings = [day.isoformat() for day in stay_dates]
        placeholders = ",".join("?" for _ in date_strings)
        results: list[RoomSearchResult] = []
        with self.db.read_connection() as conn:
            rt_rows = conn.execute(
                f"""
                SELECT rt.*, s.name AS store_name, s.city AS store_city
                FROM room_types rt
                JOIN stores s ON s.id = rt.store_id
                WHERE {where_sql}
                """,
                tuple(params),
            ).fetchall()
            for rt_row in rt_rows:
                item = self._build_search_result(
                    conn,
                    rt_row,
                    stay_dates,
                    date_strings,
                    placeholders,
                    room_qty,
                    guest_count,
                    min_price,
                    max_price,
                )
                if item is not None:
                    results.append(item)
        results.sort(key=lambda item: (item.total_price, item.room_type_id))
        return results

    def check_availability(
        self,
        city: str | None = None,
        check_in_date: date | None = None,
        check_out_date: date | None = None,
        guest_count: int = 1,
        room_qty: int = 1,
        room_type_name: str | None = None,
        min_price: Decimal | None = None,
        max_price: Decimal | None = None,
        store_id: int | None = None,
        free_cancel_only: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> list[RoomSearchResult]:
        """Search available room types across operating stores sorted by total price (REQ-014)."""
        if check_in_date is None or check_out_date is None:
            raise ValidationError("check_in_date and check_out_date are required.")
        if guest_count <= 0 or room_qty <= 0 or page < 1 or page_size < 1:
            raise ValidationError("guest_count, room_qty, page, and page_size must be positive.")

        stay_dates = self._validate_stay_dates(check_in_date, check_out_date)
        where_sql, params = self._build_search_clauses(
            city, store_id, room_type_name, free_cancel_only
        )
        results = self._collect_availability_results(
            stay_dates,
            room_qty,
            guest_count,
            min_price,
            max_price,
            where_sql,
            params,
        )
        offset = (page - 1) * page_size
        return results[offset : offset + page_size]

    @staticmethod
    def _load_active_room_type(conn: sqlite3.Connection, room_type_id: int) -> sqlite3.Row:
        """Load room type with store operating state and reject missing or inactive rows."""
        rt_row = conn.execute(
            """
            SELECT rt.*, s.is_operating
            FROM room_types rt
            JOIN stores s ON s.id = rt.store_id
            WHERE rt.id = ?
            """,
            (room_type_id,),
        ).fetchone()
        if rt_row is None:
            raise ResourceNotFoundError("RoomType", room_type_id)
        if not bool(rt_row["is_operating"]) or not bool(rt_row["is_active"]):
            raise InsufficientInventoryError("Target store or room type is inactive.")
        return rt_row

    def _insert_order_in_tx(
        self,
        conn: sqlite3.Connection,
        actor: User,
        cleaned_req_id: str,
        effective_guest_id: int,
        store_id: int,
        room_type_id: int,
        check_in_date: date,
        check_out_date: date,
        room_qty: int,
        guest_count: int,
        stay_dates: list[date],
        current_time: datetime,
    ) -> BookingOrder:
        """Deduct nightly inventory and persist new PENDING order plus allocations."""
        unit_avg, total_amount, nightly = self._deduct_nights_in_tx(
            conn, room_type_id, stay_dates, room_qty
        )
        order_no = self._generate_order_no(conn, check_in_date)
        cursor = conn.execute(
            """
            INSERT INTO booking_orders (
                order_no, request_id, guest_id, store_id, room_type_id,
                check_in_date, check_out_date, room_qty, guest_count,
                unit_price_snapshot, total_amount, deducted_amount,
                status, confirm_deadline, room_number, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', ?, ?, '', ?)
            """,
            (
                order_no,
                cleaned_req_id,
                effective_guest_id,
                store_id,
                room_type_id,
                check_in_date.isoformat(),
                check_out_date.isoformat(),
                room_qty,
                guest_count,
                str(unit_avg),
                str(total_amount),
                OrderStatus.PENDING.value,
                format_dt(current_time + timedelta(minutes=CONFIRM_WINDOW_MINUTES)),
                format_dt(current_time),
            ),
        )
        order_id = int(cursor.lastrowid)
        self._insert_night_allocations(conn, order_id, room_type_id, room_qty, nightly)
        self.audit.write_log(
            operator_id=actor.id,
            operator_role=actor.role.value,
            target_type="BOOKING_ORDER",
            target_id=order_no,
            action_type="CREATE_ORDER",
            before_value="",
            after_value=(
                f"status={OrderStatus.PENDING.value}, total={total_amount}, "
                f"dates={check_in_date}..{check_out_date}"
            ),
            now=current_time,
            conn=conn,
        )
        return fetch_order(conn, order_id)

    def create_order(
        self,
        actor: User,
        request_id: str,
        room_type_id: int,
        check_in_date: date,
        check_out_date: date,
        room_qty: int = 1,
        guest_count: int = 1,
        guest_id: int | None = None,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Create a PENDING booking atomically across all stay nights with idempotency."""
        cleaned_req_id = IdempotencyFilter.validate_request_id(request_id)
        if room_qty <= 0 or guest_count <= 0:
            raise ValidationError("room_qty and guest_count must be positive.")
        stay_dates = self._validate_stay_dates(check_in_date, check_out_date)
        effective_guest_id = actor.id if actor.role == UserRole.GUEST else (guest_id or actor.id)
        current_time = now or datetime.now()

        with self.db.write_transaction() as conn:
            existing_id = IdempotencyFilter.find_existing_order_id(conn, cleaned_req_id)
            if existing_id is not None:
                return fetch_order(conn, existing_id)

            rt_row = self._load_active_room_type(conn, room_type_id)
            store_id = int(rt_row["store_id"])
            if actor.role in (UserRole.FRONT_DESK, UserRole.STORE_MANAGER):
                self.auth.authorize(
                    actor,
                    {UserRole.FRONT_DESK, UserRole.STORE_MANAGER},
                    target_store_id=store_id,
                    action="CREATE_ORDER",
                    target_type="ROOM_TYPE",
                    target_id=str(room_type_id),
                    now=current_time,
                )
            if guest_count > int(rt_row["max_guests"]) * room_qty:
                raise ValidationError(
                    "guest_count exceeds maximum capacity for requested room quantity.",
                    field="guest_count",
                )

            return self._insert_order_in_tx(
                conn,
                actor,
                cleaned_req_id,
                effective_guest_id,
                store_id,
                room_type_id,
                check_in_date,
                check_out_date,
                room_qty,
                guest_count,
                stay_dates,
                current_time,
            )

    def modify_order(
        self,
        actor: User,
        order_id: int,
        new_check_in: date,
        new_check_out: date,
        new_room_type_id: int | None = None,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Atomically reschedule or switch room type; rolls back cleanly if new dates lack stock."""
        stay_dates = self._validate_stay_dates(new_check_in, new_check_out)
        current_time = now or datetime.now()
        with self.db.read_connection() as read_conn:
            pre_order = fetch_order(read_conn, order_id)
        self._authorize_order_actor(actor, pre_order, "MODIFY_ORDER", now=current_time)
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            if order.status not in (OrderStatus.PENDING, OrderStatus.CONFIRMED):
                raise InvalidStateTransitionError(
                    order.status.value,
                    order.status.value,
                    "Only PENDING or CONFIRMED orders can be modified.",
                )
            if current_time.date() > order.check_out_date:
                raise ValidationError("Cannot modify an order after its check_out_date.")

            target_rt_id = new_room_type_id or order.room_type_id
            rt_row = self._load_active_room_type(conn, target_rt_id)
            if int(rt_row["store_id"]) != order.store_id:
                raise ValidationError("Cannot modify booking to a different store.")
            if order.guest_count > int(rt_row["max_guests"]) * order.room_qty:
                raise ValidationError("Order guest_count exceeds target room type capacity.")

            before_desc = (
                f"rt={order.room_type_id}, {order.check_in_date}..{order.check_out_date}, "
                f"total={order.total_amount}"
            )
            self._release_allocations_in_tx(conn, order.allocations)
            unit_avg, new_total, nightly = self._deduct_nights_in_tx(
                conn, target_rt_id, stay_dates, order.room_qty
            )
            new_deadline = (
                current_time + timedelta(minutes=CONFIRM_WINDOW_MINUTES)
                if order.status == OrderStatus.PENDING
                else order.confirm_deadline
            )
            conn.execute(
                """
                UPDATE booking_orders
                SET room_type_id = ?, check_in_date = ?, check_out_date = ?,
                    unit_price_snapshot = ?, total_amount = ?, confirm_deadline = ?
                WHERE id = ?
                """,
                (
                    target_rt_id,
                    new_check_in.isoformat(),
                    new_check_out.isoformat(),
                    str(unit_avg),
                    str(new_total),
                    format_dt(new_deadline),
                    order_id,
                ),
            )
            conn.execute("DELETE FROM order_night_allocations WHERE order_id = ?", (order_id,))
            self._insert_night_allocations(conn, order_id, target_rt_id, order.room_qty, nightly)

            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="MODIFY_ORDER",
                before_value=before_desc,
                after_value=(
                    f"rt={target_rt_id}, {new_check_in}..{new_check_out}, total={new_total}"
                ),
                now=current_time,
                conn=conn,
            )
            return fetch_order(conn, order_id)

    def cancel_order(
        self,
        actor: User,
        order_id: int,
        reason: str = "客人申请取消",
        now: datetime | None = None,
    ) -> BookingOrder:
        """Cancel PENDING or CONFIRMED order, compute penalty, and restore all night rooms."""
        current_time = now or datetime.now()
        with self.db.read_connection() as read_conn:
            pre_order = fetch_order(read_conn, order_id)
        self._authorize_order_actor(actor, pre_order, "CANCEL_ORDER", now=current_time)
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            if order.status == OrderStatus.CANCELLED:
                return order
            if not order.can_transition_to(OrderStatus.CANCELLED):
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CANCELLED.value,
                    "Order status does not permit cancellation.",
                )

            rt_row = conn.execute(
                "SELECT cancel_rule FROM room_types WHERE id = ?",
                (order.room_type_id,),
            ).fetchone()
            cancel_rule = (
                CancelRule(rt_row["cancel_rule"])
                if rt_row is not None
                else CancelRule.UNCONFIGURED
            )
            deducted = order.calculate_deduction(cancel_rule)
            self._release_allocations_in_tx(conn, order.allocations)
            conn.execute(
                """
                UPDATE booking_orders
                SET status = ?, deducted_amount = ?
                WHERE id = ?
                """,
                (OrderStatus.CANCELLED.value, str(deducted), order_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="CANCEL_ORDER",
                before_value=order.status.value,
                after_value=(
                    f"{OrderStatus.CANCELLED.value} (deducted={deducted}, reason={reason})"
                ),
                now=current_time,
                conn=conn,
            )
            return fetch_order(conn, order_id)

    def get_order(self, actor: User, order_id: int) -> BookingOrder:
        """Fetch one order subject to guest ownership or store staff scope."""
        with self.db.read_connection() as conn:
            order = fetch_order(conn, order_id)
        self._authorize_order_actor(actor, order, "GET_ORDER")
        return order

    def list_orders(
        self,
        actor: User,
        store_id: int | None = None,
        status: OrderStatus | None = None,
        keyword: str = "",
    ) -> list[dict[str, object]]:
        """List orders with REQ-011 phone masking and role/store filtering."""
        clauses: list[str] = []
        params: list[object] = []

        if actor.role == UserRole.GUEST:
            clauses.append("bo.guest_id = ?")
            params.append(actor.id)
        elif actor.role in (UserRole.FRONT_DESK, UserRole.STORE_MANAGER):
            clauses.append("bo.store_id = ?")
            params.append(actor.store_id)
        elif store_id is not None:
            clauses.append("bo.store_id = ?")
            params.append(store_id)

        if status is not None:
            clauses.append("bo.status = ?")
            params.append(status.value)
        if keyword.strip():
            like_kw = f"%{keyword.strip()}%"
            clauses.append("(bo.order_no LIKE ? OR u.display_name LIKE ? OR u.phone LIKE ?)")
            params.extend([like_kw, like_kw, like_kw])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT bo.*, s.name AS store_name, rt.name AS room_type_name,
                       rt.cancel_rule, u.display_name AS guest_name, u.phone AS guest_phone
                FROM booking_orders bo
                JOIN stores s ON s.id = bo.store_id
                JOIN room_types rt ON rt.id = bo.room_type_id
                JOIN users u ON u.id = bo.guest_id
                {where_sql}
                ORDER BY bo.confirm_deadline ASC, bo.id DESC
                """,
                tuple(params),
            ).fetchall()

        return [
            {
                "id": int(row["id"]),
                "order_no": str(row["order_no"]),
                "store_id": int(row["store_id"]),
                "store_name": str(row["store_name"]),
                "room_type_id": int(row["room_type_id"]),
                "room_type_name": str(row["room_type_name"]),
                "guest_name": str(row["guest_name"]),
                "guest_phone_masked": mask_phone(str(row["guest_phone"])),
                "check_in_date": str(row["check_in_date"]),
                "check_out_date": str(row["check_out_date"]),
                "room_qty": int(row["room_qty"]),
                "total_amount": str(row["total_amount"]),
                "deducted_amount": str(row["deducted_amount"]),
                "status": str(row["status"]),
                "cancel_rule": str(row["cancel_rule"]),
                "confirm_deadline": str(row["confirm_deadline"]),
                "room_number": str(row["room_number"]),
            }
            for row in rows
        ]
