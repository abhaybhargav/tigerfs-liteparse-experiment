#!/usr/bin/env python3
"""
Seed the tigerfs_docs database with synthetic users, products, orders, and payments.

Runs SQL via `docker exec tigerfs-pg psql` so no Python DB driver is needed.
"""

import random
import subprocess
import sys
from datetime import datetime, timedelta

CONTAINER = "tigerfs-pg"
DB = "tigerfs_docs"
USER = "tigerfs"
SCHEMA = "public"

CATEGORIES = ["Electronics", "Books", "Clothing", "Home & Garden", "Sports", "Toys", "Food"]
PAYMENT_METHODS = ["credit_card", "debit_card", "paypal", "bank_transfer", "crypto"]
ORDER_STATUSES = ["pending", "confirmed", "shipped", "delivered", "cancelled"]
PAYMENT_STATUSES = ["pending", "completed", "failed", "refunded"]
ROLES = ["customer", "customer", "customer", "customer", "admin", "support"]

FIRST_NAMES = [
    "Alice", "Bob", "Charlie", "Diana", "Eve", "Frank", "Grace", "Hank",
    "Ivy", "Jack", "Karen", "Leo", "Mona", "Nate", "Olivia", "Paul",
    "Quinn", "Rita", "Sam", "Tina", "Uma", "Victor", "Wendy", "Xander",
    "Yara", "Zane", "Aria", "Blake", "Cora", "Derek",
]
LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller",
    "Davis", "Martinez", "Lopez", "Wilson", "Anderson", "Thomas", "Taylor",
    "Moore", "Jackson", "Martin", "Lee", "Perez", "White",
]
PRODUCT_ADJECTIVES = ["Premium", "Basic", "Deluxe", "Ultra", "Compact", "Pro", "Eco", "Smart"]
PRODUCT_NOUNS = [
    "Headphones", "Keyboard", "Backpack", "Notebook", "Lamp", "Charger",
    "Watch", "Sneakers", "Blender", "Camera", "Tablet", "Speaker",
    "Jacket", "Yoga Mat", "Coffee Maker", "Drone", "Sunglasses", "Toolbox",
    "Water Bottle", "Puzzle Set",
]


def rand_date(start_year=2024) -> str:
    start = datetime(start_year, 1, 1)
    offset = random.randint(0, 500)
    dt = start + timedelta(days=offset, hours=random.randint(0, 23), minutes=random.randint(0, 59))
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def esc(val: str) -> str:
    return val.replace("'", "''")


