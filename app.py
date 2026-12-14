from flask import Flask, render_template, request, redirect, url_for, flash, session, send_from_directory, send_file, abort
import mysql.connector
from mysql.connector import Error
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
from functools import wraps
from datetime import date
from calendar import month_abbr
from decimal import Decimal, InvalidOperation
import os, uuid, io, csv, re, json, time
from datetime import datetime
from collections import defaultdict

app = Flask(__name__)
app.secret_key = os.getenv("SMARTBUDGET_SECRET", "change-this-secret-before-deployment")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, "static", "receipts")
STOCK_IMPORT_FOLDER = os.path.join(BASE_DIR, "instance", "stock_imports")
os.makedirs(UPLOAD_FOLDER, exist_ok=True)
os.makedirs(STOCK_IMPORT_FOLDER, exist_ok=True)
ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "pdf"}


def connect_db():
    return mysql.connector.connect(
        host=os.getenv("DB_HOST", "localhost"),
        port=int(os.getenv("DB_PORT", "3307")),
        user=os.getenv("DB_USER", "root"),
        password=os.getenv("DB_PASSWORD", "7ghari#&"),
        database=os.getenv("DB_NAME", "smart_budget")
    )


def ensure_admin_account():
    """Set up the requested starter admin once, without resetting it on every login."""
    db = connect_db()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("""CREATE TABLE IF NOT EXISTS smartbudget_settings (
            setting_key VARCHAR(100) PRIMARY KEY,
            setting_value VARCHAR(255) NOT NULL
        )""")
        cursor.execute("SELECT setting_value FROM smartbudget_settings WHERE setting_key=%s",
                       ("admin_bootstrap_v1",))
        setup_done = cursor.fetchone()
        if not setup_done:
            cursor.execute("SELECT user_id FROM users WHERE username=%s", ("admin",))
            admin = cursor.fetchone()
            starter_hash = generate_password_hash("1234")
            if admin:
                cursor.execute("UPDATE users SET password_hash=%s, role='admin' WHERE user_id=%s",
                               (starter_hash, admin["user_id"]))
            else:
                cursor.execute(
                    "INSERT INTO users (username, password_hash, role) VALUES (%s, %s, %s)",
                    ("admin", starter_hash, "admin")
                )
            cursor.execute("INSERT INTO smartbudget_settings (setting_key, setting_value) VALUES (%s, %s)",
                           ("admin_bootstrap_v1", "done"))
            db.commit()
    finally:
        cursor.close()
        db.close()


def login_required(function):
    @wraps(function)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            flash("Please log in to continue.", "warning")
            return redirect(url_for("login"))
        return function(*args, **kwargs)
    return wrapper


def admin_required(function):
    @wraps(function)
    @login_required
    def wrapper(*args, **kwargs):
        if session.get("role") != "admin":
            abort(403)
        return function(*args, **kwargs)
    return wrapper


def current_user():
    db = connect_db()
    cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("SELECT user_id, username, role, created_at FROM users WHERE user_id=%s", (session["user_id"],))
        return cursor.fetchone()
    finally:
        cursor.close(); db.close()


def fetch_all(query, values=()):
    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        cursor.execute(query, values)
        return cursor.fetchall()
    finally:
        cursor.close(); db.close()


def ensure_stock_tables(cursor):
    """Create each user's private inventory and stock-sale history tables."""
    cursor.execute("""CREATE TABLE IF NOT EXISTS stock_products (
        product_id INT AUTO_INCREMENT PRIMARY KEY, user_id INT NOT NULL,
        product_name VARCHAR(150) NOT NULL, quantity INT NOT NULL DEFAULT 0,
        buying_price DECIMAL(12,2) NOT NULL DEFAULT 0,
        selling_price DECIMAL(12,2) NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        UNIQUE KEY unique_user_product (user_id, product_name), INDEX idx_stock_user (user_id)
    ) ENGINE=InnoDB""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS stock_sales (
        sale_id INT AUTO_INCREMENT PRIMARY KEY, user_id INT NOT NULL, product_id INT NOT NULL,
        income_id INT NOT NULL, quantity_sold INT NOT NULL, unit_price DECIMAL(12,2) NOT NULL,
        sale_date DATE NOT NULL, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_stock_sales_user (user_id), INDEX idx_stock_sales_income (income_id)
    ) ENGINE=InnoDB""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS stock_out_records (
        record_id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        product_id INT NOT NULL,
        quantity_out INT NOT NULL,
        unit_price DECIMAL(12,2) NOT NULL DEFAULT 0,
        reason VARCHAR(100) NOT NULL,
        movement_date DATE NOT NULL,
        product_name_snapshot VARCHAR(150) NULL,
        unit_cost DECIMAL(12,2) NULL,
        legacy_sale_id INT NULL UNIQUE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        INDEX idx_stock_out_user (user_id),
        INDEX idx_stock_out_product (product_id)
    ) ENGINE=InnoDB""")
    # Safe, additive migration for databases created by earlier versions.
    cursor.execute("SHOW COLUMNS FROM stock_out_records")
    existing_columns = set()
    for column in cursor.fetchall():
        existing_columns.add(column.get("Field") if isinstance(column, dict) else column[0])
    if "product_name_snapshot" not in existing_columns:
        cursor.execute("ALTER TABLE stock_out_records ADD COLUMN product_name_snapshot VARCHAR(150) NULL")
    if "unit_cost" not in existing_columns:
        cursor.execute("ALTER TABLE stock_out_records ADD COLUMN unit_cost DECIMAL(12,2) NULL")

    # Preserve sales already recorded by earlier SmartBudget versions in the new Stock Out history.
    cursor.execute("SHOW TABLES LIKE 'stock_sales'")
    if cursor.fetchone():
        cursor.execute("""INSERT IGNORE INTO stock_out_records
            (legacy_sale_id, user_id, product_id, quantity_out, unit_price, reason, movement_date)
            SELECT sale_id, user_id, product_id, quantity_sold, unit_price, 'Sale', sale_date
            FROM stock_sales""")
    # Preserve a readable product label for older records. Their historical purchase cost is
    # intentionally left NULL because the old schema did not store that value at sale time.
    cursor.execute("""UPDATE stock_out_records o
        LEFT JOIN stock_products p ON p.product_id=o.product_id AND p.user_id=o.user_id
        SET o.product_name_snapshot=COALESCE(o.product_name_snapshot, p.product_name)
        WHERE o.product_name_snapshot IS NULL""")


def allowed_file(filename):
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


def get_goal_columns(cursor):
    cursor.execute("SHOW COLUMNS FROM savings_goals")
    existing = {row[0] for row in cursor.fetchall()}
    return existing


def load_records(user_id=None, all_users=False):
    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        if all_users:
            users = fetch_all("SELECT user_id, username, role, created_at FROM users ORDER BY user_id")
            cursor.execute("SELECT * FROM incomes ORDER BY income_date DESC")
            incomes = cursor.fetchall()
            cursor.execute("SELECT * FROM expenses ORDER BY expense_date DESC")
            expenses = cursor.fetchall()
            cursor.execute("SELECT * FROM savings_goals ORDER BY user_id")
            goals = cursor.fetchall()
        else:
            users = []
            cursor.execute("SELECT * FROM incomes WHERE user_id=%s ORDER BY income_date DESC", (user_id,))
            incomes = cursor.fetchall()
            cursor.execute("SELECT * FROM expenses WHERE user_id=%s ORDER BY expense_date DESC", (user_id,))
            expenses = cursor.fetchall()
            cursor.execute("SELECT * FROM savings_goals WHERE user_id=%s ORDER BY user_id", (user_id,))
            goals = cursor.fetchall()
        return users, incomes, expenses, goals
    finally:
        cursor.close(); db.close()


@app.route("/")
def index():
    if not session.get("user_id"):
        return redirect(url_for("login"))
    return redirect(url_for("admin_dashboard" if session.get("role") == "admin" else "user_dashboard"))


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        if len(username) < 3:
            flash("Username must contain at least 3 characters.", "error")
        elif len(password) < 6:
            flash("Password must contain at least 6 characters.", "error")
        elif password != confirm:
            flash("The passwords do not match.", "error")
        else:
            db = connect_db(); cursor = db.cursor()
            try:
                cursor.execute("INSERT INTO users (username, password_hash, role) VALUES (%s, %s, 'user')",
                               (username, generate_password_hash(password)))
                db.commit()
                flash("Account created. You can now log in.", "success")
                return redirect(url_for("login"))
            except Error as error:
                db.rollback()
                flash("Could not register. That username may already be taken.", "error")
            finally:
                cursor.close(); db.close()
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        db = None; cursor = None
        try:
            ensure_admin_account()
            db = connect_db(); cursor = db.cursor(dictionary=True)
            cursor.execute("SELECT user_id, username, password_hash, role FROM users WHERE username=%s", (username,))
            user = cursor.fetchone()
            if user and check_password_hash(user["password_hash"], password):
                session.clear()
                session["user_id"] = user["user_id"]
                session["username"] = user["username"]
                session["role"] = user["role"]
                return redirect(url_for("admin_dashboard" if user["role"] == "admin" else "user_dashboard"))
            flash("Incorrect username or password.", "error")
        except Error as error:
            flash("Database connection failed: " + str(error), "error")
        finally:
            if cursor: cursor.close()
            if db: db.close()
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("login"))


