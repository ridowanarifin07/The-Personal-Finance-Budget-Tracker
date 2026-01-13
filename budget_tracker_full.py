
import os
import sqlite3
import threading
import time
from datetime import datetime, date
import hashlib
import shutil
import tkinter as tk
from tkinter import ttk, messagebox, filedialog, simpledialog
from tkcalendar import DateEntry
import pandas as pd
import matplotlib.pyplot as plt
from fpdf import FPDF
from PIL import Image, ImageTk

# -----------------------------
# Constants & DB Initialization
# -----------------------------
DB_FILE = "finance_full.db"
AUTO_REPORT_DAY = 1  # Which day of month to auto-generate monthly reports (1 = first day)

# single connection for simplicity (check_same_thread False because background threads may access)
conn = sqlite3.connect(DB_FILE, check_same_thread=False)
cursor = conn.cursor()


def init_db():
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        type TEXT NOT NULL, -- 'Income' or 'Expense'
        category TEXT NOT NULL,
        amount REAL NOT NULL,
        currency TEXT NOT NULL,
        converted_amount REAL NOT NULL, -- amount converted to base currency
        note TEXT,
        date TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )""")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS categories (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        name TEXT NOT NULL,
        type TEXT NOT NULL, -- Income/Expense
        UNIQUE(user_id, name, type),
        FOREIGN KEY(user_id) REFERENCES users(id)
    )""")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS budgets (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        year INTEGER NOT NULL,
        month INTEGER NOT NULL,
        limit_amount REAL NOT NULL,
        currency TEXT NOT NULL,
        FOREIGN KEY(user_id) REFERENCES users(id),
        UNIQUE(user_id, year, month)
    )""")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS reminders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        title TEXT NOT NULL,
        message TEXT,
        remind_at TEXT NOT NULL,
        active INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )""")
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS settings (
        user_id INTEGER PRIMARY KEY,
        base_currency TEXT NOT NULL DEFAULT 'BDT',
        conversion_rates TEXT,
        dark_mode INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(user_id) REFERENCES users(id)
    )""")
    conn.commit()


init_db()

# -----------------------------
# Utility Functions
# -----------------------------

def hash_password(password: str) -> str:
    return hashlib.sha256(password.encode('utf-8')).hexdigest()


def get_user(username):
    cursor.execute("SELECT id, username, password_hash FROM users WHERE username=?", (username,))
    return cursor.fetchone()


def create_user(username, password):
    pw_hash = hash_password(password)
    now = datetime.now().isoformat()
    try:
        cursor.execute("INSERT INTO users (username, password_hash, created_at) VALUES (?, ?, ?)",
                       (username, pw_hash, now))
        conn.commit()
        # create default settings & categories for user
        user_id = cursor.lastrowid
        cursor.execute("INSERT OR REPLACE INTO settings (user_id, base_currency, conversion_rates, dark_mode) VALUES (?, ?, ?, ?)",
                       (user_id, 'BDT', 'USD:1,EUR:1', 0))
        # default categories
        default_income = ['Salary', 'Interest', 'Gift']
        default_expense = ['Food', 'Transport', 'Rent', 'Utilities', 'Shopping']
        for c in default_income:
            cursor.execute("INSERT OR IGNORE INTO categories (user_id, name, type) VALUES (?, ?, 'Income')", (user_id, c))
        for c in default_expense:
            cursor.execute("INSERT OR IGNORE INTO categories (user_id, name, type) VALUES (?, ?, 'Expense')", (user_id, c))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


def load_settings(user_id):
    cursor.execute("SELECT base_currency, conversion_rates, dark_mode FROM settings WHERE user_id=?", (user_id,))
    r = cursor.fetchone()
    if r:
        base_currency, rates_csv, dark_mode = r
        rates = {}
        if rates_csv:
            for pair in rates_csv.split(','):
                if ':' in pair:
                    k, v = pair.split(':', 1)
                    try:
                        rates[k.strip()] = float(v)
                    except:
                        pass
        return {'base_currency': base_currency, 'rates': rates, 'dark_mode': bool(dark_mode)}
    else:
        cursor.execute("INSERT OR REPLACE INTO settings (user_id, base_currency, conversion_rates, dark_mode) VALUES (?, ?, ?, ?)",
                       (user_id, 'BDT', 'USD:1,EUR:1', 0))
        conn.commit()
        return {'base_currency': 'BDT', 'rates': {'USD': 1.0, 'EUR': 1.0}, 'dark_mode': False}


def save_settings(user_id, base_currency, rates: dict, dark_mode: bool):
    csv = ','.join([f"{k}:{v}" for k, v in rates.items()])
    cursor.execute("INSERT OR REPLACE INTO settings (user_id, base_currency, conversion_rates, dark_mode) VALUES (?, ?, ?, ?)",
                   (user_id, base_currency, csv, int(dark_mode)))
    conn.commit()


def convert_to_base(amount: float, currency: str, settings):
    # conversion uses manual rates: converted = amount * rate_of_currency (rate = base per unit)
    rates = settings.get('rates', {})
    if currency == settings.get('base_currency'):
        return amount
    rate = rates.get(currency)
    if rate is None:
        # if rate missing, return amount as-is (best-effort fallback)
        return amount
    return amount * rate

# -----------------------------
# Background Tasks: Reminders & Auto Reports
# -----------------------------
bg_threads = []


def reminder_worker(app):
    # Runs in background, checks reminders every 30s
    while True:
        try:
            if getattr(app, 'current_user_id', None):
                now_iso = datetime.now().isoformat()
                cursor.execute("SELECT id, title, message, remind_at FROM reminders WHERE user_id=? AND active=1 AND remind_at<=?",
                               (app.current_user_id, now_iso))
                rows = cursor.fetchall()
                for r in rows:
                    rid, title, message, remind_at = r
                    # show popup on main thread via app
                    app.show_popup(f"Reminder: {title}", message or "Reminder")
                    # deactivate after showing once
                    cursor.execute("UPDATE reminders SET active=0 WHERE id=?", (rid,))
                    conn.commit()
            time.sleep(30)
        except Exception:
            # avoid crashing thread
            time.sleep(30)


def monthly_report_worker(app):
    # checks daily if today is AUTO_REPORT_DAY and schedules report generation on main thread
    last_run_date = None
    while True:
        try:
            today = date.today()
            if today.day == AUTO_REPORT_DAY:
                # only run once per day
                if last_run_date != today:
                    if getattr(app, 'current_user_id', None):
                        # schedule report generation on main (tk) thread to avoid calling tkinter from background
                        try:
                            app.root.after(0, lambda: app.generate_monthly_report(auto=True))
                        except Exception:
                            pass
                    last_run_date = today
            time.sleep(3600)  # check every hour
        except Exception:
            time.sleep(3600)

# -----------------------------
# Main Application (Tkinter)
# -----------------------------
class FinanceApp:
    def __init__(self, root):
        self.root = root
        self.root.title("Personal Finance & Budget Tracker (Full)")
        self.root.geometry("1000x700")
        # app state
        self.current_user_id = None
        self.current_username = None
        self.settings = {}
        # UI variables
        self.type_var = tk.StringVar(value="Expense")
        self.category_var = tk.StringVar()
        self.amount_var = tk.StringVar()
        self.currency_var = tk.StringVar()
        self.note_var = tk.StringVar()
        self.date_var = tk.StringVar()
        self.search_var = tk.StringVar()
        self.filter_from = tk.StringVar()
        self.filter_to = tk.StringVar()
        self.filter_cat = tk.StringVar()
        self.filter_type = tk.StringVar(value="All")
        self.budget_amount_var = tk.StringVar()
        self.budget_currency_var = tk.StringVar()
        self.budget_year_var = tk.IntVar(value=datetime.now().year)
        self.budget_month_var = tk.IntVar(value=datetime.now().month)
        # login screen
        self.build_login_screen()

        # start background threads
        t1 = threading.Thread(target=reminder_worker, args=(self,), daemon=True)
        t1.start(); bg_threads.append(t1)
        t2 = threading.Thread(target=monthly_report_worker, args=(self,), daemon=True)
        t2.start(); bg_threads.append(t2)

    # -------------------------
    # Helpers
    # -------------------------
    def show_popup(self, title, message):
        # must be called in main thread. Use .after if called from bg thread.
        try:
            self.root.after(0, lambda: messagebox.showinfo(title, message))
        except:
            pass

    def clear_root(self):
        for w in self.root.winfo_children():
            w.destroy()

    # -------------------------
    # Login & Signup
    # -------------------------
    def build_login_screen(self):
        self.clear_root()
        frame = ttk.Frame(self.root, padding=20)
        frame.pack(expand=True)

        ttk.Label(frame, text="Personal Finance Tracker", font=("Arial", 18)).grid(row=0, column=0, columnspan=2, pady=10)
        ttk.Label(frame, text="Username:").grid(row=1, column=0, sticky="e")
        username_entry = ttk.Entry(frame); username_entry.grid(row=1,column=1)
        ttk.Label(frame, text="Password:").grid(row=2, column=0, sticky="e")
        password_entry = ttk.Entry(frame, show="*"); password_entry.grid(row=2,column=1)

        def login_action():
            username = username_entry.get().strip()
            password = password_entry.get().strip()
            if not username or not password:
                messagebox.showerror("Error", "Fill credentials")
                return
            user = get_user(username)
            if user:
                uid, uname, pw_hash = user
                if hash_password(password) == pw_hash:
                    self.current_user_id = uid
                    self.current_username = uname
                    self.settings = load_settings(uid)
                    self.build_main_ui()
                else:
                    messagebox.showerror("Error", "Invalid credentials")
            else:
                messagebox.showerror("Error", "User not found")

        def signup_action():
            username = username_entry.get().strip()
            password = password_entry.get().strip()
            if not username or not password:
                messagebox.showerror("Error", "Fill credentials")
                return
            ok = create_user(username, password)
            if ok:
                messagebox.showinfo("Success", "User created. Now login.")
            else:
                messagebox.showerror("Error", "Username already exists")

        ttk.Button(frame, text="Login", command=login_action).grid(row=3, column=0, pady=10)
        ttk.Button(frame, text="Sign up", command=signup_action).grid(row=3, column=1, pady=10)

    # -------------------------
    # Main UI
    # -------------------------
    def build_main_ui(self):

        
        self.clear_root()
        
        
        # menu
        menubar = tk.Menu(self.root)
        filem = tk.Menu(menubar, tearoff=0)
        filem.add_command(label="Backup DB", command=self.backup_db)
        filem.add_command(label="Restore DB", command=self.restore_db)
        filem.add_separator()
        filem.add_command(label="Logout", command=self.logout)
        filem.add_command(label="Exit", command=self.root.quit)
        menubar.add_cascade(label="File", menu=filem)

        settingsm = tk.Menu(menubar, tearoff=0)
        settingsm.add_command(label="Manage Categories", command=self.manage_categories)
        settingsm.add_command(label="Currency & Rates", command=self.currency_settings)
        settingsm.add_command(label="Profile Settings", command=self.profile_settings)
        settingsm.add_command(label="Toggle Dark Mode", command=self.toggle_dark_mode)
        menubar.add_cascade(label="Settings", menu=settingsm)

        reportm = tk.Menu(menubar, tearoff=0)
        reportm.add_command(label="Generate Monthly Report Now", command=lambda: self.generate_monthly_report(auto=False))
        reportm.add_command(label="Export All to Excel", command=self.export_all_excel)
        reportm.add_command(label="Export All to PDF", command=self.export_all_pdf)
        menubar.add_cascade(label="Reports", menu=reportm)

        self.root.config(menu=menubar)

        header = ttk.Frame(self.root)
        header.pack(fill="x", padx=10, pady=5)
        ttk.Label(header, text=f"User: {self.current_username}", font=("Arial", 12)).pack(side="left")
        ttk.Button(header, text="New Reminder", command=self.add_reminder_dialog).pack(side="right")
        ttk.Button(header, text="Auto Monthly Report (Run Now)", command=lambda: self.generate_monthly_report(auto=False)).pack(side="right", padx=5)

        # top input
        input_frame = ttk.LabelFrame(self.root, text="Add Transaction")
        input_frame.pack(fill="x", padx=10, pady=10)

        ttk.Label(input_frame, text="Type:").grid(row=0, column=0, padx=5, pady=5)
        type_cb = ttk.Combobox(input_frame, textvariable=self.type_var, values=["Income", "Expense"], width=12, state="readonly")
        type_cb.grid(row=0, column=1, padx=5)

        ttk.Label(input_frame, text="Category:").grid(row=0, column=2, padx=5)
        self.category_cb = ttk.Combobox(input_frame, textvariable=self.category_var, values=self.load_categories(), width=20)
        self.category_cb.grid(row=0, column=3, padx=5)

        # reload categories when type changes
        def on_type_change(event=None):
            vals = self.load_categories()
            self.category_cb['values'] = vals
            if vals:
                self.category_cb.set(vals[0])
            else:
                self.category_cb.set("")
        type_cb.bind("<<ComboboxSelected>>", on_type_change)

        ttk.Label(input_frame, text="Amount:").grid(row=0, column=4, padx=5)
        ttk.Entry(input_frame, textvariable=self.amount_var, width=12).grid(row=0, column=5, padx=5)

        ttk.Label(input_frame, text="Currency:").grid(row=0, column=6, padx=5)
        # currency choices from settings
        currency_choices = [self.settings.get('base_currency')] + list(self.settings.get('rates', {}).keys())
        # remove duplicates while preserving order
        seen = set(); uniq = []
        for c in currency_choices:
            if c and c not in seen:
                seen.add(c); uniq.append(c)
        self.currency_var.set(self.settings.get('base_currency'))
        ttk.Combobox(input_frame, textvariable=self.currency_var, values=uniq, width=8, state="readonly").grid(row=0, column=7, padx=5)

        ttk.Label(input_frame, text="Date:").grid(row=1, column=0, padx=5, pady=5)
        self.date_input = DateEntry(input_frame, width=12)
        self.date_input.set_date(datetime.now())
        self.date_input.grid(row=1, column=1, padx=5)

        ttk.Label(input_frame, text="Note:").grid(row=1, column=2, padx=5)
        ttk.Entry(input_frame, textvariable=self.note_var, width=30).grid(row=1, column=3, padx=5, columnspan=3)

        ttk.Button(input_frame, text="Add Transaction", command=self.add_transaction).grid(row=1, column=6, padx=5)
        ttk.Button(input_frame, text="Show Chart", command=self.show_expense_chart).grid(row=1, column=7, padx=5)

        # filter & search
        filter_frame = ttk.LabelFrame(self.root, text="Search & Filter")
        filter_frame.pack(fill="x", padx=10, pady=5)

        ttk.Label(filter_frame, text="Search:").grid(row=0, column=0, padx=5)
        ttk.Entry(filter_frame, textvariable=self.search_var, width=30).grid(row=0, column=1, padx=5)
        ttk.Label(filter_frame, text="From:").grid(row=0, column=2, padx=5)
        self.from_date = DateEntry(filter_frame, width=12)
        self.from_date.grid(row=0, column=3, padx=5)
        ttk.Label(filter_frame, text="To:").grid(row=0, column=4, padx=5)
        self.to_date = DateEntry(filter_frame, width=12)
        self.to_date.grid(row=0, column=5, padx=5)
        ttk.Label(filter_frame, text="Type:").grid(row=0, column=6, padx=5)
        ttk.Combobox(filter_frame, textvariable=self.filter_type, values=["All","Income","Expense"], width=10, state="readonly").grid(row=0, column=7, padx=5)
        ttk.Button(filter_frame, text="Apply", command=self.show_transactions).grid(row=0, column=8, padx=5)
        ttk.Button(filter_frame, text="Export Filtered to Excel", command=self.export_filtered_excel).grid(row=0, column=9, padx=5)
        ttk.Button(filter_frame, text="Export Filtered to PDF", command=self.export_filtered_pdf).grid(row=0, column=10, padx=5)

        # treeview transactions
        tree_frame = ttk.Frame(self.root)
        tree_frame.pack(fill="both", expand=True, padx=10, pady=10)
        cols = ("ID","Type","Category","Amount","Currency","Converted(Base)","Note","Date")
        self.tree = ttk.Treeview(tree_frame, columns=cols, show="headings")
        for c in cols:
            self.tree.heading(c, text=c)
            self.tree.column(c, width=110 if c!="Note" else 200)
        self.tree.pack(fill="both", expand=True, side="left")

        scrollbar = ttk.Scrollbar(tree_frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscroll=scrollbar.set)
        scrollbar.pack(side="right", fill="y")

        # bottom controls
        bottom = ttk.Frame(self.root)
        bottom.pack(fill="x", padx=10, pady=5)
        self.balance_label = ttk.Label(bottom, text="Balance: 0")
        self.balance_label.pack(side="left")
        ttk.Button(bottom, text="Delete Selected", command=self.delete_selected).pack(side="right", padx=5)
        ttk.Button(bottom, text="Set Monthly Budget", command=self.set_budget_dialog).pack(side="right", padx=5)
        ttk.Button(bottom, text="View Budgets", command=self.view_budgets).pack(side="right", padx=5)
        ttk.Button(bottom, text="Search Categories", command=self.search_categories_dialog).pack(side="right", padx=5)

        # load transactions initially
        self.show_transactions()
        # apply theme
        self.apply_theme()

    # -------------------------
    # Categories
    # -------------------------
    def load_categories(self):
        if not self.current_user_id:
            return []
        cursor.execute("SELECT name FROM categories WHERE user_id=? AND type=?", (self.current_user_id, self.type_var.get()))
        rows = cursor.fetchall()
        vals = [r[0] for r in rows]
        return vals

    def manage_categories(self):
        if not self.current_user_id:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Manage Categories")
        dlg.geometry("400x400")
        listbox = tk.Listbox(dlg)
        listbox.pack(fill="both", expand=True, padx=10, pady=10)

        def refresh():
            listbox.delete(0, tk.END)
            cursor.execute("SELECT id, name, type FROM categories WHERE user_id=?", (self.current_user_id,))
            for r in cursor.fetchall():
                listbox.insert(tk.END, f"{r[0]} | {r[2]} | {r[1]}")

        def add_cat():
            name = simpledialog.askstring("Category", "Name:")
            ctype = simpledialog.askstring("Type", "Income or Expense:", initialvalue="Expense")
            if name and ctype:
                try:
                    cursor.execute("INSERT INTO categories (user_id, name, type) VALUES (?, ?, ?)",
                                   (self.current_user_id, name.strip(), ctype.strip()))
                    conn.commit()
                    refresh()
                    # if added category matches current type, refresh combobox
                    self.category_cb['values'] = self.load_categories()
                except sqlite3.IntegrityError:
                    messagebox.showerror("Error", "Category exists")

        def delete_cat():
            sel = listbox.curselection()
            if not sel:
                return
            text = listbox.get(sel[0])
            cid = int(text.split('|')[0].strip())
            cursor.execute("DELETE FROM categories WHERE id=?", (cid,))
            conn.commit()
            refresh()
            self.category_cb['values'] = self.load_categories()

        btnf = ttk.Frame(dlg)
        btnf.pack(fill="x", pady=5)
        ttk.Button(btnf, text="Add", command=add_cat).pack(side="left", padx=5)
        ttk.Button(btnf, text="Delete", command=delete_cat).pack(side="left", padx=5)
        refresh()

    # -------------------------
    # Currency & Settings
    # -------------------------
    def currency_settings(self):
        if not self.current_user_id:
            return
        s = load_settings(self.current_user_id)
        dlg = tk.Toplevel(self.root)
        dlg.title("Currency & Conversion Rates")
        dlg.geometry("400x300")
        ttk.Label(dlg, text="Base Currency:").pack(pady=5)
        base_var = tk.StringVar(value=s.get('base_currency','BDT'))
        ttk.Entry(dlg, textvariable=base_var).pack()
        ttk.Label(dlg, text="Conversion Rates (format: USD:107.5,EUR:117.2)").pack(pady=5)
        rates_var = tk.StringVar(value=','.join([f"{k}:{v}" for k,v in s.get('rates',{}).items()]))
        ttk.Entry(dlg, textvariable=rates_var, width=60).pack(pady=5)

        def save():
            base = base_var.get().strip()
            csv = rates_var.get().strip()
            rates = {}
            if csv:
                for pair in csv.split(','):
                    if ':' in pair:
                        k,v = pair.split(':',1)
                        try:
                            rates[k.strip()] = float(v)
                        except:
                            messagebox.showerror("Error", "Bad rate format")
                            return
            save_settings(self.current_user_id, base, rates, s.get('dark_mode', False))
            messagebox.showinfo("Saved", "Settings saved. Restart app to fully apply if needed.")
            dlg.destroy()

        ttk.Button(dlg, text="Save", command=save).pack(pady=10)

    def profile_settings(self):
        # quick profile view and password change
        dlg = tk.Toplevel(self.root)
        dlg.title("Profile Settings")
        dlg.geometry("300x200")
        ttk.Label(dlg, text=f"Username: {self.current_username}").pack(pady=10)
        def change_pw():
            old = simpledialog.askstring("Old Password", "Enter old password:", show='*')
            new = simpledialog.askstring("New Password", "Enter new password:", show='*')
            if not old or not new:
                return
            cursor.execute("SELECT password_hash FROM users WHERE id=?", (self.current_user_id,))
            ph = cursor.fetchone()[0]
            if hash_password(old) != ph:
                messagebox.showerror("Error", "Old password wrong")
                return
            cursor.execute("UPDATE users SET password_hash=? WHERE id=?", (hash_password(new), self.current_user_id))
            conn.commit()
            messagebox.showinfo("Success", "Password changed")
        ttk.Button(dlg, text="Change Password", command=change_pw).pack(pady=5)

    def toggle_dark_mode(self):
        current_dark = self.settings.get('dark_mode', False)
        self.settings['dark_mode'] = not current_dark
        save_settings(self.current_user_id, self.settings.get('base_currency','BDT'), self.settings.get('rates',{}), self.settings['dark_mode'])
        messagebox.showinfo("Theme", "Theme setting saved. Restart app to fully apply.")
        self.apply_theme()

    def apply_theme(self):
        # simplistic: set background color
        dark = self.settings.get('dark_mode', False)
        bg = "#2e2e2e" if dark else "#f5f5f5"
        fg = "#ffffff" if dark else "#000000"
        style = ttk.Style()
        try:
            style.theme_use('clam')
        except:
            pass
        try:
            self.root.configure(bg=bg)
        except:
            pass
        for child in self.root.winfo_children():
            try:
                child.configure(background=bg)
            except:
                pass

    # -------------------------
    # Transactions: Add/Show/Delete
    # -------------------------
    def add_transaction(self):
        if not self.current_user_id:
            messagebox.showerror("Error", "No user")
            return
        ttype = self.type_var.get()
        cat = self.category_var.get().strip()
        amt = self.amount_var.get().strip()
        currency = self.currency_var.get().strip() or self.settings.get('base_currency')
        note = self.note_var.get().strip()
        # DateEntry.get_date() returns a date object
        date_str = self.date_input.get_date().isoformat()
        if not cat or not amt:
            messagebox.showerror("Error", "Fill category and amount")
            return
        try:
            amt_f = float(amt)
        except:
            messagebox.showerror("Error", "Amount must be number")
            return
        converted = convert_to_base(amt_f, currency, self.settings)
        cursor.execute("""
            INSERT INTO transactions (user_id, type, category, amount, currency, converted_amount, note, date)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (self.current_user_id, ttype, cat, amt_f, currency, converted, note, date_str))
        conn.commit()
        messagebox.showinfo("Success", "Transaction added")
        # clear fields
        self.amount_var.set("")
        self.note_var.set("")
        self.category_var.set("")
        self.show_transactions()
        # check budget alert
        self.check_budget_alert_for_current_month()

    def show_transactions(self):
        # clear tree
        for r in self.tree.get_children():
            self.tree.delete(r)
        # build query based on filters
        q = "SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=?"
        params = [self.current_user_id]
        # filter type
        if self.filter_type.get() in ('Income','Expense'):
            q += " AND type=?"; params.append(self.filter_type.get())
        # date range
        try:
            from_dt = self.from_date.get_date()
            to_dt = self.to_date.get_date()
            # compare by YYYY-MM-DD (substr)
            q += " AND substr(date,1,10) BETWEEN ? AND ?"
            params.extend([from_dt.isoformat(), to_dt.isoformat()])
        except:
            pass
        search = self.search_var.get().strip()
        if search:
            q += " AND (category LIKE ? OR note LIKE ?)"
            params.extend([f"%{search}%"]*2)
        q += " ORDER BY date DESC"
        cursor.execute(q, tuple(params))
        rows = cursor.fetchall()
        for r in rows:
            self.tree.insert("", tk.END, values=r)
        # update balance
        cursor.execute("SELECT SUM(converted_amount) FROM transactions WHERE user_id=? AND type='Income'", (self.current_user_id,))
        inc = cursor.fetchone()[0] or 0
        cursor.execute("SELECT SUM(converted_amount) FROM transactions WHERE user_id=? AND type='Expense'", (self.current_user_id,))
        exp = cursor.fetchone()[0] or 0
        bal = inc - exp
        base = self.settings.get('base_currency','BDT')
        self.balance_label.config(text=f"Balance ({base}): {bal:.2f}")

    def delete_selected(self):
        sel = self.tree.selection()
        if not sel:
            return
        for s in sel:
            vals = self.tree.item(s)['values']
            tid = vals[0]
            cursor.execute("DELETE FROM transactions WHERE id=?", (tid,))
        conn.commit()
        self.show_transactions()

    # -------------------------
    # Charts & Reports
    # -------------------------
    def show_expense_chart(self):
        cursor.execute("SELECT category, SUM(converted_amount) FROM transactions WHERE user_id=? AND type='Expense' GROUP BY category", (self.current_user_id,))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No Data", "No expense data to show")
            return
        cats = [r[0] for r in rows]
        vals = [r[1] for r in rows]
        plt.figure(figsize=(6,6))
        plt.pie(vals, labels=cats, autopct="%1.1f%%")
        plt.title("Expense Distribution (" + self.settings.get('base_currency','BDT') + ")")
        plt.show()

    def export_all_excel(self):
        cursor.execute("SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=?", (self.current_user_id,))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No Data", "No transactions to export")
            return
        df = pd.DataFrame(rows, columns=["ID","Type","Category","Amount","Currency","Converted(Base)","Note","Date"])
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel files","*.xlsx")])
        if not path:
            return
        df.to_excel(path, index=False)
        messagebox.showinfo("Exported", f"Saved to {path}")

    def export_filtered_excel(self):
        # reuse query from show_transactions (but simpler)
        q = "SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=?"
        params = [self.current_user_id]
        if self.filter_type.get() in ('Income','Expense'):
            q += " AND type=?"; params.append(self.filter_type.get())
        try:
            from_dt = self.from_date.get_date(); to_dt = self.to_date.get_date()
            q += " AND substr(date,1,10) BETWEEN ? AND ?"; params.extend([from_dt.isoformat(), to_dt.isoformat()])
        except:
            pass
        search = self.search_var.get().strip()
        if search:
            q += " AND (category LIKE ? OR note LIKE ?)"; params.extend([f"%{search}%"]*2)
        cursor.execute(q, tuple(params))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No Data", "No filtered data to export")
            return
        df = pd.DataFrame(rows, columns=["ID","Type","Category","Amount","Currency","Converted(Base)","Note","Date"])
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel files","*.xlsx")])
        if not path:
            return
        df.to_excel(path, index=False)
        messagebox.showinfo("Exported", f"Saved to {path}")

    def export_all_pdf(self):
        cursor.execute("SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=?", (self.current_user_id,))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No Data", "No transactions")
            return
        path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF files","*.pdf")])
        if not path:
            return
        self.create_pdf_from_rows(rows, path, title=f"All Transactions - {self.current_username}")
        messagebox.showinfo("PDF Saved", f"Saved to {path}")

    def export_filtered_pdf(self):
        q = "SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=?"
        params = [self.current_user_id]
        if self.filter_type.get() in ('Income','Expense'):
            q += " AND type=?"; params.append(self.filter_type.get())
        try:
            from_dt = self.from_date.get_date(); to_dt = self.to_date.get_date()
            q += " AND substr(date,1,10) BETWEEN ? AND ?"; params.extend([from_dt.isoformat(), to_dt.isoformat()])
        except:
            pass
        search = self.search_var.get().strip()
        if search:
            q += " AND (category LIKE ? OR note LIKE ?)"; params.extend([f"%{search}%"]*2)
        cursor.execute(q, tuple(params))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No Data", "No filtered data")
            return
        path = filedialog.asksaveasfilename(defaultextension=".pdf", filetypes=[("PDF files","*.pdf")])
        if not path:
            return
        self.create_pdf_from_rows(rows, path, title=f"Filtered Transactions - {self.current_username}")
        messagebox.showinfo("PDF Saved", f"Saved to {path}")

    def create_pdf_from_rows(self, rows, path, title="Report"):
        pdf = FPDF()
        pdf.set_auto_page_break(auto=True, margin=15)
        pdf.add_page()
        pdf.set_font("Arial", size=12)
        pdf.cell(0, 10, title, ln=1)
        pdf.ln(4)
        # header
        headers = ["ID","Type","Category","Amount","Curr","Converted(Base)","Note","Date"]
        col_widths = [10,20,35,25,18,30,40,30]
        for i,h in enumerate(headers):
            pdf.cell(col_widths[i], 8, h, border=1)
        pdf.ln()
        for r in rows:
            for i,cell in enumerate(r):
                txt = str(cell)[:35]
                pdf.cell(col_widths[i], 6, txt, border=1)
            pdf.ln()
        pdf.output(path)

    # -------------------------
    # Budgets
    # -------------------------
    def set_budget_dialog(self):
        if not self.current_user_id:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Set Monthly Budget")
        ttk.Label(dlg, text="Year:").grid(row=0, column=0, padx=5, pady=5)
        yspin = ttk.Spinbox(dlg, from_=2000, to=2100, textvariable=self.budget_year_var, width=6)
        yspin.grid(row=0, column=1)
        ttk.Label(dlg, text="Month:").grid(row=0, column=2)
        mspin = ttk.Spinbox(dlg, from_=1, to=12, textvariable=self.budget_month_var, width=4)
        mspin.grid(row=0, column=3)
        ttk.Label(dlg, text="Limit Amount:").grid(row=1, column=0)
        ttk.Entry(dlg, textvariable=self.budget_amount_var).grid(row=1, column=1, columnspan=2)
        ttk.Label(dlg, text="Currency:").grid(row=2, column=0)
        ttk.Entry(dlg, textvariable=self.budget_currency_var).grid(row=2, column=1)
        self.budget_currency_var.set(self.settings.get('base_currency','BDT'))
        def save_budget():
            try:
                amt = float(self.budget_amount_var.get())
            except:
                messagebox.showerror("Error","Invalid amount")
                return
            y = int(self.budget_year_var.get()); m = int(self.budget_month_var.get())
            cur = self.budget_currency_var.get().strip() or self.settings.get('base_currency')
            # store
            cursor.execute("INSERT OR REPLACE INTO budgets (user_id, year, month, limit_amount, currency) VALUES (?, ?, ?, ?, ?)",
                           (self.current_user_id, y, m, amt, cur))
            conn.commit()
            messagebox.showinfo("Saved","Budget saved")
            dlg.destroy()
        ttk.Button(dlg, text="Save", command=save_budget).grid(row=3, column=0, columnspan=2, pady=10)

    def view_budgets(self):
        if not self.current_user_id:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Budgets")
        tree = ttk.Treeview(dlg, columns=("Year","Month","Limit","Currency"), show="headings")
        tree.heading("Year", text="Year"); tree.heading("Month", text="Month"); tree.heading("Limit", text="Limit"); tree.heading("Currency", text="Currency")
        tree.pack(fill="both", expand=True)
        cursor.execute("SELECT year,month,limit_amount,currency FROM budgets WHERE user_id=? ORDER BY year,month DESC", (self.current_user_id,))
        for r in cursor.fetchall():
            tree.insert("", tk.END, values=r)

    def check_budget_alert_for_current_month(self):
        # check if expense exceeds budget for current month
        today = datetime.now()
        y = today.year; m = today.month
        cursor.execute("SELECT limit_amount, currency FROM budgets WHERE user_id=? AND year=? AND month=?", (self.current_user_id, y, m))
        r = cursor.fetchone()
        if not r:
            return
        lim, cur = r
        # compute expense this month converted to base currency (use substr to match year-month)
        cursor.execute("SELECT SUM(converted_amount) FROM transactions WHERE user_id=? AND type='Expense' AND substr(date,1,7)=?", (self.current_user_id, f"{y}-{m:02d}"))
        tot = cursor.fetchone()[0] or 0
        # convert budget limit to base currency
        base = self.settings.get('base_currency','BDT')
        rates = self.settings.get('rates',{})
        if cur == base:
            limit_base = lim
        else:
            rate = rates.get(cur, None)
            if rate is None:
                limit_base = lim
            else:
                limit_base = lim * rate
        if tot >= limit_base:
            messagebox.showwarning("Budget Alert", f"You have reached/exceeded your budget for {y}-{m:02d}.\nLimit (base {base}): {limit_base:.2f}\nSpent: {tot:.2f}")

    # -------------------------
    # Reminders
    # -------------------------
    def add_reminder_dialog(self):
        if not self.current_user_id:
            return
        dlg = tk.Toplevel(self.root)
        dlg.title("Add Reminder")
        ttk.Label(dlg, text="Title:").grid(row=0,column=0)
        title_var = tk.StringVar()
        ttk.Entry(dlg, textvariable=title_var).grid(row=0,column=1)
        ttk.Label(dlg, text="Message:").grid(row=1,column=0)
        msg_var = tk.StringVar()
        ttk.Entry(dlg, textvariable=msg_var).grid(row=1,column=1)
        ttk.Label(dlg, text="Remind at (YYYY-MM-DD HH:MM):").grid(row=2,column=0)
        dt_var = tk.StringVar(value=(datetime.now().strftime("%Y-%m-%d %H:%M")))
        ttk.Entry(dlg, textvariable=dt_var).grid(row=2,column=1)
        def save_rem():
            t = title_var.get().strip()
            m = msg_var.get().strip()
            dt = dt_var.get().strip()
            try:
                # parse and store ISO format with seconds (safe for string compare)
                dt_obj = datetime.strptime(dt, "%Y-%m-%d %H:%M")
                dt_iso = dt_obj.isoformat()
            except Exception:
                messagebox.showerror("Error","Bad datetime format")
                return
            cursor.execute("INSERT INTO reminders (user_id, title, message, remind_at, active) VALUES (?, ?, ?, ?, 1)",
                           (self.current_user_id, t, m, dt_iso))
            conn.commit()
            messagebox.showinfo("Saved","Reminder saved")
            dlg.destroy()
        ttk.Button(dlg, text="Save", command=save_rem).grid(row=3,column=0,columnspan=2,pady=8)

    # -------------------------
    # Auto Monthly Report
    # -------------------------
    def generate_monthly_report(self, auto=False):
        if not self.current_user_id:
            return
        # generate report for previous month when auto=True
        today = date.today()
        if auto:
            # previous month
            ym = today.month - 1
            yy = today.year
            if ym == 0:
                ym = 12; yy -= 1
        else:
            # ask user for year & month
            yy = simpledialog.askinteger("Year", "Enter year:", initialvalue=today.year)
            ym = simpledialog.askinteger("Month", "Enter month (1-12):", initialvalue=today.month)
            if not yy or not ym:
                return
        # query transactions for that month
        cursor.execute("SELECT id, type, category, amount, currency, converted_amount, note, date FROM transactions WHERE user_id=? AND substr(date,1,7)=?", (self.current_user_id, f"{yy}-{ym:02d}"))
        rows = cursor.fetchall()
        if not rows and not auto:
            messagebox.showinfo("No Data", "No transactions for that month")
            return
        # produce PDF report and Excel
        # file save location
        default_name = f"Monthly_Report_{self.current_username}_{yy}_{ym:02d}.pdf"
        path = filedialog.asksaveasfilename(defaultextension=".pdf", initialfile=default_name, filetypes=[("PDF files","*.pdf")])
        if not path:
            return
        self.create_pdf_from_rows(rows, path, title=f"Monthly Report {yy}-{ym:02d} - {self.current_username}")
        # also save excel
        df = pd.DataFrame(rows, columns=["ID","Type","Category","Amount","Currency","Converted(Base)","Note","Date"])
        excel_path = path.replace('.pdf', '.xlsx')
        df.to_excel(excel_path, index=False)
        if not auto:
            messagebox.showinfo("Report", f"Report saved: {path} and {excel_path}")

    # -------------------------
    # Backup & Restore
    # -------------------------
    def backup_db(self):
        path = filedialog.asksaveasfilename(defaultextension=".db", initialfile=f"backup_{datetime.now().strftime('%Y%m%d%H%M%S')}.db")
        if not path:
            return
        try:
            conn.commit()
            shutil.copyfile(DB_FILE, path)
            messagebox.showinfo("Backup", f"Database backed up to {path}")
        except Exception as e:
            messagebox.showerror("Error", str(e))

    def restore_db(self):
        path = filedialog.askopenfilename(filetypes=[("DB files","*.db")])
        if not path:
            return
        try:
            global conn, cursor
            conn.close()
            shutil.copyfile(path, DB_FILE)
            # reopen connection
            
            conn = sqlite3.connect(DB_FILE, check_same_thread=False)
            cursor = conn.cursor()
            messagebox.showinfo("Restore", "Database restored. Please restart the app.")
            self.root.quit()
        except Exception as e:
            messagebox.showerror("Error", str(e))

    # -------------------------
    # Search Categories Quick
    # -------------------------
    def search_categories_dialog(self):
        if not self.current_user_id:
            return
        term = simpledialog.askstring("Search Category", "Enter search term:")
        if not term:
            return
        cursor.execute("SELECT name, type FROM categories WHERE user_id=? AND name LIKE ?", (self.current_user_id, f"%{term}%"))
        rows = cursor.fetchall()
        if not rows:
            messagebox.showinfo("No", "No categories found")
            return
        s = "\n".join([f"{r[1]} | {r[0]}" for r in rows])
        messagebox.showinfo("Results", s)

    # -------------------------
    # Logout
    # -------------------------
    def logout(self):
        self.current_user_id = None
        self.current_username = None
        self.settings = {}
        self.build_login_screen()

# -----------------------------
# Run App
# -----------------------------
def main():
    root = tk.Tk()
    app = FinanceApp(root)
    root.mainloop()

if __name__ == "__main__":
    main()
