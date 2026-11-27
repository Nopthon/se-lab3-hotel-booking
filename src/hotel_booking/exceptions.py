"""Domain and application exception hierarchy for the hotel booking system."""


class HotelSystemError(Exception):
    """Base exception for all expected domain and system errors."""

    status_code = 400

    def __init__(self, message: str, code: str = "HOTEL_ERROR") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class AuthenticationError(HotelSystemError):
    """Raised when login credentials or tokens are missing or invalid."""

    status_code = 401

    def __init__(self, message: str = "Authentication failed.") -> None:
        super().__init__(message, code="AUTHENTICATION_FAILED")


class SessionExpiredError(AuthenticationError):
    """Raised when an active session times out after 30 minutes of inactivity."""

    def __init__(self, message: str = "Session expired, please log in again.") -> None:
        super().__init__(message)
        self.code = "SESSION_EXPIRED"


class PermissionDeniedError(HotelSystemError):
    """Raised when a user violates role or store-isolation boundaries (REQ-001, REQ-011)."""

    status_code = 403

    def __init__(self, message: str = "Permission denied (403).") -> None:
        super().__init__(message, code="PERMISSION_DENIED")


class ValidationError(HotelSystemError):
    """Raised when input arguments, date ranges, or business fields fail validation."""

    status_code = 422

    def __init__(self, message: str, field: str | None = None) -> None:
        super().__init__(message, code="VALIDATION_ERROR")
        self.field = field


class ConflictError(HotelSystemError):
    """Raised on duplicate names, conflicting orders during halt, or concurrent state updates."""

    status_code = 409

    def __init__(self, message: str, details: list[str] | None = None) -> None:
        super().__init__(message, code="CONFLICT")
        self.details = details or []


class InsufficientInventoryError(ConflictError):
    """Raised when one or more nights lack available rooms or are halted."""

    def __init__(self, message: str = "Insufficient room inventory for requested dates.") -> None:
        super().__init__(message)
        self.code = "INSUFFICIENT_INVENTORY"


class InvalidStateTransitionError(ConflictError):
    """Raised when an order status transition violates REQ-015 state rules."""

    def __init__(self, current_status: str, target_status: str, reason: str = "") -> None:
        detail = f" ({reason})" if reason else ""
        msg = f"Invalid state transition from {current_status} to {target_status}{detail}."
        super().__init__(msg)
        self.code = "INVALID_STATE_TRANSITION"
        self.current_status = current_status
        self.target_status = target_status


class OfflineModeError(HotelSystemError):
    """Raised when a write operation is attempted while offline read-only mode is active."""

    status_code = 503

    def __init__(self, message: str = "System is in offline read-only mode.") -> None:
        super().__init__(message, code="OFFLINE_READ_ONLY")


class ResourceNotFoundError(HotelSystemError):
    """Raised when a queried store, room type, order, approval, or todo does not exist."""

    status_code = 404

    def __init__(self, resource: str, identifier: object) -> None:
        super().__init__(f"{resource} '{identifier}' not found.", code="NOT_FOUND")
        self.resource = resource
        self.identifier = identifier
