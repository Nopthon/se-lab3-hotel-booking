"""Command-line interface for demo setup, operations, reporting, and launching GUI."""

import argparse
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
import json
from pathlib import Path
import sys

from hotel_booking.app import HotelApplication, seed_demo_data
from hotel_booking.desktop_app import launch_desktop_app
from hotel_booking.exceptions import HotelSystemError

DEMO_NOW = datetime(2026, 11, 15, 15, 55, 0)


def _parse_date(raw: str) -> date:
    """Parse YYYY-MM-DD date string."""
    return date.fromisoformat(raw)


def _build_parser() -> argparse.ArgumentParser:
    """Create CLI argument parser covering core booking, inventory, report, and backup flows."""
    parser = argparse.ArgumentParser(
        prog="hotel-booking",
        description="Chain hotel booking system CLI (REQ-001 to REQ-022).",
    )
    parser.add_argument("--db", default="hotel_demo.db", help="SQLite database path.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-demo", help="Initialize SQLite database with sanitized demo dataset.")

    p_search = sub.add_parser("search", help="Search available room types.")
    p_search.add_argument("--city", default=None)
    p_search.add_argument("--check-in", required=True)
    p_search.add_argument("--check-out", required=True)
    p_search.add_argument("--guests", type=int, default=1)
    p_search.add_argument("--qty", type=int, default=1)

    p_book = sub.add_parser("book", help="Submit a guest reservation order.")
    p_book.add_argument("--phone", default="13800000001")
    p_book.add_argument("--password", default="Password123!")
    p_book.add_argument("--request-id", required=True)
    p_book.add_argument("--room-type-id", type=int, required=True)
    p_book.add_argument("--check-in", required=True)
    p_book.add_argument("--check-out", required=True)
    p_book.add_argument("--qty", type=int, default=1)
    p_book.add_argument("--guests", type=int, default=1)

    p_orders = sub.add_parser("orders", help="List orders visible to an account.")
    p_orders.add_argument("--phone", default="13800000005")
    p_orders.add_argument("--password", default="Password123!")

    p_confirm = sub.add_parser("confirm", help="Confirm a pending order as staff.")
    p_confirm.add_argument("--phone", default="13800000005")
    p_confirm.add_argument("--password", default="Password123!")
    p_confirm.add_argument("--order-id", type=int, required=True)

    p_report = sub.add_parser("report", help="Generate group or store operational KPI report.")
    p_report.add_argument("--phone", default="13800000010")
    p_report.add_argument("--password", default="Password123!")
    p_report.add_argument("--store-id", type=int, default=None)
    p_report.add_argument("--start", default="2026-11-15")
    p_report.add_argument("--end", default="2026-11-21")

    p_audit = sub.add_parser("audit-logs", help="Query recent append-only audit logs.")
    p_audit.add_argument("--phone", default="13800000010")
    p_audit.add_argument("--password", default="Password123!")
    p_audit.add_argument("--limit", type=int, default=20)

    sub.add_parser("backup", help="Run full backup and verify restore integrity.")
    sub.add_parser("offline-demo", help="Verify offline snapshot sync and write blocking.")
    sub.add_parser("gui", help="Launch the Tkinter desktop application.")
    return parser


def _cmd_init_demo(app: HotelApplication, _args: argparse.Namespace) -> int:
    print(json.dumps(seed_demo_data(app), ensure_ascii=False, indent=2))
    return 0


def _cmd_search(app: HotelApplication, args: argparse.Namespace) -> int:
    results = app.search_rooms(
        city=args.city,
        check_in_date=_parse_date(args.check_in),
        check_out_date=_parse_date(args.check_out),
        guest_count=args.guests,
        room_qty=args.qty,
    )
    output = [
        {
            "store": item.store_name,
            "city": item.city,
            "room_type_id": item.room_type_id,
            "room_type": item.room_type_name,
            "min_available": item.min_available,
            "avg_nightly": str(item.avg_nightly_price),
            "total": str(item.total_price),
        }
        for item in results
    ]
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


