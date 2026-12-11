"""Tkinter GUI application entry point for the Roblox Account & JoinGame Suite."""

import os
import sys
import queue
import threading
import tkinter as tk
from tkinter import ttk, filedialog, messagebox, scrolledtext

try:
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception as exc:
    sys.stderr.write(f"[warn] SetProcessDpiAwareness failed: {exc}\n")

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if _BASE_DIR not in sys.path:
    sys.path.insert(0, _BASE_DIR)

from paths_cfg import (
    PROXIES_FILE,
    ACC_FILE,
    OUT_JOIN_OK,
    OUT_JOIN_FAILED,
    OUT_JOIN_DEAD,
    OUT_REG_FULL,
    OUT_REG_UP,
    OUT_REG_COOKIES,
    COUNTRY_CHOICES,
    LABEL_TO_CODE,
    CODE_TO_LABEL,
    ensure_customer_files,
    save_customer_config,
)
from proxy_core import (
    fetch_proxy_api,
    load_customer_proxies,
    save_customer_proxies,
    resolve_customer_proxies,
    test_single_proxy,
)
from join_engine import (
    CustomerJoinEngine,
    collect_done_prune_keys,
    load_accounts,
    prune_done_from_acc,
    recycle_failed_into_acc,
)
from reg_engine import CustomerRegEngine


class _PreviewLicense:
    """UI-only session while the license client is being repaired."""

    features = "all"
    max_threads = 50
    watermark_id = ""

    @staticmethod
    def can_use(_feature):
        return True

    @staticmethod
    def expiry_text():
        return "Xem giao diện"

    @staticmethod
    def quota_text():
        return "Chức năng chạy đã tạm khóa"