@app.route("/admin")
@admin_required
def admin_dashboard():
    """Platform-wide inventory overview for the administrator."""
    db = connect_db()
    cursor = db.cursor(dictionary=True)
    try:
        ensure_stock_tables(cursor)
        cursor.execute("""CREATE TABLE IF NOT EXISTS admin_activity_logs (
            log_id BIGINT AUTO_INCREMENT PRIMARY KEY,
            admin_id INT NULL,
            action_name VARCHAR(80) NOT NULL,
            target_user_id INT NULL,
            details VARCHAR(500) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            INDEX idx_admin_logs_created (created_at)
        ) ENGINE=InnoDB""")
        db.commit()

        cursor.execute("SELECT user_id, username, role, created_at FROM users ORDER BY user_id DESC")
        users = cursor.fetchall()

        cursor.execute("""SELECT COUNT(*) AS product_count,
            COALESCE(SUM(quantity), 0) AS stock_units,
            COALESCE(SUM(quantity * buying_price), 0) AS stock_value,
            COALESCE(SUM(CASE WHEN quantity <= 5 THEN 1 ELSE 0 END), 0) AS low_stock_count,
            COALESCE(SUM(CASE WHEN quantity = 0 THEN 1 ELSE 0 END), 0) AS out_of_stock_count
            FROM stock_products""")
        inventory_stats = cursor.fetchone() or {}

        cursor.execute("""SELECT COUNT(*) AS movement_count,
            COALESCE(SUM(quantity_out), 0) AS units_out,
            COALESCE(SUM(CASE WHEN reason='Sale' THEN quantity_out * unit_price ELSE 0 END), 0) AS sales_value
            FROM stock_out_records""")
        movement_stats = cursor.fetchone() or {}

        cursor.execute("""SELECT p.product_id, p.user_id, u.username, p.product_name,
            p.quantity, p.buying_price, p.selling_price, p.created_at
            FROM stock_products p
            LEFT JOIN users u ON u.user_id=p.user_id
            ORDER BY (p.quantity <= 5) DESC, p.quantity ASC, p.product_name ASC
            LIMIT 150""")
        inventory_items = cursor.fetchall()

        cursor.execute("""SELECT o.record_id, o.user_id, u.username,
            COALESCE(o.product_name_snapshot, p.product_name, 'Product removed') AS product_name,
            o.quantity_out, o.unit_price, o.reason, o.movement_date
            FROM stock_out_records o
            LEFT JOIN stock_products p ON p.product_id=o.product_id AND p.user_id=o.user_id
            LEFT JOIN users u ON u.user_id=o.user_id
            ORDER BY o.movement_date DESC, o.record_id DESC
            LIMIT 30""")
        recent_movements = cursor.fetchall()

        cursor.execute("""SELECT DATE_FORMAT(movement_date, '%Y-%m') AS month_key,
            DATE_FORMAT(movement_date, '%b %Y') AS month_label,
            COALESCE(SUM(quantity_out), 0) AS units_out,
            COALESCE(SUM(CASE WHEN reason='Sale' THEN quantity_out * unit_price ELSE 0 END), 0) AS sales_value
            FROM stock_out_records
            WHERE movement_date >= DATE_SUB(CURDATE(), INTERVAL 5 MONTH)
            GROUP BY DATE_FORMAT(movement_date, '%Y-%m'), DATE_FORMAT(movement_date, '%b %Y')
            ORDER BY month_key ASC""")
        monthly_stats = cursor.fetchall()

        cursor.execute("""SELECT p.product_name, u.username, SUM(p.quantity) AS quantity,
            SUM(p.quantity * p.buying_price) AS stock_value
            FROM stock_products p LEFT JOIN users u ON u.user_id=p.user_id
            GROUP BY p.product_id, p.product_name, u.username
            ORDER BY stock_value DESC LIMIT 5""")
        top_inventory = cursor.fetchall()

        cursor.execute("""SELECT l.log_id, l.action_name, l.target_user_id, l.details,
            l.created_at, a.username AS admin_username
            FROM admin_activity_logs l LEFT JOIN users a ON a.user_id=l.admin_id
            ORDER BY l.created_at DESC, l.log_id DESC LIMIT 100""")
        activity_logs = cursor.fetchall()
    finally:
        cursor.close()
        db.close()

    return render_template(
        "admin_dashboard.html", users=users, inventory_stats=inventory_stats,
        movement_stats=movement_stats, inventory_items=inventory_items,
        recent_movements=recent_movements, monthly_stats=monthly_stats,
        top_inventory=top_inventory, activity_logs=activity_logs,
        today=date.today().isoformat()
    )


@app.route("/admin/reports/inventory.csv")
@admin_required
def download_admin_inventory_csv():
    """Download a platform-wide inventory CSV for administrator review."""
    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        ensure_stock_tables(cursor)
        cursor.execute("""SELECT p.product_id, u.username, p.product_name, p.quantity,
            p.buying_price, p.selling_price, (p.quantity*p.buying_price) AS stock_cost_value,
            p.created_at FROM stock_products p LEFT JOIN users u ON u.user_id=p.user_id
            ORDER BY u.username, p.product_name""")
        rows = cursor.fetchall()
    finally:
        cursor.close(); db.close()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Product ID", "Owner", "Product", "Quantity", "Buying price", "Selling price", "Stock cost value", "Created"])
    for row in rows:
        writer.writerow([row["product_id"], row["username"] or "Account removed", row["product_name"],
                         row["quantity"], row["buying_price"], row["selling_price"],
                         row["stock_cost_value"], row["created_at"]])
    buffer = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    buffer.seek(0)
    return send_file(buffer, mimetype="text/csv", as_attachment=True,
                     download_name=f"smartbudget_inventory_{date.today().isoformat()}.csv")


