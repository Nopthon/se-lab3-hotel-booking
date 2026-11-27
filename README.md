# Hotel Booking System (`hotel-booking-system`)

Python 3 implementation of the chain hotel reservation system designed in SE Lab 1 and Lab 2 (`REQ-001` to `REQ-022`).

## Architecture Overview

- `hotel_booking.models`: Domain enums (`UserRole`, `CancelRule`, `OrderStatus`, `ApprovalStatus`) and entities (`User`, `Store`, `RoomType`, `DailyInventory`, `BookingOrder`, `OrderNightAllocation`, `PriceApproval`, `OtaTodo`, `AuditLog`).
- `hotel_booking.storage`: SQLite persistence with `WAL` journal mode, `CHECK` constraints, `ORDER BY biz_date ASC` locking order, `threading.RLock()` write transaction serialization, and append-only triggers on `audit_logs`.
- `hotel_booking.auth`: `AuthGateway` (PBKDF2-HMAC-SHA256 password hashing, 30-minute idle timeout, single-active-session kickout, store isolation, phone masking) and `IdempotencyFilter`.
- `hotel_booking.services`: `BookingService`, `OrderWorkflowService`, `TimeoutScheduler`, `InventoryPriceService`, `StoreRoomService`, `ReportAuditService`, `OfflineCache`, and `BackupJob`.
- `hotel_booking.app`: `HotelApplication` facade, offline read-only gate, and demo dataset initializer.
- `hotel_booking.cli` & `hotel_booking.desktop_app`: CLI entrypoint (`hotel-booking`) and Tkinter desktop workbench.

## Quick Commands

```powershell
# Run tests
python -m unittest discover -s tests -v

# Initialize demo database and inspect search/report
python -m hotel_booking init-demo --db demo.db
python -m hotel_booking search --db demo.db --city 区域A --check-in 2026-11-15 --check-out 2026-11-17

# Launch desktop UI
python -m hotel_booking gui --db demo.db
```
