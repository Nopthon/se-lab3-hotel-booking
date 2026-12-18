"""Domain entities and value objects matching UML类图.puml and Lab 2 database schema."""

from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from hotel_booking.exceptions import InsufficientInventoryError, ValidationError
from hotel_booking.models.enums import (
    ALLOWED_TRANSITIONS,
    ApprovalStatus,
    CancelRule,
    OrderStatus,
    UserRole,
)

MONEY_PRECISION = Decimal("0.01")
MAX_MONEY_AMOUNT = Decimal("1000000000000.00")


def quantize_money(value: Decimal | str | int | float) -> Decimal:
    """Normalize numeric input to two-decimal Decimal currency precision."""
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValidationError(f"Invalid monetary amount: {value!r}.", field="amount") from exc
    if not dec.is_finite() or abs(dec) > MAX_MONEY_AMOUNT:
        raise ValidationError(f"Monetary amount out of range: {value!r}.", field="amount")
    try:
        return dec.quantize(MONEY_PRECISION, rounding=ROUND_HALF_UP)
    except InvalidOperation as exc:
        raise ValidationError(f"Invalid monetary precision: {value!r}.", field="amount") from exc


@dataclass(slots=True)
class User:
    """System user account with role, optional store binding, and active session metadata."""

    id: int
    phone: str
    password_hash: str
    role: UserRole
    store_id: int | None
    display_name: str
    active_token: str | None = None
    last_active_at: datetime | None = None


@dataclass(slots=True)
class Store:
    """Hotel store record managed by group administrators."""

    id: int
    code: str
    name: str
    city: str
    address: str
    total_rooms: int
    contact_phone: str
    is_operating: bool = True

    @property
    def is_suspended(self) -> bool:
        """Mirror UML attribute isSuspended derived from operating flag."""
        return not self.is_operating


@dataclass(slots=True)
class RoomType:
    """Room type catalog entry belonging to a specific store."""

    id: int
    store_id: int
    code: str
    name: str
    bed_type: str
    max_guests: int
    base_room_count: int
    base_price: Decimal
    cancel_rule: CancelRule = CancelRule.FREE_CANCEL
    is_active: bool = True


@dataclass(slots=True)
class DailyInventory:
    """Per-room-type per-date inventory and pricing state (REQ-004, REQ-005, REQ-018)."""

    id: int
    room_type_id: int
    biz_date: date
    available_count: int
    maintenance_count: int
    price: Decimal
    is_halted: bool = False
    version: int = 1

    def deduct(self, qty: int) -> bool:
        """Validate and decrement available rooms for one night."""
        if qty <= 0:
            raise ValidationError("Room quantity must be positive.", field="room_qty")
        if self.is_halted:
            raise InsufficientInventoryError(
                f"Room type {self.room_type_id} is halted on {self.biz_date.isoformat()}."
            )
        if self.available_count < qty:
            raise InsufficientInventoryError(
                f"Insufficient rooms on {self.biz_date.isoformat()}: "
                f"need {qty}, available {self.available_count}."
            )
        self.available_count -= qty
        self.version += 1
        return True

    def release(self, qty: int) -> None:
        """Return rooms back into available inventory on cancel, reject, modify, or no-show."""
        if qty <= 0:
            raise ValidationError("Release quantity must be positive.", field="room_qty")
        self.available_count += qty
        self.version += 1

    def apply_maintenance(self, new_maintenance: int, total_physical_rooms: int) -> None:
        """Adjust maintenance rooms while keeping occupied and available counts non-negative."""
        if new_maintenance < 0:
            raise ValidationError(
                "Maintenance count cannot be negative.",
                field="maintenance_count",
            )
        delta = new_maintenance - self.maintenance_count
        new_available = self.available_count - delta
        if new_available < 0 or new_maintenance > total_physical_rooms:
            raise ValidationError(
                "Maintenance count exceeds currently unallocated rooms.",
                field="maintenance_count",
            )
        self.maintenance_count = new_maintenance
        self.available_count = new_available
        self.version += 1


@dataclass(slots=True)
class OrderNightAllocation:
    """Single-night inventory allocation and nightly rate snapshot for an order."""

    id: int
    order_id: int
    room_type_id: int
    biz_date: date
    rooms_occupied: int
    nightly_price_snapshot: Decimal


