"""Tests for store/room maintenance, >20% rate approval, and halt conflict blocking."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.exceptions import ConflictError, ValidationError
from hotel_booking.models import ApprovalStatus, PriceApproval


class InventoryPriceStoreTest(unittest.TestCase):
    """Covers REQ-005, REQ-012 (OTA todo), REQ-013, and REQ-018."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "inv_test.db"
        self.app = HotelApplication(self.db_path, data_dir=Path(self._tmp.name))
        seed_demo_data(self.app)
        self.now = datetime(2026, 11, 15, 16, 0, 0)
        self.guest_tok, _ = self.app.login("13800000001", "Password123!", now=self.now)
        self.staff_tok, _ = self.app.login("13800000005", "Password123!", now=self.now)
        self.mgr1_tok, _ = self.app.login("13800000006", "Password123!", now=self.now)
        self.admin_tok, _ = self.app.login("13800000010", "Password123!", now=self.now)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_price_approval_threshold_over_20_percent(self) -> None:
        """Changes <=20% apply immediately; >20% stay unapplied until GROUP_ADMIN approves."""
        # +10% on room_type 1 (480 -> 528) applies immediately
        direct = self.app.batch_update_rate(
            self.mgr1_tok, 1, date(2026, 11, 18), date(2026, 11, 19), 528, now=self.now
        )
        self.assertIsInstance(direct, list)
        self.assertEqual(direct[0].price, Decimal("528.00"))  # type: ignore[index]

        # +30% on room_type 1 (528 -> 688) triggers pending approval; active price remains 528
        pending = self.app.batch_update_rate(
            self.mgr1_tok, 1, date(2026, 11, 18), date(2026, 11, 19), 688, now=self.now
        )
        self.assertIsInstance(pending, PriceApproval)
        assert isinstance(pending, PriceApproval)
        self.assertEqual(pending.status, ApprovalStatus.PENDING)
        still_old = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 18), date(2026, 11, 18)
        )[0].price
        self.assertEqual(still_old, Decimal("528.00"))

        approved = self.app.review_price_approval(
            self.admin_tok, pending.id, approve=True, now=self.now + timedelta(minutes=2)
        )
        self.assertEqual(approved.status, ApprovalStatus.APPROVED)
        updated_price = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 18), date(2026, 11, 18)
        )[0].price
        self.assertEqual(updated_price, Decimal("688.00"))

    def test_halt_blocked_by_confirmed_order_and_creates_ota_todo_after_cancel(self) -> None:
        """Halting blocks with order numbers & masked phones until confirmed orders resolve."""
        # Confirmed order #3 exists on room_type 1 across 2026-11-15..2026-11-17
        with self.assertRaises(ConflictError) as ctx:
            self.app.toggle_halt(
                self.mgr1_tok, 1, date(2026, 11, 16), date(2026, 11, 16), True, now=self.now
            )
        self.assertTrue(ctx.exception.details)
        self.assertIn("****", ctx.exception.details[0])

        # Cancel confirmed order #3, then retry halt -> succeeds & emits OTA todo
        self.app.cancel_order(self.staff_tok, 3, now=self.now)
        todo = self.app.toggle_halt(
            self.mgr1_tok, 1, date(2026, 11, 16), date(2026, 11, 16), True, now=self.now
        )
        self.assertIsNotNone(todo)
        assert todo is not None
        self.assertFalse(todo.is_checked)
        checked = self.app.check_ota_todo(self.staff_tok, todo.id, now=self.now)
        self.assertTrue(checked.is_checked)

    def test_base_room_count_change_preserves_existing_dates_and_duplicate_names(self) -> None:
        """Duplicate store room names rejected; base_room_count changes only future new dates."""
        mgr_user = self.app.auth.authenticate(self.mgr1_tok, now=self.now)
        with self.assertRaises(ConflictError):
            self.app.create_room_type(
                self.mgr1_tok, 1, "RT-DUP", "豪华大床房", "1.8m", 2, 10, 500, now=self.now
            )

        existing_before = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 20), date(2026, 11, 20)
        )[0].available_count
        self.app.stores.update_room_type_base_count(mgr_user, 1, 45, now=self.now)
        existing_after = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 20), date(2026, 11, 20)
        )[0].available_count
        self.assertEqual(existing_before, existing_after)

        # Newly materialized future date uses new base_room_count=45
        future_date = date(2026, 12, 10)
        with self.app.db.write_transaction() as conn:
            future_inv = self.app.inventory.ensure_inventory_dates(conn, 1, [future_date])[0]
        self.assertEqual(future_inv.available_count, 45)

        # Negative adjustment rejected
        with self.assertRaises(ValidationError):
            self.app.inventory.adjust_inventory(mgr_user, 1, date(2026, 11, 20), -1, now=self.now)


if __name__ == "__main__":
    unittest.main()