@app.route("/dashboard")
@login_required
def user_dashboard():
    if session.get("role") == "admin":
        return redirect(url_for("admin_dashboard"))
    user = current_user()
    if not user:
        session.clear()
        return redirect(url_for("login"))

    db = connect_db()
    cursor = db.cursor(dictionary=True)
    try:
        ensure_stock_tables(cursor)
        db.commit()
        cursor.execute("SELECT * FROM stock_products WHERE user_id=%s ORDER BY product_name", (session["user_id"],))
        stock_products = cursor.fetchall()
        cursor.execute("""SELECT o.*, COALESCE(o.product_name_snapshot, p.product_name, 'Product removed') AS product_name
            FROM stock_out_records o
            LEFT JOIN stock_products p ON p.product_id=o.product_id
            WHERE o.user_id=%s
            ORDER BY o.movement_date DESC, o.record_id DESC""", (session["user_id"],))
        stock_out_records = cursor.fetchall()
    finally:
        cursor.close()
        db.close()

    _, _, _, goals = load_records(user_id=session["user_id"])
    stock_units = sum(int(item.get("quantity") or 0) for item in stock_products)
    stock_value = sum((Decimal(str(item.get("quantity") or 0)) * Decimal(str(item.get("buying_price") or 0))
                       for item in stock_products), Decimal("0"))
    total_stock_out = sum(int(row.get("quantity_out") or 0) for row in stock_out_records)
    today = date.today()

    # Inventory report filters default to the current month and never include another user's data.
    default_report_start = today.replace(day=1)
    try:
        report_start = date.fromisoformat(request.args.get("report_start", default_report_start.isoformat()))
        report_end = date.fromisoformat(request.args.get("report_end", today.isoformat()))
        if report_start > report_end:
            raise ValueError("The start date must be on or before the end date.")
        if report_end > today:
            raise ValueError("The report end date cannot be in the future.")
    except ValueError as error:
        flash("Invalid report dates: " + str(error), "warning")
        report_start, report_end = default_report_start, today
    report_reason = request.args.get("report_reason", "All")
    allowed_report_reasons = {"All", "Sale", "Damaged", "Internal use", "Other"}
    if report_reason not in allowed_report_reasons:
        report_reason = "All"
    report_records = []
    for row in stock_out_records:
        movement_day = row.get("movement_date")
        if isinstance(movement_day, datetime):
            movement_day = movement_day.date()
        elif not isinstance(movement_day, date):
            try:
                movement_day = date.fromisoformat(str(movement_day)[:10])
            except (TypeError, ValueError):
                continue
        if report_start <= movement_day <= report_end and (report_reason == "All" or row.get("reason") == report_reason):
            report_records.append(row)

    report_units = sum(int(r.get("quantity_out") or 0) for r in report_records)
    report_sale_rows = [r for r in report_records if r.get("reason") == "Sale"]
    report_sale_units = sum(int(r.get("quantity_out") or 0) for r in report_sale_rows)
    report_sales_revenue = sum((Decimal(str(r.get("unit_price") or 0)) * int(r.get("quantity_out") or 0) for r in report_sale_rows), Decimal("0"))
    report_cost_rows = [r for r in report_sale_rows if r.get("unit_cost") is not None]
    report_known_cost = sum((Decimal(str(r.get("unit_cost") or 0)) * int(r.get("quantity_out") or 0) for r in report_cost_rows), Decimal("0"))
    report_known_revenue = sum((Decimal(str(r.get("unit_price") or 0)) * int(r.get("quantity_out") or 0) for r in report_cost_rows), Decimal("0"))
    report_cost_coverage = round((sum(int(r.get("quantity_out") or 0) for r in report_cost_rows) / report_sale_units) * 100, 1) if report_sale_units else 100.0
    report_gross_profit = report_known_revenue - report_known_cost
    reason_totals = []
    for reason_name in ("Sale", "Damaged", "Internal use", "Other"):
        reason_rows = [r for r in report_records if r.get("reason") == reason_name]
        qty = sum(int(r.get("quantity_out") or 0) for r in reason_rows)
        if qty:
            reason_totals.append({"name": reason_name, "quantity": qty, "percent": round(qty / report_units * 100, 1) if report_units else 0})
    product_totals_map = {}
    for r in report_records:
        key = (r.get("product_id"), r.get("product_name") or "Product removed")
        product_totals_map.setdefault(key, {"name": key[1], "quantity": 0, "sales": Decimal("0")})
        product_totals_map[key]["quantity"] += int(r.get("quantity_out") or 0)
        if r.get("reason") == "Sale":
            product_totals_map[key]["sales"] += Decimal(str(r.get("unit_price") or 0)) * int(r.get("quantity_out") or 0)
    report_top_products = sorted(product_totals_map.values(), key=lambda x: (x["quantity"], x["sales"]), reverse=True)[:5]
    goal_progress = []
    for goal in goals:
        target = Decimal(str(goal.get("target_amount") or goal.get("goal_amount") or goal.get("target_value") or 0))
        saved = Decimal(str(goal.get("current_amount") or goal.get("saved_amount") or goal.get("amount_saved") or 0))
        goal_progress.append({
            "name": str(goal.get("goal_name") or goal.get("goal_title") or goal.get("name") or goal.get("title") or "Savings goal"),
            "target": float(target), "saved": float(saved),
            "percent": min(100, round(float(saved / target * 100), 1)) if target > 0 else 0
        })

    return render_template("user_dashboard.html", user=user, goals=goals, goal_progress=goal_progress,
                           goal_pk=get_primary_key("savings_goals"), today=today.isoformat(),
                           stock_products=stock_products, stock_units=stock_units,
                           stock_value=stock_value, stock_out_records=stock_out_records,
                           total_stock_out=total_stock_out, report_records=report_records,
                           report_start=report_start.isoformat(), report_end=report_end.isoformat(),
                           report_reason=report_reason, report_units=report_units,
                           report_sale_units=report_sale_units, report_sales_revenue=report_sales_revenue,
                           report_known_cost=report_known_cost, report_gross_profit=report_gross_profit,
                           report_cost_coverage=report_cost_coverage, report_cost_rows_count=len(report_cost_rows),
                           reason_totals=reason_totals, report_top_products=report_top_products)


@app.route("/reports/stock.pdf")
@login_required
def download_stock_report():
    """Download a date-filtered stock movement report for the signed-in user only."""
    if session.get("role") == "admin":
        abort(403)
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
        from xml.sax.saxutils import escape
    except ImportError:
        return ("PDF report support is not installed. Run: python -m pip install reportlab", 500)

    today = date.today()
    try:
        start = date.fromisoformat(request.args.get("start", today.replace(day=1).isoformat()))
        end = date.fromisoformat(request.args.get("end", today.isoformat()))
        if start > end or end > today:
            raise ValueError
    except ValueError:
        abort(400, description="Choose a valid report date range ending today or earlier.")
    reason = request.args.get("reason", "All")
    if reason not in {"All", "Sale", "Damaged", "Internal use", "Other"}:
        abort(400, description="Choose a valid stock-out reason.")

    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        ensure_stock_tables(cursor)
        query = """SELECT o.*, COALESCE(o.product_name_snapshot, p.product_name, 'Product removed') AS product_name
                   FROM stock_out_records o LEFT JOIN stock_products p ON p.product_id=o.product_id
                   WHERE o.user_id=%s AND o.movement_date BETWEEN %s AND %s"""
        values = [session["user_id"], start, end]
        if reason != "All":
            query += " AND o.reason=%s"; values.append(reason)
        query += " ORDER BY o.movement_date, o.record_id"
        cursor.execute(query, tuple(values)); rows = cursor.fetchall()
    finally:
        cursor.close(); db.close()

    units = sum(int(r.get("quantity_out") or 0) for r in rows)
    sales = [r for r in rows if r.get("reason") == "Sale"]
    sale_units = sum(int(r.get("quantity_out") or 0) for r in sales)
    revenue = sum((Decimal(str(r.get("unit_price") or 0)) * int(r.get("quantity_out") or 0) for r in sales), Decimal("0"))
    known = [r for r in sales if r.get("unit_cost") is not None]
    known_units = sum(int(r.get("quantity_out") or 0) for r in known)
    known_cost = sum((Decimal(str(r.get("unit_cost") or 0)) * int(r.get("quantity_out") or 0) for r in known), Decimal("0"))
    known_revenue = sum((Decimal(str(r.get("unit_price") or 0)) * int(r.get("quantity_out") or 0) for r in known), Decimal("0"))
    gross_profit = known_revenue - known_cost
    coverage = (known_units / sale_units * 100) if sale_units else 100
    money = lambda value: f"TSh {value:,.2f}"
    user = current_user()
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=landscape(A4), rightMargin=14*mm, leftMargin=14*mm,
                            topMargin=14*mm, bottomMargin=14*mm, title="SmartBudget Stock Movement Report")
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="SBTitle", parent=styles["Title"], textColor=colors.HexColor("#172554"), alignment=0))
    styles.add(ParagraphStyle(name="SBNote", parent=styles["Normal"], textColor=colors.HexColor("#64748b"), fontSize=8))
    story = [Paragraph("SmartBudget — Stock Movement Report", styles["SBTitle"]),
             Paragraph(f"Company account: {escape(str(user['username']))} | Period: {start:%d %b %Y} to {end:%d %b %Y} | Reason: {escape(reason)}", styles["SBNote"]),
             Spacer(1, 8)]
    summary = [["UNITS OUT", "SALE UNITS", "SALES VALUE", "KNOWN STOCK COST", "KNOWN GROSS PROFIT"],
               [str(units), str(sale_units), money(revenue), money(known_cost), money(gross_profit)]]
    t = Table(summary, colWidths=[35*mm, 35*mm, 48*mm, 48*mm, 48*mm])
    t.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#eaf0ff")),("FONTNAME",(0,0),(-1,-1),"Helvetica-Bold"),
                           ("FONTSIZE",(0,0),(-1,-1),8),("GRID",(0,0),(-1,-1),.4,colors.HexColor("#dbe3f0")),("PADDING",(0,0),(-1,-1),7)]))
    story += [t, Spacer(1, 6), Paragraph(f"Cost data coverage for sale units: {coverage:.1f}%. Older movements without a saved purchase-cost snapshot are excluded from known cost and gross-profit calculations. These figures are estimates based on recorded unit prices.", styles["SBNote"]), Spacer(1, 10)]
    data = [["Date", "Product", "Reason", "Quantity", "Sale unit price", "Sales value", "Saved unit cost"]]
    for r in rows:
        qty = int(r.get("quantity_out") or 0)
        price = Decimal(str(r.get("unit_price") or 0))
        cost = r.get("unit_cost")
        data.append([str(r.get("movement_date") or ""), escape(str(r.get("product_name") or "Product removed")),
                     escape(str(r.get("reason") or "")), str(qty), money(price) if r.get("reason") == "Sale" else "—",
                     money(price * qty) if r.get("reason") == "Sale" else "—", money(Decimal(str(cost))) if cost is not None else "Not recorded"])
    if not rows:
        data.append(["No stock movements in this period", "", "", "", "", "", ""])
    table = Table(data, colWidths=[27*mm, 57*mm, 30*mm, 22*mm, 38*mm, 38*mm, 38*mm], repeatRows=1)
    table.setStyle(TableStyle([("BACKGROUND",(0,0),(-1,0),colors.HexColor("#172554")),("TEXTCOLOR",(0,0),(-1,0),colors.white),
                               ("FONTNAME",(0,0),(-1,0),"Helvetica-Bold"),("FONTSIZE",(0,0),(-1,-1),7),
                               ("GRID",(0,0),(-1,-1),.35,colors.HexColor("#dbe3f0")),
                               ("ROWBACKGROUNDS",(0,1),(-1,-1),[colors.white,colors.HexColor("#f7f9fc")]),("PADDING",(0,0),(-1,-1),5)]))
    story.append(table)
    doc.build(story); buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True,
                     download_name=f"SmartBudget_Stock_Report_{start}_{end}_{session['user_id']}.pdf")