def _cmd_book(app: HotelApplication, args: argparse.Namespace) -> int:
    token, _ = app.login(args.phone, args.password, now=DEMO_NOW)
    order = app.create_order(
        token=token,
        request_id=args.request_id,
        room_type_id=args.room_type_id,
        check_in_date=_parse_date(args.check_in),
        check_out_date=_parse_date(args.check_out),
        room_qty=args.qty,
        guest_count=args.guests,
        now=DEMO_NOW,
    )
    print(
        json.dumps(
            {
                "id": order.id,
                "order_no": order.order_no,
                "status": order.status.value,
                "total_amount": str(order.total_amount),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_orders(app: HotelApplication, args: argparse.Namespace) -> int:
    token, _ = app.login(args.phone, args.password, now=DEMO_NOW)
    print(json.dumps(app.list_orders(token, now=DEMO_NOW), ensure_ascii=False, indent=2))
    return 0


def _cmd_confirm(app: HotelApplication, args: argparse.Namespace) -> int:
    token, _ = app.login(args.phone, args.password, now=DEMO_NOW)
    order = app.confirm_order(token, args.order_id, now=DEMO_NOW)
    print(f"Confirmed {order.order_no} -> {order.status.value}")
    return 0


def _cmd_report(app: HotelApplication, args: argparse.Namespace) -> int:
    token, _ = app.login(args.phone, args.password, now=DEMO_NOW)
    report = app.get_report(
        token,
        start_date=_parse_date(args.start),
        end_date=_parse_date(args.end),
        store_id=args.store_id,
        now=DEMO_NOW,
    )
    occ_str = (
        f"{(report.occupancy_rate * Decimal(100)):.2f}%"
        if report.occupancy_rate is not None
        else "NULL"
    )
    cancel_str = (
        f"{(report.cancel_rate * Decimal(100)):.2f}%"
        if report.cancel_rate is not None
        else "NULL"
    )
    print(
        json.dumps(
            {
                "scope": report.store_name,
                "occupied_nights": report.occupied_nights,
                "sellable_nights": report.sellable_nights,
                "occupancy_rate": occ_str,
                "cancel_rate": cancel_str,
                "room_revenue": str(report.room_revenue),
                "revenue_note": report.revenue_note,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_audit_logs(app: HotelApplication, args: argparse.Namespace) -> int:
    token, _ = app.login(args.phone, args.password, now=DEMO_NOW)
    logs = app.query_audit_logs(token, page_size=args.limit, now=DEMO_NOW)
    payload = [
        {
            "id": item.id,
            "operated_at": item.operated_at.isoformat(),
            "role": item.operator_role,
            "action": item.action_type,
            "target": f"{item.target_type}:{item.target_id}",
            "success": item.is_success,
        }
        for item in logs
    ]
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _cmd_backup(app: HotelApplication, _args: argparse.Namespace) -> int:
    rec = app.backup_job.run_full_backup(now=DEMO_NOW)
    restore_path = Path(app.data_dir) / "backups" / "drill_restore.db"
    summary = app.backup_job.restore_and_verify(rec.file_path, restore_path)
    print(json.dumps({"backup_id": rec.backup_id, **summary}, ensure_ascii=False, indent=2))
    return 0


def _cmd_offline_demo(app: HotelApplication, _args: argparse.Namespace) -> int:
    seed_demo_data(app)
    staff_tok, _ = app.login("13800000005", "Password123!", now=DEMO_NOW)
    snap_path = app.set_offline_mode(True, token=staff_tok, store_id=1, now=DEMO_NOW)
    snapshot = app.get_offline_snapshot(1)
    blocked_msg = ""
    try:
        app.confirm_order(staff_tok, 1, now=DEMO_NOW)
    except HotelSystemError as exc:
        blocked_msg = exc.message
    app.set_offline_mode(False)
    cached_list = snapshot.get("orders", [])
    cached_count = len(cached_list) if isinstance(cached_list, list) else 0
    print(
        json.dumps(
            {
                "snapshot_file": str(snap_path),
                "cached_orders": cached_count,
                "write_blocked_error": blocked_msg,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _cmd_gui(app: HotelApplication, _args: argparse.Namespace) -> int:
    seed_demo_data(app)
    launch_desktop_app(app)
    return 0


COMMAND_HANDLERS: dict[str, Callable[[HotelApplication, argparse.Namespace], int]] = {
    "init-demo": _cmd_init_demo,
    "search": _cmd_search,
    "book": _cmd_book,
    "orders": _cmd_orders,
    "confirm": _cmd_confirm,
    "report": _cmd_report,
    "audit-logs": _cmd_audit_logs,
    "backup": _cmd_backup,
    "offline-demo": _cmd_offline_demo,
    "gui": _cmd_gui,
}


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    app = HotelApplication(args.db)
    try:
        handler = COMMAND_HANDLERS.get(args.command)
        return handler(app, args) if handler is not None else 1
    except HotelSystemError as exc:
        print(f"[{exc.code}] {exc.message}", file=sys.stderr)
        return 2
    finally:
        app.close()


if __name__ == "__main__":
    raise SystemExit(main())
