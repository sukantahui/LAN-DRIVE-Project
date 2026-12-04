from __future__ import annotations

import ctypes
import logging
import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Optional
import webbrowser

from PIL import Image, ImageTk
import pystray
import qrcode

import app as app_mod

BG = "#0b1020"
PANEL = "#121a2b"
PANEL_ALT = "#182338"
LINE = "#29364e"
TEXT = "#e8eef8"
MUTED = "#93a2b8"
ACCENT = "#6d9eff"
ACCENT_DARK = "#3979ed"
OK_GREEN = "#45d49a"
DANGER = "#ff7373"


def _fmt_gb(num_bytes: int) -> str:
    if num_bytes <= 0:
        return "0 GB"
    return f"{num_bytes / (1024 ** 3):.1f} GB"


class _QueueLogHandler(logging.Handler):
    def __init__(self, log_queue: queue.Queue[str]) -> None:
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.log_queue.put(self.format(record))
        except Exception:
            pass


class LanDriveExplorerGUI:
    def __init__(self, root: tk.Tk, *, initial_port: Optional[int] = None) -> None:
        self.root = root
        self.root.title(f"LAN Drive Explorer — {app_mod.APP_ORGANIZATION}")
        self.root.geometry("800x740")
        self.root.minsize(680, 580)
        self.root.configure(bg=BG)

        icon_path = app_mod.BUNDLE_DIR / "app.ico"
        if icon_path.is_file():
            try:
                self.root.iconbitmap(default=str(icon_path))
            except tk.TclError:
                pass

        self._server = None
        self._server_thread: Optional[threading.Thread] = None
        self._running_port: Optional[int] = None
        self._tray_icon: Optional[pystray.Icon] = None
        self._qr_photo: Optional[ImageTk.PhotoImage] = None
        self._logo_photo: Optional[ImageTk.PhotoImage] = None
        self._log_queue: queue.Queue[str] = queue.Queue()
        self._drive_vars: dict[str, tk.BooleanVar] = {}
        self._drive_details: list[dict] = []

        default_port = initial_port or app_mod.get_configured_port(5000)
        self.port_var = tk.StringVar(value=str(default_port))
        self.status_var = tk.StringVar(value="Stopped")
        self.user_var = tk.StringVar()
        self.drive_summary_var = tk.StringVar()
        self.readonly_var = tk.BooleanVar(value=app_mod.is_read_only())
        self.autostart_var = tk.BooleanVar(value=app_mod.is_auto_start())

        self._configure_styles()
        self._build_ui()
        self._setup_logging()
        self._refresh_account_label()
        self._refresh_drives(initial=True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(150, self._drain_logs)

        if app_mod.is_auto_start() and app_mod.get_config() is not None:
            self.root.after(200, self.start_server)

    def _configure_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Segoe UI", 10))
        style.configure(
            "Primary.TButton",
            background=ACCENT_DARK,
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Primary.TButton", background=[("active", ACCENT), ("disabled", "#25344f")])
        style.configure(
            "Secondary.TButton",
            background=PANEL_ALT,
            foreground=TEXT,
            font=("Segoe UI", 9),
            padding=(10, 5),
            borderwidth=1,
        )
        style.map("Secondary.TButton", background=[("active", "#233452"), ("disabled", "#131b2b")])
        style.configure(
            "Danger.TButton",
            background="#6e2b36",
            foreground="#ffffff",
            font=("Segoe UI", 10, "bold"),
            padding=(12, 6),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#8c3745"), ("disabled", "#2b1d22")])

    def _build_ui(self) -> None:
        outer = tk.Frame(self.root, bg=BG, padx=18, pady=16)
        outer.pack(fill="both", expand=True)

        # Header
        header = tk.Frame(outer, bg=BG)
        header.pack(fill="x", pady=(0, 12))
        brand_box = tk.Frame(header, bg=BG)
        brand_box.pack(side="left")
        logo_path = app_mod.BUNDLE_DIR / "static" / "logo.png"
        if logo_path.is_file():
            try:
                with Image.open(logo_path) as logo_im:
                    resized = logo_im.convert("RGBA").resize((36, 36), Image.Resampling.LANCZOS)
                self._logo_photo = ImageTk.PhotoImage(resized)
                tk.Label(brand_box, image=self._logo_photo, bg=BG).pack(side="left", padx=(0, 10))
            except OSError:
                pass
        tk.Label(brand_box, text="LAN Drive Explorer", bg=BG, fg=TEXT, font=("Segoe UI", 16, "bold")).pack(side="left")
        self.status_badge = tk.Label(
            header, textvariable=self.status_var, bg=PANEL_ALT, fg=MUTED,
            font=("Segoe UI", 9, "bold"), padx=10, pady=4, relief="flat"
        )
        self.status_badge.pack(side="right")

        # Server controls card
        ctrl_card = tk.Frame(outer, bg=PANEL, highlightbackground=LINE, highlightthickness=1, padx=14, pady=12)
        ctrl_card.pack(fill="x", pady=(0, 12))

        top_row = tk.Frame(ctrl_card, bg=PANEL)
        top_row.pack(fill="x")

        tk.Label(top_row, text="Port:", bg=PANEL, fg=MUTED, font=("Segoe UI", 10)).pack(side="left")
        self.port_entry = tk.Entry(
            top_row, textvariable=self.port_var, width=7, bg=BG, fg=TEXT,
            insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1,
            font=("Segoe UI", 10)
        )
        self.port_entry.pack(side="left", padx=(6, 12), ipady=3)

        self.start_btn = ttk.Button(top_row, text="Start Server", style="Primary.TButton", command=self.start_server)
        self.start_btn.pack(side="left", padx=(0, 6))

        self.stop_btn = ttk.Button(top_row, text="Stop", style="Danger.TButton", command=self.stop_server, state="disabled")
        self.stop_btn.pack(side="left", padx=(0, 6))

        self.open_btn = ttk.Button(top_row, text="Open Browser", style="Secondary.TButton", command=self._open_browser, state="disabled")
        self.open_btn.pack(side="left", padx=(0, 6))

        self.copy_btn = ttk.Button(top_row, text="Copy URL", style="Secondary.TButton", command=self._copy_url, state="disabled")
        self.copy_btn.pack(side="left", padx=(0, 6))

        self.qr_btn = ttk.Button(top_row, text="QR Code", style="Secondary.TButton", command=self._show_qr_dialog, state="disabled")
        self.qr_btn.pack(side="left")

        options_row = tk.Frame(ctrl_card, bg=PANEL)
        options_row.pack(fill="x", pady=(10, 0))

        tk.Checkbutton(
            options_row,
            text="Read-Only mode (block uploads, renames & deletes)",
            variable=self.readonly_var,
            command=self._on_readonly_toggle,
            bg=PANEL, fg=TEXT, activebackground=PANEL, activeforeground="#ffffff",
            selectcolor=BG, font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="left", padx=(0, 14))

        tk.Checkbutton(
            options_row,
            text="Auto-start on launch",
            variable=self.autostart_var,
            command=self._on_autostart_toggle,
            bg=PANEL, fg=TEXT, activebackground=PANEL, activeforeground="#ffffff",
            selectcolor=BG, font=("Segoe UI", 9), cursor="hand2",
        ).pack(side="left")

        acct_row = tk.Frame(ctrl_card, bg=PANEL)
        acct_row.pack(fill="x", pady=(8, 0))
        tk.Label(acct_row, textvariable=self.user_var, bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(side="left")

        ttk.Button(acct_row, text="Minimize to Tray", style="Secondary.TButton", command=self._minimize_to_tray).pack(side="right")
        ttk.Button(acct_row, text="Firewall Port", style="Secondary.TButton", command=self._allow_firewall_port).pack(side="right", padx=(0, 6))
        ttk.Button(acct_row, text="Manage Users", style="Secondary.TButton", command=self._open_users_dialog).pack(side="right", padx=(0, 6))
        ttk.Button(acct_row, text="Admin Login", style="Secondary.TButton", command=self._open_login_dialog).pack(side="right", padx=(0, 6))

        # Permitted drives card
        drives_card = tk.Frame(outer, bg=PANEL, highlightbackground=LINE, highlightthickness=1, padx=14, pady=12)
        drives_card.pack(fill="both", expand=True, pady=(0, 12))

        d_header = tk.Frame(drives_card, bg=PANEL)
        d_header.pack(fill="x", pady=(0, 8))
        tk.Label(d_header, text="Permitted Drives to Share", bg=PANEL, fg=TEXT, font=("Segoe UI", 11, "bold")).pack(side="left")
        tk.Label(d_header, textvariable=self.drive_summary_var, bg=PANEL, fg=ACCENT, font=("Segoe UI", 9)).pack(side="right")

        d_actions = tk.Frame(drives_card, bg=PANEL)
        d_actions.pack(fill="x", pady=(0, 8))
        ttk.Button(d_actions, text="Allow All", style="Secondary.TButton", command=lambda: self._set_all_drives(True)).pack(side="left", padx=(0, 6))
        ttk.Button(d_actions, text="Clear All", style="Secondary.TButton", command=lambda: self._set_all_drives(False)).pack(side="left", padx=(0, 6))
        ttk.Button(d_actions, text="Refresh Drives", style="Secondary.TButton", command=lambda: self._refresh_drives(initial=False)).pack(side="left")
        tk.Label(d_actions, text="Changes apply immediately", bg=PANEL, fg=MUTED, font=("Segoe UI", 8)).pack(side="right")

        list_wrap = tk.Frame(drives_card, bg=BG, highlightbackground=LINE, highlightthickness=1)
        list_wrap.pack(fill="both", expand=True)

        self.drives_canvas = tk.Canvas(list_wrap, bg=BG, highlightthickness=0, height=180)
        scrollbar = ttk.Scrollbar(list_wrap, orient="vertical", command=self.drives_canvas.yview)
        self.drives_inner = tk.Frame(self.drives_canvas, bg=BG, padx=8, pady=6)

        self.drives_inner.bind(
            "<Configure>",
            lambda _e: self.drives_canvas.configure(scrollregion=self.drives_canvas.bbox("all")),
        )
        self._canvas_window = self.drives_canvas.create_window((0, 0), window=self.drives_inner, anchor="nw")
        self.drives_canvas.bind(
            "<Configure>",
            lambda e: self.drives_canvas.itemconfigure(self._canvas_window, width=e.width),
        )
        self.drives_canvas.configure(yscrollcommand=scrollbar.set)
        self.drives_canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")

        self.drives_canvas.bind("<Enter>", lambda _e: self.drives_canvas.bind_all("<MouseWheel>", self._on_mousewheel))
        self.drives_canvas.bind("<Leave>", lambda _e: self.drives_canvas.unbind_all("<MouseWheel>"))

        # Activity log card
        log_card = tk.Frame(outer, bg=PANEL, highlightbackground=LINE, highlightthickness=1, padx=14, pady=10)
        log_card.pack(fill="both", expand=False)

        l_header = tk.Frame(log_card, bg=PANEL)
        l_header.pack(fill="x", pady=(0, 6))
        tk.Label(l_header, text="Server Activity Log", bg=PANEL, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(side="left")
        ttk.Button(l_header, text="Clear", style="Secondary.TButton", command=self._clear_log).pack(side="right")

        self.log_box = scrolledtext.ScrolledText(
            log_card, height=8, bg=BG, fg="#c7d5eb", insertbackground=TEXT,
            relief="flat", font=("Consolas", 9), state="disabled", wrap="word"
        )
        self.log_box.pack(fill="both", expand=True)

        # Developer credit footer
        footer = tk.Frame(outer, bg=BG)
        footer.pack(fill="x", pady=(8, 0))
        tk.Label(
            footer,
            text=f"Developed by {app_mod.APP_DEVELOPER}  •  {app_mod.APP_ORGANIZATION}",
            bg=BG, fg=MUTED, font=("Segoe UI", 9),
        ).pack(side="left")
        tk.Label(footer, text="Private LAN Use Only", bg=BG, fg="#62738d", font=("Segoe UI", 8)).pack(side="right")

    def _on_mousewheel(self, event: tk.Event) -> None:
        self.drives_canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _setup_logging(self) -> None:
        handler = _QueueLogHandler(self._log_queue)
        handler.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))
        for logger_name in ("waitress", "werkzeug", app_mod.app.logger.name):
            logger = logging.getLogger(logger_name)
            logger.setLevel(logging.INFO)
            for h in list(logger.handlers):
                if isinstance(h, logging.StreamHandler) and getattr(h, "stream", None) is None:
                    logger.removeHandler(h)
            logger.addHandler(handler)
            logger.propagate = False

    def _log(self, text: str) -> None:
        self._log_queue.put(text)

    def _drain_logs(self) -> None:
        flushed = []
        while True:
            try:
                flushed.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        if flushed:
            self.log_box.configure(state="normal")
            for line in flushed:
                self.log_box.insert("end", line + "\n")
            line_count = int(self.log_box.index("end-1c").split(".")[0])
            max_lines = 1000
            if line_count > max_lines:
                self.log_box.delete("1.0", f"{line_count - max_lines + 1}.0")
            self.log_box.see("end")
            self.log_box.configure(state="disabled")
        self.root.after(150, self._drain_logs)

    def _clear_log(self) -> None:
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")

    def _refresh_account_label(self) -> None:
        cfg = app_mod.get_config()
        if cfg:
            all_users = app_mod.list_all_users()
            extra_admins = sum(1 for u in all_users if not u["primary"] and u["role"] == "admin")
            normal_count = sum(1 for u in all_users if u["role"] != "admin")
            extra_admin_txt = f" (+{extra_admins} admin)" if extra_admins else ""
            self.user_var.set(
                f"Admin: {cfg['username']}{extra_admin_txt}  |  Normal users (download-only): {normal_count}"
            )
        else:
            self.user_var.set("Admin: Not configured yet (click 'Admin Login')")

    def _on_readonly_toggle(self) -> None:
        enabled = bool(self.readonly_var.get())
        app_mod.set_read_only(enabled, persist=True)
        self._log(f"Read-Only mode {'ENABLED' if enabled else 'DISABLED'}.")

    def _on_autostart_toggle(self) -> None:
        enabled = bool(self.autostart_var.get())
        app_mod.set_auto_start(enabled, persist=True)
        self._log(f"Auto-start on launch {'enabled' if enabled else 'disabled'}.")

    def _refresh_drives(self, *, initial: bool = False) -> None:
        for child in self.drives_inner.winfo_children():
            child.destroy()

        self._drive_details = app_mod.get_drive_details(force_refresh=True)
        allowed = app_mod.get_allowed_drive_letters()
        disallowed = set(app_mod.get_disallowed_drive_letters())
        previous = {k: v.get() for k, v in self._drive_vars.items()}
        self._drive_vars.clear()

        if not self._drive_details:
            tk.Label(self.drives_inner, text="No drives detected on this machine.", bg=BG, fg=DANGER).pack(anchor="w")
            self._update_drive_summary()
            return

        for info in self._drive_details:
            letter = info["letter"]
            if letter in previous and not initial:
                checked = previous[letter]
            elif allowed is not None:
                checked = (letter in allowed) and (letter not in disallowed)
            else:
                checked = letter not in disallowed

            var = tk.BooleanVar(value=checked)
            self._drive_vars[letter] = var

            label_text = f"{info['root']}"
            if info["label"]:
                label_text += f"  ({info['label']})"
            space_text = f"{_fmt_gb(info['free_bytes'])} free / {_fmt_gb(info['total_bytes'])}"

            row = tk.Frame(self.drives_inner, bg=PANEL_ALT, padx=8, pady=5)
            row.pack(fill="x", pady=2)

            tk.Checkbutton(
                row,
                text=label_text,
                variable=var,
                command=self._on_drive_toggle,
                bg=PANEL_ALT, fg=TEXT,
                activebackground=PANEL_ALT, activeforeground="#ffffff",
                selectcolor=BG, font=("Segoe UI", 10, "bold"),
                anchor="w", cursor="hand2",
            ).pack(side="left", fill="x", expand=True)
            tk.Label(row, text=space_text, bg=PANEL_ALT, fg=MUTED, font=("Segoe UI", 9)).pack(side="right", padx=(8, 2))

        self._update_drive_summary()
        if not initial:
            self._log(f"Refreshed drives ({len(self._drive_details)} detected).")

    def _selected_drive_letters(self) -> list[str]:
        return [letter for letter, var in self._drive_vars.items() if var.get()]

    def _update_drive_summary(self) -> None:
        selected = self._selected_drive_letters()
        total = len(self._drive_details)
        if selected:
            preview = ", ".join(f"{d}:" for d in selected[:8])
            if len(selected) > 8:
                preview += f" +{len(selected) - 8} more"
            self.drive_summary_var.set(f"Permitted: {len(selected)}/{total} ({preview})")
        else:
            self.drive_summary_var.set(f"Permitted: 0/{total} (none shared)")

    def _on_drive_toggle(self) -> None:
        selected = self._selected_drive_letters()
        self._update_drive_summary()
        if app_mod.get_config() is not None:
            app_mod.set_allowed_drives(selected, persist=True)
        self._log(f"Permitted drives updated: {', '.join(selected) if selected else 'None'}")

    def _set_all_drives(self, enabled: bool) -> None:
        for var in self._drive_vars.values():
            var.set(enabled)
        self._on_drive_toggle()

    def _open_login_dialog(self, start_after: bool = False) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("Configure Admin Login")
        dialog.configure(bg=PANEL)
        dialog.transient(self.root)
        dialog.grab_set()

        cfg = app_mod.get_config()
        user_var = tk.StringVar(value=cfg["username"] if cfg else "lanuser")
        pass_var = tk.StringVar()
        confirm_var = tk.StringVar()

        pad = tk.Frame(dialog, bg=PANEL, padx=18, pady=16)
        pad.pack(fill="both", expand=True)

        tk.Label(pad, text="Username", bg=PANEL, fg=TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=user_var, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1).pack(fill="x", pady=(3, 10), ipady=4)

        tk.Label(pad, text="Password (at least 10 characters)", bg=PANEL, fg=TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        p_entry = tk.Entry(pad, textvariable=pass_var, show="*", bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1)
        p_entry.pack(fill="x", pady=(3, 10), ipady=4)

        tk.Label(pad, text="Confirm Password", bg=PANEL, fg=TEXT, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=confirm_var, show="*", bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1).pack(fill="x", pady=(3, 14), ipady=4)

        def save() -> None:
            uname = user_var.get().strip()
            pw = pass_var.get()
            if not uname:
                messagebox.showerror("Invalid Username", "Enter a username.", parent=dialog)
                return
            if len(pw) < 10:
                messagebox.showerror("Weak Password", "Use a password with at least 10 characters.", parent=dialog)
                return
            if pw != confirm_var.get():
                messagebox.showerror("Mismatch", "Passwords do not match.", parent=dialog)
                return
            try:
                port_val = int(self.port_var.get().strip())
                if not (1 <= port_val <= 65535):
                    port_val = 5000
            except ValueError:
                port_val = 5000
            app_mod.save_credentials(
                uname,
                pw,
                allowed_drives=self._selected_drive_letters(),
                disallowed_drives=[d for d, var in self._drive_vars.items() if not var.get()],
                port=port_val,
            )
            app_mod.set_read_only(bool(self.readonly_var.get()), persist=True)
            app_mod.set_auto_start(bool(self.autostart_var.get()), persist=True)
            self._refresh_account_label()
            self._log(f"Saved web login for '{uname}'.")
            dialog.destroy()
            if start_after:
                self.start_server()

        btns = tk.Frame(pad, bg=PANEL)
        btns.pack(fill="x")
        ttk.Button(btns, text="Save", style="Primary.TButton", command=save).pack(side="right")
        ttk.Button(btns, text="Cancel", style="Secondary.TButton", command=dialog.destroy).pack(side="right", padx=(0, 8))

        dialog.update_idletasks()
        w = max(dialog.winfo_reqwidth() + 24, 380)
        h = dialog.winfo_reqheight() + 16
        dialog.geometry(f"{w}x{h}")
        dialog.minsize(w, h)
        p_entry.focus_set()

    def _open_users_dialog(self) -> None:
        if app_mod.get_config() is None:
            messagebox.showinfo("Setup Required", "Configure the Admin Login first.", parent=self.root)
            self._open_login_dialog()
            return

        dlg = tk.Toplevel(self.root)
        dlg.title("Manage Users & Permissions")
        dlg.configure(bg=PANEL)
        dlg.transient(self.root)
        dlg.grab_set()

        pad = tk.Frame(dlg, bg=PANEL, padx=18, pady=16)
        pad.pack(fill="both", expand=True)

        tk.Label(
            pad,
            text="Admin: full access (upload, create folder, rename, delete, download).\nNormal User: browse, preview, and download only.",
            bg=PANEL, fg=MUTED, font=("Segoe UI", 9), justify="left",
        ).pack(anchor="w", pady=(0, 8))

        listbox = tk.Listbox(
            pad, height=4, bg=BG, fg=TEXT, selectbackground=ACCENT_DARK,
            relief="flat", highlightbackground=LINE, highlightthickness=1, font=("Segoe UI", 10)
        )
        listbox.pack(fill="x", pady=(0, 6))

        u_var = tk.StringVar()
        role_var = tk.StringVar(value="Normal User (Download Only)")
        p_var = tk.StringVar()
        c_var = tk.StringVar()

        def refresh_list() -> None:
            listbox.delete(0, "end")
            for entry in app_mod.list_all_users():
                tag = "Admin - Primary" if entry["primary"] else ("Admin - Full Access" if entry["role"] == "admin" else "Normal User - Download Only")
                listbox.insert("end", f"{entry['username']}  [{tag}]")

        def on_select(_event: tk.Event) -> None:
            sel = listbox.curselection()
            if not sel:
                return
            accounts = app_mod.list_all_users()
            chosen = accounts[sel[0]]
            u_var.set(chosen["username"])
            role_var.set("Admin (Full Access)" if chosen["role"] == "admin" else "Normal User (Download Only)")

        listbox.bind("<<ListboxSelect>>", on_select)
        refresh_list()

        def remove_selected() -> None:
            sel = listbox.curselection()
            if not sel:
                return
            accounts = app_mod.list_all_users()
            chosen = accounts[sel[0]]
            if chosen["primary"]:
                messagebox.showinfo("Protected Account", "The primary Admin account cannot be removed.", parent=dlg)
                return
            target = chosen["username"]
            if not messagebox.askyesno("Remove User", f"Remove user '{target}'?", parent=dlg):
                return
            app_mod.remove_normal_user(target)
            refresh_list()
            self._refresh_account_label()
            self._log(f"Removed user '{target}'.")

        ttk.Button(pad, text="Remove Selected User", style="Danger.TButton", command=remove_selected).pack(anchor="e", pady=(0, 12))

        tk.Label(pad, text="Add / Update User", bg=PANEL, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(anchor="w", pady=(0, 6))

        tk.Label(pad, text="Username", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=u_var, bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1).pack(fill="x", pady=(2, 8), ipady=3)

        tk.Label(pad, text="User Type", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        role_row = tk.Frame(pad, bg=PANEL)
        role_row.pack(fill="x", pady=(2, 8))
        for label in ("Normal User (Download Only)", "Admin (Full Access)"):
            tk.Radiobutton(
                role_row,
                text=label,
                value=label,
                variable=role_var,
                bg=PANEL, fg=TEXT, activebackground=PANEL, activeforeground="#ffffff",
                selectcolor=BG, font=("Segoe UI", 9), cursor="hand2",
            ).pack(side="left", padx=(0, 12))

        tk.Label(pad, text="Password (min 10 chars)", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        tk.Entry(pad, textvariable=p_var, show="*", bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1).pack(fill="x", pady=(2, 8), ipady=3)

        tk.Label(pad, text="Confirm Password", bg=PANEL, fg=MUTED, font=("Segoe UI", 9)).pack(anchor="w")
        c_entry = tk.Entry(pad, textvariable=c_var, show="*", bg=BG, fg=TEXT, insertbackground=TEXT, relief="flat", highlightbackground=LINE, highlightthickness=1)
        c_entry.pack(fill="x", pady=(2, 12), ipady=3)

        def save_user() -> None:
            uname = u_var.get().strip()
            pw = p_var.get()
            selected_role = "admin" if role_var.get().startswith("Admin") else "user"
            if not uname:
                messagebox.showerror("Invalid Username", "Enter a username.", parent=dlg)
                return
            if len(pw) < 10:
                messagebox.showerror("Weak Password", "Use a password with at least 10 characters.", parent=dlg)
                return
            if pw != c_var.get():
                messagebox.showerror("Mismatch", "Passwords do not match.", parent=dlg)
                return
            try:
                app_mod.add_or_update_user(uname, pw, role=selected_role)
            except ValueError as exc:
                messagebox.showerror("Cannot Save User", str(exc), parent=dlg)
                return
            u_var.set("")
            p_var.set("")
            c_var.set("")
            refresh_list()
            self._refresh_account_label()
            role_label = "Admin" if selected_role == "admin" else "Normal User (Download Only)"
            self._log(f"Saved user '{uname}' as {role_label}.")

        c_entry.bind("<Return>", lambda _e: save_user())

        btns = tk.Frame(pad, bg=PANEL)
        btns.pack(side="bottom", fill="x", pady=(4, 0))
        ttk.Button(btns, text="Save User", style="Primary.TButton", command=save_user).pack(side="right")
        ttk.Button(btns, text="Close", style="Secondary.TButton", command=dlg.destroy).pack(side="right", padx=(0, 8))

        dlg.update_idletasks()
        w = max(dlg.winfo_reqwidth() + 24, 460)
        h = dlg.winfo_reqheight() + 16
        dlg.geometry(f"{w}x{h}")
        dlg.minsize(w, h)

    def _show_qr_dialog(self) -> None:
        port = self._running_port or app_mod.get_configured_port(5000)
        url = f"http://{app_mod.get_client_ip()}:{port}"

        qr = qrcode.QRCode(border=2, box_size=8)
        qr.add_data(url)
        qr.make(fit=True)
        qr_img = qr.make_image(fill_color="#0b1020", back_color="#ffffff").convert("RGB")
        self._qr_photo = ImageTk.PhotoImage(qr_img)

        dlg = tk.Toplevel(self.root)
        dlg.title("Connect from Phone / Tablet")
        dlg.resizable(False, False)
        dlg.configure(bg=PANEL)
        dlg.transient(self.root)

        wrap = tk.Frame(dlg, bg=PANEL, padx=22, pady=18)
        wrap.pack()
        tk.Label(wrap, text="Scan on your phone (same Wi-Fi / LAN)", bg=PANEL, fg=TEXT, font=("Segoe UI", 10, "bold")).pack(pady=(0, 10))
        tk.Label(wrap, image=self._qr_photo, bg="#ffffff", padx=8, pady=8).pack()
        tk.Label(wrap, text=url, bg=PANEL, fg=ACCENT, font=("Consolas", 11, "bold")).pack(pady=(10, 4))
        ttk.Button(wrap, text="Copy URL", style="Secondary.TButton", command=self._copy_url).pack(pady=(6, 0))

    def _allow_firewall_port(self) -> None:
        try:
            port = int(self.port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid Port", "Enter a valid TCP port between 1 and 65535.", parent=self.root)
            return

        if not messagebox.askyesno(
            "Windows Firewall Rule",
            f"Add an inbound Windows Defender Firewall rule allowing TCP port {port} on Private networks?\n\nWindows will prompt for Administrator permission.",
            parent=self.root,
        ):
            return

        rule_name = f"LAN Drive Explorer (Port {port})"
        args = (
            f'advfirewall firewall add rule name="{rule_name}" '
            f'dir=in action=allow protocol=TCP localport={port} profile=private'
        )
        try:
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "netsh", args, None, 0)
            if rc <= 32:
                self._log(f"Firewall prompt cancelled or failed (code {rc}).")
            else:
                self._log(f"Requested Windows Firewall rule '{rule_name}' on Private profile.")
        except OSError as exc:
            self._log(f"Could not launch firewall rule command: {exc}")

    def _load_tray_pil_image(self) -> Image.Image:
        fav = app_mod.BUNDLE_DIR / "static" / "favicon.png"
        if fav.is_file():
            with Image.open(fav) as im:
                return im.convert("RGBA")
        ico = app_mod.BUNDLE_DIR / "app.ico"
        if ico.is_file():
            with Image.open(ico) as im:
                return im.convert("RGBA")
        return Image.new("RGBA", (64, 64), (57, 121, 237, 255))

    def _minimize_to_tray(self) -> None:
        if self._tray_icon is not None:
            self.root.withdraw()
            return

        icon_image = self._load_tray_pil_image()
        menu = pystray.Menu(
            pystray.MenuItem("Show LAN Drive Explorer", lambda: self.root.after(0, self._restore_from_tray), default=True),
            pystray.MenuItem("Open in Browser", lambda: self.root.after(0, self._open_browser)),
            pystray.MenuItem("Quit", lambda: self.root.after(0, self._on_close)),
        )
        self._tray_icon = pystray.Icon("lan_drive_explorer", icon_image, "LAN Drive Explorer", menu)
        self.root.withdraw()
        self._tray_icon.run_detached()

    def _restore_from_tray(self) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def start_server(self) -> None:
        if self._server is not None:
            return
        if app_mod.get_config() is None:
            messagebox.showinfo("Setup Required", "Create a web login username and password first.", parent=self.root)
            self._open_login_dialog(start_after=True)
            return

        try:
            port = int(self.port_var.get().strip())
            if not (1 <= port <= 65535):
                raise ValueError
        except ValueError:
            messagebox.showerror("Invalid Port", "Enter a valid TCP port between 1 and 65535.", parent=self.root)
            return

        selected = self._selected_drive_letters()
        app_mod.set_allowed_drives(selected, persist=True)
        app_mod.set_configured_port(port)
        app_mod.set_read_only(bool(self.readonly_var.get()), persist=True)
        app_mod.set_auto_start(bool(self.autostart_var.get()), persist=True)

        try:
            server = app_mod.create_waitress_server(port)
        except OSError as exc:
            messagebox.showerror(
                "Could Not Start Server",
                f"Failed to listen on port {port}.\n\n{exc}",
                parent=self.root,
            )
            self._log(f"ERROR starting server on port {port}: {exc}")
            return

        self._server = server
        self._running_port = port
        self._server_thread = threading.Thread(target=server.run, daemon=True)
        self._server_thread.start()

        lan_ip = app_mod.get_client_ip()
        self.status_var.set(f"Running — http://{lan_ip}:{port}")
        self.status_badge.configure(fg=OK_GREEN)
        self.port_entry.configure(state="disabled")
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.open_btn.configure(state="normal")
        self.copy_btn.configure(state="normal")
        self.qr_btn.configure(state="normal")

        self._log(f"Waitress server started at http://{lan_ip}:{port} (local: http://127.0.0.1:{port})")
        self._log(f"Sharing drives: {', '.join(selected) if selected else 'None'} | Read-Only: {'ON' if app_mod.is_read_only() else 'OFF'}")
        if not selected:
            self._log("WARNING: No drives are permitted. Check at least one drive above to share files.")

    def stop_server(self) -> None:
        if self._server is None:
            return
        srv = self._server
        self._server = None
        self._running_port = None

        def shutdown_worker() -> None:
            try:
                srv.close()
            except OSError:
                pass
            self.root.after(0, self._on_server_stopped)

        self.stop_btn.configure(state="disabled")
        threading.Thread(target=shutdown_worker, daemon=True).start()

    def _on_server_stopped(self) -> None:
        self.status_var.set("Stopped")
        self.status_badge.configure(fg=MUTED)
        self.port_entry.configure(state="normal")
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        self.open_btn.configure(state="disabled")
        self.copy_btn.configure(state="disabled")
        self.qr_btn.configure(state="disabled")
        self._log("Server stopped.")

    def _open_browser(self) -> None:
        port = self._running_port or app_mod.get_configured_port(5000)
        webbrowser.open(f"http://127.0.0.1:{port}")

    def _copy_url(self) -> None:
        port = self._running_port or app_mod.get_configured_port(5000)
        url = f"http://{app_mod.get_client_ip()}:{port}"
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self._log(f"Copied LAN URL to clipboard: {url}")

    def _on_close(self) -> None:
        if self._tray_icon is not None:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        if self._server is not None:
            srv = self._server
            self._server = None
            try:
                srv.close()
            except OSError:
                pass
        app_mod._cleanup_orphaned_temp_zips()
        self.root.destroy()


def launch_gui(*, initial_port: Optional[int] = None) -> None:
    root = tk.Tk()
    LanDriveExplorerGUI(root, initial_port=initial_port)
    root.mainloop()


if __name__ == "__main__":
    launch_gui()