@app.route("/reports/download")
@login_required
def download_financial_report():
    """Build a PDF report containing only the signed-in user's financial records."""
    if session.get("role") == "admin":
        abort(403)

    try:
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER, TA_LEFT
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether
    except ImportError:
        return ("PDF report support is not installed. Run: pip install reportlab", 500)

    user = current_user()
    if not user:
        session.clear()
        return redirect(url_for("login"))

    _, all_incomes, all_expenses, goals = load_records(user_id=session["user_id"])
    money = lambda value: f"TSh {float(value or 0):,.2f}"

    # Supplying month and year creates a monthly PDF; without them, download the full account report.
    month_arg = request.args.get("month")
    year_arg = request.args.get("year")
    selected_month = selected_year = None
    if month_arg is not None or year_arg is not None:
        try:
            selected_month = int(month_arg)
            selected_year = int(year_arg)
            if selected_month < 1 or selected_month > 12 or selected_year < 2000 or selected_year > 2100:
                raise ValueError
        except (TypeError, ValueError):
            abort(400, description="Choose a valid month and year for the report.")

        def in_month(row, field):
            value = row.get(field)
            if hasattr(value, "year") and hasattr(value, "month"):
                return value.year == selected_year and value.month == selected_month
            try:
                parsed = date.fromisoformat(str(value)[:10])
                return parsed.year == selected_year and parsed.month == selected_month
            except (TypeError, ValueError):
                return False

        incomes = [r for r in all_incomes if in_month(r, "income_date")]
        expenses = [r for r in all_expenses if in_month(r, "expense_date")]
        report_heading = f"{date(selected_year, selected_month, 1).strftime('%B %Y')} Monthly Report"
        filename = f"SmartBudget_{selected_year}_{selected_month:02d}_Report_{session['user_id']}.pdf"
    else:
        incomes, expenses = all_incomes, all_expenses
        report_heading = "Overall Account Report"
        filename = f"SmartBudget_Overall_Report_{session['user_id']}.pdf"

    total_income = sum((Decimal(str(row.get("amount") or 0)) for row in incomes), Decimal("0"))
    total_expenses = sum((Decimal(str(row.get("amount") or 0)) for row in expenses), Decimal("0"))
    balance = total_income - total_expenses
    overall_income = sum((Decimal(str(row.get("amount") or 0)) for row in all_incomes), Decimal("0"))
    overall_expenses = sum((Decimal(str(row.get("amount") or 0)) for row in all_expenses), Decimal("0"))

    def date_text(value):
        return value.strftime("%d %b %Y") if hasattr(value, "strftime") else str(value or "—")

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=17*mm, leftMargin=17*mm,
                            topMargin=17*mm, bottomMargin=17*mm, title="SmartBudget Financial Report")
    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="ReportTitle", parent=styles["Title"], textColor=colors.HexColor("#172554"), alignment=TA_LEFT, fontSize=22, spaceAfter=4))
    styles.add(ParagraphStyle(name="SectionTitle", parent=styles["Heading2"], textColor=colors.HexColor("#1d4ed8"), fontSize=13, spaceBefore=13, spaceAfter=7))
    styles.add(ParagraphStyle(name="SmallNote", parent=styles["Normal"], textColor=colors.HexColor("#64748b"), fontSize=8))
    story = [Paragraph("SmartBudget", styles["ReportTitle"]),
             Paragraph(report_heading, styles["Heading2"]),
             Paragraph(f"Account: {user['username']} &nbsp;&nbsp; | &nbsp;&nbsp; Generated: {date.today().strftime('%d %B %Y')}", styles["SmallNote"]), Spacer(1, 10)]

    summary = [["REPORT INCOME", "REPORT EXPENSES", "REPORT BALANCE"],
               [money(total_income), money(total_expenses), money(balance)]]
    if selected_month is not None:
        summary.extend([["OVERALL INCOME", "OVERALL EXPENSES", "OVERALL BALANCE"],
                        [money(overall_income), money(overall_expenses), money(overall_income-overall_expenses)]])
    summary_table = Table(summary, colWidths=[55*mm, 55*mm, 55*mm])
    summary_table.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#eaf0ff")),
        ("TEXTCOLOR", (0,0), (-1,0), colors.HexColor("#334155")),
        ("TEXTCOLOR", (0,1), (-1,1), colors.HexColor("#172554")),
        ("FONTNAME", (0,0), (-1,-1), "Helvetica-Bold"),
        ("FONTSIZE", (0,0), (-1,0), 8), ("FONTSIZE", (0,1), (-1,1), 10),
        ("BOX", (0,0), (-1,-1), .5, colors.HexColor("#dbe3f0")),
        ("INNERGRID", (0,0), (-1,-1), .4, colors.HexColor("#dbe3f0")),
        ("PADDING", (0,0), (-1,-1), 9),
    ]))
    story.extend([summary_table, Paragraph("Income records", styles["SectionTitle"])])

    def add_data_table(headers, rows, widths):
        data = [headers] + (rows if rows else [["No records"] + [""] * (len(headers) - 1)])
        table = Table(data, colWidths=widths, repeatRows=1, hAlign="LEFT")
        table.setStyle(TableStyle([
            ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#172554")),
            ("TEXTCOLOR", (0,0), (-1,0), colors.white),
            ("FONTNAME", (0,0), (-1,0), "Helvetica-Bold"),
            ("FONTSIZE", (0,0), (-1,-1), 8),
            ("GRID", (0,0), (-1,-1), .35, colors.HexColor("#dbe3f0")),
            ("ROWBACKGROUNDS", (0,1), (-1,-1), [colors.white, colors.HexColor("#f7f9fc")]),
            ("VALIGN", (0,0), (-1,-1), "TOP"), ("PADDING", (0,0), (-1,-1), 6),
        ]))
        story.append(table)

    add_data_table(["Date", "Description", "Amount"],
                   [[date_text(r.get("income_date")), str(r.get("description") or "Income"), money(r.get("amount"))] for r in incomes],
                   [35*mm, 95*mm, 35*mm])
    story.append(Paragraph("Expense records", styles["SectionTitle"]))
    add_data_table(["Date", "Category", "Amount"],
                   [[date_text(r.get("expense_date")), str(r.get("category") or "Other"), money(r.get("amount"))] for r in expenses],
                   [35*mm, 95*mm, 35*mm])

    story.append(Paragraph("Savings goals", styles["SectionTitle"]))
    goal_rows = []
    for goal in goals:
        name = goal.get("goal_name") or goal.get("goal_title") or goal.get("name") or goal.get("title") or "Savings goal"
        target = goal.get("target_amount") or goal.get("goal_amount") or goal.get("target_value") or 0
        saved = goal.get("current_amount") or goal.get("saved_amount") or goal.get("amount_saved") or 0
        percent = (float(saved) / float(target) * 100) if float(target or 0) > 0 else 0
        goal_rows.append([str(name), money(saved), money(target), f"{min(percent, 100):.1f}%"])
    add_data_table(["Goal", "Saved", "Target", "Progress"], goal_rows,
                   [65*mm, 35*mm, 35*mm, 30*mm])

    # Monthly totals provide a compact trend summary in the downloadable report.
    monthly = defaultdict(lambda: [Decimal("0"), Decimal("0")])
    for row in incomes:
        value = row.get("income_date")
        key = value.strftime("%Y-%m") if hasattr(value, "strftime") else str(value or "")[:7]
        if key: monthly[key][0] += Decimal(str(row.get("amount") or 0))
    for row in expenses:
        value = row.get("expense_date")
        key = value.strftime("%Y-%m") if hasattr(value, "strftime") else str(value or "")[:7]
        if key: monthly[key][1] += Decimal(str(row.get("amount") or 0))
    if monthly:
        story.append(Paragraph("Monthly summary", styles["SectionTitle"]))
        month_rows = [[month, money(values[0]), money(values[1]), money(values[0]-values[1])]
                      for month, values in sorted(monthly.items(), reverse=True)]
        add_data_table(["Month", "Income", "Expenses", "Balance"], month_rows,
                       [30*mm, 45*mm, 45*mm, 45*mm])
    story.extend([Spacer(1, 12), Paragraph("This report is generated from the records saved in your SmartBudget account.", styles["SmallNote"])])
    doc.build(story)
    buffer.seek(0)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True,
                     download_name=filename)


def log_admin_action(cursor, action_name, target_user_id, details):
    cursor.execute("""INSERT INTO admin_activity_logs
        (admin_id, action_name, target_user_id, details) VALUES (%s, %s, %s, %s)""",
        (session.get("user_id"), action_name, target_user_id, details[:500]))


