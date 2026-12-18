"""Application facade wiring services, offline read-only gate, and demo data seeding."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from hotel_booking.auth import AuthGateway
from hotel_booking.exceptions import OfflineModeError
from hotel_booking.models import (
    AuditLog,
    BookingOrder,
    CancelRule,
    DailyInventory,
    OrderStatus,
    OtaTodo,
    PriceApproval,
    RoomSearchResult,
    RoomType,
    Store,
    StoreReport,
    User,
    UserRole,
)
from hotel_booking.services import (
    BackupJob,
    BookingService,
    InventoryPriceService,
    NotificationChannel,
    OfflineCache,
    OrderWorkflowService,
    ReportAuditService,
    StoreRoomService,
    TimeoutScheduler,
)
from hotel_booking.storage import Database


class HotelApplication:  # pylint: disable=too-many-public-methods
    """Unified application boundary exposing authenticated and offline-guarded use cases."""

    def __init__(
        self,
        db_path: str | Path,
        data_dir: str | Path | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        default_dir = (
            self.db_path.parent
            if str(db_path) != ":memory:"
            else Path.cwd() / ".hotel_runtime"
        )
        self.data_dir = Path(data_dir) if data_dir is not None else default_dir
        self.db = Database(db_path)
        self.auth = AuthGateway(self.db)
        self.audit = ReportAuditService(self.db, self.auth)
        self.notifier = NotificationChannel(self.audit)
        self.stores = StoreRoomService(self.db, self.auth, self.audit)
        self.inventory = InventoryPriceService(self.db, self.auth, self.audit)
        self.booking = BookingService(self.db, self.auth, self.audit, self.inventory)
        self.workflow = OrderWorkflowService(
            self.db,
            self.auth,
            self.audit,
            self.inventory,
            self.notifier,
        )
        self.scheduler = TimeoutScheduler(self.workflow)
        self.offline_cache = OfflineCache(self.db, self.auth)
        self.backup_job = BackupJob(self.db, self.audit, self.data_dir / "backups")
        self.offline_mode = False
        self.snapshot_dir = self.data_dir / "snapshots"

    def _require_online(self, operation_name: str) -> None:
        """Reject write operations when offline read-only mode is enabled (REQ-012)."""
        if self.offline_mode:
            raise OfflineModeError(
                f"Operation '{operation_name}' is disabled while in offline read-only mode."
            )

    def _authenticate(self, token: str, now: datetime | None = None) -> User:
        """Resolve active session token into authenticated User."""
        return self.auth.authenticate(token, now=now)

    def set_offline_mode(
        self,
        enabled: bool,
        token: str | None = None,
        store_id: int | None = None,
        now: datetime | None = None,
    ) -> Path | None:
        """Toggle offline read-only mode; syncs local store snapshot before disconnecting."""
        if enabled:
            snapshot_file: Path | None = None
            if token and store_id is not None and not self.offline_mode:
                actor = self._authenticate(token, now=now)
                snapshot_file = self.offline_cache.sync_snapshot(
                    actor,
                    store_id,
                    self.snapshot_dir / f"store_{store_id}.json",
                    now=now,
                )
            self.offline_mode = True
            return snapshot_file
        self.offline_mode = False
        return None

    def get_offline_snapshot(self, store_id: int) -> dict[str, object]:
        """Read locally cached store房态 and order snapshot during offline mode."""
        return self.offline_cache.read_snapshot(self.snapshot_dir / f"store_{store_id}.json")

    def login(self, phone: str, password: str, now: datetime | None = None) -> tuple[str, User]:
        """Authenticate a user by phone and password."""
        self._require_online("login")
        return self.auth.login(phone, password, now=now)

    def search_rooms(
        self,
        check_in_date: date,
        check_out_date: date,
        city: str | None = None,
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
        """Query available rooms sorted by total price."""
        self._require_online("search_rooms")
        return self.booking.check_availability(
            city=city,
            check_in_date=check_in_date,
            check_out_date=check_out_date,
            guest_count=guest_count,
            room_qty=room_qty,
            room_type_name=room_type_name,
            min_price=min_price,
            max_price=max_price,
            store_id=store_id,
            free_cancel_only=free_cancel_only,
            page=page,
            page_size=page_size,
        )

    def create_order(
        self,
        token: str,
        request_id: str,
        room_type_id: int,
        check_in_date: date,
        check_out_date: date,
        room_qty: int = 1,
        guest_count: int = 1,
        guest_id: int | None = None,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Submit an atomic multi-night booking order."""
        self._require_online("create_order")
        actor = self._authenticate(token, now=now)
        return self.booking.create_order(
            actor=actor,
            request_id=request_id,
            room_type_id=room_type_id,
            check_in_date=check_in_date,
            check_out_date=check_out_date,
            room_qty=room_qty,
            guest_count=guest_count,
            guest_id=guest_id,
            now=now,
        )

    def modify_order(
        self,
        token: str,
        order_id: int,
        new_check_in: date,
        new_check_out: date,
        new_room_type_id: int | None = None,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Modify order dates or room type."""
        self._require_online("modify_order")
        actor = self._authenticate(token, now=now)
        return self.booking.modify_order(
            actor=actor,
            order_id=order_id,
            new_check_in=new_check_in,
            new_check_out=new_check_out,
            new_room_type_id=new_room_type_id,
            now=now,
        )

    def cancel_order(
        self,
        token: str,
        order_id: int,
        reason: str = "客人申请取消",
        now: datetime | None = None,
    ) -> BookingOrder:
        """Cancel an order and return occupied inventory."""
        self._require_online("cancel_order")
        actor = self._authenticate(token, now=now)
        return self.booking.cancel_order(actor=actor, order_id=order_id, reason=reason, now=now)

    def confirm_order(
        self,
        token: str,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Confirm a PENDING order within its 30-minute confirmation window."""
        self._require_online("confirm_order")
        actor = self._authenticate(token, now=now)
        return self.workflow.confirm_order(actor, order_id, now=now)

    def reject_order(
        self,
        token: str,
        order_id: int,
        reason: str,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Reject/release a PENDING order manually with a recorded reason."""
        self._require_online("reject_order")
        actor = self._authenticate(token, now=now)
        return self.workflow.reject_order(actor, order_id, reason, now=now)

    def check_in(
        self,
        token: str,
        order_id: int,
        room_number: str = "",
        now: datetime | None = None,
    ) -> BookingOrder:
        """Check in a CONFIRMED order."""
        self._require_online("check_in")
        actor = self._authenticate(token, now=now)
        return self.workflow.check_in(actor, order_id, room_number=room_number, now=now)

    def check_out(
        self,
        token: str,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Check out a CHECKED_IN order."""
        self._require_online("check_out")
        actor = self._authenticate(token, now=now)
        return self.workflow.check_out(actor, order_id, now=now)

    def mark_no_show(
        self,
        token: str,
        order_id: int,
        now: datetime | None = None,
    ) -> BookingOrder:
        """Mark an overdue CONFIRMED order as NO_SHOW after check-in next day 00:00."""
        self._require_online("mark_no_show")
        actor = self._authenticate(token, now=now)
        return self.workflow.mark_no_show(actor, order_id, now=now)

    def list_orders(
        self,
        token: str,
        store_id: int | None = None,
        status: OrderStatus | None = None,
        keyword: str = "",
        now: datetime | None = None,
    ) -> list[dict[str, object]]:
        """List orders visible to actor; uses local snapshot in offline store mode."""
        if self.offline_mode and store_id is not None:
            snapshot = self.get_offline_snapshot(store_id)
            orders = snapshot.get("orders", [])
            if not isinstance(orders, list):
                return []
            return list(orders)
        actor = self._authenticate(token, now=now)
        return self.booking.list_orders(actor, store_id=store_id, status=status, keyword=keyword)

    def batch_update_rate(
        self,
        token: str,
        room_type_id: int,
        start_date: date,
        end_date: date,
        new_price: Decimal | str | int | float,
        now: datetime | None = None,
    ) -> PriceApproval | list[DailyInventory]:
        """Adjust nightly rates or queue approval when change exceeds 20%."""
        self._require_online("batch_update_rate")
        actor = self._authenticate(token, now=now)
        return self.inventory.batch_update_rate(
            actor=actor,
            room_type_id=room_type_id,
            start_date=start_date,
            end_date=end_date,
            new_price=new_price,
            now=now,
        )

    def review_price_approval(
        self,
        token: str,
        approval_id: int,
        approve: bool,
        now: datetime | None = None,
    ) -> PriceApproval:
        """Approve or reject a pending price approval."""
        self._require_online("review_price_approval")
        actor = self._authenticate(token, now=now)
        return self.inventory.review_price_approval(actor, approval_id, approve, now=now)

    def toggle_halt(
        self,
        token: str,
        room_type_id: int,
        start_date: date,
        end_date: date,
        halt: bool,
        now: datetime | None = None,
    ) -> OtaTodo | None:
        """Halt or resume sales for a room type over [start_date, end_date]."""
        self._require_online("toggle_halt")
        actor = self._authenticate(token, now=now)
        return self.inventory.toggle_halt(actor, room_type_id, start_date, end_date, halt, now=now)

    def set_maintenance_rooms(
        self,
        token: str,
        room_type_id: int,
        biz_date: date,
        new_maintenance_count: int,
        now: datetime | None = None,
    ) -> DailyInventory:
        """Update maintenance room count for a date."""
        self._require_online("set_maintenance_rooms")
        actor = self._authenticate(token, now=now)
        return self.inventory.set_maintenance_rooms(
            actor, room_type_id, biz_date, new_maintenance_count, now=now
        )

    def check_ota_todo(
        self,
        token: str,
        todo_id: int,
        now: datetime | None = None,
    ) -> OtaTodo:
        """Mark an OTA manual closure checklist item as completed."""
        self._require_online("check_ota_todo")
        actor = self._authenticate(token, now=now)
        return self.inventory.check_ota_todo(actor, todo_id, now=now)

    def get_report(
        self,
        token: str,
        start_date: date,
        end_date: date,
        store_id: int | None = None,
        now: datetime | None = None,
    ) -> StoreReport:
        """Generate store or group operational metrics report."""
        self._require_online("get_report")
        actor = self._authenticate(token, now=now)
        if store_id is None:
            return self.audit.generate_group_report(actor, start_date, end_date, now=now)
        return self.audit.generate_store_report(actor, store_id, start_date, end_date, now=now)

    def query_audit_logs(
        self,
        token: str,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        operator_id: int | None = None,
        target_type: str | None = None,
        page: int = 1,
        page_size: int = 50,
        now: datetime | None = None,
    ) -> list[AuditLog]:
        """Query immutable audit logs (GROUP_ADMIN only)."""
        self._require_online("query_audit_logs")
        actor = self._authenticate(token, now=now)
        return self.audit.query_logs(
            actor,
            start_time=start_time,
            end_time=end_time,
            operator_id=operator_id,
            target_type=target_type,
            page=page,
            page_size=page_size,
            now=now,
        )

    def create_store(
        self,
        token: str,
        code: str,
        name: str,
        city: str,
        address: str,
        total_rooms: int,
        contact_phone: str,
        now: datetime | None = None,
    ) -> Store:
        """Create a store via GROUP_ADMIN."""
        self._require_online("create_store")
        actor = self._authenticate(token, now=now)
        return self.stores.create_store(
            actor, code, name, city, address, total_rooms, contact_phone, now=now
        )

    def create_room_type(
        self,
        token: str,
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
        """Create a store room type and generate calendar inventory."""
        self._require_online("create_room_type")
        actor = self._authenticate(token, now=now)
        return self.stores.create_room_type(
            actor=actor,
            store_id=store_id,
            code=code,
            name=name,
            bed_type=bed_type,
            max_guests=max_guests,
            base_room_count=base_room_count,
            base_price=base_price,
            cancel_rule=cancel_rule,
            calendar_start=calendar_start,
            calendar_days=calendar_days,
            now=now,
        )

    def close(self) -> None:
        """Release all tracked SQLite connections."""
        self.db.close_all()


def seed_demo_data(
    app: HotelApplication,
    base_date: date = date(2026, 11, 15),
) -> dict[str, object]:
    """Populate deterministic demo stores, room types, accounts, orders, and approvals."""
    if app.stores.list_stores():
        return {"already_seeded": True}

    seed_time = datetime.combine(base_date, datetime.min.time()) + timedelta(hours=15, minutes=53)

    admin = app.auth.create_user(
        phone="13800000010",
        password="Password123!",
        role=UserRole.GROUP_ADMIN,
        display_name="admin1",
    )
    admin_token, admin = app.login("13800000010", "Password123!", now=seed_time)

    store1 = app.create_store(
        admin_token,
        "STORE-01",
        "1号门店",
        "区域A",
        "区域A 1号路 100 号",
        84,
        "010-00000001",
        now=seed_time,
    )
    store2 = app.create_store(
        admin_token,
        "STORE-02",
        "2号门店",
        "区域A",
        "区域A 2号路 200 号",
        108,
        "010-00000002",
        now=seed_time,
    )
    store3 = app.create_store(
        admin_token,
        "STORE-03",
        "3号门店",
        "区域B",
        "区域B 3号路 300 号",
        76,
        "010-00000003",
        now=seed_time,
    )

    app.auth.create_user("13800000001", "Password123!", UserRole.GUEST, "tester1")
    app.auth.create_user("13800000002", "Password123!", UserRole.GUEST, "tester2")
    app.auth.create_user("13800000003", "Password123!", UserRole.GUEST, "tester3")
    app.auth.create_user(
        "13800000005", "Password123!", UserRole.FRONT_DESK, "staff1", store_id=store1.id
    )
    app.auth.create_user(
        "13800000006", "Password123!", UserRole.STORE_MANAGER, "manager1", store_id=store1.id
    )
    app.auth.create_user(
        "13800000007", "Password123!", UserRole.STORE_MANAGER, "manager2", store_id=store3.id
    )

    rt_std_k = app.create_room_type(
        admin_token,
        store1.id,
        "RT-STD-K",
        "高级大床房",
        "1.8m 大床",
        2,
        32,
        480,
        CancelRule.FREE_CANCEL,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )
    rt_dlx_k = app.create_room_type(
        admin_token,
        store1.id,
        "RT-DLX-K",
        "豪华大床房",
        "1.8m 大床",
        2,
        24,
        520,
        CancelRule.FREE_CANCEL,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )
    rt_dlx_t = app.create_room_type(
        admin_token,
        store1.id,
        "RT-DLX-T",
        "豪华双床房",
        "1.35m x 2 双床",
        3,
        20,
        560,
        CancelRule.FREE_CANCEL,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )
    app.create_room_type(
        admin_token,
        store1.id,
        "RT-EXE-S",
        "行政套房",
        "2.0m 大床",
        3,
        8,
        880,
        CancelRule.NON_REFUNDABLE,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )
    app.create_room_type(
        admin_token,
        store2.id,
        "RT-201",
        "商务大床房",
        "1.8m 大床",
        2,
        40,
        540,
        CancelRule.FREE_CANCEL,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )
    rt_s3 = app.create_room_type(
        admin_token,
        store3.id,
        "RT-301",
        "精品大床房",
        "1.8m 大床",
        2,
        26,
        640,
        CancelRule.NON_REFUNDABLE,
        calendar_start=base_date,
        calendar_days=14,
        now=seed_time,
    )

    t1_tok, _ = app.login("13800000001", "Password123!", now=seed_time)
    t2_tok, _ = app.login("13800000002", "Password123!", now=seed_time)
    t3_tok, _ = app.login("13800000003", "Password123!", now=seed_time)
    staff_tok, _ = app.login("13800000005", "Password123!", now=seed_time)
    mgr1_tok, _ = app.login("13800000006", "Password123!", now=seed_time)

    # Maintenance example + halted day with OTA todo
    app.set_maintenance_rooms(mgr1_tok, rt_dlx_k.id, base_date, 1, now=seed_time)
    app.toggle_halt(
        mgr1_tok,
        rt_dlx_t.id,
        base_date + timedelta(days=6),
        base_date + timedelta(days=6),
        True,
        now=seed_time,
    )

    # Sample orders covering PENDING, CONFIRMED, and CHECKED_IN
    app.create_order(
        t1_tok,
        "seed-req-001",
        rt_dlx_k.id,
        base_date,
        base_date + timedelta(days=2),
        room_qty=1,
        guest_count=2,
        now=seed_time,
    )
    app.create_order(
        t2_tok,
        "seed-req-002",
        rt_dlx_t.id,
        base_date,
        base_date + timedelta(days=1),
        room_qty=2,
        guest_count=2,
        now=seed_time - timedelta(minutes=22),
    )
    ord_confirmed = app.create_order(
        t3_tok,
        "seed-req-003",
        rt_std_k.id,
        base_date,
        base_date + timedelta(days=2),
        room_qty=1,
        guest_count=1,
        now=seed_time - timedelta(minutes=10),
    )
    app.confirm_order(staff_tok, ord_confirmed.id, now=seed_time)

    ord_checked_in = app.create_order(
        t1_tok,
        "seed-req-004",
        rt_s3.id,
        base_date,
        base_date + timedelta(days=1),
        room_qty=1,
        guest_count=1,
        now=seed_time - timedelta(minutes=30),
    )
    app.confirm_order(admin_token, ord_checked_in.id, now=seed_time - timedelta(minutes=20))
    app.check_in(admin_token, ord_checked_in.id, room_number="0806", now=seed_time)

    # Pending >20% rate adjustment approval (+30.8%: 520 -> 680)
    app.batch_update_rate(
        mgr1_tok,
        rt_dlx_k.id,
        base_date + timedelta(days=5),
        base_date + timedelta(days=6),
        680,
        now=seed_time,
    )

    # Refresh local store 1 snapshot so offline toggle works immediately in GUI/CLI
    app.offline_cache.sync_snapshot(
        app._authenticate(staff_tok, now=seed_time),  # pylint: disable=protected-access
        store1.id,
        app.snapshot_dir / f"store_{store1.id}.json",
        now=seed_time,
    )
    return {
        "already_seeded": False,
        "stores": [store1.id, store2.id, store3.id],
        "admin_id": admin.id,
    }
