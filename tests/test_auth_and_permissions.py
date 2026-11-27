"""Tests for authentication, password hashing, session expiry, and store/role isolation."""

from datetime import date, datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.auth import PasswordHasher, mask_phone
from hotel_booking.exceptions import (
    AuthenticationError,
    PermissionDeniedError,
    SessionExpiredError,
    ValidationError,
)
from hotel_booking.models import UserRole


class AuthAndPermissionsTest(unittest.TestCase):
    """Covers REQ-001 and REQ-011 security & access-control constraints."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "auth_test.db"
        self.app = HotelApplication(self.db_path, data_dir=Path(self._tmp.name))
        seed_demo_data(self.app)
        self.now = datetime(2026, 11, 15, 16, 0, 0)

    def tearDown(self) -> None:
        self.app.close()
        self._tmp.cleanup()

    def test_password_stored_irreversibly(self) -> None:
        """Plaintext password never appears in users table and verifies via PBKDF2."""
        user = self.app.auth.get_user_by_phone("13800000001")
        self.assertIsNotNone(user)
        assert user is not None
        self.assertNotIn("Password123!", user.password_hash)
        self.assertTrue(user.password_hash.startswith("pbkdf2_sha256$"))
        self.assertTrue(PasswordHasher.verify_password("Password123!", user.password_hash))
        self.assertFalse(PasswordHasher.verify_password("WrongPass!", user.password_hash))

    def test_single_active_session_and_30min_timeout(self) -> None:
        """Second login kicks previous token; 30-minute idle triggers SessionExpiredError."""
        tok_old, _ = self.app.login("13800000001", "Password123!", now=self.now)
        tok_new, _ = self.app.login(
            "13800000001", "Password123!", now=self.now + timedelta(minutes=1)
        )
        with self.assertRaises(AuthenticationError):
            self.app.auth.authenticate(tok_old, now=self.now + timedelta(minutes=2))

        user = self.app.auth.authenticate(tok_new, now=self.now + timedelta(minutes=20))
        self.assertEqual(user.display_name, "tester1")

        with self.assertRaises(SessionExpiredError):
            self.app.auth.authenticate(tok_new, now=self.now + timedelta(minutes=51))

    def test_store_staff_must_bind_store_and_cannot_cross_stores(self) -> None:
        """Cross-store reads/writes raise 403 and record failed audit entry."""
        with self.assertRaises(ValidationError):
            self.app.auth.create_user(
                "13800000099", "Password123!", UserRole.FRONT_DESK, "unbound_staff", store_id=None
            )

        mgr1_tok, _ = self.app.login("13800000006", "Password123!", now=self.now)
        with self.assertRaises(PermissionDeniedError):
            self.app.get_report(
                mgr1_tok, date(2026, 11, 15), date(2026, 11, 18), store_id=3, now=self.now
            )

        admin_tok, _ = self.app.login("13800000010", "Password123!", now=self.now)
        logs = self.app.query_audit_logs(admin_tok, now=self.now)
        failed_logs = [log for log in logs if not log.is_success]
        self.assertTrue(any("Store boundary violation" in log.fail_reason for log in failed_logs))

    def test_phone_masking_in_helper_and_order_listing(self) -> None:
        """Phones in listings mask middle 4 digits per REQ-011."""
        self.assertEqual(mask_phone("13800000001"), "138****0001")
        staff_tok, _ = self.app.login("13800000005", "Password123!", now=self.now)
        rows = self.app.list_orders(staff_tok, now=self.now)
        self.assertTrue(rows)
        for row in rows:
            self.assertIn("****", str(row["guest_phone_masked"]))
            self.assertNotIn("1380000", str(row["guest_phone_masked"]))


if __name__ == "__main__":
    unittest.main()
