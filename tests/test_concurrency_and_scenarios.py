"""500-thread concurrency stress tests, 4-role simulated scenarios, and GUI smoke tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.desktop_app import HotelDesktopApp
from hotel_booking.exceptions import ConflictError, InsufficientInventoryError, OfflineModeError
from hotel_booking.models import CancelRule, OrderStatus, UserRole


class ConcurrencyAndScenarioTest(unittest.TestCase):
    """Covers REQ-010, REQ-017 concurrency targets, multi-role journeys, and Tkinter GUI."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    @staticmethod
    def _percentile_95(latencies: list[float]) -> float:
        """Compute 95th percentile latency in seconds."""
        ordered = sorted(latencies)
        idx = min(len(ordered) - 1, int(0.95 * (len(ordered) - 1)))
        return ordered[idx]

    def test_500_concurrent_threads_for_last_single_room(self) -> None:
        """REQ-017: 500 concurrent booking attempts on 1 remaining room yield exactly 1 order."""
        db_path = self.tmp_dir / "race_single.db"
        app = HotelApplication(db_path, data_dir=self.tmp_dir)
        try:
            now = datetime(2026, 11, 15, 16, 0, 0)
            admin = app.auth.create_user("13800000100", "Password123!", UserRole.GROUP_ADMIN, "admin1")
            admin_tok, _ = app.login("13800000100", "Password123!", now=now)
            store = app.create_store(
                admin_tok, "ST-RACE1", "1号门店", "区域A", "addr", 1, "010-1", now=now
            )
            rt = app.create_room_type(
                admin_tok,
                store.id,
                "RT-RACE1",
                "限量大床房",
                "1.8m",
                2,
                1,
                500,
                CancelRule.FREE_CANCEL,
                calendar_start=date(2026, 11, 15),
                calendar_days=5,
                now=now,
            )
            guest = app.auth.create_user("13800000101", "Password123!", UserRole.GUEST, "tester5")

            def attempt(index: int) -> bool:
                try:
                    app.booking.create_order(
                        actor=guest,
                        request_id=f"race-single-{index}",
                        room_type_id=rt.id,
                        check_in_date=date(2026, 11, 16),
                        check_out_date=date(2026, 11, 17),
                        room_qty=1,
                        guest_count=1,
                        now=now,
                    )
                    return True
                except InsufficientInventoryError:
                    return False

            with ThreadPoolExecutor(max_workers=64) as pool:
                outcomes = list(pool.map(attempt, range(500)))

            success_count = sum(1 for ok in outcomes if ok)
            self.assertEqual(success_count, 1)
            inv = app.inventory.get_inventory_grid(rt.id, date(2026, 11, 16), date(2026, 11, 16))[0]
            self.assertEqual(inv.available_count, 0)
            with app.db.read_connection() as conn:
                total_orders = conn.execute("SELECT COUNT(*) FROM booking_orders").fetchone()[0]
            self.assertEqual(total_orders, 1)
        finally:
            app.close()

    def test_500_concurrent_threads_for_100_rooms_p95_under_3s(self) -> None:
        """REQ-010: 500 concurrent requests on 100 rooms produce 100 orders with P95 < 3.0s."""
        db_path = self.tmp_dir / "race_hundred.db"
        app = HotelApplication(db_path, data_dir=self.tmp_dir)
        try:
            now = datetime(2026, 11, 15, 16, 0, 0)
            admin = app.auth.create_user("13800000200", "Password123!", UserRole.GROUP_ADMIN, "admin1")
            admin_tok, _ = app.login("13800000200", "Password123!", now=now)
            store = app.create_store(
                admin_tok, "ST-RACE100", "2号门店", "区域A", "addr", 100, "010-2", now=now
            )
            rt = app.create_room_type(
                admin_tok,
                store.id,
                "RT-RACE100",
                "标准大床房",
                "1.8m",
                2,
                100,
                460,
                CancelRule.FREE_CANCEL,
                calendar_start=date(2026, 11, 15),
                calendar_days=5,
                now=now,
            )
            guest = app.auth.create_user("13800000201", "Password123!", UserRole.GUEST, "tester6")

            def attempt(index: int) -> tuple[bool, float]:
                t0 = time.perf_counter()
                try:
                    app.booking.create_order(
                        actor=guest,
                        request_id=f"race-100-{index}",
                        room_type_id=rt.id,
                        check_in_date=date(2026, 11, 16),
                        check_out_date=date(2026, 11, 17),
                        room_qty=1,
                        guest_count=1,
                        now=now,
                    )
                    return True, time.perf_counter() - t0
                except InsufficientInventoryError:
                    return False, time.perf_counter() - t0

            with ThreadPoolExecutor(max_workers=64) as pool:
                outcomes = list(pool.map(attempt, range(500)))

            successes = sum(1 for ok, _ in outcomes if ok)
            latencies = [elapsed for _, elapsed in outcomes]
            p95 = self._percentile_95(latencies)
            print(f"[REQ-010 Benchmark] 500 threads / 100 rooms -> successes={successes}, p95={p95:.4f}s")
            self.assertEqual(successes, 100)
            self.assertLess(p95, 3.0)
            inv = app.inventory.get_inventory_grid(rt.id, date(2026, 11, 16), date(2026, 11, 16))[0]
            self.assertEqual(inv.available_count, 0)
        finally:
            app.close()

    def test_four_role_end_to_end_user_simulation(self) -> None:
        """Simulates Guest, Front Desk, Store Manager, and Group Admin end-to-end journey."""
        app = HotelApplication(self.tmp_dir / "scenario.db", data_dir=self.tmp_dir)
        try:
            seed_demo_data(app)
            now = datetime(2026, 11, 15, 16, 0, 0)
            guest_tok, _ = app.login("13800000001", "Password123!", now=now)
            staff_tok, _ = app.login("13800000005", "Password123!", now=now)
            mgr1_tok, _ = app.login("13800000006", "Password123!", now=now)
            admin_tok, _ = app.login("13800000010", "Password123!", now=now)

            # 1. Guest searches, books, and checks in/out via front desk
            rooms = app.search_rooms(
                date(2026, 11, 16), date(2026, 11, 18), city="区域A", room_qty=1
            )
            self.assertTrue(rooms)
            target_rt = rooms[0].room_type_id
            order = app.create_order(
                guest_tok,
                "sim-req-01",
                target_rt,
                date(2026, 11, 16),
                date(2026, 11, 18),
                now=now,
            )
            confirmed = app.confirm_order(staff_tok, order.id, now=now + timedelta(minutes=2))
            self.assertEqual(confirmed.status, OrderStatus.CONFIRMED)

            # 2. Store manager tries to halt while confirmed order exists -> blocked
            with self.assertRaises(ConflictError):
                app.toggle_halt(
                    mgr1_tok, target_rt, date(2026, 11, 16), date(2026, 11, 16), True, now=now
                )

            # 3. Guest arrives on 2026-11-16, checks in, and checks out on 2026-11-18
            staff_tok_16, _ = app.login("13800000005", "Password123!", now=datetime(2026, 11, 16, 14, 0))
            checked_in = app.check_in(
                staff_tok_16, order.id, room_number="0612", now=datetime(2026, 11, 16, 14, 5)
            )
            self.assertEqual(checked_in.status, OrderStatus.CHECKED_IN)
            staff_tok_18, _ = app.login("13800000005", "Password123!", now=datetime(2026, 11, 18, 11, 0))
            checked_out = app.check_out(
                staff_tok_18, order.id, now=datetime(2026, 11, 18, 11, 5)
            )
            self.assertEqual(checked_out.status, OrderStatus.CHECKED_OUT)

            # 4. Group admin approves pending price approval & verifies report + offline guard
            admin_tok_18, _ = app.login("13800000010", "Password123!", now=datetime(2026, 11, 18, 11, 10))
            report = app.get_report(
                admin_tok_18, date(2026, 11, 15), date(2026, 11, 21), now=datetime(2026, 11, 18, 11, 11)
            )
            self.assertGreater(report.room_revenue, 0)

            app.set_offline_mode(
                True, token=staff_tok_18, store_id=1, now=datetime(2026, 11, 18, 11, 12)
            )
            with self.assertRaises(OfflineModeError):
                app.create_order(
                    guest_tok,
                    "sim-offline-fail",
                    target_rt,
                    date(2026, 11, 19),
                    date(2026, 11, 20),
                    now=datetime(2026, 11, 18, 11, 12),
                )
        finally:
            app.close()

    def test_tkinter_desktop_app_smoke(self) -> None:
        """Instantiates desktop workbench cleanly across all tabs and offline toggle."""
        app = HotelApplication(self.tmp_dir / "gui_smoke.db", data_dir=self.tmp_dir)
        try:
            root = tk.Tk()
        except tk.TclError:
            app.close()
            self.skipTest("Tkinter display unavailable in headless environment.")
            return
        root.withdraw()
        try:
            seed_demo_data(app)
            ui = HotelDesktopApp(root, app, show_dialogs=False)
            self.assertGreater(len(ui.trees["search"].get_children()), 0)
            ui.vars["account"].set("staff1 (1号门店前台)")
            ui._on_account_changed()  # pylint: disable=protected-access
            ui.offline_var.set(True)
            ui._on_toggle_offline()  # pylint: disable=protected-access
            self.assertTrue(app.offline_mode)
            self.assertEqual(str(ui.write_buttons[0].cget("state")), "disabled")
            ui.offline_var.set(False)
            ui._on_toggle_offline()  # pylint: disable=protected-access
            self.assertFalse(app.offline_mode)
            self.assertEqual(str(ui.write_buttons[0].cget("state")), "normal")
        finally:
            root.destroy()
            app.close()


if __name__ == "__main__":
    unittest.main()
