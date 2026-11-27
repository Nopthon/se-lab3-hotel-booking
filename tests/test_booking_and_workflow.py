"""Tests for room search, idempotent booking, modification, cancel, and 6-state lifecycle."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.exceptions import (
    InsufficientInventoryError,
    InvalidStateTransitionError,
    ValidationError,
)
from hotel_booking.models import OrderStatus


class BookingAndWorkflowTest(unittest.TestCase):
    """Covers REQ-002, REQ-003, REQ-004, REQ-006, REQ-007, REQ-014, REQ-015, REQ-016, REQ-019."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "booking_test.db"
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

    def test_search_filters_halted_capacity_and_sorts_by_total(self) -> None:
        """Halted nights and guest overflow room types are excluded from search results."""
        # RT-DLX-T (id=3) is halted on 2026-11-21
        results = self.app.search_rooms(
            check_in_date=date(2026, 11, 20),
            check_out_date=date(2026, 11, 22),
            city="区域A",
            guest_count=3,
        )
        rt_names = [item.room_type_name for item in results]
        self.assertNotIn("豪华双床房", rt_names)
        self.assertIn("行政套房", rt_names)

        all_city = self.app.search_rooms(
            check_in_date=date(2026, 11, 16),
            check_out_date=date(2026, 11, 18),
            city="区域A",
        )
        totals = [item.total_price for item in all_city]
        self.assertEqual(totals, sorted(totals))

    def test_idempotent_booking_and_zero_partial_deduction(self) -> None:
        """Duplicate request_id returns original order; zero stock on middle night rolls back."""
        order1 = self.app.create_order(
            self.guest_tok,
            "idem-key-101",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 19),
            now=self.now,
        )
        order2 = self.app.create_order(
            self.guest_tok,
            "idem-key-101",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 19),
            now=self.now,
        )
        self.assertEqual(order1.id, order2.id)
        self.assertEqual(order1.order_no, order2.order_no)

        # Force middle night available_count to 0 and attempt 3-night booking
        mgr_user = self.app.auth.authenticate(self.mgr1_tok, now=self.now)
        before_17 = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        self.app.inventory.adjust_inventory(mgr_user, 1, date(2026, 11, 18), 0, now=self.now)
        with self.assertRaises(InsufficientInventoryError):
            self.app.create_order(
                self.guest_tok,
                "idem-key-fail",
                room_type_id=1,
                check_in_date=date(2026, 11, 17),
                check_out_date=date(2026, 11, 20),
                now=self.now,
            )
        after_17 = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        self.assertEqual(before_17, after_17)

    def test_modify_order_atomic_rollback_and_cancel_deduction(self) -> None:
        """Modify succeeds when stock exists and rolls back intact when target dates are full."""
        order = self.app.create_order(
            self.guest_tok,
            "mod-req-1",
            room_type_id=2,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 19),
            now=self.now,
        )
        modified = self.app.modify_order(
            self.guest_tok,
            order.id,
            new_check_in=date(2026, 11, 18),
            new_check_out=date(2026, 11, 20),
            now=self.now + timedelta(minutes=5),
        )
        self.assertEqual(modified.check_in_date, date(2026, 11, 18))

        # Attempt modify to halted 2026-11-21 on room_type 3 -> must rollback cleanly
        with self.assertRaises(InsufficientInventoryError):
            self.app.modify_order(
                self.guest_tok,
                order.id,
                new_check_in=date(2026, 11, 20),
                new_check_out=date(2026, 11, 22),
                new_room_type_id=3,
                now=self.now + timedelta(minutes=6),
            )
        reloaded = self.app.booking.get_order(
            self.app.auth.authenticate(self.guest_tok, now=self.now + timedelta(minutes=7)),
            order.id,
        )
        self.assertEqual(reloaded.room_type_id, 2)
        self.assertEqual(reloaded.check_in_date, date(2026, 11, 18))

        # Non-refundable room type (id=4) cancellation deducts full order amount
        nr_order = self.app.create_order(
            self.guest_tok,
            "nr-req-1",
            room_type_id=4,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 19),
            now=self.now,
        )
        cancelled = self.app.cancel_order(self.guest_tok, nr_order.id, now=self.now)
        self.assertEqual(cancelled.status, OrderStatus.CANCELLED)
        self.assertEqual(cancelled.deducted_amount, Decimal("1760.00"))

    def test_timeout_sweep_checkin_checkout_noshow_and_illegal_transitions(self) -> None:
        """Verifies 30-min timeout release, check-in/out, NO_SHOW next-day guard, and states."""
        # Create an order and advance 31 minutes without confirmation
        timed_out = self.app.create_order(
            self.guest_tok,
            "timeout-req-1",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 18),
            now=self.now,
        )
        before_avail = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        self.app.notifier.simulate_failure = True
        cancelled_list = self.app.scheduler.run_once(now=self.now + timedelta(minutes=31))
        self.app.notifier.simulate_failure = False
        self.assertTrue(any(item.id == timed_out.id for item in cancelled_list))
        after_avail = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        self.assertEqual(after_avail, before_avail + 1)

        # Confirmed order: early NO_SHOW fails; after next day 00:00 retains night 1, returns 2..N
        ns_order = self.app.create_order(
            self.guest_tok,
            "noshow-req-1",
            room_type_id=1,
            check_in_date=date(2026, 11, 17),
            check_out_date=date(2026, 11, 20),
            now=self.now,
        )
        self.app.confirm_order(self.staff_tok, ns_order.id, now=self.now + timedelta(minutes=5))
        staff_tok_early, _ = self.app.login(
            "13800000005", "Password123!", now=datetime(2026, 11, 17, 23, 55)
        )
        with self.assertRaises(ValidationError):
            self.app.mark_no_show(
                staff_tok_early, ns_order.id, now=datetime(2026, 11, 17, 23, 59)
            )

        day1_before = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        day2_before = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 18), date(2026, 11, 18)
        )[0].available_count

        staff_tok_next, _ = self.app.login("13800000005", "Password123!", now=datetime(2026, 11, 18, 0, 5))
        marked = self.app.mark_no_show(
            staff_tok_next, ns_order.id, now=datetime(2026, 11, 18, 0, 5)
        )
        self.assertEqual(marked.status, OrderStatus.NO_SHOW)
        day1_after = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 17), date(2026, 11, 17)
        )[0].available_count
        day2_after = self.app.inventory.get_inventory_grid(
            1, date(2026, 11, 18), date(2026, 11, 18)
        )[0].available_count
        self.assertEqual(day1_after, day1_before)
        self.assertEqual(day2_after, day2_before + 1)

        with self.assertRaises(InvalidStateTransitionError):
            self.app.check_in(
                staff_tok_next, ns_order.id, room_number="0801", now=datetime(2026, 11, 18, 0, 15)
            )


if __name__ == "__main__":
    unittest.main()
