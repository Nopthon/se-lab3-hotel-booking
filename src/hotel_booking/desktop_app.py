"""Tkinter desktop workbench covering Guest, Front Desk, Store Manager, and Group Admin."""

from datetime import date, datetime
from decimal import Decimal
import tkinter as tk
from tkinter import messagebox, ttk
import uuid

from hotel_booking.app import HotelApplication
from hotel_booking.exceptions import ConflictError, HotelSystemError
from hotel_booking.models import ApprovalStatus

ROLE_ACCOUNTS: dict[str, tuple[str, str, int | None]] = {
    "tester1 (客人)": ("13800000001", "Password123!", None),
    "staff1 (1号门店前台)": ("13800000005", "Password123!", 1),
    "manager1 (1号门店店长)": ("13800000006", "Password123!", 1),
    "admin1 (集团管理员)": ("13800000010", "Password123!", None),
}


def _create_tree(
    parent: ttk.Frame,
    columns: dict[str, tuple[str, str]],
    height: int,
    right_aligned: set[str] | None = None,
) -> ttk.Treeview:
    """Create a configured ttk Treeview with column headings."""
    tree = ttk.Treeview(
        parent,
        columns=tuple(columns.keys()),
        show="headings",
        height=height,
    )
    right_cols = right_aligned or set()
    for col_id, (heading, _) in columns.items():
        tree.heading(col_id, text=heading)
        anchor = "e" if col_id in right_cols else "w"
        tree.column(col_id, width=120, anchor=anchor)
    return tree


