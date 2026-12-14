<img width="1366" height="768" alt="Screenshot (8)" src="https://github.com/user-attachments/assets/abb471ab-9c0b-452a-88aa-c9d243242cba" />

<img width="1366" height="768" alt="Screenshot (15)" src="https://github.com/user-attachments/assets/785ee97a-3ab6-4d12-a51e-d6a963e815ea" />

# SmartBudget Inventory Management System

A web-based inventory management application built with **Python, Flask, and MySQL**. It provides separate user and administrator dashboards for tracking stock, stock movements, and inventory performance.

## Main features

### User dashboard
- Register and sign in with password hashing.
- Maintain a private inventory for each user account.
- Add, edit, and remove stock products.
- Track product quantity, buying price, and selling price.
- Identify low-stock products (5 units or fewer) and out-of-stock products.
- Record stock leaving inventory for **Sale**, **Damaged**, **Internal use**, or **Other**.
- Automatically reduce stock when a stock-out movement is recorded.
- Restore stock when a stock-out record is undone/deleted.
- Import stock from CSV or Excel (`.xlsx`) after previewing the rows.
- Filter stock movement reports by date and reason.
- Download inventory reports as PDF.

### Administrator dashboard
- View platform-wide inventory totals and stock value.
- Monitor low-stock and out-of-stock products.
- View inventories across user accounts.
- Review recent stock movements and recorded sales value.
- Switch between dashboard sections from the sidebar without scrolling through one long page.
- Search and filter global inventory, stock movements, and user accounts.
- View six-month stock movement analytics and the highest-value inventory products.
- Download a platform-wide inventory CSV report for Excel.
- Review administrator activity logs for user updates, password resets, and account deletions.

## Technology
- Python
- Flask
- MySQL
- mysql-connector-python
- HTML and CSS
- ReportLab (PDF reports)
- openpyxl (Excel imports)

## Project structure

```text
SmartBudget_Advanced/
├── app.py
├── requirements.txt
├── README.md
├── .gitignore
├── .env.example
├── static/
│   └── style.css
└── templates/
    ├── admin_dashboard.html
    ├── user_dashboard.html
    ├── login.html
    ├── register.html
    ├── auth_base.html
    ├── error.html
    └── stock_import_preview.html
```

## Requirements

- Python 3.10 or newer
- MySQL Server
- A MySQL database named `smart_budget`
- Git (only needed for GitHub upload)

The application creates its inventory and administrator activity-log tables automatically when the administrator dashboard is opened. Activity logs capture administrator account-management actions; they do not store passwords.

The application expects the existing `users` table with these columns:

```sql
user_id, username, password_hash, role, created_at
```

The current app also uses the existing `incomes`, `expenses`, and `savings_goals` tables for legacy compatibility. Inventory tables are created by the application when needed.

## Setup

### 1. Create the database

In MySQL Workbench, run:

```sql
CREATE DATABASE IF NOT EXISTS smart_budget;
```

Make sure the required existing user and legacy tables are present before running the application.

### 2. Open a terminal in this project folder

The folder should contain `app.py` and `requirements.txt`.

### 3. Install Python packages

```bash
python -m pip install -r requirements.txt
```

### 4. Configure environment variables

Set the database connection values for your own computer. Example values:

| Variable | Example |
|---|---|
| `DB_HOST` | `localhost` |
| `DB_PORT` | `3307` |
| `DB_USER` | `root` |
| `DB_PASSWORD` | your local MySQL password |
| `DB_NAME` | `smart_budget` |
| `SMARTBUDGET_SECRET` | a long random secret value |

On Windows Command Prompt, for the current terminal session:

```bat
set DB_HOST=localhost
set DB_PORT=3307
set DB_USER=root
set DB_PASSWORD=YOUR_MYSQL_PASSWORD
set DB_NAME=smart_budget
set SMARTBUDGET_SECRET=REPLACE_WITH_A_LONG_RANDOM_SECRET
```

Do not put real passwords or secret keys in source code. Do not commit a `.env` file or credentials to GitHub.

### 5. Run the application

```bash
python app.py
```

Open this address in your browser:

```text
http://127.0.0.1:5000
```

## First administrator account

The current development version bootstraps an administrator account:

- Username: `admin`
- Initial password: `1234`

Change this password immediately after the first sign-in. Do not use the starter credentials on a public server. The bootstrap behavior is intended for local development and should be replaced with a secure administrator setup before deployment.

## Uploading to GitHub

From this project folder, run:

```bash
git init
git add .
git commit -m "Initial SmartBudget inventory management system"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/SmartBudget-Inventory-System.git
git push -u origin main
```

Replace `YOUR-USERNAME` with your GitHub username.

## Important security and deployment notes

This is a learning/development project, not a production-hardened service. Before deploying it publicly:

- Use a strong, private `SMARTBUDGET_SECRET`.
- Use a dedicated MySQL account with limited permissions rather than the MySQL root account.
- Change the starter administrator password and improve the bootstrap process.
- Enable HTTPS and add CSRF protection.
- Configure secure session cookies, upload validation, backups, and production error logging.
- Never commit database passwords, `.env` files, receipt uploads, or real customer data.

## Inventory report accuracy

New stock-out records save product-name and buying-cost snapshots so later product edits do not rewrite historical report values. Older records may not have cost snapshots; the application does not guess missing historical costs. Reported gross profit is before overhead expenses such as rent, wages, transport, and taxes.

## License

No license has been selected yet. Add a `LICENSE` file if you decide how you want others to use, modify, and distribute this project.