def build_sql(
    n_users: int = 30,
    n_products: int = 40,
    n_orders: int = 120,
) -> str:
    lines = []

    lines.append(f"""
DROP TABLE IF EXISTS {SCHEMA}.payments CASCADE;
DROP TABLE IF EXISTS {SCHEMA}.orders CASCADE;
DROP TABLE IF EXISTS {SCHEMA}.products CASCADE;
DROP TABLE IF EXISTS {SCHEMA}.users CASCADE;

CREATE TABLE {SCHEMA}.users (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE,
    role TEXT NOT NULL DEFAULT 'customer',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE {SCHEMA}.products (
    id SERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    price NUMERIC(10,2) NOT NULL,
    category TEXT NOT NULL,
    stock INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE {SCHEMA}.orders (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES {SCHEMA}.users(id),
    product_id INTEGER NOT NULL REFERENCES {SCHEMA}.products(id),
    quantity INTEGER NOT NULL DEFAULT 1,
    total NUMERIC(10,2) NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE {SCHEMA}.payments (
    id SERIAL PRIMARY KEY,
    order_id INTEGER NOT NULL REFERENCES {SCHEMA}.orders(id),
    amount NUMERIC(10,2) NOT NULL,
    method TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    paid_at TIMESTAMPTZ
);
""")

    # --- Users ---
    used_emails: set[str] = set()
    users = []
    for _ in range(n_users):
        first = random.choice(FIRST_NAMES)
        last = random.choice(LAST_NAMES)
        name = f"{first} {last}"
        base_email = f"{first.lower()}.{last.lower()}@example.com"
        email = base_email
        counter = 2
        while email in used_emails:
            email = f"{first.lower()}.{last.lower()}{counter}@example.com"
            counter += 1
        used_emails.add(email)
        role = random.choice(ROLES)
        created = rand_date()
        users.append((name, email, role, created))

    lines.append(f"INSERT INTO {SCHEMA}.users (name, email, role, created_at) VALUES")
    rows = []
    for name, email, role, created in users:
        rows.append(f"  ('{esc(name)}', '{esc(email)}', '{role}', '{created}')")
    lines.append(",\n".join(rows) + ";\n")

    # --- Products ---
    used_names: set[str] = set()
    products = []
    for _ in range(n_products):
        while True:
            pname = f"{random.choice(PRODUCT_ADJECTIVES)} {random.choice(PRODUCT_NOUNS)}"
            if pname not in used_names:
                used_names.add(pname)
                break
        desc = f"High-quality {pname.lower()} for everyday use."
        price = round(random.uniform(9.99, 499.99), 2)
        cat = random.choice(CATEGORIES)
        stock = random.randint(0, 500)
        created = rand_date()
        products.append((pname, desc, price, cat, stock, created))

    lines.append(f"INSERT INTO {SCHEMA}.products (name, description, price, category, stock, created_at) VALUES")
    rows = []
    for pname, desc, price, cat, stock, created in products:
        rows.append(f"  ('{esc(pname)}', '{esc(desc)}', {price}, '{cat}', {stock}, '{created}')")
    lines.append(",\n".join(rows) + ";\n")

    # --- Orders ---
    orders = []
    for _ in range(n_orders):
        uid = random.randint(1, n_users)
        pid = random.randint(1, n_products)
        qty = random.randint(1, 5)
        product_price = products[pid - 1][2]
        total = round(product_price * qty, 2)
        status = random.choice(ORDER_STATUSES)
        created = rand_date()
        orders.append((uid, pid, qty, total, status, created))

    lines.append(f"INSERT INTO {SCHEMA}.orders (user_id, product_id, quantity, total, status, created_at) VALUES")
    rows = []
    for uid, pid, qty, total, status, created in orders:
        rows.append(f"  ({uid}, {pid}, {qty}, {total}, '{status}', '{created}')")
    lines.append(",\n".join(rows) + ";\n")

    # --- Payments (one per non-cancelled order) ---
    lines.append(f"INSERT INTO {SCHEMA}.payments (order_id, amount, method, status, paid_at) VALUES")
    rows = []
    for i, (uid, pid, qty, total, status, created) in enumerate(orders, start=1):
        if status == "cancelled":
            continue
        method = random.choice(PAYMENT_METHODS)
        if status == "delivered":
            pstatus = "completed"
        elif status == "pending":
            pstatus = random.choice(["pending", "completed"])
        else:
            pstatus = random.choice(PAYMENT_STATUSES)
        paid_at = f"'{rand_date()}'" if pstatus == "completed" else "NULL"
        rows.append(f"  ({i}, {total}, '{method}', '{pstatus}', {paid_at})")
    lines.append(",\n".join(rows) + ";\n")

    return "\n".join(lines)


def main():
    n_users = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    n_products = int(sys.argv[2]) if len(sys.argv) > 2 else 40
    n_orders = int(sys.argv[3]) if len(sys.argv) > 3 else 120

    print(f"Generating: {n_users} users, {n_products} products, {n_orders} orders ...")
    sql = build_sql(n_users, n_products, n_orders)

    result = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "psql", "-U", USER, "-d", DB],
        input=sql,
        capture_output=True,
        text=True,
    )

    if result.returncode != 0:
        print(f"ERROR:\n{result.stderr}", file=sys.stderr)
        sys.exit(1)

    print("Done. Tables created and seeded:")
    for line in result.stdout.strip().splitlines():
        if line.startswith("INSERT") or line.startswith("CREATE") or line.startswith("DROP"):
            print(f"  {line}")


if __name__ == "__main__":
    main()