class HotelDesktopApp:
    """Desktop GUI bound to HotelApplication with offline read-only locking."""

    def __init__(
        self,
        root: tk.Tk,
        app: HotelApplication,
        show_dialogs: bool = True,
    ) -> None:
        self.root = root
        self.app = app
        self.show_dialogs = show_dialogs
        self.demo_now = datetime(2026, 11, 15, 15, 55, 0)
        self.current_token = ""
        self.write_buttons: list[ttk.Button] = []
        self.vars: dict[str, tk.StringVar] = {
            "account": tk.StringVar(value="tester1 (客人)"),
            "status": tk.StringVar(value="在线运行"),
            "city": tk.StringVar(value="区域A"),
            "checkin": tk.StringVar(value="2026-11-15"),
            "checkout": tk.StringVar(value="2026-11-17"),
            "qty": tk.StringVar(value="1"),
            "room_no": tk.StringVar(value="0808"),
            "mgr_rt": tk.StringVar(value="2"),
            "mgr_date": tk.StringVar(value="2026-11-20"),
            "mgr_price": tk.StringVar(value="680"),
            "kpi": tk.StringVar(value="集团指标加载中..."),
        }
        self.offline_var = tk.BooleanVar(value=self.app.offline_mode)
        self.trees: dict[str, ttk.Treeview] = {}
        self.tabs: dict[str, ttk.Frame] = {}

        self.root.title("连锁酒店预订系统工作台")
        self.root.geometry("1120x700")
        self.root.configure(bg="#f5f5f7")

        self._configure_styles()
        self._build_topbar()
        self._build_tabs()
        self._login_selected_account()
        self.refresh_all()

    def _notify(self, title: str, message: str, is_error: bool = False) -> None:
        """Update status bar and optionally show modal dialog outside headless tests."""
        self.vars["status"].set(f"{title}: {message}")
        if not self.show_dialogs:
            return
        if is_error:
            messagebox.showwarning(title, message)
        else:
            messagebox.showinfo(title, message)

    def _configure_styles(self) -> None:
        """Apply light, uncluttered ttk visual styling."""
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background="#f5f5f7")
        style.configure("Card.TFrame", background="#ffffff", relief="solid", borderwidth=1)
        style.configure("TLabel", background="#f5f5f7", foreground="#1d1d1f")
        style.configure("Card.TLabel", background="#ffffff", foreground="#1d1d1f")
        style.configure("TNotebook", background="#f5f5f7")
        style.configure("TNotebook.Tab", padding=(14, 6))
        style.configure(
            "Treeview",
            rowheight=26,
            background="#ffffff",
            fieldbackground="#ffffff",
        )

    def _build_topbar(self) -> None:
        """Create role selector, offline read-only switch, and status readout."""
        toolbar = ttk.Frame(self.root, padding=(14, 10))
        toolbar.pack(fill="x")

        ttk.Label(toolbar, text="当前账号:").pack(side="left")
        account_box = ttk.Combobox(
            toolbar,
            textvariable=self.vars["account"],
            values=list(ROLE_ACCOUNTS.keys()),
            state="readonly",
            width=24,
        )
        account_box.pack(side="left", padx=(6, 16))
        account_box.bind("<<ComboboxSelected>>", self._on_account_changed)

        ttk.Checkbutton(
            toolbar,
            text="离线只读",
            variable=self.offline_var,
            command=self._on_toggle_offline,
        ).pack(side="left", padx=(0, 12))

        ttk.Label(toolbar, textvariable=self.vars["status"]).pack(side="left")
        ttk.Button(toolbar, text="刷新数据", command=self.refresh_all).pack(side="right")

    def _build_tabs(self) -> None:
        """Create the four operational tabs aligned with Lab 2 UI prototypes."""
        notebook = ttk.Notebook(self.root)
        notebook.pack(fill="both", expand=True, padx=14, pady=(0, 14))

        tab_defs = [
            ("guest", "客人查房与订单"),
            ("front", "前台工作台"),
            ("manager", "店长房态与调价"),
            ("admin", "集团审批与报表"),
        ]
        for key, title in tab_defs:
            frame = ttk.Frame(notebook, padding=10)
            self.tabs[key] = frame
            notebook.add(frame, text=title)

        self._init_guest_tab()
        self._init_front_tab()
        self._init_manager_tab()
        self._init_admin_tab()

    def _init_guest_tab(self) -> None:
        """Build room search and booking controls alongside guest order list."""
        parent = self.tabs["guest"]
        toolbar = ttk.Frame(parent, style="Card.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(0, 8))

        for label, var_key, width in (
            ("区域:", "city", 10),
            ("入住:", "checkin", 12),
            ("离店:", "checkout", 12),
            ("间数:", "qty", 5),
        ):
            ttk.Label(toolbar, text=label, style="Card.TLabel").pack(side="left")
            ttk.Entry(toolbar, textvariable=self.vars[var_key], width=width).pack(
                side="left", padx=6
            )

        ttk.Button(toolbar, text="查询房型", command=self.refresh_guest_search).pack(
            side="left", padx=6
        )
        book_btn = ttk.Button(toolbar, text="提交预订", command=self._book_selected_room)
        book_btn.pack(side="left", padx=4)
        cancel_btn = ttk.Button(toolbar, text="取消选中订单", command=self._cancel_guest_order)
        cancel_btn.pack(side="right")
        self.write_buttons.extend([book_btn, cancel_btn])

        search_cols = {
            "room_type_id": ("房型ID", "w"),
            "store": ("门店", "w"),
            "room_type": ("房型", "w"),
            "rule": ("取消规则", "w"),
            "avail": ("最低余量", "e"),
            "avg": ("日均价", "e"),
            "total": ("连住总价", "e"),
        }
        self.trees["search"] = _create_tree(parent, search_cols, 7, {"avail", "avg", "total"})
        self.trees["search"].pack(fill="x", pady=(0, 8))

        order_cols = {
            "id": ("ID", "w"),
            "order_no": ("订单编号", "w"),
            "store": ("门店", "w"),
            "room_type": ("房型", "w"),
            "dates": ("入离日期", "w"),
            "total": ("金额", "e"),
            "status": ("状态", "w"),
        }
        self.trees["guest_orders"] = _create_tree(parent, order_cols, 7, {"total"})
        self.trees["guest_orders"].pack(fill="both", expand=True)

    def _init_front_tab(self) -> None:
        """Build front-desk fulfillment queue and action bar."""
        parent = self.tabs["front"]
        toolbar = ttk.Frame(parent, style="Card.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(0, 8))

        ttk.Label(toolbar, text="房号:", style="Card.TLabel").pack(side="left")
        ttk.Entry(toolbar, textvariable=self.vars["room_no"], width=10).pack(side="left", padx=6)

        for label, action in (
            ("确认接单", "confirm"),
            ("拒单释放", "reject"),
            ("办理入住", "checkin"),
            ("办理退房", "checkout"),
        ):
            btn = ttk.Button(
                toolbar,
                text=label,
                command=lambda act=action: self._front_action(act),
            )
            btn.pack(side="left", padx=4)
            self.write_buttons.append(btn)

        front_cols = {
            "id": ("ID", "w"),
            "order_no": ("订单号", "w"),
            "guest": ("客人", "w"),
            "phone": ("脱敏手机", "w"),
            "room_type": ("房型", "w"),
            "dates": ("入离日期", "w"),
            "status": ("状态", "w"),
            "deadline": ("确认时限", "w"),
        }
        self.trees["front"] = _create_tree(parent, front_cols, 14)
        self.trees["front"].pack(fill="both", expand=True)

    def _init_manager_tab(self) -> None:
        """Build manager inventory viewer, rate adjustment, and halt controls."""
        parent = self.tabs["manager"]
        toolbar = ttk.Frame(parent, style="Card.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(0, 8))

        for label, var_key, width in (
            ("房型ID:", "mgr_rt", 6),
            ("日期:", "mgr_date", 12),
            ("新房价:", "mgr_price", 8),
        ):
            ttk.Label(toolbar, text=label, style="Card.TLabel").pack(side="left")
            ttk.Entry(toolbar, textvariable=self.vars[var_key], width=width).pack(
                side="left", padx=6
            )

        btn_rate = ttk.Button(toolbar, text="提交调价", command=self._submit_rate_update)
        btn_halt = ttk.Button(toolbar, text="当日停售", command=self._submit_halt)
        btn_rate.pack(side="left", padx=4)
        btn_halt.pack(side="left", padx=4)
        self.write_buttons.extend([btn_rate, btn_halt])

        inv_cols = {
            "room_type_id": ("房型ID", "w"),
            "biz_date": ("营业日期", "w"),
            "available": ("可售", "e"),
            "maintenance": ("维修", "e"),
            "price": ("房价", "e"),
            "halted": ("停售状态", "w"),
        }
        self.trees["inventory"] = _create_tree(
            parent, inv_cols, 14, {"available", "maintenance", "price"}
        )
        self.trees["inventory"].pack(fill="both", expand=True)

    def _init_admin_tab(self) -> None:
        """Build group approval actions, KPI summary text, and audit log viewer."""
        parent = self.tabs["admin"]
        toolbar = ttk.Frame(parent, style="Card.TFrame", padding=10)
        toolbar.pack(fill="x", pady=(0, 8))

        btn_approve = ttk.Button(
            toolbar, text="批准选中调价", command=lambda: self._review_approval(True)
        )
        btn_reject = ttk.Button(
            toolbar, text="驳回选中调价", command=lambda: self._review_approval(False)
        )
        btn_backup = ttk.Button(toolbar, text="立即全量备份", command=self._run_backup)
        for btn in (btn_approve, btn_reject, btn_backup):
            btn.pack(side="left", padx=4)
            self.write_buttons.append(btn)

        ttk.Label(toolbar, textvariable=self.vars["kpi"], style="Card.TLabel").pack(side="right")

        app_cols = {
            "id": ("审批ID", "w"),
            "room_type_id": ("房型ID", "w"),
            "range": ("日期区间", "w"),
            "old_price": ("原价", "e"),
            "new_price": ("新价", "e"),
            "ratio": ("幅度", "e"),
            "status": ("状态", "w"),
        }
        self.trees["approvals"] = _create_tree(
            parent, app_cols, 6, {"old_price", "new_price", "ratio"}
        )
        self.trees["approvals"].pack(fill="x", pady=(0, 8))

        log_cols = {
            "id": ("日志ID", "w"),
            "time": ("操作时间", "w"),
            "role": ("角色", "w"),
            "action": ("动作", "w"),
            "target": ("对象", "w"),
            "result": ("结果", "w"),
        }
        self.trees["audit"] = _create_tree(parent, log_cols, 8)
        self.trees["audit"].pack(fill="both", expand=True)

    def _login_selected_account(self) -> None:
        """Log in using the currently selected role preset when online."""
        key = self.vars["account"].get()
        phone, password, _ = ROLE_ACCOUNTS[key]
        if not self.app.offline_mode:
            self.current_token, _ = self.app.login(phone, password, now=self.demo_now)

    def _on_account_changed(self, _event: object = None) -> None:
        """Handle role dropdown change."""
        try:
            self._login_selected_account()
            self.refresh_all()
        except HotelSystemError as exc:
            self._notify("切换失败", exc.message, is_error=True)

    def _on_toggle_offline(self) -> None:
        """Switch offline read-only state and lock/unlock write actions."""
        enabled = self.offline_var.get()
        _, _, store_id = ROLE_ACCOUNTS[self.vars["account"].get()]
        target_store = store_id or 1
        try:
            self.app.set_offline_mode(
                enabled,
                token=self.current_token,
                store_id=target_store,
                now=self.demo_now,
            )
            state = "disabled" if enabled else "normal"
            for btn in self.write_buttons:
                btn.configure(state=state)
            self.vars["status"].set("只读快照模式" if enabled else "在线运行")
            self.refresh_all()
        except HotelSystemError as exc:
            self.offline_var.set(not enabled)
            self._notify("模式切换失败", exc.message, is_error=True)

    @staticmethod
    def _clear_tree(tree: ttk.Treeview) -> None:
        """Remove all rows from a ttk Treeview."""
        for item in tree.get_children():
            tree.delete(item)

    def refresh_guest_search(self) -> None:
        """Populate room availability table for the guest tab."""
        search_tree = self.trees["search"]
        self._clear_tree(search_tree)
        if self.app.offline_mode:
            return
        try:
            results = self.app.search_rooms(
                city=self.vars["city"].get() or None,
                check_in_date=date.fromisoformat(self.vars["checkin"].get()),
                check_out_date=date.fromisoformat(self.vars["checkout"].get()),
                room_qty=int(self.vars["qty"].get()),
            )
        except (ValueError, HotelSystemError):
            return
        for item in results:
            search_tree.insert(
                "",
                "end",
                values=(
                    item.room_type_id,
                    item.store_name,
                    item.room_type_name,
                    item.cancel_rule.value,
                    item.min_available,
                    f"¥{item.avg_nightly_price}",
                    f"¥{item.total_price}",
                ),
            )

    def _refresh_orders(self) -> None:
        """Reload guest and front-desk order trees."""
        guest_tree = self.trees["guest_orders"]
        front_tree = self.trees["front"]
        self._clear_tree(guest_tree)
        self._clear_tree(front_tree)
        try:
            orders = self.app.list_orders(
                self.current_token,
                store_id=1 if self.app.offline_mode else None,
                now=self.demo_now,
            )
        except HotelSystemError:
            orders = []

        for row in orders:
            guest_tree.insert(
                "",
                "end",
                values=(
                    row.get("id", "-"),
                    row["order_no"],
                    row.get("store_name", "1号门店"),
                    row["room_type_name"],
                    f"{row['check_in_date']}~{row['check_out_date']}",
                    f"¥{row['total_amount']}",
                    row["status"],
                ),
            )
            front_tree.insert(
                "",
                "end",
                values=(
                    row.get("id", "-"),
                    row["order_no"],
                    row["guest_name"],
                    row["guest_phone_masked"],
                    row["room_type_name"],
                    f"{row['check_in_date']}~{row['check_out_date']}",
                    row["status"],
                    row.get("confirm_deadline", "-"),
                ),
            )

    def _refresh_inventory_and_admin(self) -> None:
        """Reload inventory grid, price approvals, KPI summary, and audit log tree."""
        _, _, store_id = ROLE_ACCOUNTS[self.vars["account"].get()]
        inv_tree = self.trees["inventory"]
        self._clear_tree(inv_tree)
        if self.app.offline_mode:
            snap = self.app.get_offline_snapshot(store_id or 1)
            cached_inv = snap.get("inventories", [])
            if isinstance(cached_inv, list):
                for inv in cached_inv:
                    inv_tree.insert(
                        "",
                        "end",
                        values=(
                            inv["room_type_name"],
                            inv["biz_date"],
                            inv["available_count"],
                            inv["maintenance_count"],
                            f"¥{inv['price']}",
                            "已停售" if inv["is_halted"] else "在售",
                        ),
                    )
        else:
            for rt in self.app.stores.list_room_types(1):
                for inv in self.app.inventory.get_inventory_grid(
                    rt.id, date(2026, 11, 15), date(2026, 11, 21)
                ):
                    inv_tree.insert(
                        "",
                        "end",
                        values=(
                            f"{rt.id}:{rt.name}",
                            inv.biz_date.isoformat(),
                            inv.available_count,
                            inv.maintenance_count,
                            f"¥{inv.price}",
                            "已停售" if inv.is_halted else "在售",
                        ),
                    )

        approval_tree = self.trees["approvals"]
        self._clear_tree(approval_tree)
        for app_row in self.app.inventory.list_price_approvals():
            approval_tree.insert(
                "",
                "end",
                values=(
                    app_row.id,
                    app_row.room_type_id,
                    app_row.date_range,
                    f"¥{app_row.old_price}",
                    f"¥{app_row.new_price}",
                    f"{(app_row.change_ratio * Decimal(100)):.1f}%",
                    app_row.status.value,
                ),
            )

        audit_tree = self.trees["audit"]
        self._clear_tree(audit_tree)
        if self.app.offline_mode:
            return
        try:
            report = self.app.get_report(
                self.current_token,
                date(2026, 11, 15),
                date(2026, 11, 21),
                store_id=store_id,
                now=self.demo_now,
            )
            occ = (
                f"{(report.occupancy_rate * Decimal(100)):.1f}%"
                if report.occupancy_rate is not None
                else "NULL"
            )
            self.vars["kpi"].set(
                f"{report.store_name} | 出租率 {occ} | 房费 ¥{report.room_revenue}"
            )
        except HotelSystemError:
            self.vars["kpi"].set("当前账号无全局报表权限")

        try:
            logs = self.app.query_audit_logs(
                self.current_token, page_size=30, now=self.demo_now
            )
            for log in logs:
                audit_tree.insert(
                    "",
                    "end",
                    values=(
                        log.id,
                        log.operated_at.isoformat(),
                        log.operator_role,
                        log.action_type,
                        f"{log.target_type}:{log.target_id}",
                        "成功" if log.is_success else f"失败:{log.fail_reason}",
                    ),
                )
        except HotelSystemError:
            pass

    def refresh_all(self) -> None:
        """Reload data views across all four role tabs."""
        self.refresh_guest_search()
        self._refresh_orders()
        self._refresh_inventory_and_admin()

    def _book_selected_room(self) -> None:
        """Submit booking for the selected search result."""
        search_tree = self.trees["search"]
        selected = search_tree.selection()
        if not selected:
            self._notify("提示", "请先在房型列表选择一条记录。")
            return
        rt_id = int(search_tree.item(selected[0], "values")[0])
        try:
            order = self.app.create_order(
                token=self.current_token,
                request_id=f"ui-{uuid.uuid4().hex[:10]}",
                room_type_id=rt_id,
                check_in_date=date.fromisoformat(self.vars["checkin"].get()),
                check_out_date=date.fromisoformat(self.vars["checkout"].get()),
                room_qty=int(self.vars["qty"].get()),
                now=self.demo_now,
            )
            self._notify("预订成功", f"生成待确认订单：{order.order_no}")
            self.refresh_all()
        except (ValueError, HotelSystemError) as exc:
            self._notify("预订失败", str(exc), is_error=True)

    def _cancel_guest_order(self) -> None:
        """Cancel the selected order from the guest list."""
        guest_tree = self.trees["guest_orders"]
        selected = guest_tree.selection()
        if not selected:
            return
        order_id = int(guest_tree.item(selected[0], "values")[0])
        try:
            order = self.app.cancel_order(self.current_token, order_id, now=self.demo_now)
            self._notify("已取消", f"订单 {order.order_no} 应扣金额 ¥{order.deducted_amount}")
            self.refresh_all()
        except HotelSystemError as exc:
            self._notify("取消失败", exc.message, is_error=True)

    def _front_action(self, action: str) -> None:
        """Run front-desk confirmation, rejection, check-in, or check-out."""
        front_tree = self.trees["front"]
        selected = front_tree.selection()
        if not selected:
            self._notify("提示", "请先选择一条订单。")
            return
        order_id = int(front_tree.item(selected[0], "values")[0])
        try:
            if action == "confirm":
                self.app.confirm_order(self.current_token, order_id, now=self.demo_now)
            elif action == "reject":
                self.app.reject_order(
                    self.current_token, order_id, "前台手动释放", now=self.demo_now
                )
            elif action == "checkin":
                self.app.check_in(
                    self.current_token, order_id, self.vars["room_no"].get(), now=self.demo_now
                )
            elif action == "checkout":
                self.app.check_out(self.current_token, order_id, now=self.demo_now)
            self.refresh_all()
        except HotelSystemError as exc:
            self._notify("操作受阻", exc.message, is_error=True)

    def _submit_rate_update(self) -> None:
        """Submit rate adjustment for selected room type and date."""
        try:
            target_date = date.fromisoformat(self.vars["mgr_date"].get())
            result = self.app.batch_update_rate(
                token=self.current_token,
                room_type_id=int(self.vars["mgr_rt"].get()),
                start_date=target_date,
                end_date=target_date,
                new_price=self.vars["mgr_price"].get(),
                now=self.demo_now,
            )
            if isinstance(result, list):
                self._notify("调价生效", "已直接更新目标日期房价。")
            else:
                self._notify(
                    "已提交审批",
                    f"调价幅度超过 20%，审批单 #{result.id} 状态：{ApprovalStatus.PENDING.value}",
                )
            self.refresh_all()
        except (ValueError, HotelSystemError) as exc:
            self._notify("调价失败", str(exc), is_error=True)

    def _submit_halt(self) -> None:
        """Attempt halting room sales for target room type and date."""
        try:
            target_date = date.fromisoformat(self.vars["mgr_date"].get())
            todo = self.app.toggle_halt(
                token=self.current_token,
                room_type_id=int(self.vars["mgr_rt"].get()),
                start_date=target_date,
                end_date=target_date,
                halt=True,
                now=self.demo_now,
            )
            msg = f"已停售，生成 OTA 待办 #{todo.id}" if todo else "已停售"
            self._notify("停售成功", msg)
            self.refresh_all()
        except ConflictError as exc:
            detail = f"\n冲突订单: {', '.join(exc.details)}" if exc.details else ""
            self._notify("停售被阻断", f"{exc.message}{detail}", is_error=True)
        except (ValueError, HotelSystemError) as exc:
            self._notify("停售失败", str(exc), is_error=True)

    def _review_approval(self, approve: bool) -> None:
        """Approve or reject selected pending price adjustment."""
        approval_tree = self.trees["approvals"]
        selected = approval_tree.selection()
        if not selected:
            return
        approval_id = int(approval_tree.item(selected[0], "values")[0])
        try:
            self.app.review_price_approval(
                self.current_token, approval_id, approve, now=self.demo_now
            )
            self.refresh_all()
        except HotelSystemError as exc:
            self._notify("审批失败", exc.message, is_error=True)

    def _run_backup(self) -> None:
        """Trigger manual full database backup."""
        try:
            record = self.app.backup_job.run_full_backup(now=self.demo_now)
            self._notify(
                "备份完成",
                f"编号：{record.backup_id}\nSHA256：{record.checksum_sha256[:16]}",
            )
            self.refresh_all()
        except HotelSystemError as exc:
            self._notify("备份失败", exc.message, is_error=True)


def launch_desktop_app(app: HotelApplication) -> None:
    """Create root Tk window and run mainloop."""
    root = tk.Tk()
    HotelDesktopApp(root, app)
    root.mainloop()