@app.route("/admin/users/<int:user_id>/update", methods=["POST"])
@admin_required
def update_user(user_id):
    username = request.form.get("username", "").strip()
    role = request.form.get("role", "user")
    new_password = request.form.get("password", "")
    if not username or role not in ("user", "admin"):
        flash("Enter a valid username and role.", "error")
        return redirect(url_for("admin_dashboard"))
    db = connect_db(); cursor = db.cursor()
    try:
        if new_password:
            if len(new_password) < 6: raise ValueError("New password must have at least 6 characters.")
            cursor.execute("UPDATE users SET username=%s, role=%s, password_hash=%s WHERE user_id=%s",
                           (username, role, generate_password_hash(new_password), user_id))
        else:
            cursor.execute("UPDATE users SET username=%s, role=%s WHERE user_id=%s", (username, role, user_id))
        if cursor.rowcount == 0:
            db.rollback(); flash("User was not found or no details changed.", "warning")
        else:
            log_admin_action(cursor, "User updated", user_id, f"Updated account '{username}' and role '{role}'.")
            db.commit(); flash("User account updated.", "success")
    except (Error, ValueError) as error:
        db.rollback(); flash("Could not update user. Check whether the username is already used. " + str(error), "error")
    finally:
        cursor.close(); db.close()
    return redirect(url_for("admin_dashboard"))


def remove_user_records(cursor, user_id):
    cursor.execute("SELECT receipt_filename FROM expenses WHERE user_id=%s", (user_id,))
    receipts = [row[0] for row in cursor.fetchall() if row[0]]
    cursor.execute("SHOW TABLES LIKE 'stock_out_records'")
    if cursor.fetchone(): cursor.execute("DELETE FROM stock_out_records WHERE user_id=%s", (user_id,))
    cursor.execute("SHOW TABLES LIKE 'stock_sales'")
    if cursor.fetchone(): cursor.execute("DELETE FROM stock_sales WHERE user_id=%s", (user_id,))
    cursor.execute("SHOW TABLES LIKE 'stock_products'")
    if cursor.fetchone(): cursor.execute("DELETE FROM stock_products WHERE user_id=%s", (user_id,))
    cursor.execute("DELETE FROM incomes WHERE user_id=%s", (user_id,))
    cursor.execute("DELETE FROM expenses WHERE user_id=%s", (user_id,))
    cursor.execute("DELETE FROM savings_goals WHERE user_id=%s", (user_id,))
    cursor.execute("DELETE FROM users WHERE user_id=%s", (user_id,))
    return receipts


