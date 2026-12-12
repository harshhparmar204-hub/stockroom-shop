"""Stockroom: a local, SQLite-backed shop management web app."""

from __future__ import annotations

import csv
import getpass
import hashlib
import hmac
import io
import json
import re
import math
import os
import secrets
import sqlite3
import sys
from contextlib import contextmanager
from http.cookies import SimpleCookie
from datetime import date, datetime, timedelta
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).parent
DB_PATH = Path(os.environ.get("SHOP_DB_PATH", str(ROOT / "shop.db")))
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
COOKIE_SECURE = os.environ.get("SHOP_SECURE_COOKIES", "0").lower() in ("1", "true", "yes")
SHOP_SETUP_KEY = os.environ.get("SHOP_SETUP_KEY", "")


@contextmanager
def connect():
    db = sqlite3.connect(DB_PATH, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def add_column(db, table, name, definition):
    columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if name not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")


def initialize():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with connect() as db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                sku TEXT NOT NULL UNIQUE, category TEXT NOT NULL DEFAULT 'General',
                price REAL NOT NULL CHECK(price >= 0), stock INTEGER NOT NULL DEFAULT 0 CHECK(stock >= 0),
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS customers (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                phone TEXT DEFAULT '', email TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS suppliers (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                company TEXT DEFAULT '', phone TEXT DEFAULT '', email TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS transactions (
                sale_ref TEXT PRIMARY KEY, customer_id INTEGER REFERENCES customers(id),
                subtotal REAL NOT NULL, discount REAL NOT NULL DEFAULT 0,
                tax REAL NOT NULL DEFAULT 0, total REAL NOT NULL,
                payment_method TEXT NOT NULL DEFAULT 'Cash', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sales (
                id INTEGER PRIMARY KEY AUTOINCREMENT, product_id INTEGER NOT NULL REFERENCES products(id),
                quantity INTEGER NOT NULL, unit_price REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS returns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, sale_id INTEGER NOT NULL REFERENCES sales(id),
                quantity INTEGER NOT NULL, refund_amount REAL NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS purchases (
                id INTEGER PRIMARY KEY AUTOINCREMENT, purchase_ref TEXT NOT NULL UNIQUE,
                supplier_id INTEGER REFERENCES suppliers(id), note TEXT DEFAULT '',
                total REAL NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS purchase_lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT, purchase_id INTEGER NOT NULL REFERENCES purchases(id),
                product_id INTEGER NOT NULL REFERENCES products(id), quantity INTEGER NOT NULL,
                unit_cost REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS expenses (
                id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, category TEXT NOT NULL,
                amount REAL NOT NULL CHECK(amount >= 0), note TEXT DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE, password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'staff' CHECK(role IN ('admin','staff')),
                active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS login_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT NOT NULL,
                client_ip TEXT NOT NULL, success INTEGER NOT NULL, attempted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS shop_settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                action TEXT NOT NULL, details TEXT DEFAULT '', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
        """)
        db.executemany("INSERT OR IGNORE INTO shop_settings(key,value) VALUES(?,?)", [
            ("shop_name", "Stockroom Shop"), ("shop_phone", ""), ("shop_address", ""), ("default_tax", "0")
        ])
        for name, definition in (
            ("cost_price", "REAL NOT NULL DEFAULT 0"),
            ("min_stock", "INTEGER NOT NULL DEFAULT 10"),
            ("active", "INTEGER NOT NULL DEFAULT 1"),
        ):
            add_column(db, "products", name, definition)
        add_column(db, "sales", "sale_ref", "TEXT")
        add_column(db, "sales", "cost_price", "REAL NOT NULL DEFAULT 0")
        for row in db.execute("SELECT id, quantity, unit_price, created_at FROM sales WHERE sale_ref IS NULL").fetchall():
            ref = f"OLD-{row['id']}"
            db.execute("UPDATE sales SET sale_ref=? WHERE id=?", (ref, row["id"]))
            db.execute("INSERT OR IGNORE INTO transactions(sale_ref,subtotal,total,created_at) VALUES(?,?,?,?)",
                       (ref, row["quantity"] * row["unit_price"], row["quantity"] * row["unit_price"], row["created_at"]))
        if db.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0:
            db.executemany(
                "INSERT INTO products(name,sku,category,price,stock,cost_price,min_stock) VALUES(?,?,?,?,?,?,?)",
                [
                    ("Everyday Notebook", "ST-1001", "Stationery", 4.50, 42, 2.10, 10),
                    ("Canvas Tote Bag", "AC-2040", "Accessories", 12.00, 8, 6.00, 10),
                    ("Ceramic Mug", "HM-3102", "Home", 9.75, 16, 4.80, 10),
                    ("Gel Pen Set", "ST-1022", "Stationery", 6.25, 5, 2.65, 10),
                ],
            )


def now_text():
    return datetime.now().isoformat(timespec="seconds")


def new_ref(prefix):
    return f"{prefix}-{datetime.now():%y%m%d}-{secrets.token_hex(3).upper()}"


def number(value, name, minimum=0, whole=False):
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be a finite number.")
    if whole and not numeric.is_integer():
        raise ValueError(f"{name} must be a whole number.")
    result = int(numeric) if whole else numeric
    if result < minimum:
        raise ValueError(f"{name} must be at least {minimum}.")
    return result


PASSWORD_ITERATIONS = 310_000
SESSION_HOURS = 12


def password_hash(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password, encoded):
    try:
        _, iterations, salt, expected = encoded.split("$", 3)
        digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), int(iterations))
        return hmac.compare_digest(digest.hex(), expected)
    except (ValueError, TypeError):
        return False


def audit_event(user_id, action, details=""):
    try:
        with connect() as db:
            db.execute("INSERT INTO audit_logs(user_id,action,details,created_at) VALUES(?,?,?,?)",
                       (user_id, action, details[:500], now_text()))
    except sqlite3.Error:
        pass


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT / "static"), **kwargs)

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; form-action 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'")
        if COOKIE_SECURE:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        super().end_headers()

    def reject_cross_origin_write(self):
        origin=self.headers.get("Origin")
        if not origin:
            return False
        expected=self.headers.get("Host", "")
        if os.environ.get("RENDER"):
            expected=self.headers.get("X-Forwarded-Host", expected)
        if urlparse(origin).netloc.lower()!=expected.lower():
            self.send_json({"error":"Cross-origin requests are not allowed."},403)
            return True
        return False

    def send_json(self, data, status=200, extra_headers=None):
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (extra_headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(payload)

    def session_token(self):
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get("Cookie", ""))
            morsel = cookie.get("stockroom_session")
            return morsel.value if morsel else ""
        except Exception:
            return ""

    def current_user(self):
        token = self.session_token()
        if not token:
            return None
        digest = hashlib.sha256(token.encode()).hexdigest()
        with connect() as db:
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (now_text(),))
            row = db.execute("""
                SELECT u.id,u.name,u.username,u.role,u.active FROM sessions s
                JOIN users u ON u.id=s.user_id WHERE s.token_hash=? AND s.expires_at>?
            """, (digest, now_text())).fetchone()
        return dict(row) if row and row["active"] else None

    def issue_session(self, user_id):
        token = secrets.token_urlsafe(36)
        digest = hashlib.sha256(token.encode()).hexdigest()
        expires = (datetime.now()+timedelta(hours=SESSION_HOURS)).isoformat(timespec="seconds")
        with connect() as db:
            db.execute("INSERT INTO sessions(token_hash,user_id,expires_at) VALUES(?,?,?)", (digest,user_id,expires))
        secure = "; Secure" if COOKIE_SECURE else ""
        return f"stockroom_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_HOURS*3600}{secure}"

    @staticmethod
    def clear_session_cookie():
        secure = "; Secure" if COOKIE_SECURE else ""
        return f"stockroom_session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0{secure}"

    def require_user(self):
        user = self.current_user()
        if not user:
            self.send_json({"error":"Please sign in to continue."},401)
            return None
        self.user = user
        return user

    def require_admin(self):
        user = self.require_user()
        if not user:
            return None
        if user["role"] != "admin":
            self.send_json({"error":"This action is only available to an admin."},403)
            return None
        return user

    def client_fingerprint(self):
        address=self.client_address[0]
        forwarded=self.headers.get("X-Forwarded-For","")
        if os.environ.get("RENDER") and forwarded:
            address=forwarded.split(",",1)[0].strip()
        return hashlib.sha256(address.encode("utf-8")).hexdigest()[:24]

    def read_json(self):
        size = int(self.headers.get("Content-Length", 0))
        if size > 1_000_000:
            raise ValueError("Request is too large.")
        return json.loads(self.rfile.read(size) or b"{}")

    def send_csv(self, filename, headers, rows):
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(headers)
        writer.writerows(rows)
        payload = output.getvalue().encode("utf-8-sig")
        self.send_response(200)
        self.send_header("Content-Type", "text/csv; charset=utf-8")
        self.send_header("Content-Disposition", f"attachment; filename={filename}")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/healthz":
            payload=b"ok"
            self.send_response(200)
            self.send_header("Content-Type","text/plain; charset=utf-8")
            self.send_header("Content-Length",str(len(payload)))
            self.end_headers()
            return self.wfile.write(payload)
        if path == "/api/auth/status":
            with connect() as db:
                count = db.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]
            user = self.current_user()
            return self.send_json({"setup_required":count==0,"setup_key_required":bool(count==0 and SHOP_SETUP_KEY),"user":user})
        if path.startswith("/api/"):
            user = self.require_user()
            if not user:
                return
            if path in ("/api/users", "/api/audit") and user["role"] != "admin":
                return self.send_json({"error":"This page is only available to an admin."},403)
            if user["role"]=="staff" and path in ("/api/suppliers","/api/purchases","/api/expenses","/api/reports","/api/backup.json"):
                return self.send_json({"error":"This section is only available to an admin."},403)
        if path == "/api/settings":
            with connect() as db:
                settings = {r["key"]:r["value"] for r in db.execute("SELECT key,value FROM shop_settings")}
            return self.send_json(settings)
        if path == "/api/users":
            with connect() as db:
                rows = db.execute("SELECT id,name,username,role,active,created_at FROM users ORDER BY name COLLATE NOCASE").fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/audit":
            with connect() as db:
                rows = db.execute("""
                    SELECT a.id,a.action,a.details,a.created_at,COALESCE(u.name,'Former user') AS user_name
                    FROM audit_logs a LEFT JOIN users u ON u.id=a.user_id ORDER BY a.id DESC LIMIT 150
                """).fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/summary":
            today = date.today().isoformat()
            with connect() as db:
                row = db.execute("""
                    SELECT COUNT(*) AS products, COALESCE(SUM(stock),0) AS units,
                    COALESCE(SUM(stock*cost_price),0) AS stock_value,
                    SUM(CASE WHEN stock<=min_stock THEN 1 ELSE 0 END) AS low_stock
                    FROM products WHERE active=1
                """).fetchone()
                sales = db.execute("SELECT COALESCE(SUM(total),0) FROM transactions WHERE date(created_at)=?", (today,)).fetchone()[0]
                returns = db.execute("SELECT COALESCE(SUM(refund_amount),0) FROM returns WHERE date(created_at)=?", (today,)).fetchone()[0]
                orders = db.execute("SELECT COUNT(*) FROM transactions WHERE date(created_at)=?", (today,)).fetchone()[0]
                expenses = db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE date(created_at)=?", (today,)).fetchone()[0]
            return self.send_json({**dict(row), "sales_today": sales, "returns_today": returns,
                                   "net_sales_today": sales-returns, "orders_today": orders, "expenses_today": expenses})
        if path == "/api/products":
            with connect() as db:
                rows = db.execute("SELECT * FROM products WHERE active=1 ORDER BY name COLLATE NOCASE").fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/sales":
            with connect() as db:
                transactions = [dict(r) for r in db.execute("""
                    SELECT t.*, COALESCE(c.name,'Walk-in') AS customer_name
                    FROM transactions t LEFT JOIN customers c ON c.id=t.customer_id
                    ORDER BY t.created_at DESC, t.rowid DESC LIMIT 300
                """).fetchall()]
                lines = db.execute("""
                    SELECT s.id,s.sale_ref,s.product_id,p.name,p.sku,s.quantity,s.unit_price,
                    COALESCE(r.returned,0) AS returned
                    FROM sales s JOIN products p ON p.id=s.product_id
                    LEFT JOIN (SELECT sale_id,SUM(quantity) returned FROM returns GROUP BY sale_id) r ON r.sale_id=s.id
                    ORDER BY s.id
                """).fetchall()
            grouped = {}
            for line in lines:
                item = dict(line); grouped.setdefault(item["sale_ref"], []).append(item)
            for sale in transactions:
                sale["items"] = grouped.get(sale["sale_ref"], [])
            return self.send_json(transactions)
        if path == "/api/customers":
            with connect() as db:
                rows = db.execute("""
                    SELECT c.*,COUNT(DISTINCT t.sale_ref) AS orders,COALESCE(SUM(t.total),0) AS lifetime_value
                    FROM customers c LEFT JOIN transactions t ON t.customer_id=c.id
                    GROUP BY c.id ORDER BY c.name COLLATE NOCASE
                """).fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/suppliers":
            with connect() as db:
                rows = db.execute("SELECT * FROM suppliers ORDER BY name COLLATE NOCASE").fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/expenses":
            with connect() as db:
                rows = db.execute("SELECT * FROM expenses ORDER BY created_at DESC,id DESC LIMIT 300").fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/purchases":
            with connect() as db:
                rows = db.execute("""
                    SELECT p.*,COALESCE(s.name,'Independent') AS supplier_name
                    FROM purchases p LEFT JOIN suppliers s ON s.id=p.supplier_id
                    ORDER BY p.created_at DESC,p.id DESC LIMIT 200
                """).fetchall()
            return self.send_json([dict(r) for r in rows])
        if path == "/api/reports":
            start = date.today()-timedelta(days=6)
            with connect() as db:
                trend = db.execute("""
                    SELECT date(created_at) day,SUM(total) sales FROM transactions
                    WHERE date(created_at)>=? GROUP BY date(created_at) ORDER BY day
                """, (start.isoformat(),)).fetchall()
                top = db.execute("""
                    SELECT p.name,SUM(s.quantity) units,SUM(s.quantity*s.unit_price) revenue
                    FROM sales s JOIN products p ON p.id=s.product_id
                    GROUP BY p.id ORDER BY units DESC LIMIT 5
                """).fetchall()
                costs = db.execute("SELECT COALESCE(SUM(amount),0) FROM expenses WHERE date(created_at)>=?", (start.isoformat(),)).fetchone()[0]
                purchase_cost = db.execute("SELECT COALESCE(SUM(total),0) FROM purchases WHERE date(created_at)>=?", (start.isoformat(),)).fetchone()[0]
                sales_total = db.execute("SELECT COALESCE(SUM(total),0) FROM transactions WHERE date(created_at)>=?", (start.isoformat(),)).fetchone()[0]
            by_day = {r["day"]: r["sales"] for r in trend}
            series = [{"day": (start+timedelta(days=i)).isoformat(), "sales": by_day.get((start+timedelta(days=i)).isoformat(), 0)} for i in range(7)]
            return self.send_json({"trend": series, "top_products": [dict(r) for r in top],
                                   "sales": sales_total, "expenses": costs, "purchases": purchase_cost,
                                   "gross_margin": sales_total-purchase_cost-costs})
        if path == "/api/sales.csv":
            with connect() as db:
                rows = db.execute("""
                    SELECT t.sale_ref,t.created_at,COALESCE(c.name,'Walk-in'),t.payment_method,
                    t.subtotal,t.discount,t.tax,t.total FROM transactions t
                    LEFT JOIN customers c ON c.id=t.customer_id ORDER BY t.created_at DESC
                """).fetchall()
            return self.send_csv("stockroom-sales.csv", ["Receipt", "Date", "Customer", "Payment", "Subtotal", "Discount", "Tax", "Total"], [tuple(r) for r in rows])
        if path == "/api/backup.json":
            with connect() as db:
                backup = {}
                for table in ("products", "customers", "suppliers", "transactions", "sales", "returns", "purchases", "purchase_lines", "expenses"):
                    backup[table] = [dict(r) for r in db.execute(f"SELECT * FROM {table}").fetchall()]
                backup["shop_settings"] = {r["key"]:r["value"] for r in db.execute("SELECT key,value FROM shop_settings")}
                backup["users"] = [dict(r) for r in db.execute("SELECT id,name,username,role,active,created_at FROM users")]
                backup["audit_logs"] = [dict(r) for r in db.execute("SELECT id,user_id,action,details,created_at FROM audit_logs")]
            payload = json.dumps({"app": "Stockroom", "exported_at": now_text(), "data": backup}, ensure_ascii=False, indent=2).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", "attachment; filename=stockroom-backup.json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            return self.wfile.write(payload)
        if path == "/":
            self.path = "/index.html"
        return super().do_GET()

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if self.reject_cross_origin_write():
                return
            body = self.read_json()
            if path == "/api/auth/setup":
                name = str(body.get("name", "")).strip()
                username = str(body.get("username", "")).strip().lower()
                password = str(body.get("password", ""))
                if not name or not re.fullmatch(r"[a-z0-9._-]{3,32}", username):
                    raise ValueError("Enter a name and a 3–32 character username (letters, numbers, dot, dash or underscore).")
                if len(password) < 10:
                    raise ValueError("Use a password with at least 10 characters.")
                if len(password)>128:
                    raise ValueError("Password is too long (maximum 128 characters).")
                if SHOP_SETUP_KEY and not hmac.compare_digest(str(body.get("setup_key","")),SHOP_SETUP_KEY):
                    return self.send_json({"error":"The private owner setup key is incorrect."},403)
                encoded = password_hash(password)
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if db.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]:
                        return self.send_json({"error":"Owner setup has already been completed. Please sign in."},409)
                    cur = db.execute("INSERT INTO users(name,username,password_hash,role) VALUES(?,?,?,'admin')",
                                     (name,username,encoded))
                    if body.get("shop_name"):
                        db.execute("UPDATE shop_settings SET value=? WHERE key='shop_name'",(str(body["shop_name"]).strip()[:100],))
                user_id=cur.lastrowid
                audit_event(user_id,"Account setup","First shop administrator created")
                cookie=self.issue_session(user_id)
                return self.send_json({"ok":True,"user":{"id":user_id,"name":name,"username":username,"role":"admin"}},201,
                                      {"Set-Cookie":cookie})
            if path == "/api/auth/login":
                username=str(body.get("username"," ")).strip().lower()
                password=str(body.get("password",""))
                if not username or not password:
                    raise ValueError("Enter your username and password.")
                if len(password)>128:
                    raise ValueError("Password is too long (maximum 128 characters).")
                client=self.client_fingerprint()
                cutoff=(datetime.now()-timedelta(minutes=10)).isoformat(timespec="seconds")
                with connect() as db:
                    attempts=db.execute("SELECT COUNT(*) FROM login_attempts WHERE username=? AND client_ip=? AND success=0 AND attempted_at>=?",
                                        (username,client,cutoff)).fetchone()[0]
                    if attempts>=5:
                        return self.send_json({"error":"Too many sign-in attempts. Wait 10 minutes and try again."},429)
                    user=db.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE AND active=1",(username,)).fetchone()
                    valid=verify_password(password,user["password_hash"] if user else password_hash("invalid-login-placeholder"))
                    if not (user and valid):
                        db.execute("INSERT INTO login_attempts(username,client_ip,success,attempted_at) VALUES(?,?,0,?)",
                                   (username,client,now_text()))
                        return self.send_json({"error":"Username or password is incorrect."},401)
                    db.execute("DELETE FROM login_attempts WHERE username=? AND client_ip=?",(username,client))
                    db.execute("INSERT INTO login_attempts(username,client_ip,success,attempted_at) VALUES(?,?,1,?)",
                               (username,client,now_text()))
                    user_id=user["id"]
                audit_event(user_id,"Sign in","Successful sign-in")
                cookie=self.issue_session(user_id)
                return self.send_json({"ok":True,"user":{"id":user["id"],"name":user["name"],"username":user["username"],"role":user["role"]}},200,
                                      {"Set-Cookie":cookie})
            user=self.require_user()
            if not user:
                return
            if path == "/api/auth/logout":
                token=self.session_token()
                if token:
                    with connect() as db:
                        db.execute("DELETE FROM sessions WHERE token_hash=?",(hashlib.sha256(token.encode()).hexdigest(),))
                audit_event(user["id"],"Sign out","Session ended")
                return self.send_json({"ok":True},200,{"Set-Cookie":self.clear_session_cookie()})
            if path == "/api/password":
                old_password=str(body.get("current_password",""));new_password=str(body.get("new_password",""))
                with connect() as db:
                    row=db.execute("SELECT password_hash FROM users WHERE id=?",(user["id"],)).fetchone()
                    if not row or not verify_password(old_password,row["password_hash"]):
                        return self.send_json({"error":"Current password is incorrect."},400)
                    if len(new_password)<10:
                        raise ValueError("New password must have at least 10 characters.")
                    if len(new_password)>128:
                        raise ValueError("New password is too long (maximum 128 characters).")
                    db.execute("UPDATE users SET password_hash=? WHERE id=?",(password_hash(new_password),user["id"]))
                    db.execute("DELETE FROM sessions WHERE user_id=?",(user["id"],))
                audit_event(user["id"],"Password changed","All previous sessions ended")
                return self.send_json({"ok":True},200,{"Set-Cookie":self.issue_session(user["id"])})
            if user["role"]=="staff" and path not in ("/api/checkout","/api/returns","/api/customers"):
                return self.send_json({"error":"Ask an admin to perform this action."},403)
            if path == "/api/users":
                if user["role"]!="admin":
                    return self.send_json({"error":"Only an admin can add team members."},403)
                name=str(body.get("name"," ")).strip();username=str(body.get("username"," ")).strip().lower();password=str(body.get("password",""));role=str(body.get("role","staff"))
                if not name or not re.fullmatch(r"[a-z0-9._-]{3,32}",username):
                    raise ValueError("Enter a name and a valid username (3–32 letters, numbers, dot, dash or underscore).")
                if role not in ("admin","staff"):
                    raise ValueError("Choose admin or staff role.")
                if len(password)<10:
                    raise ValueError("Use a password with at least 10 characters.")
                if len(password)>128:
                    raise ValueError("Password is too long (maximum 128 characters).")
                with connect() as db:
                    cur=db.execute("INSERT INTO users(name,username,password_hash,role) VALUES(?,?,?,?)",
                                   (name,username,password_hash(password),role))
                audit_event(user["id"],"Team member added",f"{username} · {role}")
                return self.send_json({"id":cur.lastrowid},201)
            reset_match=re.fullmatch(r"/api/users/(\d+)/reset-password",path)
            if reset_match:
                if user["role"]!="admin":
                    return self.send_json({"error":"Only an admin can reset team passwords."},403)
                new_password=str(body.get("new_password",""))
                if len(new_password)<10:
                    raise ValueError("Temporary password must have at least 10 characters.")
                if len(new_password)>128:
                    raise ValueError("Temporary password is too long (maximum 128 characters).")
                target_id=int(reset_match.group(1))
                with connect() as db:
                    cur=db.execute("UPDATE users SET password_hash=? WHERE id=?",(password_hash(new_password),target_id))
                    if not cur.rowcount:
                        return self.send_json({"error":"Team member not found."},404)
                    db.execute("DELETE FROM sessions WHERE user_id=?",(target_id,))
                audit_event(user["id"],"Team password reset",f"User ID {target_id}; their sessions were ended")
                return self.send_json({"ok":True})
            if path == "/api/products":
                name, sku = str(body.get("name", "")).strip(), str(body.get("sku", "")).strip().upper()
                category = str(body.get("category", "General")).strip() or "General"
                price, stock = number(body["price"], "Price"), number(body["stock"], "Stock", whole=True)
                cost = number(body.get("cost_price", 0), "Cost price")
                min_stock = number(body.get("min_stock", 10), "Low-stock level", whole=True)
                if not name or not sku:
                    raise ValueError("Product name and SKU are required.")
                with connect() as db:
                    cur = db.execute("INSERT INTO products(name,sku,category,price,stock,cost_price,min_stock) VALUES(?,?,?,?,?,?,?)",
                                     (name, sku, category, price, stock, cost, min_stock))
                audit_event(user["id"],"Product added",f"{sku} · {name}")
                return self.send_json({"id": cur.lastrowid}, 201)
            if path == "/api/checkout":
                items = body.get("items", [])
                if not isinstance(items, list) or not items:
                    raise ValueError("Add at least one item to the sale.")
                quantities = {}
                for item in items:
                    pid, qty = int(item["product_id"]), number(item["quantity"], "Quantity", 1, whole=True)
                    quantities[pid] = quantities.get(pid, 0)+qty
                discount_pct = number(body.get("discount_percent", 0), "Discount", 0)
                tax_pct = number(body.get("tax_percent", 0), "Tax", 0)
                if discount_pct > 100 or tax_pct > 100:
                    raise ValueError("Discount and tax must not exceed 100%.")
                customer_id = body.get("customer_id") or None
                payment = str(body.get("payment_method", "Cash"))
                if payment not in ("Cash", "UPI", "Card", "Bank transfer"):
                    raise ValueError("Choose a valid payment method.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    product_rows = {}
                    for pid, qty in quantities.items():
                        p = db.execute("SELECT * FROM products WHERE id=? AND active=1", (pid,)).fetchone()
                        if p is None:
                            raise ValueError("A product in this sale is unavailable.")
                        if p["stock"] < qty:
                            raise ValueError(f"Not enough stock for {p['name']}.")
                        product_rows[pid] = p
                    if customer_id and not db.execute("SELECT 1 FROM customers WHERE id=?", (customer_id,)).fetchone():
                        raise ValueError("Choose a valid customer.")
                    subtotal = sum(product_rows[pid]["price"]*qty for pid, qty in quantities.items())
                    discount = round(subtotal*discount_pct/100, 2)
                    tax = round((subtotal-discount)*tax_pct/100, 2)
                    total = round(subtotal-discount+tax, 2)
                    sale_ref = new_ref("SR")
                    created = now_text()
                    db.execute("INSERT INTO transactions(sale_ref,customer_id,subtotal,discount,tax,total,payment_method,created_at) VALUES(?,?,?,?,?,?,?,?)",
                               (sale_ref, customer_id, subtotal, discount, tax, total, payment, created))
                    for pid, qty in quantities.items():
                        p = product_rows[pid]
                        db.execute("UPDATE products SET stock=stock-?,updated_at=? WHERE id=?", (qty, created, pid))
                        db.execute("INSERT INTO sales(product_id,quantity,unit_price,created_at,sale_ref,cost_price) VALUES(?,?,?,?,?,?)",
                                   (pid, qty, p["price"], created, sale_ref, p["cost_price"]))
                audit_event(user["id"],"Sale completed",f"{sale_ref} · {total:.2f}")
                return self.send_json({"ok": True, "sale_ref": sale_ref, "subtotal": subtotal,
                                       "discount": discount, "tax": tax, "total": total,
                                       "items": len(quantities), "created_at": created}, 201)
            if path == "/api/customers":
                name = str(body.get("name", "")).strip()
                if not name:
                    raise ValueError("Customer name is required.")
                with connect() as db:
                    cur = db.execute("INSERT INTO customers(name,phone,email) VALUES(?,?,?)",
                                     (name, str(body.get("phone", "")).strip(), str(body.get("email", "")).strip()))
                audit_event(user["id"],"Customer added",name)
                return self.send_json({"id": cur.lastrowid}, 201)
            if path == "/api/suppliers":
                name = str(body.get("name", "")).strip()
                if not name:
                    raise ValueError("Supplier name is required.")
                with connect() as db:
                    cur = db.execute("INSERT INTO suppliers(name,company,phone,email) VALUES(?,?,?,?)",
                                     (name, str(body.get("company", "")).strip(), str(body.get("phone", "")).strip(), str(body.get("email", "")).strip()))
                audit_event(user["id"],"Supplier added",name)
                return self.send_json({"id": cur.lastrowid}, 201)
            if path == "/api/expenses":
                title, category = str(body.get("title", "")).strip(), str(body.get("category", "Other")).strip() or "Other"
                amount = number(body["amount"], "Amount", 0.01)
                if not title:
                    raise ValueError("Expense title is required.")
                with connect() as db:
                    cur = db.execute("INSERT INTO expenses(title,category,amount,note) VALUES(?,?,?,?)",
                                     (title, category, amount, str(body.get("note", "")).strip()))
                audit_event(user["id"],"Expense recorded",f"{title} · {amount:.2f}")
                return self.send_json({"id": cur.lastrowid}, 201)
            if path == "/api/purchases":
                items = body.get("items", [])
                if not items:
                    raise ValueError("Add at least one product to the stock receipt.")
                supplier_id = body.get("supplier_id") or None
                total = 0
                parsed = [(int(i["product_id"]), number(i["quantity"], "Quantity", 1, whole=True), number(i["unit_cost"], "Unit cost")) for i in items]
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if supplier_id and not db.execute("SELECT 1 FROM suppliers WHERE id=?", (supplier_id,)).fetchone():
                        raise ValueError("Choose a valid supplier.")
                    for pid, qty, cost in parsed:
                        product = db.execute("SELECT id FROM products WHERE id=? AND active=1", (pid,)).fetchone()
                        if not product:
                            raise ValueError("A product in this receipt is unavailable.")
                        total += qty*cost
                    ref, created = new_ref("PO"), now_text()
                    cur = db.execute("INSERT INTO purchases(purchase_ref,supplier_id,note,total,created_at) VALUES(?,?,?,?,?)",
                                     (ref, supplier_id, str(body.get("note", "")).strip(), total, created))
                    for pid, qty, cost in parsed:
                        db.execute("INSERT INTO purchase_lines(purchase_id,product_id,quantity,unit_cost) VALUES(?,?,?,?)", (cur.lastrowid,pid,qty,cost))
                        db.execute("UPDATE products SET stock=stock+?,cost_price=?,updated_at=? WHERE id=?", (qty,cost,created,pid))
                audit_event(user["id"],"Stock received",f"{ref} · {total:.2f}")
                return self.send_json({"ok": True, "purchase_ref": ref, "total": round(total,2)}, 201)
            if path == "/api/returns":
                sale_id = int(body["sale_id"])
                qty = number(body["quantity"], "Return quantity", 1, whole=True)
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    sale = db.execute("SELECT * FROM sales WHERE id=?",(sale_id,)).fetchone()
                    if not sale:
                        raise ValueError("Sale line not found.")
                    returned = db.execute("SELECT COALESCE(SUM(quantity),0) FROM returns WHERE sale_id=?",(sale_id,)).fetchone()[0]
                    if qty > sale["quantity"]-returned:
                        raise ValueError("Return quantity is greater than the unreturned amount.")
                    receipt = db.execute("SELECT subtotal,total FROM transactions WHERE sale_ref=?",(sale["sale_ref"],)).fetchone()
                    paid_ratio = (receipt["total"]/receipt["subtotal"]) if receipt and receipt["subtotal"] else 1
                    refund = round(qty*sale["unit_price"]*paid_ratio,2)
                    db.execute("INSERT INTO returns(sale_id,quantity,refund_amount) VALUES(?,?,?)", (sale_id,qty,refund))
                    db.execute("UPDATE products SET stock=stock+?,updated_at=? WHERE id=?",(qty,now_text(),sale["product_id"]))
                audit_event(user["id"],"Sale returned",f"Sale line {sale_id} · refund {refund:.2f}")
                return self.send_json({"ok":True,"refund":refund})
            parts = path.strip("/").split("/")
            if len(parts)==4 and parts[0:2]==["api","products"] and parts[3]=="restock":
                pid, qty = int(parts[2]), number(body.get("quantity",0),"Quantity",1,whole=True)
                with connect() as db:
                    cur = db.execute("UPDATE products SET stock=stock+?,updated_at=? WHERE id=? AND active=1",(qty,now_text(),pid))
                if not cur.rowcount:
                    return self.send_json({"error":"Product not found."},404)
                audit_event(user["id"],"Stock adjusted",f"Product {pid} +{qty}")
                return self.send_json({"ok":True})
            return self.send_json({"error":"Not found."},404)
        except sqlite3.IntegrityError as exc:
            detail=str(exc).lower()
            message = "That SKU already exists." if "sku" in detail else "That username is already in use." if "username" in detail else "This record conflicts with saved data."
            return self.send_json({"error":message},409)
        except (KeyError,TypeError,ValueError,json.JSONDecodeError) as exc:
            return self.send_json({"error":str(exc) or "Check the submitted values."},400)

    def do_PUT(self):
        try:
            if self.reject_cross_origin_write():
                return
            parts = urlparse(self.path).path.strip("/").split("/")
            user=self.require_admin()
            if not user:
                return
            if parts==["api","settings"]:
                body=self.read_json()
                allowed={"shop_name","shop_phone","shop_address","default_tax"}
                updates={k:str(v).strip() for k,v in body.items() if k in allowed}
                if "shop_name" in updates and not updates["shop_name"]:
                    raise ValueError("Shop name cannot be empty.")
                if "default_tax" in updates:
                    tax=number(updates["default_tax"],"Default tax",0)
                    if tax>100:
                        raise ValueError("Default tax cannot exceed 100%.")
                    updates["default_tax"]=str(tax)
                with connect() as db:
                    db.executemany("INSERT INTO shop_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   updates.items())
                audit_event(user["id"],"Shop settings updated",", ".join(updates.keys()))
                return self.send_json({"ok":True})
            if len(parts)==3 and parts[:2]==["api","users"]:
                target_id=int(parts[2]);body=self.read_json()
                name=str(body.get("name","")).strip();role=str(body.get("role","staff"));active=int(body.get("active",1))
                if not name or role not in ("admin","staff") or active not in (0,1):
                    raise ValueError("Enter a name, valid role, and active status.")
                if target_id==user["id"] and (not active or role!="admin"):
                    raise ValueError("You cannot disable or demote your own admin account.")
                with connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    cur=db.execute("UPDATE users SET name=?,role=?,active=? WHERE id=?",(name,role,active,target_id))
                    if not cur.rowcount:
                        return self.send_json({"error":"Team member not found."},404)
                    if db.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]==0:
                        raise ValueError("Keep at least one active admin account.")
                    if not active:
                        db.execute("DELETE FROM sessions WHERE user_id=?",(target_id,))
                audit_event(user["id"],"Team access updated",f"User ID {target_id} · {role} · active={active}")
                return self.send_json({"ok":True})
            if len(parts)!=3 or parts[:2]!=["api","products"]:
                return self.send_json({"error":"Not found."},404)
            pid = int(parts[2]); body = self.read_json()
            name, sku = str(body.get("name", "")).strip(), str(body.get("sku", "")).strip().upper()
            category = str(body.get("category", "General")).strip() or "General"
            price, cost = number(body["price"],"Price"), number(body.get("cost_price",0),"Cost price")
            minimum = number(body.get("min_stock",10),"Low-stock level",whole=True)
            if not name or not sku:
                raise ValueError("Product name and SKU are required.")
            with connect() as db:
                cur=db.execute("UPDATE products SET name=?,sku=?,category=?,price=?,cost_price=?,min_stock=?,updated_at=? WHERE id=? AND active=1",
                               (name,sku,category,price,cost,minimum,now_text(),pid))
            if not cur.rowcount:
                return self.send_json({"error":"Product not found."},404)
            audit_event(user["id"],"Product updated",f"SKU {sku}")
            return self.send_json({"ok":True})
        except sqlite3.IntegrityError:
            return self.send_json({"error":"That SKU already exists."},409)
        except (KeyError,TypeError,ValueError,json.JSONDecodeError) as exc:
            return self.send_json({"error":str(exc) or "Check the submitted values."},400)

    def do_DELETE(self):
        try:
            if self.reject_cross_origin_write():
                return
            user=self.require_admin()
            if not user:
                return
            parts=urlparse(self.path).path.strip("/").split("/")
            if len(parts)!=3 or parts[:2]!=["api","products"]:
                return self.send_json({"error":"Not found."},404)
            with connect() as db:
                cur=db.execute("UPDATE products SET active=0,updated_at=? WHERE id=? AND active=1",(now_text(),int(parts[2])))
            if not cur.rowcount:
                return self.send_json({"error":"Product not found."},404)
            audit_event(user["id"],"Product archived",f"Product ID {int(parts[2])}")
            return self.send_json({"ok":True})
        except (TypeError,ValueError):
            return self.send_json({"error":"Invalid product id."},400)

    def log_message(self, fmt, *args):
        print(f"{self.log_date_time_string()} {args[0] if args else ''}")


if __name__ == "__main__":
    initialize()
    if len(sys.argv)>1 and sys.argv[1]=="--reset-password":
        username=input("Admin username: ").strip().lower()
        with connect() as db:
            user=db.execute("SELECT id FROM users WHERE username=? COLLATE NOCASE AND role='admin' AND active=1",(username,)).fetchone()
        if not user:
            raise SystemExit("No active admin account found for that username.")
        password=getpass.getpass("New password (10–128 characters): ")
        confirm=getpass.getpass("Confirm password: ")
        if password!=confirm or not 10<=len(password)<=128:
            raise SystemExit("Passwords did not match or were outside the allowed length.")
        with connect() as db:
            db.execute("UPDATE users SET password_hash=? WHERE id=?",(password_hash(password),user["id"]))
            db.execute("DELETE FROM sessions WHERE user_id=?",(user["id"],))
        print("Password updated. Sign in with the new password.")
        raise SystemExit(0)
    server=ThreadingHTTPServer((HOST,PORT),Handler)
    print(f"Stockroom is live at http://{HOST}:{PORT}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServer stopped.")
        server.server_close()
