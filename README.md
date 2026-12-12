# Stockroom â€” Shop management

A local, responsive shop-management website built with Python's standard library, SQLite, and plain HTML/CSS/JavaScript. All records stay in `shop.db` on this computer.

## Features

- Live dashboard with today's sales, orders, stock value, low-stock alerts, and seven-day sales chart.
- Product catalogue: create, edit, archive, unique SKU/barcode, selling price, cost, category, and reorder threshold.
- Product search by name, category, or SKU; low-stock and out-of-stock filters.
- Point-of-sale basket with multiple products, editable quantities, customer, payment method, percentage discount, and tax.
- Atomic checkout that records a receipt and reduces stock; the basket total is a preview until checkout is completed.
- Printable receipts; sales ledger with customer, payment, item details, CSV export, and return/refund action that restores stock.
- Customer records and lifetime order totals.
- Supplier records; stock receiving logs a supplier/purchase reference, increases inventory, and updates unit cost.
- Expense records and seven-day sales/cost report with top-selling products.
- Dark-mode preference and complete JSON data backup download.
- First-run owner setup, secure sign-in/sign-out, 12-hour sessions, and a 10-minute lock after repeated failed logins.
- Admin and staff roles, teammate creation/disable, password reset, and password change.
- Shop profile settings (name, phone, address, default tax) and an activity audit trail.
- Admin-only access to finance, reports, supplier records, team controls, and data backups; staff access is limited to checkout/customer work and shop-floor views.
- Passwords stored as salted PBKDF2 hashes; session tokens are random, HTTP-only, SameSite cookies and only their hashes are stored.
- SQLite database migration: new app tables and columns are added while existing products and sales are retained.

## Run on Windows

From this folder, run:

```powershell
python app.py
```

If the Windows Python Store alias is inactive, use the installed interpreter directly:

```powershell
& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" app.py
```

Then open [http://127.0.0.1:8000](http://127.0.0.1:8000). Stop the server with `Ctrl+C`.

On first open, create the shop owner account. There is no built-in default username or password. The owner can create staff accounts from **Team & shop settings**. If the owner forgets their password, stop the server and run `python app.py --reset-password` (or `& "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe" app.py --reset-password` on this Windows setup), then restart the app.

The app needs no pip packages. Four sample products are inserted only if the database is empty. Replace those samples with your shop's real catalogue before relying on the reports for business decisions. The app runs locally; it is not published to the public internet.

## Public college demo (Render Free)

`render.yaml` describes a free Render web service in Singapore. The SQLite demo database uses `/tmp/shop.db`, HTTPS cookies are enabled, and `/healthz` is the health check. First owner setup is protected by a generated `SHOP_SETUP_KEY`.

The free service can sleep when idle, and its temporary filesystem can be cleared when it restarts or redeploys. If that happens, the demo account and records need to be set up again. Use sample data only; do not enter real shop or customer records. See [Render free-plan limits](https://render.com/docs/free).

To deploy, create a GitHub repository for this source, connect it to Render, choose **New â†’ Blueprint**, and approve the `render.yaml` service. After deployment, copy the generated `SHOP_SETUP_KEY` from the service's environment settings and enter it on the first owner-setup screen. The hosted demo database starts empty and is separate from this computer's `shop.db`.

