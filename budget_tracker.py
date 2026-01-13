import tkinter as tk
from tkinter import ttk, messagebox
import sqlite3
import matplotlib.pyplot as plt
from datetime import datetime

# ==============================
# Database Setup
# ==============================
conn = sqlite3.connect("finance.db")
cursor = conn.cursor()
cursor.execute("""
CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    category TEXT NOT NULL,
    amount REAL NOT NULL,
    date TEXT NOT NULL
)
""")
conn.commit()

# ==============================
# Functions
# ==============================
def add_transaction():
    t_type = type_var.get()
    category = category_var.get()
    amount = amount_var.get()

    if not amount or not category:
        messagebox.showerror("Error", "Please fill all fields")
        return

    try:
        amount = float(amount)
    except ValueError:
        messagebox.showerror("Error", "Amount must be a number")
        return

    date = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cursor.execute("INSERT INTO transactions (type, category, amount, date) VALUES (?, ?, ?, ?)",
                   (t_type, category, amount, date))
    conn.commit()
    messagebox.showinfo("Success", f"{t_type} added successfully")
    amount_var.set("")
    category_var.set("")
    show_transactions()

def show_transactions():
    for row in tree.get_children():
        tree.delete(row)

    cursor.execute("SELECT type, category, amount, date FROM transactions ORDER BY date DESC")
    rows = cursor.fetchall()
    for r in rows:
        tree.insert("", tk.END, values=r)

    update_balance()

def update_balance():
    cursor.execute("SELECT SUM(amount) FROM transactions WHERE type='Income'")
    income = cursor.fetchone()[0] or 0

    cursor.execute("SELECT SUM(amount) FROM transactions WHERE type='Expense'")
    expense = cursor.fetchone()[0] or 0

    balance = income - expense
    balance_label.config(text=f"Balance: {balance:.2f}")

def show_chart():
    cursor.execute("SELECT category, SUM(amount) FROM transactions WHERE type='Expense' GROUP BY category")
    data = cursor.fetchall()

    if not data:
        messagebox.showinfo("Info", "No expense data to display")
        return

    categories = [row[0] for row in data]
    amounts = [row[1] for row in data]

    plt.figure(figsize=(6, 6))
    plt.pie(amounts, labels=categories, autopct="%1.1f%%")
    plt.title("Expense Distribution")
    plt.show()

# ==============================
# GUI Setup
# ==============================
root = tk.Tk()
root.title("Personal Finance & Budget Tracker")
root.geometry("700x500")
root.configure(bg="#f5f5f5")

# Input Frame
input_frame = tk.Frame(root, bg="#f5f5f5")
input_frame.pack(pady=10)

type_var = tk.StringVar(value="Income")
category_var = tk.StringVar()
amount_var = tk.StringVar()

ttk.Label(input_frame, text="Type:").grid(row=0, column=0, padx=5)
ttk.OptionMenu(input_frame, type_var, "Income", "Income", "Expense").grid(row=0, column=1, padx=5)

ttk.Label(input_frame, text="Category:").grid(row=0, column=2, padx=5)
ttk.Entry(input_frame, textvariable=category_var).grid(row=0, column=3, padx=5)

ttk.Label(input_frame, text="Amount:").grid(row=0, column=4, padx=5)
ttk.Entry(input_frame, textvariable=amount_var).grid(row=0, column=5, padx=5)

ttk.Button(input_frame, text="Add", command=add_transaction).grid(row=0, column=6, padx=5)

# Balance
balance_label = ttk.Label(root, text="Balance: 0.00", font=("Arial", 14))
balance_label.pack(pady=5)

# Treeview for transactions
tree_frame = tk.Frame(root)
tree_frame.pack(pady=10, fill="both", expand=True)

columns = ("Type", "Category", "Amount", "Date")
tree = ttk.Treeview(tree_frame, columns=columns, show="headings")
for col in columns:
    tree.heading(col, text=col)
    tree.column(col, width=150)

tree.pack(fill="both", expand=True)

# Buttons
btn_frame = tk.Frame(root, bg="#f5f5f5")
btn_frame.pack(pady=5)

ttk.Button(btn_frame, text="Show Transactions", command=show_transactions).grid(row=0, column=0, padx=10)
ttk.Button(btn_frame, text="Show Chart", command=show_chart).grid(row=0, column=1, padx=10)

show_transactions()

root.mainloop()
