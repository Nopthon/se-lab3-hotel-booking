"""Expanded unit tests for coverage (>85% core) and regression verification of all 5 Lab 4 fixes."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.auth import PasswordHasher, mask_phone
from hotel_booking.cli import main as cli_main
from hotel_booking.exceptions import (
    AuthenticationError,
    ConflictError,
    InsufficientInventoryError,
    InvalidStateTransitionError,
    PermissionDeniedError,
    ResourceNotFoundError,
    SessionExpiredError,
    ValidationError,
)
from hotel_booking.models import (
    ApprovalStatus,
    CancelRule,
    DailyInventory,
    OrderStatus,
    UserRole,
    quantize_money,
)
from hotel_booking.services.store_room import StoreRoomService
from hotel_booking.services.workflow import OrderWorkflowService


class UnitCoverageAndFixRegressionTest(unittest.TestCase):
    """Covers boundary paths and verifies all five Lab 4 defect repairs."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "unit_cov.db"
        self.app = HotelApplication(self.db_path, data_dir=self.tmp_dir)
        seed_demo_data(self.app)
        self.now = datetime(2026, 11, 15, 16, 0, 0)
        self.guest1_tok, self.guest1 = self.app.login("13800000001", "Password123!", now=self.now)
        self.guest2_tok, self.guest2 = self.app.login("13800000002", "Password123!", now=self.now)
        self.staff_tok, self.staff = self.app.login("13800000005", "Password123!", now=self.now)
        self.mgr1_tok, self.mgr1 = self.app.login("13800000006", "Password123!", now=self.now)
        self.admin_tok, self.admin = self.app.login("13800000010", "Password123!", now=self.now)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_fix1_expired_session_token_persists_null_in_db(self) -> None:
        """Fix 1 (CWE-613): expired session commits active_token=NULL instead of rolling back."""
        tok, _ = self.app.login("13800000003", "Password123!", now=self.now)
        with self.assertRaises(SessionExpiredError):
            self.app.auth.authenticate(tok, now=self.now + timedelta(minutes=35))
        user = self.app.auth.get_user_by_phone("13800000003")
        self.assertIsNotNone(user)
        assert user is not None
        self.assertIsNone(user.active_token)
        # Re-checking the same expired token now fails immediately as invalid token
        with self.assertRaises(AuthenticationError):
            self.app.auth.authenticate(tok, now=self.now + timedelta(minutes=36))

    def test_fix2_guest_cross_order_raises_403_and_persists_audit_log(self) -> None:
        """Fix 2 (CWE-863): guest accessing another guest's order raises 403 and saves audit log."""
        order = self.app.create_order(
            self.guest1_tok,
            "fix2-req-1",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 19),
            now=self.now,
        )
        with self.assertRaises(PermissionDeniedError) as mod_ctx:
            self.app.modify_order(
                self.guest2_tok,
                order.id,
                new_check_in=date(2026, 11, 18),
                new_check_out=date(2026, 11, 20),
                now=self.now,
            )
        self.assertEqual(mod_ctx.exception.status_code, 403)
        with self.assertRaises(PermissionDeniedError):
            self.app.cancel_order(self.guest2_tok, order.id, now=self.now)

        logs = self.app.query_audit_logs(self.admin_tok, page_size=100, now=self.now)
        failed_guest_logs = [
            log for log in logs
            if not log.is_success
            and log.target_id == order.order_no
            and log.action_type in ("MODIFY_ORDER", "CANCEL_ORDER")
        ]
        self.assertEqual(len(failed_guest_logs), 2)

    def test_fix3_noshow_revenue_uses_actual_first_night_price_not_average(self) -> None:
        """Fix 3 (CWE-682): NO_SHOW report revenue uses night-1 snapshot on multi-rate stays."""
        # Day 1 (11-18) = 480.00, Day 2 (11-19) = 560.00 (+16.7% <= 20%, applies immediately)
        self.app.batch_update_rate(
            self.mgr1_tok, 1, date(2026, 11, 19), date(2026, 11, 19), 560, now=self.now
        )
        order = self.app.create_order(
            self.guest1_tok,
            "fix3-noshow-multi-rate",
            room_type_id=1,
            check_in_date=date(2026, 11, 18),
            check_out_date=date(2026, 11, 20),
            room_qty=1,
            guest_count=1,
            now=self.now,
        )
        self.assertEqual(order.unit_price_snapshot, Decimal("520.00"))
        self.assertEqual(order.total_amount, Decimal("1040.00"))
        self.app.confirm_order(self.staff_tok, order.id, now=self.now + timedelta(minutes=2))

        next_day = datetime(2026, 11, 19, 0, 10)
        staff_next, _ = self.app.login("13800000005", "Password123!", now=next_day)
        marked = self.app.mark_no_show(staff_next, order.id, now=next_day)
        self.assertEqual(marked.deducted_amount, Decimal("480.00"))

        admin_next, _ = self.app.login("13800000010", "Password123!", now=next_day)
        store_report = self.app.get_report(
            admin_next, date(2026, 11, 18), date(2026, 11, 19), store_id=1, now=next_day
        )
        # Must equal actual first-night rate 480.00, NOT multi-night average 520.00
        self.assertEqual(store_report.room_revenue, Decimal("480.00"))
        self.assertEqual(store_report.occupied_nights, 1)

    def test_fix4_and_fix5_quantize_money_and_date_overflow_guards(self) -> None:
        """Fix 4 & 5 (CWE-20, CWE-190): bad money strings/floats and max dates raise ValidationError."""
        for bad_val in ("", "abc", float("nan"), float("inf"), float("-inf"), 1e132):
            with self.assertRaises(ValidationError):
                quantize_money(bad_val)
        self.assertEqual(quantize_money("123.456"), Decimal("123.46"))

        with self.assertRaises(ValidationError):
            OrderWorkflowService.compute_no_show_unlock_time(date.max)
        with self.assertRaises(ValidationError):
            StoreRoomService.compute_calendar_end_day(date(9999, 12, 20), 30)
        with self.assertRaises(ValidationError):
            StoreRoomService.compute_calendar_end_day(date(2026, 11, 15), -1)

    def test_auth_masking_and_password_hasher_boundaries(self) -> None:
        """Covers mask_phone short/non-11 lengths and PasswordHasher malformed hash handling."""
        self.assertEqual(mask_phone("1234"), "****")
        self.assertEqual(mask_phone("12345678"), "12****78")
        with self.assertRaises(ValidationError):
            PasswordHasher.hash_password("")
        self.assertFalse(PasswordHasher.verify_password("x", "invalid_format"))
        self.assertFalse(PasswordHasher.verify_password("x", "pbkdf2_sha256$notint$a$b"))
        with self.assertRaises(AuthenticationError):
            self.app.auth.authenticate("", now=self.now)
        with self.assertRaises(AuthenticationError):
            self.app.login("13800000001", "WrongPassword!", now=self.now)
        self.assertIsNotNone(self.app.auth.get_user(self.guest1.id))

    def test_booking_search_and_order_validation_boundaries(self) -> None:
        """Covers BookingService filter combinations, invalid params, reject, and idempotent ops."""
        with self.assertRaises(ValidationError):
            self.app.booking.check_availability(check_in_date=None, check_out_date=None)
        with self.assertRaises(ValidationError):
            self.app.search_rooms(date(2026, 11, 17), date(2026, 11, 17))
        with self.assertRaises(ValidationError):
            self.app.search_rooms(date(2026, 11, 15), date(2026, 11, 17), guest_count=0)

        filtered = self.app.search_rooms(
            date(2026, 11, 16),
            date(2026, 11, 18),
            store_id=1,
            room_type_name="豪华",
            min_price=Decimal("500"),
            max_price=Decimal("580"),
            free_cancel_only=True,
        )
        self.assertTrue(filtered)
        self.assertTrue(all(item.cancel_rule == CancelRule.FREE_CANCEL for item in filtered))

        # Reject pending order with blank reason fails; valid reason releases stock
        pending = self.app.create_order(
            self.guest1_tok,
            "rej-req-1",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 18),
            now=self.now,
        )
        with self.assertRaises(ValidationError):
            self.app.reject_order(self.staff_tok, pending.id, "   ", now=self.now)
        rejected = self.app.reject_order(self.staff_tok, pending.id, "客人重复下单", now=self.now)
        self.assertEqual(rejected.status, OrderStatus.CANCELLED)

        # Idempotent cancel on already cancelled order returns same order
        same = self.app.cancel_order(self.guest1_tok, rejected.id, now=self.now)
        self.assertEqual(same.status, OrderStatus.CANCELLED)

        # Cannot modify cancelled order
        with self.assertRaises(InvalidStateTransitionError):
            self.app.modify_order(
                self.guest1_tok, rejected.id, date(2026, 11, 18), date(2026, 11, 19), now=self.now
            )

        # Keyword search in list_orders
        matched = self.app.list_orders(self.staff_tok, keyword=rejected.order_no, now=self.now)
        self.assertEqual(len(matched), 1)

    def test_store_suspend_room_deactivate_and_inventory_boundaries(self) -> None:
        """Covers store suspension blocking/success, room deactivation, and inventory edges."""
        # Store 1 has unfinished orders -> suspend_store must raise ConflictError
        with self.assertRaises(ConflictError):
            self.app.stores.suspend_store(self.admin, 1, now=self.now)

        # Create clean store 4 with room type, then deactivate room type & suspend store
        store4 = self.app.create_store(
            self.admin_tok,
            "STORE-04",
            "4号门店",
            "区域C",
            "区域C 4号路",
            20,
            "010-00000004",
            now=self.now,
        )
        rt4 = self.app.create_room_type(
            self.admin_tok,
            store4.id,
            "RT-401",
            "标准双床房",
            "1.2m x 2",
            2,
            10,
            400,
            CancelRule.FREE_CANCEL,
            calendar_start=date(2026, 11, 15),
            calendar_days=5,
            now=self.now,
        )
        deactivated = self.app.stores.deactivate_room_type(self.admin, rt4.id, now=self.now)
        self.assertFalse(deactivated.is_active)
        suspended = self.app.stores.suspend_store(self.admin, store4.id, now=self.now)
        self.assertTrue(suspended.is_suspended)

        # Booking on inactive room type raises InsufficientInventoryError
        with self.assertRaises(InsufficientInventoryError):
            self.app.create_order(
                self.guest1_tok,
                "inactive-rt-req",
                rt4.id,
                date(2026, 11, 15),
                date(2026, 11, 16),
                now=self.now,
            )

        # Inventory maintenance boundaries and DailyInventory domain guards
        inv = DailyInventory(1, 1, date(2026, 11, 15), 5, 0, Decimal("500.00"))
        with self.assertRaises(ValidationError):
            inv.deduct(0)
        with self.assertRaises(ValidationError):
            inv.release(0)
        with self.assertRaises(ValidationError):
            inv.apply_maintenance(-1, 5)
        with self.assertRaises(ValidationError):
            inv.apply_maintenance(6, 5)

        # Rejecting a pending price approval keeps original price unchanged
        pending_approvals = self.app.inventory.list_price_approvals(ApprovalStatus.PENDING)
        self.assertTrue(pending_approvals)
        rejected_app = self.app.review_price_approval(
            self.admin_tok, pending_approvals[0].id, approve=False, now=self.now
        )
        self.assertEqual(rejected_app.status, ApprovalStatus.REJECTED)
        with self.assertRaises(ConflictError):
            self.app.review_price_approval(
                self.admin_tok, pending_approvals[0].id, approve=True, now=self.now
            )
        with self.assertRaises(ResourceNotFoundError):
            self.app.inventory.check_ota_todo(self.staff, 999999, now=self.now)

    def test_cli_subcommands_end_to_end(self) -> None:
        """Exercises CLI subcommands against an isolated temporary SQLite database."""
        cli_db = str(self.tmp_dir / "cli_unit.db")
        self.assertEqual(cli_main(["--db", cli_db, "init-demo"]), 0)
        self.assertEqual(
            cli_main(
                [
                    "--db",
                    cli_db,
                    "search",
                    "--city",
                    "区域A",
                    "--check-in",
                    "2026-11-15",
                    "--check-out",
                    "2026-11-17",
                ]
            ),
            0,
        )
        self.assertEqual(
            cli_main(
                [
                    "--db",
                    cli_db,
                    "book",
                    "--request-id",
                    "cli-book-1",
                    "--room-type-id",
                    "1",
                    "--check-in",
                    "2026-11-17",
                    "--check-out",
                    "2026-11-18",
                ]
            ),
            0,
        )
        self.assertEqual(cli_main(["--db", cli_db, "orders"]), 0)
        self.assertEqual(cli_main(["--db", cli_db, "confirm", "--order-id", "1"]), 0)
        self.assertEqual(cli_main(["--db", cli_db, "report"]), 0)
        self.assertEqual(cli_main(["--db", cli_db, "audit-logs", "--limit", "5"]), 0)
        self.assertEqual(cli_main(["--db", cli_db, "backup"]), 0)
        self.assertEqual(cli_main(["--db", cli_db, "offline-demo"]), 0)
        # Error path returns exit code 2
        self.assertEqual(cli_main(["--db", cli_db, "confirm", "--order-id", "99999"]), 2)


if __name__ == "__main__":
    unittest.main()
