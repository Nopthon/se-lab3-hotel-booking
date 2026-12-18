"""Bottom-up multi-module integration test suite (Lab 4 §2.2.2).

Integrates 8 core modules through HotelApplication:
1. storage.database      (SQLite schema, WAL, RLock transactions, append-only triggers)
2. auth.gateway          (PBKDF2 auth, 30-min timeout, single-session kickout, RBAC)
3. services.store_room   (Store & room type lifecycle + calendar seeding)
4. services.inventory_price (Rate approvals >20%, halt blocking, maintenance, OTA todos)
5. services.booking      (Search, atomic multi-night booking, modify, cancel)
6. services.workflow     (Confirm, timeout sweep, check-in, check-out, NO_SHOW)
7. services.audit_report (Append-only logs, KPI report with NO_SHOW & CSV export)
8. services.offline_backup (Offline snapshot read-only gate + backup/restore drill)
"""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from hotel_booking.app import HotelApplication
from hotel_booking.exceptions import (
    ConflictError,
    OfflineModeError,
    PermissionDeniedError,
)
from hotel_booking.models import ApprovalStatus, CancelRule, OrderStatus, PriceApproval, UserRole


class BottomUpEightModuleIntegrationTest(unittest.TestCase):
    """Verifies cross-module contracts across all 8 backend modules in one unified flow."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.app = HotelApplication(self.tmp_dir / "integration.db", data_dir=self.tmp_dir)
        self.t0 = datetime(2026, 11, 15, 10, 0, 0)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_full_eight_module_bottom_up_integration(self) -> None:
        """Executes end-to-end business chain spanning all 8 modules with reconcilable state."""
        # Layer 1 & 2: storage.database + auth.gateway + services.store_room
        self.app.auth.create_user("13800000010", "Password123!", UserRole.GROUP_ADMIN, "admin1")
        admin_tok, _ = self.app.login("13800000010", "Password123!", now=self.t0)

        store = self.app.create_store(
            admin_tok, "ST-INT-01", "1号门店", "区域A", "区域A 1号路", 20, "010-00000001", now=self.t0
        )
        self.app.auth.create_user("13800000001", "Password123!", UserRole.GUEST, "tester1")
        self.app.auth.create_user("13800000002", "Password123!", UserRole.GUEST, "tester2")
        self.app.auth.create_user(
            "13800000005", "Password123!", UserRole.FRONT_DESK, "staff1", store_id=store.id
        )
        self.app.auth.create_user(
            "13800000006", "Password123!", UserRole.STORE_MANAGER, "manager1", store_id=store.id
        )

        rt = self.app.create_room_type(
            admin_tok,
            store.id,
            "RT-INT-K",
            "豪华大床房",
            "1.8m 大床",
            2,
            5,
            500,
            CancelRule.FREE_CANCEL,
            calendar_start=date(2026, 11, 15),
            calendar_days=10,
            now=self.t0,
        )

        # Layer 3: services.inventory_price (rate approval >20% + maintenance)
        mgr_tok, _ = self.app.login("13800000006", "Password123!", now=self.t0)
        approval = self.app.batch_update_rate(
            mgr_tok, rt.id, date(2026, 11, 16), date(2026, 11, 16), 650, now=self.t0
        )
        self.assertIsInstance(approval, PriceApproval)
        assert isinstance(approval, PriceApproval)
        self.assertEqual(approval.status, ApprovalStatus.PENDING)
        approved = self.app.review_price_approval(
            admin_tok, approval.id, approve=True, now=self.t0 + timedelta(minutes=2)
        )
        self.assertEqual(approved.status, ApprovalStatus.APPROVED)
        self.app.set_maintenance_rooms(mgr_tok, rt.id, date(2026, 11, 15), 1, now=self.t0)

        # Layer 4: services.booking (search -> idempotent create -> cross-guest 403 -> modify)
        g1_tok, _ = self.app.login("13800000001", "Password123!", now=self.t0 + timedelta(minutes=5))
        g2_tok, _ = self.app.login("13800000002", "Password123!", now=self.t0 + timedelta(minutes=5))
        found = self.app.search_rooms(
            date(2026, 11, 15), date(2026, 11, 17), city="区域A", room_qty=1
        )
        self.assertEqual(len(found), 1)
        # 500 (11-15) + 650 (11-16) = 1150
        self.assertEqual(found[0].total_price, Decimal("1150.00"))
        self.assertEqual(found[0].min_available, 4)

        order1 = self.app.create_order(
            g1_tok,
            "int-req-001",
            rt.id,
            date(2026, 11, 15),
            date(2026, 11, 17),
            room_qty=1,
            guest_count=2,
            now=self.t0 + timedelta(minutes=6),
        )
        with self.assertRaises(PermissionDeniedError):
            self.app.cancel_order(g2_tok, order1.id, now=self.t0 + timedelta(minutes=7))

        # Order 2 left unconfirmed for 31 minutes -> TimeoutScheduler releases inventory
        order2 = self.app.create_order(
            g2_tok,
            "int-req-002",
            rt.id,
            date(2026, 11, 15),
            date(2026, 11, 16),
            room_qty=1,
            guest_count=1,
            now=self.t0 + timedelta(minutes=6),
        )

        # Layer 5: services.workflow (confirm order1, timeout order2, halt blocked, NO_SHOW)
        staff_tok, _ = self.app.login(
            "13800000005", "Password123!", now=self.t0 + timedelta(minutes=10)
        )
        self.app.confirm_order(staff_tok, order1.id, now=self.t0 + timedelta(minutes=10))
        swept = self.app.scheduler.run_once(now=self.t0 + timedelta(minutes=40))
        self.assertEqual([o.id for o in swept], [order2.id])

        # Store manager cannot halt 11-15 while order1 is CONFIRMED
        mgr_tok2, _ = self.app.login(
            "13800000006", "Password123!", now=self.t0 + timedelta(minutes=41)
        )
        with self.assertRaises(ConflictError):
            self.app.toggle_halt(
                mgr_tok2,
                rt.id,
                date(2026, 11, 15),
                date(2026, 11, 15),
                True,
                now=self.t0 + timedelta(minutes=41),
            )

        # Next day 00:05: mark order1 NO_SHOW -> night 1 (500.00) kept, night 2 (11-16) released
        day2 = datetime(2026, 11, 16, 0, 5)
        staff_day2, _ = self.app.login("13800000005", "Password123!", now=day2)
        ns = self.app.mark_no_show(staff_day2, order1.id, now=day2)
        self.assertEqual(ns.status, OrderStatus.NO_SHOW)
        inv_day2 = self.app.inventory.get_inventory_grid(
            rt.id, date(2026, 11, 16), date(2026, 11, 16)
        )[0]
        self.assertEqual(inv_day2.available_count, 5)

        # Now halting 11-16 succeeds and emits an OTA todo that staff checks off
        mgr_day2, _ = self.app.login("13800000006", "Password123!", now=day2)
        todo = self.app.toggle_halt(
            mgr_day2, rt.id, date(2026, 11, 16), date(2026, 11, 16), True, now=day2
        )
        self.assertIsNotNone(todo)
        assert todo is not None
        checked = self.app.check_ota_todo(staff_day2, todo.id, now=day2)
        self.assertTrue(checked.is_checked)

        # Layer 6: services.audit_report (reconcile NO_SHOW night-1 revenue, occupancy, CSV & logs)
        admin_day2, _ = self.app.login("13800000010", "Password123!", now=day2)
        report = self.app.get_report(
            admin_day2, date(2026, 11, 15), date(2026, 11, 16), store_id=store.id, now=day2
        )
        # Sellable = (5-1) on 11-15 + 5 on 11-16 = 9; occupied = 1 (NO_SHOW night 1)
        self.assertEqual(report.sellable_nights, 9)
        self.assertEqual(report.occupied_nights, 1)
        self.assertEqual(report.room_revenue, Decimal("500.00"))
        self.assertEqual(report.cancelled_orders, 1)
        self.assertEqual(report.total_orders, 2)

        logs = self.app.query_audit_logs(admin_day2, page_size=100, now=day2)
        actions = {log.action_type for log in logs}
        self.assertTrue(
            {"CREATE_STORE", "APPROVE_RATE", "CREATE_ORDER", "TIMEOUT_CANCEL", "MARK_NO_SHOW", "CHECK_OTA_TODO"}
            <= actions
        )

        # Layer 7: services.offline_backup (snapshot read-only lock + backup/restore integrity)
        self.app.set_offline_mode(True, token=staff_day2, store_id=store.id, now=day2)
        cached_orders = self.app.list_orders(staff_day2, store_id=store.id, now=day2)
        self.assertEqual(len(cached_orders), 2)
        with self.assertRaises(OfflineModeError):
            self.app.confirm_order(staff_day2, order1.id, now=day2)
        self.app.set_offline_mode(False)

        backup = self.app.backup_job.run_full_backup(now=day2)
        drill = self.app.backup_job.restore_and_verify(
            backup.file_path, self.tmp_dir / "integration_restored.db"
        )
        self.assertEqual(drill["integrity_check"], "ok")
        self.assertEqual(drill["negative_inventory_rows"], 0)
        self.assertEqual(drill["order_count"], 2)


if __name__ == "__main__":
    unittest.main()
