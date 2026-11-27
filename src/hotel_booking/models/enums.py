"""Enumerations and state transition tables aligned with Lab 2 UML diagrams."""

from enum import Enum


class UserRole(str, Enum):
    """Supported user roles under REQ-001."""

    GUEST = "GUEST"
    FRONT_DESK = "FRONT_DESK"
    STORE_MANAGER = "STORE_MANAGER"
    GROUP_ADMIN = "GROUP_ADMIN"


class CancelRule(str, Enum):
    """Cancellation fee policy attached to a room type (REQ-013, REQ-019)."""

    FREE_CANCEL = "FREE_CANCEL"
    NON_REFUNDABLE = "NON_REFUNDABLE"
    UNCONFIGURED = "UNCONFIGURED"


class OrderStatus(str, Enum):
    """Six-state order lifecycle defined in REQ-015 and UML状态图.puml."""

    PENDING = "PENDING"
    CONFIRMED = "CONFIRMED"
    CHECKED_IN = "CHECKED_IN"
    CHECKED_OUT = "CHECKED_OUT"
    CANCELLED = "CANCELLED"
    NO_SHOW = "NO_SHOW"


class ApprovalStatus(str, Enum):
    """Lifecycle states for price adjustments exceeding 20% (REQ-005)."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


TERMINAL_STATUSES: frozenset[OrderStatus] = frozenset(
    {
        OrderStatus.CHECKED_OUT,
        OrderStatus.CANCELLED,
        OrderStatus.NO_SHOW,
    }
)

ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.CONFIRMED, OrderStatus.CANCELLED}),
    OrderStatus.CONFIRMED: frozenset(
        {
            OrderStatus.CHECKED_IN,
            OrderStatus.CANCELLED,
            OrderStatus.NO_SHOW,
        }
    ),
    OrderStatus.CHECKED_IN: frozenset({OrderStatus.CHECKED_OUT}),
    OrderStatus.CHECKED_OUT: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.NO_SHOW: frozenset(),
}
