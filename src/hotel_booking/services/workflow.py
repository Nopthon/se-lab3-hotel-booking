"""Order fulfillment workflow, timeout cancellation scheduler, and notifications."""

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
import sqlite3

from hotel_booking.auth import AuthGateway
from hotel_booking.exceptions import InvalidStateTransitionError, ValidationError
from hotel_booking.models import BookingOrder, OrderStatus, User, UserRole
from hotel_booking.services.audit_report import ReportAuditService
from hotel_booking.services.booking import fetch_order
from hotel_booking.services.inventory_price import InventoryPriceService
from hotel_booking.storage.database import Database, format_dt


@dataclass(slots=True)
class NotificationEvent:
    """In-memory notification record dispatched to guests and stores."""

    recipient: str
    order_no: str
    message: str
    sent_at: datetime
    delivered: bool


class NotificationChannel:
    """Simulated notification channel supporting fault injection without breaking transactions."""

    def __init__(self, audit: ReportAuditService, simulate_failure: bool = False) -> None:
        self.audit = audit
        self.simulate_failure = simulate_failure
        self.events: list[NotificationEvent] = []

    def send(
        self,
        recipient: str,
        order_no: str,
        message: str,
        now: datetime | None = None,
    ) -> bool:
        """Emit notification; record failures into audit_logs without raising (REQ-003)."""
        current_time = now or datetime.now()
        delivered = not self.simulate_failure
        self.events.append(
            NotificationEvent(
                recipient=recipient,
                order_no=order_no,
                message=message,
                sent_at=current_time,
                delivered=delivered,
            )
        )
        if not delivered:
            self.audit.write_log(
                operator_id=None,
                operator_role="SYSTEM",
                target_type="NOTIFICATION",
                target_id=order_no,
                action_type="SEND_NOTIFICATION",
                before_value="",
                after_value=message,
                is_success=False,
                fail_reason="Simulated notification channel failure.",
                now=current_time,
            )
        return delivered


