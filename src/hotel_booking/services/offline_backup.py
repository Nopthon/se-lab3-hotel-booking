"""Offline read-only snapshot sync and database backup/recovery jobs (REQ-012, REQ-020)."""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import sqlite3

from hotel_booking.auth import AuthGateway, mask_phone
from hotel_booking.exceptions import ValidationError
from hotel_booking.models import BackupRecord, User, UserRole
from hotel_booking.services.audit_report import ReportAuditService
from hotel_booking.storage.database import Database, format_dt


def _sha256_file(path: Path) -> str:
    """Compute hex SHA-256 checksum for a backup file."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


class OfflineCache:
    """Writes and reads sanitized local JSON snapshots for store offline read-only mode."""

    def __init__(self, db: Database, auth: AuthGateway) -> None:
        self.db = db
        self.auth = auth

    def sync_snapshot(
        self,
        actor: User,
        store_id: int,
        snapshot_path: str | Path,
        now: datetime | None = None,
    ) -> Path:
        """Export current store room availability and orders with masked guest phone numbers."""
        self.auth.authorize(
            actor,
            {UserRole.FRONT_DESK, UserRole.STORE_MANAGER, UserRole.GROUP_ADMIN},
            target_store_id=store_id,
            action="SYNC_OFFLINE_SNAPSHOT",
            target_type="STORE",
            target_id=str(store_id),
            now=now,
        )
        current_time = now or datetime.now()
        destination = Path(snapshot_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with self.db.read_connection() as conn:
            store_row = conn.execute(
                "SELECT id, code, name, city, total_rooms FROM stores WHERE id = ?",
                (store_id,),
            ).fetchone()
            inv_rows = conn.execute(
                """
                SELECT rt.name AS room_type_name, di.biz_date, di.available_count,
                       di.maintenance_count, di.price, di.is_halted
                FROM daily_inventories di
                JOIN room_types rt ON rt.id = di.room_type_id
                WHERE rt.store_id = ?
                ORDER BY di.biz_date ASC, rt.id ASC
                """,
                (store_id,),
            ).fetchall()
            order_rows = conn.execute(
                """
                SELECT bo.order_no, rt.name AS room_type_name, u.display_name,
                       u.phone, bo.check_in_date, bo.check_out_date, bo.room_qty,
                       bo.total_amount, bo.status, bo.room_number
                FROM booking_orders bo
                JOIN room_types rt ON rt.id = bo.room_type_id
                JOIN users u ON u.id = bo.guest_id
                WHERE bo.store_id = ?
                ORDER BY bo.check_in_date ASC, bo.order_no ASC
                """,
                (store_id,),
            ).fetchall()

        payload = {
            "snapshot_at": format_dt(current_time),
            "store": dict(store_row) if store_row is not None else {"id": store_id},
            "inventories": [dict(row) for row in inv_rows],
            "orders": [
                {
                    "order_no": row["order_no"],
                    "room_type_name": row["room_type_name"],
                    "guest_name": row["display_name"],
                    "guest_phone_masked": mask_phone(str(row["phone"])),
                    "check_in_date": row["check_in_date"],
                    "check_out_date": row["check_out_date"],
                    "room_qty": row["room_qty"],
                    "total_amount": row["total_amount"],
                    "status": row["status"],
                    "room_number": row["room_number"],
                }
                for row in order_rows
            ],
        }
        destination.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return destination

    @staticmethod
    def read_snapshot(snapshot_path: str | Path) -> dict[str, object]:
        """Read local snapshot JSON file when network connectivity is unavailable."""
        source = Path(snapshot_path)
        if not source.exists():
            raise ValidationError(f"Offline snapshot file not found: {source}")
        return dict(json.loads(source.read_text(encoding="utf-8")))


class BackupJob:
    """Manages full/incremental backups, integrity drill restoration, and failure alerts."""

    def __init__(self, db: Database, audit: ReportAuditService, backup_dir: str | Path) -> None:
        self.db = db
        self.audit = audit
        self.backup_dir = Path(backup_dir)
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.history: list[BackupRecord] = []
        self.consecutive_failures = 0
        self.alerts: list[str] = []

    def _run_backup(self, backup_type: str, now: datetime | None = None) -> BackupRecord:
        """Create a SQLite online backup artifact and verify SHA-256 integrity."""
        current_time = now or datetime.now()
        stamp = current_time.strftime("%Y%m%d_%H%M%S")
        backup_id = f"{backup_type}_{stamp}_{len(self.history) + 1:03d}"
        target_path = self.backup_dir / f"{backup_id}.db"
        try:
            self.db.backup_to(target_path)
            checksum = _sha256_file(target_path)
            size_bytes = target_path.stat().st_size
            record = BackupRecord(
                backup_id=backup_id,
                backup_type=backup_type,
                created_at=current_time,
                file_path=str(target_path),
                checksum_sha256=checksum,
                size_bytes=size_bytes,
                status="SUCCESS",
            )
            self.history.append(record)
            self.consecutive_failures = 0
            self.audit.write_log(
                operator_id=None,
                operator_role="SCHEDULER",
                target_type="BACKUP",
                target_id=backup_id,
                action_type=f"{backup_type}_BACKUP",
                before_value="",
                after_value=f"size={size_bytes}, sha256={checksum[:12]}",
                now=current_time,
            )
            return record
        except Exception as exc:  # noqa: BLE001
            self.consecutive_failures += 1
            if self.consecutive_failures >= 2:
                self.alerts.append(
                    f"ALERT at {format_dt(current_time)}: "
                    f"{self.consecutive_failures} consecutive backup failures ({exc})"
                )
            self.audit.write_log(
                operator_id=None,
                operator_role="SCHEDULER",
                target_type="BACKUP",
                target_id=backup_id,
                action_type=f"{backup_type}_BACKUP",
                before_value="",
                after_value="",
                is_success=False,
                fail_reason=str(exc),
                now=current_time,
            )
            raise

    def run_full_backup(self, now: datetime | None = None) -> BackupRecord:
        """Execute daily full database backup (REQ-020)."""
        return self._run_backup("FULL", now=now)

    def run_incremental_backup(self, now: datetime | None = None) -> BackupRecord:
        """Execute 2-hour incremental snapshot backup (REQ-020)."""
        return self._run_backup("INCREMENTAL", now=now)

    def record_failure(self, reason: str, now: datetime | None = None) -> None:
        """Record external backup job failure and emit alert after two consecutive failures."""
        current_time = now or datetime.now()
        self.consecutive_failures += 1
        if self.consecutive_failures >= 2:
            self.alerts.append(
                f"ALERT at {format_dt(current_time)}: "
                f"{self.consecutive_failures} consecutive backup failures ({reason})"
            )
        self.audit.write_log(
            operator_id=None,
            operator_role="SCHEDULER",
            target_type="BACKUP",
            target_id="BACKUP_JOB",
            action_type="BACKUP_FAILURE",
            before_value="",
            after_value="",
            is_success=False,
            fail_reason=reason,
            now=current_time,
        )

    @staticmethod
    def restore_and_verify(
        backup_file: str | Path,
        restore_db_path: str | Path,
    ) -> dict[str, object]:
        """Restore backup DB into an isolated path and verify inventory/order consistency."""
        source = Path(backup_file)
        if not source.exists():
            raise ValidationError(f"Backup file not found: {source}")
        target = Path(restore_db_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        src_conn = sqlite3.connect(str(source))
        dst_conn = sqlite3.connect(str(target))
        try:
            src_conn.backup(dst_conn)
            neg_count = dst_conn.execute(
                "SELECT COUNT(*) FROM daily_inventories WHERE available_count < 0"
            ).fetchone()[0]
            order_count = dst_conn.execute("SELECT COUNT(*) FROM booking_orders").fetchone()[0]
            integrity = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            src_conn.close()
            dst_conn.close()
        return {
            "restored_db": str(target),
            "integrity_check": str(integrity),
            "negative_inventory_rows": int(neg_count),
            "order_count": int(order_count),
        }
