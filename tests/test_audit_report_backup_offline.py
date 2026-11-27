"""Tests for append-only audit logs, KPI metrics, CSV export, offline mode, and backup drills."""

from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
import tempfile
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.exceptions import OfflineModeError, PermissionDeniedError


class AuditReportBackupOfflineTest(unittest.TestCase):
    """Covers REQ-008, REQ-009, REQ-012, REQ-020, and REQ-022."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "audit_test.db"
        self.app = HotelApplication(self.db_path, data_dir=self.tmp_dir)
        seed_demo_data(self.app)
        self.now = datetime(2026, 11, 15, 16, 0, 0)
        self.staff_tok, _ = self.app.login("13800000005", "Password123!", now=self.now)
        self.mgr1_tok, _ = self.app.login("13800000006", "Password123!", now=self.now)
        self.admin_tok, _ = self.app.login("13800000010", "Password123!", now=self.now)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_audit_log_append_only_service_and_db_triggers(self) -> None:
        """Audit logs cannot be deleted via service OR direct SQL UPDATE/DELETE triggers."""
        admin = self.app.auth.authenticate(self.admin_tok, now=self.now)
        with self.assertRaises(PermissionDeniedError):
            self.app.audit.delete_log(admin, 1, now=self.now)

        with self.app.db.write_transaction() as conn:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE audit_logs SET after_value = 'tampered' WHERE id = 1")
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM audit_logs WHERE id = 1")

        # Retention filter excludes entries older than 365 days
        old_time = self.now - timedelta(days=400)
        self.app.audit.write_log(
            admin.id, "GROUP_ADMIN", "SYSTEM", "OLD", "OLD_ACTION", "", "", now=old_time
        )
        recent_logs = self.app.query_audit_logs(self.admin_tok, page_size=200, now=self.now)
        self.assertFalse(any(log.action_type == "OLD_ACTION" for log in recent_logs))

    def test_report_metrics_zero_denominator_and_csv_export(self) -> None:
        """Report handles zero sellable denominator cleanly and exports phone-masked CSV."""
        # Store 2 has base_room_count 40 on RT-201; mark all 40 maintenance on 2026-11-25 -> 0 sellable
        self.app.set_maintenance_rooms(self.admin_tok, 5, date(2026, 11, 25), 40, now=self.now)
        zero_report = self.app.get_report(
            self.admin_tok,
            date(2026, 11, 25),
            date(2026, 11, 25),
            store_id=2,
            now=self.now,
        )
        self.assertEqual(zero_report.sellable_nights, 0)
        self.assertIsNone(zero_report.occupancy_rate)

        # Group report counts CHECKED_IN sample order #4 on store 3 (640.00)
        group_report = self.app.get_report(
            self.admin_tok, date(2026, 11, 15), date(2026, 11, 21), now=self.now
        )
        self.assertEqual(group_report.room_revenue, Decimal("640.00"))

        admin = self.app.auth.authenticate(self.admin_tok, now=self.now)
        csv_path = self.app.audit.export_report_csv(
            admin, self.tmp_dir / "report.csv", date(2026, 11, 15), date(2026, 11, 21), now=self.now
        )
        csv_text = csv_path.read_text(encoding="utf-8-sig")
        self.assertIn("不含早餐、加床与服务费", csv_text)
        self.assertIn("138****0001", csv_text)
        self.assertNotIn("13800000001", csv_text)

    def test_offline_snapshot_blocks_writes_and_backup_restore_drill(self) -> None:
        """Offline mode reads local snapshot while blocking writes; backup drill restores clean."""
        snap_file = self.app.set_offline_mode(
            True, token=self.staff_tok, store_id=1, now=self.now
        )
        self.assertIsNotNone(snap_file)
        assert snap_file is not None and snap_file.exists()
        cached_orders = self.app.list_orders(self.staff_tok, store_id=1, now=self.now)
        self.assertGreaterEqual(len(cached_orders), 3)
        with self.assertRaises(OfflineModeError):
            self.app.confirm_order(self.staff_tok, 1, now=self.now)

        self.app.set_offline_mode(False)
        full_rec = self.app.backup_job.run_full_backup(now=self.now)
        inc_rec = self.app.backup_job.run_incremental_backup(now=self.now + timedelta(hours=2))
        self.assertTrue(Path(inc_rec.file_path).exists())
        drill = self.app.backup_job.restore_and_verify(
            full_rec.file_path, self.tmp_dir / "restored.db"
        )
        self.assertEqual(drill["integrity_check"], "ok")
        self.assertEqual(drill["negative_inventory_rows"], 0)
        self.assertGreaterEqual(drill["order_count"], 4)

        self.app.backup_job.record_failure("disk timeout 1", now=self.now)
        self.app.backup_job.record_failure("disk timeout 2", now=self.now + timedelta(minutes=5))
        self.assertEqual(len(self.app.backup_job.alerts), 1)


if __name__ == "__main__":
    unittest.main()