class OrderWorkflowService:
    """Manages order confirmation, manual reject, timeout release, check-in, check-out, no-show."""

    def __init__(
        self,
        db: Database,
        auth: AuthGateway,
        audit: ReportAuditService,
        inventory: InventoryPriceService,
        notifier: NotificationChannel | None = None,
    ) -> None:
        self.db = db
        self.auth = auth
        self.audit = audit
        self.inventory = inventory
        self.notifier = notifier or NotificationChannel(audit)

    def _release_dates_in_tx(
        self,
        conn: sqlite3.Connection,
        order: BookingOrder,
        after_date: str | None = None,
    ) -> None:
        """Return all or post-first-night allocations back to daily_inventories."""
        for alloc in sorted(order.allocations, key=lambda item: item.biz_date):
            if after_date is not None and alloc.biz_date.isoformat() <= after_date:
                continue
            inv = self.inventory.ensure_inventory_dates(
                conn, alloc.room_type_id, [alloc.biz_date]
            )[0]
            inv.release(alloc.rooms_occupied)
            conn.execute(
                """
                UPDATE daily_inventories
                SET available_count = ?, version = ?
                WHERE id = ?
                """,
                (inv.available_count, inv.version, inv.id),
            )

    def confirm_order(
        self,
        actor: User,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Confirm a PENDING order within the 30-minute confirmation window (REQ-003)."""
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            self.auth.authorize(
                actor,
                {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
                target_store_id=order.store_id,
                action="CONFIRM_ORDER",
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                now=current_time,
            )
            if not order.can_transition_to(OrderStatus.CONFIRMED):
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CONFIRMED.value,
                    "Order already transitioned out of PENDING.",
                )
            cursor = conn.execute(
                """
                UPDATE booking_orders
                SET status = ?
                WHERE id = ? AND status = ?
                """,
                (OrderStatus.CONFIRMED.value, order_id, OrderStatus.PENDING.value),
            )
            if cursor.rowcount == 0:
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CONFIRMED.value,
                    "Order modified concurrently.",
                )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="CONFIRM_ORDER",
                before_value=OrderStatus.PENDING.value,
                after_value=OrderStatus.CONFIRMED.value,
                now=current_time,
                conn=conn,
            )
            updated = fetch_order(conn, order_id)
        self.notifier.send(
            f"guest:{updated.guest_id}",
            updated.order_no,
            f"订单 {updated.order_no} 已确认接单",
            now=current_time,
        )
        return updated

    def reject_order(
        self,
        actor: User,
        order_id: int,
        reason: str,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Manually reject and release inventory for a PENDING order with mandatory reason."""
        if not reason.strip():
            raise ValidationError("Rejection reason is required.", field="reason")
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            self.auth.authorize(
                actor,
                {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
                target_store_id=order.store_id,
                action="REJECT_ORDER",
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                now=current_time,
            )
            if order.status != OrderStatus.PENDING:
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CANCELLED.value,
                    "Only PENDING orders can be rejected.",
                )
            self._release_dates_in_tx(conn, order)
            conn.execute(
                "UPDATE booking_orders SET status = ? WHERE id = ?",
                (OrderStatus.CANCELLED.value, order_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="REJECT_ORDER",
                before_value=OrderStatus.PENDING.value,
                after_value=f"{OrderStatus.CANCELLED.value} (reason={reason.strip()})",
                now=current_time,
                conn=conn,
            )
            updated = fetch_order(conn, order_id)
        self.notifier.send(
            f"guest:{updated.guest_id}",
            updated.order_no,
            f"订单 {updated.order_no} 已被门店拒绝并释放房源：{reason.strip()}",
            now=current_time,
        )
        return updated

    def cancel_timeout_orders(self, now: datetime | None = None) -> list[BookingOrder]:
        """Auto-cancel all PENDING orders past their 30-minute confirmation deadline (REQ-003)."""
        current_time = now or datetime.now()
        cancelled_orders: list[BookingOrder] = []
        with self.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT id FROM booking_orders
                WHERE status = ? AND confirm_deadline <= ?
                ORDER BY confirm_deadline ASC, id ASC
                """,
                (OrderStatus.PENDING.value, format_dt(current_time)),
            ).fetchall()
            for row in rows:
                order = fetch_order(conn, int(row["id"]))
                if order.status != OrderStatus.PENDING:
                    continue
                self._release_dates_in_tx(conn, order)
                conn.execute(
                    "UPDATE booking_orders SET status = ? WHERE id = ? AND status = ?",
                    (OrderStatus.CANCELLED.value, order.id, OrderStatus.PENDING.value),
                )
                self.audit.write_log(
                    operator_id=None,
                    operator_role="SCHEDULER",
                    target_type="BOOKING_ORDER",
                    target_id=order.order_no,
                    action_type="TIMEOUT_CANCEL",
                    before_value=OrderStatus.PENDING.value,
                    after_value=OrderStatus.CANCELLED.value,
                    now=current_time,
                    conn=conn,
                )
                cancelled_orders.append(fetch_order(conn, order.id))

        for cancelled in cancelled_orders:
            self.notifier.send(
                f"guest:{cancelled.guest_id}",
                cancelled.order_no,
                f"订单 {cancelled.order_no} 超过30分钟未确认，已自动取消",
                now=current_time,
            )
            self.notifier.send(
                f"store:{cancelled.store_id}",
                cancelled.order_no,
                f"订单 {cancelled.order_no} 接单超时自动释放库存",
                now=current_time,
            )
        return cancelled_orders

    def check_in(
        self,
        actor: User,
        order_id: int,
        room_number: str = "",
        now: datetime | None = None,
    ) -> BookingOrder:
        """Transition a CONFIRMED order within its stay window into CHECKED_IN (REQ-016)."""
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            self.auth.authorize(
                actor,
                {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
                target_store_id=order.store_id,
                action="CHECK_IN",
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                now=current_time,
            )
            if order.status == OrderStatus.CHECKED_IN:
                return order
            if not order.can_transition_to(OrderStatus.CHECKED_IN):
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CHECKED_IN.value,
                    "Only CONFIRMED orders can check in.",
                )
            today = current_time.date()
            if today < order.check_in_date or today >= order.check_out_date:
                raise ValidationError(
                    f"Check-in only allowed between {order.check_in_date} "
                    f"and {order.check_out_date}.",
                    field="check_in_date",
                )
            conn.execute(
                """
                UPDATE booking_orders
                SET status = ?, checked_in_at = ?, room_number = ?
                WHERE id = ?
                """,
                (
                    OrderStatus.CHECKED_IN.value,
                    format_dt(current_time),
                    room_number.strip(),
                    order_id,
                ),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="CHECK_IN",
                before_value=OrderStatus.CONFIRMED.value,
                after_value=f"{OrderStatus.CHECKED_IN.value} (room={room_number.strip()})",
                now=current_time,
                conn=conn,
            )
            return fetch_order(conn, order_id)

    def check_out(
        self,
        actor: User,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Transition CHECKED_IN order to terminal CHECKED_OUT status (REQ-016)."""
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            self.auth.authorize(
                actor,
                {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
                target_store_id=order.store_id,
                action="CHECK_OUT",
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                now=current_time,
            )
            if not order.can_transition_to(OrderStatus.CHECKED_OUT):
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.CHECKED_OUT.value,
                    "Only CHECKED_IN orders can check out.",
                )
            conn.execute(
                """
                UPDATE booking_orders
                SET status = ?, checked_out_at = ?
                WHERE id = ?
                """,
                (OrderStatus.CHECKED_OUT.value, format_dt(current_time), order_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="CHECK_OUT",
                before_value=OrderStatus.CHECKED_IN.value,
                after_value=OrderStatus.CHECKED_OUT.value,
                now=current_time,
                conn=conn,
            )
            return fetch_order(conn, order_id)

    @staticmethod
    def compute_no_show_unlock_time(check_in_date: date) -> datetime:
        """Compute next-day 00:00 unlock time with date.max overflow guard (CWE-190)."""
        if check_in_date >= date.max:
            raise ValidationError(
                "check_in_date is at maximum supported date; cannot compute next day.",
                field="check_in_date",
            )
        return datetime.combine(check_in_date + timedelta(days=1), time.min)

    def mark_no_show(
        self,
        actor: User,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Mark overdue CONFIRMED order as NO_SHOW, keeping night 1 and releasing nights 2..N."""
        current_time = now or datetime.now()
        with self.db.write_transaction() as conn:
            order = fetch_order(conn, order_id)
            self.auth.authorize(
                actor,
                {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
                target_store_id=order.store_id,
                action="MARK_NO_SHOW",
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                now=current_time,
            )
            if order.status == OrderStatus.NO_SHOW:
                return order
            if not order.can_transition_to(OrderStatus.NO_SHOW):
                raise InvalidStateTransitionError(
                    order.status.value,
                    OrderStatus.NO_SHOW.value,
                    "Only CONFIRMED orders can be marked NO_SHOW.",
                )
            no_show_unlock_time = self.compute_no_show_unlock_time(order.check_in_date)
            if current_time < no_show_unlock_time:
                raise ValidationError(
                    f"NO_SHOW can only be marked after {no_show_unlock_time.isoformat()}.",
                    field="check_in_date",
                )

            first_night = order.check_in_date.isoformat()
            self._release_dates_in_tx(conn, order, after_date=first_night)
            first_night_charge = (
                order.allocations[0].nightly_price_snapshot * order.room_qty
                if order.allocations
                else order.unit_price_snapshot * order.room_qty
            )
            conn.execute(
                """
                UPDATE booking_orders
                SET status = ?, deducted_amount = ?
                WHERE id = ?
                """,
                (OrderStatus.NO_SHOW.value, str(first_night_charge), order_id),
            )
            self.audit.write_log(
                operator_id=actor.id,
                operator_role=actor.role.value,
                target_type="BOOKING_ORDER",
                target_id=order.order_no,
                action_type="MARK_NO_SHOW",
                before_value=OrderStatus.CONFIRMED.value,
                after_value=f"{OrderStatus.NO_SHOW.value} (first_night_fee={first_night_charge})",
                now=current_time,
                conn=conn,
            )
            return fetch_order(conn, order_id)


class TimeoutScheduler:
    """Thin scheduler facade matching UML组件图.puml TimeoutScheduler artifact."""

    def __init__(self, workflow: OrderWorkflowService) -> None:
        self.workflow = workflow

    def run_once(self, now: datetime | None = None) -> list[BookingOrder]:
        """Execute one timeout cancellation sweep."""
        return self.workflow.cancel_timeout_orders(now=now)