@app.route("/admin/users/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_delete_user(user_id):
    if user_id == session["user_id"]:
        flash("You cannot delete the admin account currently in use.", "error")
        return redirect(url_for("admin_dashboard"))
    db = connect_db(); cursor = db.cursor()
    try:
        cursor.execute("SELECT role FROM users WHERE user_id=%s", (user_id,))
        target = cursor.fetchone()
        if not target:
            flash("User was not found.", "error")
        elif target[0] == "admin":
            flash("Admin accounts cannot be deleted from this screen.", "error")
        else:
            receipts = remove_user_records(cursor, user_id)
            log_admin_action(cursor, "User deleted", user_id, f"Deleted user account #{user_id} and its records.")
            db.commit()
            for filename in receipts:
                path = os.path.join(UPLOAD_FOLDER, os.path.basename(filename))
                if os.path.isfile(path): os.remove(path)
            flash("User and their inventory records were deleted.", "success")
    except Error as error:
        db.rollback(); flash("Could not delete user: " + str(error), "error")
    finally:
        cursor.close(); db.close()
    return redirect(url_for("admin_dashboard"))


@app.route("/account/delete", methods=["POST"])
@login_required
def delete_own_account():
    if session.get("role") == "admin":
        flash("The admin account cannot be deleted here.", "error")
        return redirect(url_for("admin_dashboard"))
    password = request.form.get("password", "")
    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        cursor.execute("SELECT password_hash FROM users WHERE user_id=%s", (session["user_id"],))
        account = cursor.fetchone()
        if not account or not check_password_hash(account["password_hash"], password):
            flash("Your password was incorrect. Account was not deleted.", "error")
            return redirect(url_for("user_dashboard"))
        receipts = remove_user_records(cursor, session["user_id"])
        db.commit()
        for filename in receipts:
            path = os.path.join(UPLOAD_FOLDER, os.path.basename(filename))
            if os.path.isfile(path): os.remove(path)
        session.clear(); flash("Your account and its records have been deleted.", "success")
        return redirect(url_for("login"))
    except Error as error:
        db.rollback(); flash("Could not delete account: " + str(error), "error")
        return redirect(url_for("user_dashboard"))
    finally:
        cursor.close(); db.close()



def table_primary_key(cursor, table):
    """Return the primary-key column for one of our fixed application tables."""
    if table not in {"incomes", "expenses", "savings_goals"}:
        raise ValueError("Unsupported record type.")
    cursor.execute("SHOW KEYS FROM `" + table + "` WHERE Key_name='PRIMARY'")
    keys = cursor.fetchall()
    if keys:
        # SHOW KEYS returns the column name at index 4 with a normal cursor.
        return keys[0][4]
    candidates = {"incomes": ["income_id", "id"],
                  "expenses": ["expense_id", "id"],
                  "savings_goals": ["goal_id", "savings_goal_id", "id"]}[table]
    cursor.execute("SHOW COLUMNS FROM `" + table + "`")
    columns = {row[0] for row in cursor.fetchall()}
    return next((name for name in candidates if name in columns), None)


def get_primary_key(table):
    db = connect_db(); cursor = db.cursor()
    try:
        return table_primary_key(cursor, table)
    finally:
        cursor.close(); db.close()


def record_config(cursor, table):
    """Get safe editable columns, including the existing savings-goal aliases."""
    if table == "incomes":
        return {"amount": "amount", "description": "description", "income_date": "income_date"}
    if table == "expenses":
        return {"category": "category", "amount": "amount", "expense_date": "expense_date"}
    if table == "savings_goals":
        cursor.execute("SHOW COLUMNS FROM savings_goals")
        existing = {row[0] for row in cursor.fetchall()}
        aliases = {
            "goal_name": ["goal_name", "goal_title", "name", "title"],
            "target_amount": ["target_amount", "goal_amount", "target_value"],
            "current_amount": ["current_amount", "saved_amount", "amount_saved"],
            "target_date": ["target_date", "deadline", "goal_date"]
        }
        return {field: next((col for col in choices if col in existing), None)
                for field, choices in aliases.items()}
    raise ValueError("Unsupported record type.")


def get_owned_record(table, record_id, user_id=None):
    if table not in {"incomes", "expenses", "savings_goals"}:
        abort(404)
    db = connect_db(); cursor = db.cursor(dictionary=True)
    try:
        key = table_primary_key(cursor, table)
        if not key:
            raise ValueError("Could not identify the record ID column in " + table + ".")
        query = "SELECT * FROM `" + table + "` WHERE `" + key + "`=%s"
        values = [record_id]
        if user_id is not None:
            query += " AND user_id=%s"; values.append(user_id)
        cursor.execute(query, tuple(values))
        return cursor.fetchone()
    finally:
        cursor.close(); db.close()


@app.route("/admin/users/<int:user_id>/reset-password", methods=["POST"])
@admin_required
def reset_user_password(user_id):
    new_password = request.form.get("new_password", "")
    if len(new_password) < 6:
        flash("A new password must contain at least 6 characters.", "error")
        return redirect(url_for("admin_dashboard") + "#users")
    db = connect_db(); cursor = db.cursor()
    try:
        cursor.execute("UPDATE users SET password_hash=%s WHERE user_id=%s",
                       (generate_password_hash(new_password), user_id))
        if cursor.rowcount == 0:
            flash("User was not found or the password was unchanged.", "error")
        else:
            log_admin_action(cursor, "Password reset", user_id, f"Reset password for user account #{user_id}.")
            db.commit(); flash("Password reset successfully.", "success")
    except Error as error:
        db.rollback(); flash("Could not reset password: " + str(error), "error")
    finally:
        cursor.close(); db.close()
    return redirect(url_for("admin_dashboard") + "#users")


@app.route("/records/<table>/<int:record_id>/update", methods=["POST"])
@login_required
def update_record(table, record_id):
    if table not in {"incomes", "expenses", "savings_goals"}:
        abort(404)
    admin = session.get("role") == "admin"
    owner_id = None if admin else session["user_id"]
    db = None; cursor = None
    try:
        db = connect_db(); cursor = db.cursor()
        key = table_primary_key(cursor, table)
        if not key:
            raise ValueError("Could not identify the primary key for " + table + ".")
        config = record_config(cursor, table)
        assignments, values = [], []
        for form_field, column in config.items():
            if column and form_field in request.form:
                value = request.form.get(form_field, "").strip()
                if form_field in {"amount", "target_amount", "current_amount"}:
                    number = Decimal(value or "0")
                    if number < 0 or (form_field in {"amount", "target_amount"} and number == 0):
                        raise ValueError("Amounts must be greater than zero (or zero for current savings).")
                    value = str(number)
                if form_field in {"target_date"} and value == "": value = None
                assignments.append("`" + column + "`=%s"); values.append(value)
        if not assignments:
            raise ValueError("No editable fields were submitted.")
        query = "UPDATE `" + table + "` SET " + ", ".join(assignments) + " WHERE `" + key + "`=%s"
        values.append(record_id)
        if not admin:
            query += " AND user_id=%s"; values.append(owner_id)
        cursor.execute(query, tuple(values))
        if cursor.rowcount == 0:
            db.rollback(); flash("Record not found or you do not have permission to edit it.", "error")
        else:
            db.commit(); flash("Record updated successfully.", "success")
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db: db.rollback()
        flash("Could not update record: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("admin_dashboard" if admin else "user_dashboard") + "#records")


@app.route("/records/<table>/<int:record_id>/delete", methods=["POST"])
@login_required
def delete_record(table, record_id):
    if table not in {"incomes", "expenses", "savings_goals"}:
        abort(404)
    admin = session.get("role") == "admin"
    owner_id = None if admin else session["user_id"]
    db = connect_db(); cursor = db.cursor()
    receipt_filename = None
    try:
        key = table_primary_key(cursor, table)
        if not key:
            raise ValueError("Could not identify the primary key for " + table + ".")
        if table == "expenses":
            query = "SELECT receipt_filename FROM expenses WHERE expense_id=%s"
            values = [record_id]
            if not admin: query += " AND user_id=%s"; values.append(owner_id)
            cursor.execute(query, tuple(values)); found = cursor.fetchone()
            if found: receipt_filename = found[0]
        if table == "incomes":
            cursor.execute("SHOW TABLES LIKE 'stock_sales'")
            if cursor.fetchone():
                sale_query = "SELECT product_id, quantity_sold FROM stock_sales WHERE income_id=%s"
                sale_values = [record_id]
                if not admin:
                    sale_query += " AND user_id=%s"; sale_values.append(owner_id)
                cursor.execute(sale_query, tuple(sale_values)); linked_sale = cursor.fetchone()
                if linked_sale:
                    cursor.execute("UPDATE stock_products SET quantity=quantity+%s WHERE product_id=%s", (linked_sale[1], linked_sale[0]))
                    cursor.execute("DELETE FROM stock_sales WHERE income_id=%s", (record_id,))
        query = "DELETE FROM `" + table + "` WHERE `" + key + "`=%s"
        values = [record_id]
        if not admin: query += " AND user_id=%s"; values.append(owner_id)
        cursor.execute(query, tuple(values))
        if cursor.rowcount == 0:
            db.rollback(); flash("Record not found or you do not have permission to delete it.", "error")
        else:
            db.commit()
            if receipt_filename:
                path = os.path.join(UPLOAD_FOLDER, os.path.basename(receipt_filename))
                if os.path.isfile(path): os.remove(path)
            flash("Record deleted successfully.", "success")
    except (Error, ValueError) as error:
        db.rollback(); flash("Could not delete record: " + str(error), "error")
    finally:
        cursor.close(); db.close()
    return redirect(url_for("admin_dashboard" if admin else "user_dashboard") + "#records")

def form_user_id():
    if session.get("role") == "admin":
        value = request.form.get("user_id")
        if not value: raise ValueError("Choose a user.")
        return int(value)
    return int(session["user_id"])


def normalize_stock_header(value):
    """Normalize spreadsheet headings so common variations are accepted."""
    return re.sub(r"[^a-z0-9]", "", str(value or "").strip().lower())


def read_stock_upload(upload):
    """Read CSV/XLSX inventory data and return validated product rows."""
    filename = secure_filename(upload.filename or "")
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    if extension not in {"csv", "xlsx"}:
        raise ValueError("Please upload a CSV or Excel (.xlsx) file.")

    if extension == "csv":
        try:
            content = upload.stream.read().decode("utf-8-sig")
            reader = csv.reader(io.StringIO(content))
            raw_rows = list(reader)
        except UnicodeDecodeError:
            raise ValueError("The CSV file must use UTF-8 encoding. Save it as CSV UTF-8 and try again.")
    else:
        try:
            from openpyxl import load_workbook
            workbook = load_workbook(upload.stream, read_only=True, data_only=True)
            sheet = workbook.active
            raw_rows = list(sheet.iter_rows(values_only=True))
            workbook.close()
        except Exception as error:
            raise ValueError("Could not read this Excel file. Please check that it is a valid .xlsx file.") from error

    if not raw_rows or not raw_rows[0]:
        raise ValueError("The uploaded file is empty.")

    headers = [normalize_stock_header(value) for value in raw_rows[0]]
    aliases = {
        "product_name": {"product", "productname", "name", "item", "itemname", "stockitem"},
        "quantity": {"quantity", "qty", "stock", "stockquantity", "availablequantity", "units"},
        "buying_price": {"buyingprice", "buyprice", "cost", "costprice", "purchaseprice", "buyingpricetsh"},
        "selling_price": {"sellingprice", "saleprice", "unitprice", "retailprice", "sellingpricetsh"},
    }
    columns = {}
    for field, names in aliases.items():
        for index, heading in enumerate(headers):
            if heading in names:
                columns[field] = index
                break
    missing = [field.replace("_", " ") for field in aliases if field not in columns]
    if missing:
        raise ValueError("Missing required column(s): " + ", ".join(missing) + ". Download the sample template to see the correct headings.")

    products = []
    seen_names = set()
    for row_number, row in enumerate(raw_rows[1:], start=2):
        if not row or not any(str(value or "").strip() for value in row):
            continue
        try:
            name = str(row[columns["product_name"]] or "").strip()
            if not name:
                raise ValueError("product name is missing")
            if len(name) > 150:
                raise ValueError("product name is longer than 150 characters")
            quantity_value = Decimal(str(row[columns["quantity"]]).replace(",", "").strip())
            buying = Decimal(str(row[columns["buying_price"]]).replace(",", "").strip())
            selling = Decimal(str(row[columns["selling_price"]]).replace(",", "").strip())
            if quantity_value < 0 or quantity_value != quantity_value.to_integral_value():
                raise ValueError("quantity must be a whole number of zero or more")
            if buying < 0 or selling <= 0:
                raise ValueError("buying price must be zero or more and selling price must be greater than zero")
            if not buying.is_finite() or not selling.is_finite():
                raise ValueError("prices must be valid numbers")
            key = name.casefold()
            if key in seen_names:
                raise ValueError("the same product appears more than once in this file")
            seen_names.add(key)
            products.append({"name": name, "quantity": int(quantity_value),
                             "buying_price": buying, "selling_price": selling})
            if len(products) > 1000:
                raise ValueError("A maximum of 1,000 products can be imported at a time.")
        except (IndexError, InvalidOperation, TypeError, ValueError) as error:
            raise ValueError(f"Row {row_number}: {error}") from error

    if not products:
        raise ValueError("No product rows were found beneath the headings.")
    return products


@app.route("/stock/import-template")
@login_required
def download_stock_import_template():
    if session.get("role") == "admin":
        abort(403)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["product_name", "quantity", "buying_price", "selling_price"])
    writer.writerow(["Bottled Water", 50, 500, 1000])
    writer.writerow(["Notebook", 30, 1200, 2000])
    data = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    data.seek(0)
    return send_file(data, mimetype="text/csv", as_attachment=True,
                     download_name="SmartBudget_Stock_Import_Template.csv")


@app.route("/stock/import", methods=["POST"])
@login_required
def import_stock_products():
    """Read the uploaded spreadsheet and show a preview before changing stock."""
    if session.get("role") == "admin":
        abort(403)
    try:
        upload = request.files.get("stock_file")
        if not upload or not upload.filename:
            raise ValueError("Choose a CSV or Excel file first.")
        products = read_stock_upload(upload)
        token = uuid.uuid4().hex
        payload = {
            "user_id": int(session["user_id"]),
            "created_at": int(time.time()),
            "products": [{"name": p["name"], "quantity": p["quantity"],
                          "buying_price": str(p["buying_price"]),
                          "selling_price": str(p["selling_price"])} for p in products]
        }
        preview_path = os.path.join(STOCK_IMPORT_FOLDER, token + ".json")
        with open(preview_path, "w", encoding="utf-8") as preview_file:
            json.dump(payload, preview_file)
        return render_template("stock_import_preview.html", products=products,
                               import_token=token, total_products=len(products))
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        flash("Could not read stock file: " + str(error), "error")
        return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/import/confirm", methods=["POST"])
@login_required
def confirm_stock_import():
    if session.get("role") == "admin":
        abort(403)
    token = request.form.get("import_token", "")
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        abort(400)
    preview_path = os.path.join(STOCK_IMPORT_FOLDER, token + ".json")
    db = None
    cursor = None
    authorized_preview = False
    try:
        with open(preview_path, "r", encoding="utf-8") as preview_file:
            payload = json.load(preview_file)
        if payload.get("user_id") != int(session["user_id"]):
            abort(403)
        authorized_preview = True
        if time.time() - int(payload.get("created_at", 0)) > 1800:
            raise ValueError("This preview has expired. Please upload the file again.")
        products = payload.get("products", [])
        if not products or len(products) > 1000:
            raise ValueError("The stock import preview is invalid. Please upload the file again.")
        db = connect_db()
        cursor = db.cursor()
        ensure_stock_tables(cursor)
        imported = 0
        updated = 0
        for product in products:
            cursor.execute("SELECT product_id FROM stock_products WHERE user_id=%s AND LOWER(product_name)=LOWER(%s)",
                           (session["user_id"], product["name"]))
            exists = cursor.fetchone()
            cursor.execute("""INSERT INTO stock_products
                (user_id, product_name, quantity, buying_price, selling_price)
                VALUES (%s,%s,%s,%s,%s)
                ON DUPLICATE KEY UPDATE quantity=quantity+VALUES(quantity),
                    buying_price=VALUES(buying_price), selling_price=VALUES(selling_price)""",
                (session["user_id"], product["name"], int(product["quantity"]),
                 product["buying_price"], product["selling_price"]))
            if exists:
                updated += 1
            else:
                imported += 1
        db.commit()
        flash(f"Stock import successful: {imported} new product(s), {updated} existing product(s) updated. Existing quantities were increased by the imported quantities.", "success")
    except FileNotFoundError:
        flash("The import preview could not be found. Please upload your file again.", "error")
    except (Error, ValueError, InvalidOperation, TypeError, KeyError) as error:
        if db:
            db.rollback()
        flash("Stock import failed: " + str(error), "error")
    finally:
        if cursor:
            cursor.close()
        if db:
            db.close()
        if authorized_preview and os.path.exists(preview_path):
            os.remove(preview_path)
    return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/import/cancel", methods=["POST"])
@login_required
def cancel_stock_import():
    if session.get("role") == "admin":
        abort(403)
    token = request.form.get("import_token", "")
    if re.fullmatch(r"[a-f0-9]{32}", token):
        preview_path = os.path.join(STOCK_IMPORT_FOLDER, token + ".json")
        if os.path.exists(preview_path):
            try:
                with open(preview_path, "r", encoding="utf-8") as preview_file:
                    payload = json.load(preview_file)
                if payload.get("user_id") == int(session["user_id"]):
                    os.remove(preview_path)
            except (OSError, ValueError, TypeError):
                pass
    flash("Stock import cancelled. Your stock was not changed.", "info")
    return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/add", methods=["POST"])
@login_required
def add_stock_product():
    if session.get("role") == "admin": return redirect(url_for("admin_dashboard"))
    db=None; cursor=None
    try:
        name=request.form.get("product_name", "").strip(); quantity=int(request.form.get("quantity", "0"))
        buying=Decimal(request.form.get("buying_price", "0")); selling=Decimal(request.form.get("selling_price", "0"))
        if not name or quantity < 0 or buying < 0 or selling <= 0: raise ValueError("Enter a product name, valid quantity and valid prices.")
        db=connect_db(); cursor=db.cursor(); ensure_stock_tables(cursor)
        cursor.execute("INSERT INTO stock_products (user_id, product_name, quantity, buying_price, selling_price) VALUES (%s,%s,%s,%s,%s)",
                       (session["user_id"], name, quantity, str(buying), str(selling)))
        db.commit(); flash("Product added to your stock list.", "success")
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db: db.rollback()
        flash("Could not add product: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/<int:product_id>/update", methods=["POST"])
@login_required
def update_stock_product(product_id):
    if session.get("role") == "admin": abort(403)
    db=None; cursor=None
    try:
        name=request.form.get("product_name", "").strip(); quantity=int(request.form.get("quantity", "0"))
        buying=Decimal(request.form.get("buying_price", "0")); selling=Decimal(request.form.get("selling_price", "0"))
        if not name or quantity < 0 or buying < 0 or selling <= 0: raise ValueError("Enter a valid name, quantity and prices.")
        db=connect_db(); cursor=db.cursor(); ensure_stock_tables(cursor)
        cursor.execute("UPDATE stock_products SET product_name=%s, quantity=%s, buying_price=%s, selling_price=%s WHERE product_id=%s AND user_id=%s",
                       (name, quantity, str(buying), str(selling), product_id, session["user_id"]))
        if cursor.rowcount == 0: raise ValueError("Product not found or no changes were made.")
        db.commit(); flash("Stock product updated.", "success")
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db: db.rollback()
        flash("Could not update product: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/<int:product_id>/delete", methods=["POST"])
@login_required
def delete_stock_product(product_id):
    if session.get("role") == "admin": abort(403)
    db=connect_db(); cursor=db.cursor()
    try:
        ensure_stock_tables(cursor)
        cursor.execute("SELECT COUNT(*) FROM stock_out_records WHERE product_id=%s AND user_id=%s", (product_id, session["user_id"]))
        if cursor.fetchone()[0]: raise ValueError("This product has stock-out history. Set its quantity to zero instead of deleting it.")
        cursor.execute("DELETE FROM stock_products WHERE product_id=%s AND user_id=%s", (product_id, session["user_id"]))
        db.commit(); flash("Product removed from stock.", "success")
    except (Error, ValueError) as error:
        db.rollback(); flash("Could not delete product: " + str(error), "error")
    finally: cursor.close(); db.close()
    return redirect(url_for("user_dashboard") + "#stock")


@app.route("/stock/out", methods=["POST"])
@login_required
def record_stock_out():
    if session.get("role") == "admin":
        abort(403)
    db = None
    cursor = None
    try:
        product_id = int(request.form.get("product_id", "0"))
        quantity = int(request.form.get("quantity_out", "0"))
        reason = request.form.get("reason", "Other").strip()
        movement_date_text = request.form.get("movement_date") or date.today().isoformat()
        movement_date = date.fromisoformat(movement_date_text)
        allowed_reasons = {"Sale", "Damaged", "Internal use", "Other"}
        if product_id <= 0 or quantity <= 0:
            raise ValueError("Choose a product and enter a quantity greater than zero.")
        if reason not in allowed_reasons:
            raise ValueError("Choose a valid stock-out reason.")
        if movement_date > date.today():
            raise ValueError("Stock-out date cannot be in the future.")
        db = connect_db()
        cursor = db.cursor(dictionary=True)
        ensure_stock_tables(cursor)
        cursor.execute("SELECT * FROM stock_products WHERE product_id=%s AND user_id=%s FOR UPDATE",
                       (product_id, session["user_id"]))
        product = cursor.fetchone()
        if not product:
            raise ValueError("That product is not in your stock list.")
        available = int(product["quantity"])
        if quantity > available:
            raise ValueError(f"Not enough stock. Only {available} unit(s) are available.")
        unit_price = Decimal("0")
        unit_cost = Decimal(str(product["buying_price"]))
        if reason == "Sale":
            entered_price = request.form.get("sale_unit_price", "").strip()
            unit_price = Decimal(entered_price) if entered_price else Decimal(str(product["selling_price"]))
            if unit_price <= 0:
                raise ValueError("Sale price must be greater than zero.")
        cursor.execute("""INSERT INTO stock_out_records
            (user_id, product_id, quantity_out, unit_price, reason, movement_date, product_name_snapshot, unit_cost)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (session["user_id"], product_id, quantity, str(unit_price), reason, movement_date,
             product["product_name"], str(unit_cost) if reason == "Sale" else None))
        cursor.execute("UPDATE stock_products SET quantity=quantity-%s WHERE product_id=%s AND user_id=%s AND quantity >= %s",
                       (quantity, product_id, session["user_id"], quantity))
        if cursor.rowcount != 1:
            raise ValueError("Stock quantity changed. Refresh the page and try again.")
        db.commit()
        if reason == "Sale":
            value = unit_price * quantity
            flash(f"Sale recorded: {quantity} × {product['product_name']} at TSh {unit_price:,.2f} each (sales value TSh {value:,.2f}). Stock updated.", "success")
        else:
            flash(f"Stock out recorded: {quantity} × {product['product_name']} ({reason.lower()}). Available stock updated.", "success")
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db:
            db.rollback()
        flash("Could not record stock out: " + str(error), "error")
    finally:
        if cursor:
            cursor.close()
        if db:
            db.close()
    return redirect(url_for("user_dashboard") + "#stock-out")


@app.route("/stock-out/<int:record_id>/edit", methods=["POST"])
@login_required
def edit_stock_out(record_id):
    """Edit a user's stock-out movement while keeping on-hand stock accurate."""
    if session.get("role") == "admin":
        abort(403)

    db = None
    cursor = None
    try:
        quantity = int(request.form.get("quantity_out", "0"))
        reason = request.form.get("reason", "Other").strip()
        movement_date = date.fromisoformat(
            request.form.get("movement_date") or date.today().isoformat()
        )
        allowed_reasons = {"Sale", "Damaged", "Internal use", "Other"}

        if quantity <= 0:
            raise ValueError("Quantity moved out must be greater than zero.")
        if reason not in allowed_reasons:
            raise ValueError("Choose a valid stock-out reason.")
        if movement_date > date.today():
            raise ValueError("Stock-out date cannot be in the future.")

        db = connect_db()
        cursor = db.cursor(dictionary=True)
        ensure_stock_tables(cursor)

        cursor.execute(
            "SELECT * FROM stock_out_records WHERE record_id=%s AND user_id=%s FOR UPDATE",
            (record_id, session["user_id"])
        )
        record = cursor.fetchone()
        if not record:
            raise ValueError("Stock-out record not found.")

        cursor.execute(
            "SELECT * FROM stock_products WHERE product_id=%s AND user_id=%s FOR UPDATE",
            (record["product_id"], session["user_id"])
        )
        product = cursor.fetchone()
        if not product:
            raise ValueError("The product linked to this movement no longer exists.")

        # Put the old quantity back in the calculation, then apply the edited quantity.
        available_after_restore = int(product["quantity"]) + int(record["quantity_out"])
        if quantity > available_after_restore:
            raise ValueError(
                f"Not enough stock for this edit. Maximum quantity available is "
                f"{available_after_restore}."
            )
        new_available = available_after_restore - quantity

        unit_price = Decimal("0")
        if reason == "Sale":
            entered_price = request.form.get("sale_unit_price", "").strip()
            if entered_price:
                unit_price = Decimal(entered_price)
            elif record["reason"] == "Sale" and record.get("unit_price") is not None:
                unit_price = Decimal(str(record["unit_price"]))
            else:
                unit_price = Decimal(str(product["selling_price"]))
            if unit_price <= 0:
                raise ValueError("Sale price must be greater than zero.")

        cursor.execute(
            "UPDATE stock_products SET quantity=%s WHERE product_id=%s AND user_id=%s",
            (new_available, record["product_id"], session["user_id"])
        )

        legacy_sale_id = record.get("legacy_sale_id")
        if legacy_sale_id is not None:
            if reason == "Sale":
                cursor.execute(
                    """UPDATE stock_sales
                       SET quantity_sold=%s, unit_price=%s, sale_date=%s
                       WHERE sale_id=%s AND user_id=%s""",
                    (quantity, str(unit_price), movement_date, legacy_sale_id, session["user_id"])
                )
            else:
                cursor.execute(
                    "DELETE FROM stock_sales WHERE sale_id=%s AND user_id=%s",
                    (legacy_sale_id, session["user_id"])
                )
                legacy_sale_id = None

        cursor.execute(
            """UPDATE stock_out_records
               SET quantity_out=%s, unit_price=%s, reason=%s, movement_date=%s,
                   legacy_sale_id=%s
               WHERE record_id=%s AND user_id=%s""",
            (quantity, str(unit_price), reason, movement_date, legacy_sale_id,
             record_id, session["user_id"])
        )
        db.commit()
        flash("Stock-out record updated and available stock recalculated.", "success")

    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db:
            db.rollback()
        flash("Could not update stock-out record: " + str(error), "error")
    finally:
        if cursor:
            cursor.close()
        if db:
            db.close()

    return redirect(url_for("user_dashboard") + "#stock-out")


@app.route("/stock-out/<int:record_id>/delete", methods=["POST"])
@login_required
def delete_stock_out(record_id):
    if session.get("role") == "admin":
        abort(403)
    db = None
    cursor = None
    try:
        db = connect_db()
        cursor = db.cursor(dictionary=True)
        ensure_stock_tables(cursor)
        cursor.execute("SELECT * FROM stock_out_records WHERE record_id=%s AND user_id=%s FOR UPDATE",
                       (record_id, session["user_id"]))
        record = cursor.fetchone()
        if not record:
            raise ValueError("Stock-out record not found.")
        cursor.execute("UPDATE stock_products SET quantity=quantity+%s WHERE product_id=%s AND user_id=%s",
                       (record["quantity_out"], record["product_id"], session["user_id"]))
        # If this was copied from the old sales table, remove its legacy movement row too
        # so the one-time migration does not recreate it on the next dashboard visit.
        if record.get("legacy_sale_id") is not None:
            cursor.execute("DELETE FROM stock_sales WHERE sale_id=%s AND user_id=%s",
                           (record["legacy_sale_id"], session["user_id"]))
        cursor.execute("DELETE FROM stock_out_records WHERE record_id=%s AND user_id=%s",
                       (record_id, session["user_id"]))
        db.commit()
        flash("Stock-out record deleted and its quantity returned to available stock.", "success")
    except (Error, ValueError) as error:
        if db:
            db.rollback()
        flash("Could not delete stock-out record: " + str(error), "error")
    finally:
        if cursor:
            cursor.close()
        if db:
            db.close()
    return redirect(url_for("user_dashboard") + "#stock-out")


@app.route("/add-income", methods=["POST"])
@login_required
def add_income():
    db = None; cursor = None
    try:
        user_id = form_user_id(); amount = Decimal(request.form.get("amount", "0"))
        if amount <= 0: raise ValueError("Amount must be greater than zero.")
        db = connect_db(); cursor = db.cursor()
        cursor.execute("INSERT INTO incomes (user_id, amount, description, income_date) VALUES (%s,%s,%s,%s)",
                       (user_id, str(amount), request.form.get("description", "").strip(), request.form.get("income_date")))
        db.commit(); flash("Income added successfully.", "success")
    except (Error, ValueError, InvalidOperation, TypeError) as error:
        if db: db.rollback()
        flash("Could not add income: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("admin_dashboard" if session.get("role") == "admin" else "user_dashboard"))


@app.route("/add-expense", methods=["POST"])
@login_required
def add_expense():
    receipt = request.files.get("receipt"); saved_filename = None; saved_path = None
    db = None; cursor = None
    try:
        user_id = form_user_id(); amount = Decimal(request.form.get("amount", "0"))
        if amount <= 0: raise ValueError("Amount must be greater than zero.")
        if receipt and receipt.filename:
            safe = secure_filename(receipt.filename)
            if not safe or not allowed_file(safe): raise ValueError("Receipt must be PNG, JPG, JPEG or PDF.")
            saved_filename = uuid.uuid4().hex + "." + safe.rsplit(".", 1)[1].lower()
            saved_path = os.path.join(UPLOAD_FOLDER, saved_filename); receipt.save(saved_path)
        db = connect_db(); cursor = db.cursor()
        cursor.execute("INSERT INTO expenses (user_id, category, amount, expense_date, receipt_filename) VALUES (%s,%s,%s,%s,%s)",
                       (user_id, request.form.get("category", "").strip(), str(amount), request.form.get("expense_date"), saved_filename))
        db.commit(); flash("Expense and receipt saved." if saved_filename else "Expense saved.", "success")
    except (Error, OSError, ValueError, InvalidOperation, TypeError) as error:
        if db: db.rollback()
        if saved_path and os.path.isfile(saved_path): os.remove(saved_path)
        flash("Could not add expense: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("admin_dashboard" if session.get("role") == "admin" else "user_dashboard"))


@app.route("/add-goal", methods=["POST"])
@login_required
def add_goal():
    db = None; cursor = None
    try:
        user_id = form_user_id(); db = connect_db(); cursor = db.cursor()
        columns = get_goal_columns(cursor)
        options = {"user_id": ["user_id"], "goal_name": ["goal_name", "goal_title", "name", "title"],
                   "target_amount": ["target_amount", "goal_amount", "target_value"],
                   "current_amount": ["current_amount", "saved_amount", "amount_saved"],
                   "target_date": ["target_date", "deadline", "goal_date"]}
        values = {"user_id": user_id, "goal_name": request.form.get("goal_name", "").strip(),
                  "target_amount": request.form.get("target_amount"), "current_amount": request.form.get("current_amount") or 0,
                  "target_date": request.form.get("target_date") or None}
        names, data = [], []
        for field, choices in options.items():
            actual = next((name for name in choices if name in columns), None)
            if actual and (field != "goal_name" or values[field]): names.append("`" + actual + "`"); data.append(values[field])
        if "user_id" not in [n.strip("`") for n in names] or not any(n.strip("`") in options["target_amount"] for n in names):
            raise ValueError("Check the user_id and target amount columns in savings_goals.")
        cursor.execute("INSERT INTO savings_goals (" + ",".join(names) + ") VALUES (" + ",".join(["%s"]*len(data)) + ")", tuple(data))
        db.commit(); flash("Savings goal added.", "success")
    except (Error, ValueError) as error:
        if db: db.rollback()
        flash("Could not add goal: " + str(error), "error")
    finally:
        if cursor: cursor.close()
        if db: db.close()
    return redirect(url_for("admin_dashboard" if session.get("role") == "admin" else "user_dashboard"))


@app.route("/receipt/<filename>")
@login_required
def uploaded_receipt(filename):
    if not filename or secure_filename(filename) != filename: abort(404)
    if session.get("role") != "admin":
        found = fetch_all("SELECT expense_id FROM expenses WHERE user_id=%s AND receipt_filename=%s", (session["user_id"], filename))
        if not found: abort(404)
    return send_from_directory(UPLOAD_FOLDER, filename, as_attachment=False)


@app.errorhandler(403)
def forbidden(error):
    return render_template("error.html", message="You do not have permission to access this page."), 403


@app.errorhandler(413)
def too_large(error):
    flash("Receipt is too large. Maximum size is 5 MB.", "error")
    return redirect(url_for("user_dashboard" if session.get("role") != "admin" else "admin_dashboard"))


if __name__ == "__main__":
    app.run(debug=True)