@dataclass(slots=True)
class BookingOrder:
    """Reservation order tracking lifecycle status, snapshots, and cancellation deduction."""

    id: int
    order_no: str
    request_id: str
    guest_id: int
    store_id: int
    room_type_id: int
    check_in_date: date
    check_out_date: date
    room_qty: int
    guest_count: int
    unit_price_snapshot: Decimal
    total_amount: Decimal
    deducted_amount: Decimal
    status: OrderStatus
    confirm_deadline: datetime
    room_number: str = ""
    checked_in_at: datetime | None = None
    checked_out_at: datetime | None = None
    created_at: datetime | None = None
    allocations: list[OrderNightAllocation] = field(default_factory=list)

    def can_cancel_free(self, cancel_rule: CancelRule) -> bool:
        """Return True when cancellation incurs zero room-fee deduction."""
        return cancel_rule in (CancelRule.FREE_CANCEL, CancelRule.UNCONFIGURED)

    def calculate_deduction(self, cancel_rule: CancelRule) -> Decimal:
        """Compute offline penalty amount using the room type's cancel rule (REQ-019)."""
        if self.can_cancel_free(cancel_rule):
            return quantize_money(0)
        return quantize_money(self.total_amount)

    def can_transition_to(self, target: OrderStatus) -> bool:
        """Verify whether transitioning from current status to target satisfies REQ-015."""
        return target in ALLOWED_TRANSITIONS.get(self.status, frozenset())


@dataclass(slots=True)
class PriceApproval:
    """Approval request generated when a rate change exceeds 20% (REQ-005)."""

    id: int
    room_type_id: int
    start_date: date
    end_date: date
    old_price: Decimal
    new_price: Decimal
    change_ratio: Decimal
    status: ApprovalStatus
    applicant_id: int
    reviewer_id: int | None = None
    reviewed_at: datetime | None = None
    created_at: datetime | None = None

    @property
    def date_range(self) -> str:
        """Human-readable inclusive date span matching UML PriceApproval.dateRange."""
        return f"{self.start_date.isoformat()}..{self.end_date.isoformat()}"


@dataclass(slots=True)
class OtaTodo:
    """Manual OTA channel closure checklist item created upon halting rooms (REQ-012, REQ-018)."""

    id: int
    store_id: int
    room_type_id: int
    start_date: date
    end_date: date
    channel: str = "OTA人工渠道"
    is_checked: bool = False
    checked_by: int | None = None
    checked_at: datetime | None = None


@dataclass(slots=True)
class AuditLog:
    """Append-only operation audit record retained for 12 months (REQ-008)."""

    id: int
    operator_id: int | None
    operator_role: str
    operated_at: datetime
    target_type: str
    target_id: str
    action_type: str
    before_value: str
    after_value: str
    is_success: bool
    fail_reason: str = ""


@dataclass(slots=True)
class RoomSearchResult:
    """Aggregated availability and rate summary returned by room search (REQ-014)."""

    store_id: int
    store_name: str
    city: str
    room_type_id: int
    room_type_name: str
    bed_type: str
    max_guests: int
    cancel_rule: CancelRule
    min_available: int
    avg_nightly_price: Decimal
    total_price: Decimal
    nightly_prices: list[tuple[date, Decimal, int]]


@dataclass(slots=True)
class StoreReport:
    """Operational metrics report for one store or aggregated across stores (REQ-009, REQ-022)."""

    store_id: int | None
    store_name: str
    start_date: date
    end_date: date
    occupied_nights: int
    sellable_nights: int
    occupancy_rate: Decimal | None
    cancelled_orders: int
    total_orders: int
    cancel_rate: Decimal | None
    room_revenue: Decimal
    revenue_note: str = "房费营收仅统计房费本身，不含早餐、加床与服务费（REQ-022待确认口径）"


@dataclass(slots=True)
class BackupRecord:
    """Metadata emitted for each full or incremental backup operation (REQ-020)."""

    backup_id: str
    backup_type: str
    created_at: datetime
    file_path: str
    checksum_sha256: str
    size_bytes: int
    status: str = "SUCCESS"