def _open_text_modal(
    parent,
    title,
    subtitle,
    file_path,
    on_saved=None,
    extra_import_path=None,
    extra_import_label=None,
):
    win = tk.Toplevel(parent)
    win.title(title)
    win.geometry("800x520")
    win.configure(bg="#0f172a")
    win.transient(parent)
    win.grab_set()

    tk.Label(
        win,
        text=subtitle,
        fg="#94a3b8",
        bg="#0f172a",
        font=("Segoe UI", 9),
        wraplength=760,
        justify=tk.LEFT,
    ).pack(anchor=tk.W, padx=14, pady=(12, 6))

    txt = scrolledtext.ScrolledText(
        win,
        bg="#1e293b",
        fg="#f8fafc",
        insertbackground="#ffffff",
        font=("Consolas", 10),
        relief=tk.FLAT,
        padx=8,
        pady=8,
    )
    txt.pack(fill=tk.BOTH, expand=True, padx=14, pady=6)

    if os.path.exists(file_path):
        try:
            with open(file_path, "r", encoding="utf-8", errors="ignore") as f:
                txt.insert("1.0", f.read())
        except Exception as exc:
            sys.stderr.write(f"[warn] read {file_path} failed: {exc}\n")

    def _paste_clip():
        try:
            clip = parent.clipboard_get()
        except Exception as exc:
            sys.stderr.write(f"[warn] clipboard_get failed: {exc}\n")
            clip = ""
        if not clip or not str(clip).strip():
            messagebox.showwarning(
                "Clipboard trống",
                "Chưa có dữ liệu văn bản trong Clipboard để dán!",
                parent=win,
            )
            return
        cur = txt.get("1.0", tk.END)
        if cur.strip() and not cur.endswith("\n\n"):
            if not cur.endswith("\n"):
                txt.insert(tk.END, "\n")
        txt.insert(tk.END, str(clip).strip() + "\n")
        txt.see(tk.END)

    def _pick_file():
        fp = filedialog.askopenfilename(
            parent=win,
            title="Chọn file .txt",
            filetypes=[("Text files", "*.txt"), ("All files", "*.*")],
        )
        if not fp:
            return
        try:
            with open(fp, "r", encoding="utf-8", errors="ignore") as rf:
                data = rf.read().strip()
        except Exception as ex:
            messagebox.showerror("Lỗi đọc file", str(ex), parent=win)
            return
        if not data:
            messagebox.showinfo("Trống", "File nguồn hiện đang trống.", parent=win)
            return
        cur = txt.get("1.0", tk.END)
        if cur.strip() and not cur.endswith("\n"):
            txt.insert(tk.END, "\n")
        txt.insert(tk.END, data + "\n")
        txt.see(tk.END)

    def _import_extra():
        if not extra_import_path or not os.path.exists(extra_import_path):
            messagebox.showinfo(
                "Trống",
                "Chưa có tài khoản nào trong file nguồn.",
                parent=win,
            )
            return
        try:
            with open(extra_import_path, "r", encoding="utf-8", errors="ignore") as rf:
                data = rf.read().strip()
        except Exception as ex:
            messagebox.showerror("Lỗi đọc file", str(ex), parent=win)
            return
        if not data:
            messagebox.showinfo(
                "Trống",
                "Chưa có tài khoản nào trong file nguồn.",
                parent=win,
            )
            return
        cur = txt.get("1.0", tk.END)
        if cur.strip() and not cur.endswith("\n"):
            txt.insert(tk.END, "\n")
        txt.insert(tk.END, data + "\n")
        txt.see(tk.END)

    ctx = tk.Menu(win, tearoff=0, bg="#1e293b", fg="#f8fafc")
    ctx.add_command(label="Dán từ Clipboard", command=_paste_clip)
    ctx.add_command(
        label="Chọn tất cả",
        command=lambda: txt.tag_add(tk.SEL, "1.0", tk.END),
    )
    ctx.add_command(
        label="Xóa trắng",
        command=lambda: txt.delete("1.0", tk.END),
    )
    txt.bind("<Button-3>", lambda e: ctx.tk_popup(e.x_root, e.y_root))
    txt.focus_set()

    bar = tk.Frame(win, bg="#0f172a")
    bar.pack(fill=tk.X, padx=14, pady=(6, 12))

    def _save():
        content = txt.get("1.0", tk.END)
        lines = [
            ln.strip()
            for ln in content.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        try:
            with open(file_path, "w", encoding="utf-8") as wf:
                wf.write(content.strip() + ("\n" if content.strip() else ""))
        except Exception as ex:
            messagebox.showerror("Lỗi", str(ex), parent=win)
            return
        win.destroy()
        if on_saved:
            on_saved(len(lines))

    tk.Button(
        bar,
        text="Dán Clipboard",
        command=_paste_clip,
        bg="#0369a1",
        fg="#fff",
        relief=tk.FLAT,
        font=("Segoe UI", 9, "bold"),
        padx=10,
        pady=5,
    ).pack(side=tk.LEFT, padx=(0, 6))

    tk.Button(
        bar,
        text="Chọn file .txt",
        command=_pick_file,
        bg="#334155",
        fg="#fff",
        relief=tk.FLAT,
        font=("Segoe UI", 9, "bold"),
        padx=10,
        pady=5,
    ).pack(side=tk.LEFT, padx=(0, 6))

    if extra_import_path and extra_import_label:
        tk.Button(
            bar,
            text=extra_import_label,
            command=_import_extra,
            bg="#7c3aed",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT, padx=(0, 6))

    tk.Button(
        bar,
        text="Xóa hết",
        command=lambda: txt.delete("1.0", tk.END),
        bg="#7f1d1d",
        fg="#fff",
        relief=tk.FLAT,
        font=("Segoe UI", 9, "bold"),
        padx=10,
        pady=5,
    ).pack(side=tk.LEFT)

    tk.Button(
        bar,
        text="Hủy",
        command=win.destroy,
        bg="#475569",
        fg="#fff",
        relief=tk.FLAT,
        font=("Segoe UI", 9, "bold"),
        padx=10,
        pady=5,
    ).pack(side=tk.RIGHT, padx=(8, 0))

    tk.Button(
        bar,
        text="Lưu danh sách",
        command=_save,
        bg="#16a34a",
        fg="#fff",
        relief=tk.FLAT,
        font=("Segoe UI", 9, "bold"),
        padx=16,
        pady=5,
    ).pack(side=tk.RIGHT)


def _open_file_in_notepad(path):
    try:
        if not os.path.exists(path):
            with open(path, "w", encoding="utf-8") as f:
                f.write("")
        os.startfile(path)
    except Exception as e:
        messagebox.showinfo("Đường dẫn file", f"{path}\n({e})")


class CustomerApp:
    def __init__(self, saved_key=None):
        self.cfg = ensure_customer_files()
        self.preview_mode = os.environ.get("SOLVEROBLOX_LICENSE_MODE") != "1"
        self.root = tk.Tk()
        self.root.title("Roblox Account & JoinGame Suite — by Danhvng | SĐT: 0868036712")
        self.root.geometry("1120x710")
        self.root.minsize(980, 610)
        self.root.configure(bg="#0b1120")

        self.ui_queue = queue.Queue()
        self.active_join = None
        self.active_reg = None

        if self.preview_mode:
            self.lic = _PreviewLicense()
        else:
            from license_client import LicenseClient

            self.lic = LicenseClient(
                on_revoked_cb=lambda msg: self.ui_queue.put(("revoked", msg))
            )
        self._style_ui()

        self.container = tk.Frame(self.root, bg="#0b1120")
        self.container.pack(fill=tk.BOTH, expand=True)

        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(100, self._poll_queue)

        if self.preview_mode:
            self._build_main_screen()
        else:
            self._build_gate_screen()
            k = saved_key or self.lic.load_saved_key()
            if k:
                self.key_var.set(k)
                self._trigger_activate()

    def _style_ui(self):
        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TNotebook", background="#0b1120", borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background="#1e293b",
            foreground="#94a3b8",
            padding=[16, 8],
            font=("Segoe UI", 10, "bold"),
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", "#0284c7")],
            foreground=[("selected", "#ffffff")],
        )
        style.configure(
            "Dark.Treeview",
            background="#111827",
            foreground="#f8fafc",
            fieldbackground="#111827",
            rowheight=26,
            font=("Segoe UI", 9),
            borderwidth=0,
        )
        style.configure(
            "Dark.Treeview.Heading",
            background="#1e293b",
            foreground="#38bdf8",
            font=("Segoe UI", 9, "bold"),
            relief="flat",
        )

    def _clear_container(self):
        for w in self.container.winfo_children():
            w.destroy()

    def _build_gate_screen(self, err_msg=""):
        self._clear_container()
        box = tk.Frame(
            self.container,
            bg="#111827",
            bd=0,
            highlightthickness=1,
            highlightbackground="#334155",
            padx=32,
            pady=28,
        )
        box.place(relx=0.5, rely=0.47, anchor=tk.CENTER)

        tk.Label(
            box,
            text="KÍCH HOẠT BẢN QUYỀN",
            font=("Segoe UI", 15, "bold"),
            fg="#38bdf8",
            bg="#111827",
        ).pack(pady=(0, 6))

        tk.Label(
            box,
            text="Nhập Key bản quyền để mở khóa công cụ",
            font=("Segoe UI", 9),
            fg="#94a3b8",
            bg="#111827",
        ).pack(pady=(0, 14))

        self.key_var = tk.StringVar()
        ent = tk.Entry(
            box,
            textvariable=self.key_var,
            width=34,
            font=("Consolas", 12, "bold"),
            bg="#1e293b",
            fg="#ffffff",
            insertbackground="#ffffff",
            relief=tk.FLAT,
            justify=tk.CENTER,
        )
        ent.pack(ipady=7, pady=(0, 10))
        ent.bind("<Return>", lambda _e: self._trigger_activate())
        ent.focus_set()

        self.lbl_gate_status = tk.Label(
            box,
            text=err_msg,
            font=("Segoe UI", 9),
            fg="#f87171",
            bg="#111827",
            wraplength=340,
        )
        self.lbl_gate_status.pack(pady=(0, 10))

        self.btn_act = tk.Button(
            box,
            text="MỞ KHÓA",
            command=self._trigger_activate,
            bg="#0284c7",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 10, "bold"),
            width=24,
            pady=7,
            cursor="hand2",
        )
        self.btn_act.pack()

        tk.Label(
            box,
            text="Bản quyền by Danhvng  •  Liên hệ mua Key / Hỗ trợ: 0868036712",
            font=("Segoe UI", 9, "bold"),
            fg="#facc15",
            bg="#111827",
        ).pack(pady=(12, 0))

        tk.Label(
            box,
            text=f"Mã máy: {self.lic.hwid[:16].upper()}",
            font=("Consolas", 8),
            fg="#64748b",
            bg="#111827",
        ).pack(pady=(6, 0))

    def _trigger_activate(self):
        k = self.key_var.get().strip()
        if not k:
            self.lbl_gate_status.config(
                text="Vui lòng nhập Key bản quyền",
                fg="#f87171",
            )
            return
        self.btn_act.config(state=tk.DISABLED, text="Đang kiểm tra...")
        self.lbl_gate_status.config(
            text="Đang xác thực với máy chủ...",
            fg="#38bdf8",
        )

        def _bg():
            ok, msg = self.lic.activate(k)
            self.ui_queue.put(("auth_done", (ok, msg)))

        threading.Thread(target=_bg, daemon=True).start()

    def _build_main_screen(self):
        self._clear_container()

        hdr = tk.Frame(self.container, bg="#111827", padx=16, pady=10)
        hdr.pack(fill=tk.X)

        tk.Label(
            hdr,
            text="ROBLOX TOOL SUITE",
            font=("Segoe UI", 12, "bold"),
            fg="#38bdf8",
            bg="#111827",
        ).pack(side=tk.LEFT)

        tk.Label(
            hdr,
            text="  by Danhvng  |  SĐT/Zalo: 0868036712",
            font=("Segoe UI", 9, "bold"),
            fg="#facc15",
            bg="#111827",
        ).pack(side=tk.LEFT, padx=(6, 0))

        feat_txt = ""
        if self.lic.features == "all" or (
            isinstance(self.lic.features, (list, tuple, set))
            and "joingame" in self.lic.features
            and "reg" in self.lic.features
        ):
            feat_txt = "Reg + JoinGame"
        elif self.lic.can_use("joingame"):
            feat_txt = "JoinGame"
        elif self.lic.can_use("reg"):
            feat_txt = "Reg Account"

        self.lbl_lic = tk.Label(
            hdr,
            text=self._lic_badge_text(feat_txt),
            font=("Consolas", 9),
            fg="#4ade80",
            bg="#111827",
        )
        self.lbl_lic.pack(side=tk.LEFT, padx=(10, 0))

        if not self.preview_mode:
            tk.Button(
                hdr,
                text="Đổi Key",
                command=self._logout_key,
                bg="#334155",
                fg="#e2e8f0",
                relief=tk.FLAT,
                font=("Segoe UI", 8, "bold"),
                padx=10,
                pady=3,
                cursor="hand2",
            ).pack(side=tk.RIGHT)

        tk.Button(
            hdr,
            text="Tải lại giao diện",
            command=self._reload_ui,
            bg="#0284c7",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 6))

        tk.Button(
            hdr,
            text="Hướng dẫn dùng",
            command=self._show_guide,
            bg="#1e293b",
            fg="#38bdf8",
            relief=tk.FLAT,
            font=("Segoe UI", 8, "bold"),
            padx=10,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(0, 6))

        top = tk.Frame(self.container, bg="#1e293b", padx=14, pady=9)
        top.pack(fill=tk.X, padx=12, pady=(10, 6))

        self.btn_proxy = tk.Button(
            top,
            text="Thêm / Cài Đặt Proxy (0)",
            command=self._open_proxy_manager,
            bg="#0284c7",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=4,
            cursor="hand2",
        )
        self.btn_proxy.pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            top,
            text="Mở file proxies.txt",
            command=lambda: _open_file_in_notepad(PROXIES_FILE),
            bg="#334155",
            fg="#e2e8f0",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(
            top,
            text="Quốc gia Proxy:",
            fg="#e2e8f0",
            bg="#1e293b",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))

        cc = self.cfg.get("proxy_country", "ALL")
        self.country_var = tk.StringVar(value=CODE_TO_LABEL.get(cc, COUNTRY_CHOICES[0]))
        cbo = ttk.Combobox(
            top,
            textvariable=self.country_var,
            values=COUNTRY_CHOICES,
            width=22,
            state="readonly",
            font=("Segoe UI", 9),
        )
        cbo.pack(side=tk.LEFT, padx=(0, 12))

        tk.Label(
            top,
            text="Proxy lấy từ: proxies.txt hoặc Link API (Chạy ẩn hoàn toàn)",
            fg="#94a3b8",
            bg="#1e293b",
            font=("Segoe UI", 8),
        ).pack(side=tk.RIGHT)

        nb = ttk.Notebook(self.container)
        nb.pack(fill=tk.BOTH, expand=True, padx=12, pady=(2, 12))

        if self.lic.can_use("joingame"):
            tab_j = tk.Frame(nb, bg="#0b1120")
            nb.add(tab_j, text="  Join Game  ")
            self._build_join_tab(tab_j)

        if self.lic.can_use("reg"):
            tab_r = tk.Frame(nb, bg="#0b1120")
            nb.add(tab_r, text="  Reg Account  ")
            self._build_reg_tab(tab_r)

        self._refresh_proxy_btn()

    def _lic_badge_text(self, feat_txt):
        if self.preview_mode:
            return "XEM GIAO DIỆN | JoinGame và Reg tạm khóa"
        wm = f"ID: {self.lic.watermark_id}  |  " if self.lic.watermark_id else ""
        return (
            f"[{feat_txt}]  {wm}{self.lic.expiry_text()}  |  "
            f"Max {self.lic.max_threads}T  |  {self.lic.quota_text()}"
        )

    def _show_guide(self):
        win = tk.Toplevel(self.root)
        win.title("Hướng Dẫn Sử Dụng Nhanh")
        win.geometry("680x440")
        win.configure(bg="#0f172a")
        win.transient(self.root)
        win.grab_set()

        txt = scrolledtext.ScrolledText(
            win,
            bg="#1e293b",
            fg="#f8fafc",
            font=("Segoe UI", 10),
            relief=tk.FLAT,
            padx=14,
            pady=12,
            wrap=tk.WORD,
        )
        txt.pack(fill=tk.BOTH, expand=True, padx=14, pady=14)
        txt.insert(
            "1.0",
            "1. CHỖ THÊM PROXY:\n"
            "   - Cách 1: Bấm nút [Thêm / Cài Đặt Proxy] ở góc trên bên trái để dán thẳng danh sách Proxy hoặc điền Link API Proxy rồi bấm Lưu.\n"
            f"   - Cách 2: Mở trực tiếp file proxies.txt trong thư mục tool ({PROXIES_FILE}) và dán mỗi Proxy 1 dòng.\n"
            "   - Định dạng hỗ trợ MỌI NHÀ MẠNG: ip:port | ip:port:user:pass | user:pass:ip:port | http/socks5://user:pass@ip:port | chuỗi xoay {session}/{country} | hoặc dán thẳng Link API Proxy (TMProxy, Tinsoft, KiotProxy, WWProxy, Webshare...) vào proxies.txt hay ô Link API (tự động xoay mỗi 45s).\n\n"
            "2. CHỨC NĂNG JOIN GAME:\n"
            "   - Bấm [Nhập / Dán Acc] hoặc mở trực tiếp acc.txt để bỏ cookie hoặc tk:mk:cookie (mỗi acc 1 dòng).\n"
            "   - Chỉnh Place ID, Số luồng (tối đa theo Key), Max Browser PX (máy yếu đặt 6-10, máy khỏe đặt 16-24), Thử lại và Timeout.\n"
            "   - Kết quả tách thành 3 file cạnh file chạy:\n"
            "     + Thành công: joined_ok.txt (nút Mở OK)\n"
            "     + Acc chết/khóa: accounts_dead.txt (nút Mở Dead)\n"
            "     + Acc lỗi tạm: accounts_failed.txt (nút Mở Lỗi — tự bỏ lại chạy tiếp nếu bật 'Tự chạy lại acc lỗi')\n\n"
            "3. CHỨC NĂNG REG ACCOUNT:\n"
            "   - Chọn Số lượng Reg, Số luồng, Max Browser PX, Tiền tố tên và Mật khẩu -> bấm BẮT ĐẦU REG.\n"
            "   - Kết quả tự lưu ra accounts_full.txt (tk:mk:cookie), accounts_user_pass.txt, cookies_only.txt.\n\n"
            "4. CHẾ ĐỘ CHẠY ẨN:\n"
            "   - Toàn bộ trình duyệt xử lý chạy ẩn hoàn toàn để nhẹ máy và tăng tốc.\n\n"
            "5. BẢN QUYỀN & HỖ TRỢ:\n"
            "   - Tool by Danhvng | Liên hệ mua Key / Gia hạn / Reset HWID: 0868036712 (SĐT/Zalo).",
        )
        txt.config(state=tk.DISABLED)

    def _reload_ui(self):
        self.cfg = ensure_customer_files()
        if self.active_join or self.active_reg:
            self._refresh_proxy_btn()
            if hasattr(self, "btn_j_acc") and self.btn_j_acc.winfo_exists():
                self._refresh_join_acc_cnt()
            messagebox.showinfo(
                "Đã tải lại",
                "Đã cập nhật lại danh sách Proxy và Acc (đang có tiến trình chạy nên giữ nguyên tab hiện tại).",
            )
            return

        self._build_main_screen()
        acc_cnt = len(load_accounts(skip_done=bool(self.cfg.get("prune_acc", True))))
        prx_cnt = len(load_customer_proxies())
        if hasattr(self, "lbl_j_stats") and self.lbl_j_stats.winfo_exists():
            self.lbl_j_stats.config(
                text=f"Đã tải lại: {acc_cnt} acc | {prx_cnt} proxy sẵn sàng",
                fg="#38bdf8",
            )
        if hasattr(self, "lbl_r_stats") and self.lbl_r_stats.winfo_exists():
            self.lbl_r_stats.config(
                text=f"Đã tải lại: {prx_cnt} proxy sẵn sàng",
                fg="#38bdf8",
            )

    def _sync_shared_cfg(self):
        if hasattr(self, "country_var"):
            self.cfg["proxy_country"] = LABEL_TO_CODE.get(self.country_var.get(), "ALL")
        save_customer_config(self.cfg)

    def _refresh_proxy_btn(self):
        cnt = len(load_customer_proxies())
        has_api = bool(self.cfg.get("proxy_api_url", "").strip())
        lbl = f"Thêm / Cài Đặt Proxy ({cnt}{' + API' if has_api else ''})"
        self.btn_proxy.config(text=lbl)

    def _open_proxy_manager(self):
        win = tk.Toplevel(self.root)
        win.title("Thêm & Cài Đặt Proxy")
        win.geometry("760x540")
        win.configure(bg="#0f172a")
        win.transient(self.root)
        win.grab_set()

        tk.Label(
            win,
            text=(
                f"File Proxy: {PROXIES_FILE}\n"
                "Dán MỌI loại Proxy hoặc Link API xoay mỗi dòng 1 cái "
                "(hỗ trợ ip:port, host:port:user:pass, user:pass:host:port, "
                "socks5://..., chuỗi có {session}/{country}, hoặc Link API xoay tự làm mới mỗi 45s):"
            ),
            fg="#cbd5e1",
            bg="#0f172a",
            font=("Segoe UI", 9),
            justify=tk.LEFT,
            wraplength=720,
        ).pack(anchor=tk.W, padx=14, pady=(12, 6))

        txt = scrolledtext.ScrolledText(
            win,
            bg="#1e293b",
            fg="#f8fafc",
            insertbackground="#ffffff",
            font=("Consolas", 10),
            relief=tk.FLAT,
            height=14,
            padx=8,
            pady=8,
        )
        txt.pack(fill=tk.BOTH, expand=True, padx=14, pady=(0, 10))
        if os.path.exists(PROXIES_FILE):
            try:
                with open(PROXIES_FILE, "r", encoding="utf-8", errors="ignore") as f:
                    txt.insert("1.0", f.read())
            except Exception as exc:
                sys.stderr.write(f"[warn] read {PROXIES_FILE} failed: {exc}\n")

        api_row = tk.Frame(win, bg="#0f172a")
        api_row.pack(fill=tk.X, padx=14, pady=(0, 8))

        tk.Label(
            api_row,
            text="Link API Proxy (tùy chọn, cách dấu , nếu nhiều):",
            fg="#e2e8f0",
            bg="#0f172a",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 8))

        api_var = tk.StringVar(value=self.cfg.get("proxy_api_url", ""))
        tk.Entry(
            api_row,
            textvariable=api_var,
            bg="#1e293b",
            fg="#38bdf8",
            insertbackground="#ffffff",
            relief=tk.FLAT,
            font=("Consolas", 9),
        ).pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=4)

        lbl_chk = tk.Label(
            win,
            text="",
            fg="#38bdf8",
            bg="#0f172a",
            font=("Segoe UI", 9),
        )
        lbl_chk.pack(anchor=tk.W, padx=14, pady=(2, 4))

        bar = tk.Frame(win, bg="#0f172a")
        bar.pack(fill=tk.X, padx=14, pady=(4, 12))

        def _test_one():
            lines = [
                ln.strip()
                for ln in txt.get("1.0", tk.END).splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]
            target_p = lines[0] if lines else ""
            if not target_p and api_var.get().strip():
                fetched = fetch_proxy_api(api_var.get().strip().split(",")[0].strip())
                if fetched:
                    target_p = fetched[0]
            if not target_p:
                lbl_chk.config(text="Chưa có proxy để kiểm tra!", fg="#f87171")
                return
            cc = LABEL_TO_CODE.get(self.country_var.get(), "ALL")
            lbl_chk.config(text="Đang kiểm tra proxy đầu tiên...", fg="#38bdf8")

            def _bg_chk():
                ok, msg = test_single_proxy(target_p, country_code=cc)
                win.after(
                    0,
                    lambda: lbl_chk.config(
                        text=f"Kết quả test: {msg}",
                        fg="#4ade80" if ok else "#f87171",
                    ),
                )

            threading.Thread(target=_bg_chk, daemon=True).start()

        def _save():
            save_customer_proxies(txt.get("1.0", tk.END))
            self.cfg["proxy_api_url"] = api_var.get().strip()
            save_customer_config(self.cfg)
            self._refresh_proxy_btn()
            win.destroy()

        tk.Button(
            bar,
            text="Kiểm tra Proxy",
            command=_test_one,
            bg="#334155",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.LEFT)

        tk.Button(
            bar,
            text="Lưu Proxy",
            command=_save,
            bg="#16a34a",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=16,
            pady=5,
        ).pack(side=tk.RIGHT)

        tk.Button(
            bar,
            text="Hủy",
            command=win.destroy,
            bg="#475569",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=5,
        ).pack(side=tk.RIGHT, padx=(0, 8))

    def _build_join_tab(self, parent):
        ctrl = tk.Frame(parent, bg="#111827", padx=12, pady=10)
        ctrl.pack(fill=tk.X, pady=(8, 6))

        r1 = tk.Frame(ctrl, bg="#111827")
        r1.pack(fill=tk.X)

        self.j_place_var = tk.StringVar(value=str(self.cfg.get("join_place_id", 606431901)))
        self.j_job_var = tk.StringVar(value=str(self.cfg.get("join_job_id", "")))
        default_jth = min(int(self.cfg.get("join_threads", 25)), self.lic.max_threads)
        self.j_th_var = tk.StringVar(value=str(default_jth))
        self.j_px_var = tk.StringVar(value=str(self.cfg.get("join_max_px", 12)))
        self.j_ret_var = tk.StringVar(value=str(self.cfg.get("join_retries", 6)))
        self.j_to_var = tk.StringVar(value=str(self.cfg.get("join_timeout", 15)))

        for lbl, var, w in [
            ("Place ID:", self.j_place_var, 13),
            ("Job ID:", self.j_job_var, 18),
            (f"Số luồng (1-{self.lic.max_threads}):", self.j_th_var, 5),
            ("Max Browser PX:", self.j_px_var, 5),
            ("Thử lại:", self.j_ret_var, 4),
            ("Timeout(s):", self.j_to_var, 4),
        ]:
            tk.Label(
                r1,
                text=lbl,
                fg="#cbd5e1",
                bg="#111827",
                font=("Segoe UI", 9, "bold"),
            ).pack(side=tk.LEFT, padx=(0, 4))
            tk.Entry(
                r1,
                textvariable=var,
                width=w,
                bg="#1e293b",
                fg="#ffffff",
                insertbackground="#ffffff",
                relief=tk.FLAT,
                font=("Consolas", 10, "bold"),
            ).pack(side=tk.LEFT, padx=(0, 10), ipady=4)

        r2 = tk.Frame(ctrl, bg="#111827")
        r2.pack(fill=tk.X, pady=(10, 0))

        self.btn_j_acc = tk.Button(
            r2,
            text="Nhập / Dán Acc (0)",
            command=self._edit_join_accs,
            bg="#0284c7",
            fg="#ffffff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=12,
            pady=4,
            cursor="hand2",
        )
        self.btn_j_acc.pack(side=tk.LEFT, padx=(0, 8))

        tk.Button(
            r2,
            text="Mở acc.txt",
            command=lambda: _open_file_in_notepad(ACC_FILE),
            bg="#334155",
            fg="#e2e8f0",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.LEFT, padx=(0, 14))

        self.j_recycle_var = tk.BooleanVar(
            value=bool(self.cfg.get("auto_recycle_failed", True))
        )
        tk.Checkbutton(
            r2,
            text="Tự chạy lại acc lỗi khi bấm Bắt đầu",
            variable=self.j_recycle_var,
            bg="#111827",
            fg="#e2e8f0",
            selectcolor="#1e293b",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 12))

        self.j_prune_var = tk.BooleanVar(
            value=bool(self.cfg.get("prune_acc", True))
        )
        tk.Checkbutton(
            r2,
            text="Tự lọc acc đã OK/Dead",
            variable=self.j_prune_var,
            command=lambda: (
                self.cfg.__setitem__("prune_acc", bool(self.j_prune_var.get())),
                save_customer_config(self.cfg),
                self._refresh_join_acc_cnt(),
            ),
            bg="#111827",
            fg="#e2e8f0",
            selectcolor="#1e293b",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 10))

        tk.Button(
            r2,
            text="Tải lại Acc",
            command=self._refresh_join_acc_cnt,
            bg="#334155",
            fg="#e2e8f0",
            relief=tk.FLAT,
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=3,
            cursor="hand2",
        ).pack(side=tk.LEFT)

        bar = tk.Frame(parent, bg="#0b1120", pady=4)
        bar.pack(fill=tk.X)

        self.lbl_j_stats = tk.Label(
            bar,
            text="Sẵn sàng...",
            fg="#94a3b8",
            bg="#0b1120",
            font=("Consolas", 10, "bold"),
        )
        self.lbl_j_stats.pack(side=tk.LEFT)

        tk.Button(
            bar,
            text="Mở Lỗi",
            command=lambda: _open_file_in_notepad(OUT_JOIN_FAILED),
            bg="#b45309",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        tk.Button(
            bar,
            text="Mở Dead",
            command=lambda: _open_file_in_notepad(OUT_JOIN_DEAD),
            bg="#7f1d1d",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        tk.Button(
            bar,
            text="Mở OK",
            command=lambda: _open_file_in_notepad(OUT_JOIN_OK),
            bg="#334155",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        self.btn_j_stop = tk.Button(
            bar,
            text="DỪNG",
            command=self._stop_join,
            state=tk.DISABLED,
            bg="#dc2626",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self.btn_j_stop.pack(side=tk.RIGHT, padx=(8, 0))

        self.btn_j_start = tk.Button(
            bar,
            text="BẮT ĐẦU JOIN",
            command=self._start_join,
            bg="#16a34a",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=16,
            pady=5,
            cursor="hand2",
        )
        self.btn_j_start.pack(side=tk.RIGHT)
        if self.preview_mode:
            self.btn_j_start.config(state=tk.DISABLED)

        cols = ("wid", "user", "status", "detail")
        self.j_tree = ttk.Treeview(
            parent,
            columns=cols,
            show="headings",
            style="Dark.Treeview",
            height=16,
        )
        for c, h, w in [
            ("wid", "Luồng", 70),
            ("user", "Tài khoản", 190),
            ("status", "Trạng thái", 180),
            ("detail", "Chi tiết", 560),
        ]:
            self.j_tree.heading(c, text=h)
            self.j_tree.column(c, width=w, anchor=tk.W)
        self.j_tree.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

        self._refresh_join_acc_cnt()

    def _refresh_join_acc_cnt(self, saved_raw_cnt=None):
        do_prune = bool(self.cfg.get("prune_acc", True))
        raw_accs = load_accounts(skip_done=False)

        if saved_raw_cnt is not None:
            if do_prune and raw_accs:
                rm_u, rm_c, rm_r = collect_done_prune_keys()
                kept_est = 0
                for u, _p, c, raw in raw_accs:
                    is_done = (
                        (u and u.lower() in rm_u)
                        or (c and c in rm_c)
                        or (raw and raw in rm_r)
                    )
                    if not is_done:
                        kept_est += 1
                if kept_est == 0:
                    re_run = messagebox.askyesno(
                        "Acc đã từng chạy trước đó",
                        f"Bạn vừa nhập {len(raw_accs)} acc nhưng tất cả đều đã có trong danh sách OK/Dead cũ.\n\n"
                        "Bấm [Yes] để TẮT tự lọc và giữ lại toàn bộ acc vừa nhập để chạy lại!",
                    )
                    if re_run:
                        do_prune = False
                        self.j_prune_var.set(False)
                        self.cfg["prune_acc"] = False
                        save_customer_config(self.cfg)
            if do_prune:
                prune_done_from_acc()
            elif saved_raw_cnt > 0 and not raw_accs:
                messagebox.showwarning(
                    "Sai định dạng acc",
                    f"Bạn vừa lưu {saved_raw_cnt} dòng nhưng không nhận diện được acc hợp lệ.\n"
                    "Định dạng chuẩn: cookie | tk:mk:cookie | tk|mk|cookie | tk:mk (mỗi acc 1 dòng).",
                )

        cnt = len(load_accounts(skip_done=do_prune))
        self.btn_j_acc.config(text=f"Nhập / Dán Acc ({cnt})")

    def _edit_join_accs(self):
        _open_text_modal(
            self.root,
            "Danh Sách Tài Khoản (acc.txt)",
            f"File: {ACC_FILE}\nDán cookie, tk:mk:cookie hoặc tk:mk (mỗi acc 1 dòng). Hỗ trợ nút Dán Clipboard / Chọn file .txt bên dưới:",
            ACC_FILE,
            on_saved=lambda raw_cnt: self._refresh_join_acc_cnt(saved_raw_cnt=raw_cnt),
            extra_import_path=OUT_REG_FULL,
            extra_import_label="Nạp acc vừa Reg",
        )

    def _start_join(self):
        if self.preview_mode:
            messagebox.showinfo("Chế độ xem", "JoinGame tạm khóa khi xem giao diện.")
            return
        if self.active_join or self.active_reg:
            messagebox.showwarning(
                "Đang chạy",
                "Vui lòng dừng tiến trình hiện tại trước.",
            )
            return

        self._sync_shared_cfg()
        try:
            self.cfg["join_place_id"] = int(self.j_place_var.get().strip())
            self.cfg["join_job_id"] = self.j_job_var.get().strip()
            self.cfg["join_threads"] = max(
                1, min(int(self.j_th_var.get().strip()), self.lic.max_threads)
            )
            self.cfg["join_max_px"] = max(
                1, min(int(self.j_px_var.get().strip()), 50)
            )
            self.cfg["join_retries"] = max(
                0, min(int(self.j_ret_var.get().strip()), 20)
            )
            self.cfg["join_timeout"] = max(
                5, min(int(self.j_to_var.get().strip()), 60)
            )
            self.cfg["auto_recycle_failed"] = bool(self.j_recycle_var.get())
            save_customer_config(self.cfg)
        except Exception:
            messagebox.showerror(
                "Lỗi nhập liệu",
                "Place ID, Số luồng, Max Browser, Thử lại và Timeout phải là số hợp lệ.",
            )
            return

        proxies = resolve_customer_proxies(self.cfg)
        if not proxies:
            messagebox.showwarning(
                "Thiếu Proxy",
                "Chưa có Proxy nào! Hãy bấm [Thêm / Cài Đặt Proxy] ở thanh trên để dán Proxy hoặc mở file proxies.txt.",
            )
            return

        if self.cfg.get("auto_recycle_failed", True):
            recycle_failed_into_acc()

        if self.cfg.get("prune_acc", True):
            raw_before = load_accounts(skip_done=False)
            if raw_before:
                rm_u, rm_c, rm_r = collect_done_prune_keys()
                kept_est = 0
                for u, _p, c, raw in raw_before:
                    is_done = (
                        (u and u.lower() in rm_u)
                        or (c and c in rm_c)
                        or (raw and raw in rm_r)
                    )
                    if not is_done:
                        kept_est += 1
                if kept_est == 0:
                    re_run = messagebox.askyesno(
                        "Acc đã có trong OK/Dead cũ",
                        f"File acc.txt đang có {len(raw_before)} acc nhưng đã có trong kết quả OK/Dead trước đó.\n"
                        "Bấm [Yes] để chạy lại toàn bộ các acc này ngay?",
                    )
                    if re_run:
                        self.j_prune_var.set(False)
                        self.cfg["prune_acc"] = False
                        save_customer_config(self.cfg)
                    else:
                        prune_done_from_acc()
                else:
                    prune_done_from_acc()

        accs = load_accounts(skip_done=bool(self.cfg.get("prune_acc", True)))
        if not accs:
            messagebox.showwarning(
                "Chưa có tài khoản",
                "Chưa có tài khoản mới trong acc.txt. Bấm [Nhập / Dán Acc] để thêm.",
            )
            return

        for r in self.j_tree.get_children():
            self.j_tree.delete(r)

        self.btn_j_start.config(state=tk.DISABLED)
        self.btn_j_stop.config(state=tk.NORMAL)
        self.lbl_j_stats.config(
            text=f"Đang chạy: 0/{len(accs)} | OK: 0 | Dead: 0 | Lỗi: 0",
            fg="#38bdf8",
        )

        cbs = {
            "on_status": lambda p: self.ui_queue.put(("j_status", p)),
            "on_idle": lambda p: self.ui_queue.put(("j_idle", p)),
            "on_done": lambda p: self.ui_queue.put(("j_done", p)),
            "on_finished": lambda _: self.ui_queue.put(("j_finished", None)),
        }
        eng = CustomerJoinEngine(self.cfg, accs, proxies, self.lic, cbs)
        self.active_join = eng
        threading.Thread(target=eng.start_batch, daemon=True).start()

    def _stop_join(self):
        if self.active_join:
            self.active_join.stop()
            self.btn_j_stop.config(state=tk.DISABLED)

    def _build_reg_tab(self, parent):
        ctrl = tk.Frame(parent, bg="#111827", padx=12, pady=10)
        ctrl.pack(fill=tk.X, pady=(8, 6))

        r1 = tk.Frame(ctrl, bg="#111827")
        r1.pack(fill=tk.X)

        self.r_target_var = tk.StringVar(value=str(self.cfg.get("reg_target", 50)))
        default_rth = min(int(self.cfg.get("reg_threads", 25)), self.lic.max_threads)
        self.r_th_var = tk.StringVar(value=str(default_rth))
        self.r_px_var = tk.StringVar(value=str(self.cfg.get("reg_max_px", 12)))
        self.r_pfx_var = tk.StringVar(value=str(self.cfg.get("reg_username_prefix", "")))
        self.r_pmode_var = tk.StringVar(value=str(self.cfg.get("reg_password_mode", "natural")))
        self.r_pcust_var = tk.StringVar(value=str(self.cfg.get("reg_custom_password", "")))

        for lbl, var, w in [
            ("Số lượng Reg:", self.r_target_var, 7),
            (f"Số luồng (1-{self.lic.max_threads}):", self.r_th_var, 5),
            ("Max Browser PX:", self.r_px_var, 5),
            ("Tiền tố Tên (tùy chọn):", self.r_pfx_var, 15),
        ]:
            tk.Label(
                r1,
                text=lbl,
                fg="#cbd5e1",
                bg="#111827",
                font=("Segoe UI", 9, "bold"),
            ).pack(side=tk.LEFT, padx=(0, 4))
            tk.Entry(
                r1,
                textvariable=var,
                width=w,
                bg="#1e293b",
                fg="#ffffff",
                insertbackground="#ffffff",
                relief=tk.FLAT,
                font=("Consolas", 10, "bold"),
            ).pack(side=tk.LEFT, padx=(0, 10), ipady=4)

        r2 = tk.Frame(ctrl, bg="#111827")
        r2.pack(fill=tk.X, pady=(10, 0))

        tk.Label(
            r2,
            text="Mật khẩu:",
            fg="#e2e8f0",
            bg="#111827",
            font=("Segoe UI", 9, "bold"),
        ).pack(side=tk.LEFT, padx=(0, 6))

        tk.Radiobutton(
            r2,
            text="Ngẫu nhiên",
            variable=self.r_pmode_var,
            value="natural",
            bg="#111827",
            fg="#e2e8f0",
            selectcolor="#1e293b",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 8))

        tk.Radiobutton(
            r2,
            text="Tự đặt:",
            variable=self.r_pmode_var,
            value="custom",
            bg="#111827",
            fg="#e2e8f0",
            selectcolor="#1e293b",
            font=("Segoe UI", 9),
        ).pack(side=tk.LEFT, padx=(0, 4))

        self.r_pw_ent = tk.Entry(
            r2,
            textvariable=self.r_pcust_var,
            width=18,
            bg="#1e293b",
            fg="#ffffff",
            insertbackground="#ffffff",
            relief=tk.FLAT,
            font=("Consolas", 10, "bold"),
        )
        self.r_pw_ent.pack(side=tk.LEFT, ipady=4)

        bar = tk.Frame(parent, bg="#0b1120", pady=4)
        bar.pack(fill=tk.X)

        self.lbl_r_stats = tk.Label(
            bar,
            text="Sẵn sàng...",
            fg="#94a3b8",
            bg="#0b1120",
            font=("Consolas", 10, "bold"),
        )
        self.lbl_r_stats.pack(side=tk.LEFT)

        tk.Button(
            bar,
            text="Mở Cookie",
            command=lambda: _open_file_in_notepad(OUT_REG_COOKIES),
            bg="#334155",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        tk.Button(
            bar,
            text="Mở User:Pass",
            command=lambda: _open_file_in_notepad(OUT_REG_UP),
            bg="#334155",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        tk.Button(
            bar,
            text="Mở Full",
            command=lambda: _open_file_in_notepad(OUT_REG_FULL),
            bg="#334155",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=9,
            pady=4,
            cursor="hand2",
        ).pack(side=tk.RIGHT, padx=(5, 0))

        self.btn_r_stop = tk.Button(
            bar,
            text="DỪNG",
            command=self._stop_reg,
            state=tk.DISABLED,
            bg="#dc2626",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=5,
            cursor="hand2",
        )
        self.btn_r_stop.pack(side=tk.RIGHT, padx=(8, 0))

        self.btn_r_start = tk.Button(
            bar,
            text="BẮT ĐẦU REG",
            command=self._start_reg,
            bg="#16a34a",
            fg="#fff",
            relief=tk.FLAT,
            font=("Segoe UI", 9, "bold"),
            padx=16,
            pady=5,
            cursor="hand2",
        )
        self.btn_r_start.pack(side=tk.RIGHT)
        if self.preview_mode:
            self.btn_r_start.config(state=tk.DISABLED)

        cols = ("wid", "user", "status", "detail")
        self.r_tree = ttk.Treeview(
            parent,
            columns=cols,
            show="headings",
            style="Dark.Treeview",
            height=16,
        )
        for c, h, w in [
            ("wid", "Luồng", 70),
            ("user", "Tài khoản", 190),
            ("status", "Trạng thái", 180),
            ("detail", "Chi tiết", 560),
        ]:
            self.r_tree.heading(c, text=h)
            self.r_tree.column(c, width=w, anchor=tk.W)
        self.r_tree.pack(fill=tk.BOTH, expand=True, pady=(4, 0))

    def _start_reg(self):
        if self.preview_mode:
            messagebox.showinfo("Chế độ xem", "Reg Account tạm khóa khi xem giao diện.")
            return
        if self.active_join or self.active_reg:
            messagebox.showwarning(
                "Đang chạy",
                "Vui lòng dừng tiến trình hiện tại trước.",
            )
            return

        self._sync_shared_cfg()
        try:
            self.cfg["reg_target"] = max(1, int(self.r_target_var.get().strip()))
            self.cfg["reg_threads"] = max(
                1, min(int(self.r_th_var.get().strip()), self.lic.max_threads)
            )
            self.cfg["reg_max_px"] = max(
                1, min(int(self.r_px_var.get().strip()), 50)
            )
            self.cfg["reg_username_prefix"] = self.r_pfx_var.get().strip()
            self.cfg["reg_password_mode"] = self.r_pmode_var.get()
            self.cfg["reg_custom_password"] = self.r_pcust_var.get()
            if (
                self.cfg["reg_password_mode"] == "custom"
                and len(self.cfg["reg_custom_password"]) < 8
            ):
                messagebox.showwarning(
                    "Mật khẩu ngắn",
                    "Mật khẩu tự đặt phải dài từ 8 ký tự trở lên.",
                )
                return
            save_customer_config(self.cfg)
        except Exception:
            messagebox.showerror(
                "Lỗi nhập liệu",
                "Số lượng, Số luồng và Max Browser phải là số hợp lệ.",
            )
            return

        proxies = resolve_customer_proxies(self.cfg)
        if not proxies:
            messagebox.showwarning(
                "Thiếu Proxy",
                "Chưa có Proxy nào! Hãy bấm [Thêm / Cài Đặt Proxy] ở thanh trên để dán Proxy hoặc mở file proxies.txt.",
            )
            return

        for r in self.r_tree.get_children():
            self.r_tree.delete(r)

        self.btn_r_start.config(state=tk.DISABLED)
        self.btn_r_stop.config(state=tk.NORMAL)
        self.lbl_r_stats.config(
            text=f"Đang Reg: 0/{self.cfg['reg_target']} | Thử lại: 0",
            fg="#38bdf8",
        )

        cbs = {
            "on_status": lambda p: self.ui_queue.put(("r_status", p)),
            "on_idle": lambda p: self.ui_queue.put(("r_idle", p)),
            "on_created": lambda p: self.ui_queue.put(("r_created", p)),
            "on_finished": lambda _: self.ui_queue.put(("r_finished", None)),
        }
        eng = CustomerRegEngine(self.cfg, proxies, self.lic, cbs)
        self.active_reg = eng
        threading.Thread(target=eng.start_batch, daemon=True).start()

    def _stop_reg(self):
        if self.active_reg:
            self.active_reg.stop()
            self.btn_r_stop.config(state=tk.DISABLED)

    def _logout_key(self):
        if self.active_join or self.active_reg:
            messagebox.showwarning(
                "Đang chạy",
                "Vui lòng bấm DỪNG trước khi đổi Key.",
            )
            return
        self.lic.on_revoked_cb = lambda msg: self.ui_queue.put(("revoked", msg))
        self._build_gate_screen()

    def _poll_queue(self):
        for _ in range(120):
            try:
                kind, payload = self.ui_queue.get_nowait()
            except queue.Empty:
                break

            if kind == "auth_done":
                ok, msg = payload
                if ok:
                    self._build_main_screen()
                else:
                    self.btn_act.config(state=tk.NORMAL, text="MỞ KHÓA")
                    self.lbl_gate_status.config(text=msg, fg="#f87171")
            elif kind == "revoked":
                try:
                    if self.active_join:
                        self.active_join.stop()
                except Exception as exc:
                    sys.stderr.write(f"[warn] stop active_join on revoke failed: {exc}\n")
                try:
                    if self.active_reg:
                        self.active_reg.stop()
                except Exception as exc:
                    sys.stderr.write(f"[warn] stop active_reg on revoke failed: {exc}\n")
                self._build_gate_screen(f"Phiên bản quyền kết thúc: {payload}")
            elif kind == "j_status":
                if isinstance(payload, dict):
                    wid = int(payload.get("wid", 0))
                    u = str(payload.get("user", "-"))
                    st = str(payload.get("stage") or payload.get("status") or "")
                    dt = str(payload.get("msg") or payload.get("detail") or "")
                else:
                    wid, u, st, dt = payload
                iid = f"jw_{wid:03d}"
                vals = (f"T-{wid:03d}", u, st, dt)
                if hasattr(self, "j_tree") and self.j_tree.winfo_exists():
                    if self.j_tree.exists(iid):
                        self.j_tree.item(iid, values=vals)
                    else:
                        self.j_tree.insert("", tk.END, iid=iid, values=vals)
            elif kind == "j_idle":
                wid = int(payload.get("wid", 0)) if isinstance(payload, dict) else int(payload)
                iid = f"jw_{wid:03d}"
                if hasattr(self, "j_tree") and self.j_tree.winfo_exists():
                    if self.j_tree.exists(iid):
                        self.j_tree.delete(iid)
            elif kind == "j_done":
                if isinstance(payload, dict) and hasattr(self, "j_tree") and self.j_tree.winfo_exists():
                    wid = int(payload.get("wid", 0))
                    iid = f"jw_{wid:03d}"
                    vals = (
                        f"T-{wid:03d}",
                        str(payload.get("user", "-")),
                        str(payload.get("status", "")),
                        str(payload.get("reason", "")),
                    )
                    if self.j_tree.exists(iid):
                        self.j_tree.item(iid, values=vals)
                    else:
                        self.j_tree.insert("", tk.END, iid=iid, values=vals)
                if self.active_join and hasattr(self, "lbl_j_stats") and self.lbl_j_stats.winfo_exists():
                    s = self.active_join.stats
                    self.lbl_j_stats.config(
                        text=(
                            f"Tiến độ: {s.get('processed', 0)}/{s.get('total', 0)} | "
                            f"OK: {s.get('ok', 0)} | Dead: {s.get('dead', 0)} | "
                            f"Lỗi: {s.get('failed', 0)}"
                        ),
                        fg="#38bdf8",
                    )
            elif kind == "j_finished":
                s = self.active_join.stats if self.active_join else {}
                self.active_join = None
                if hasattr(self, "btn_j_start") and self.btn_j_start.winfo_exists():
                    self.btn_j_start.config(state=tk.NORMAL)
                if hasattr(self, "btn_j_stop") and self.btn_j_stop.winfo_exists():
                    self.btn_j_stop.config(state=tk.DISABLED)
                if hasattr(self, "btn_j_acc") and self.btn_j_acc.winfo_exists():
                    self._refresh_join_acc_cnt()
                if hasattr(self, "lbl_j_stats") and self.lbl_j_stats.winfo_exists():
                    self.lbl_j_stats.config(
                        text=(
                            f"HOÀN TẤT: {s.get('processed', 0)}/{s.get('total', 0)} | "
                            f"OK: {s.get('ok', 0)} | Dead: {s.get('dead', 0)} | "
                            f"Lỗi: {s.get('failed', 0)}"
                        ),
                        fg="#4ade80",
                    )
            elif kind == "r_status":
                if isinstance(payload, dict):
                    wid = int(payload.get("wid", 0))
                    u = str(payload.get("username") or payload.get("user") or "-")
                    st = str(payload.get("status") or payload.get("stage") or "")
                    dt = str(payload.get("detail") or payload.get("msg") or "")
                else:
                    wid, u, st, dt = payload
                iid = f"rw_{wid:03d}"
                vals = (f"T-{wid:03d}", u, st, dt)
                if hasattr(self, "r_tree") and self.r_tree.winfo_exists():
                    if self.r_tree.exists(iid):
                        self.r_tree.item(iid, values=vals)
                    else:
                        self.r_tree.insert("", tk.END, iid=iid, values=vals)
            elif kind == "r_idle":
                wid = int(payload.get("wid", 0)) if isinstance(payload, dict) else int(payload)
                iid = f"rw_{wid:03d}"
                if hasattr(self, "r_tree") and self.r_tree.winfo_exists():
                    if self.r_tree.exists(iid):
                        self.r_tree.delete(iid)
            elif kind == "r_created":
                if self.active_reg and hasattr(self, "lbl_r_stats") and self.lbl_r_stats.winfo_exists():
                    s = self.active_reg.stats
                    self.lbl_r_stats.config(
                        text=(
                            f"Thành công: {s.get('success', 0)}/{s.get('target', 0)} | "
                            f"Đang thử: {s.get('retried', 0)}"
                        ),
                        fg="#38bdf8",
                    )
            elif kind == "r_finished":
                s = self.active_reg.stats if self.active_reg else {}
                self.active_reg = None
                if hasattr(self, "btn_r_start") and self.btn_r_start.winfo_exists():
                    self.btn_r_start.config(state=tk.NORMAL)
                if hasattr(self, "btn_r_stop") and self.btn_r_stop.winfo_exists():
                    self.btn_r_stop.config(state=tk.DISABLED)
                if hasattr(self, "lbl_r_stats") and self.lbl_r_stats.winfo_exists():
                    self.lbl_r_stats.config(
                        text=(
                            f"HOÀN TẤT: Thành công {s.get('success', 0)}/{s.get('target', 0)} | "
                            f"Thử lại: {s.get('retried', 0)}"
                        ),
                        fg="#4ade80",
                    )

        self.root.after(100, self._poll_queue)

    def _on_close(self):
        try:
            self._sync_shared_cfg()
        except Exception as exc:
            sys.stderr.write(f"[warn] sync config on close failed: {exc}\n")
        try:
            if self.active_join:
                self.active_join.stop()
        except Exception as exc:
            sys.stderr.write(f"[warn] stop active_join on close failed: {exc}\n")
        try:
            if self.active_reg:
                self.active_reg.stop()
        except Exception as exc:
            sys.stderr.write(f"[warn] stop active_reg on close failed: {exc}\n")
        try:
            self.root.destroy()
        except Exception as exc:
            sys.stderr.write(f"[warn] root.destroy failed: {exc}\n")

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    CustomerApp().run()
