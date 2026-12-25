# POS — multi-tenant SaaS point of sale

A web-based, multi-tenant point-of-sale platform. Anyone can create an account. After verifying their email, a user can apply to register a business, and a platform Superadmin approves, rejects or suspends each application. Every business (tenant) starts with one shop. The schema supports many shops per tenant, limited by the subscription plan.

Architecture, security model and migration notes: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

## Requirements

- Python 3.12
- PostgreSQL 14 or newer
- pip

Runtime dependencies use FastAPI, SQLAlchemy 2.0, Psycopg 3, Alembic, Jinja2, and Pydantic Settings. Monetary columns use `NUMERIC` with three decimal places for BHD. Store all monetary values in Python as `Decimal`; do not use floats.

## Install Python dependencies

### macOS

From the repository root:

```bash
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

Install/start PostgreSQL if needed:

```bash
brew install postgresql@16
brew services start postgresql@16
```

### Windows PowerShell

Install PostgreSQL 14 or newer with the official Windows installer, then open PowerShell at the repository root:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

If PowerShell blocks activation, use Command Prompt and run:

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
copy .env.example .env
```

## Create development and test databases

Create two separate databases and a local role. Choose a password for your own machine; do not commit it:

```sql
CREATE ROLE pos_user LOGIN PASSWORD 'replace-with-a-local-password';
CREATE DATABASE food_pos_db OWNER pos_user;
CREATE DATABASE food_pos_test_db OWNER pos_user;
```

Run these statements as a PostgreSQL administrator, for example with `psql -U postgres`. If your role or databases already exist, keep them and configure their connection details rather than recreating them. The test database name must clearly contain `test`.

Set `DATABASE_URL` and `TEST_DATABASE_URL` in the ignored local `.env` file. Example format:

```dotenv
APP_ENV=development
DATABASE_URL=postgresql+psycopg://pos_user:password@localhost:5432/food_pos_db
TEST_DATABASE_URL=postgresql+psycopg://pos_user:password@localhost:5432/food_pos_test_db
BUSINESS_TIMEZONE=Asia/Bahrain
CURRENCY=BHD
```

URL-encode reserved characters in passwords. `.env.example` uses only placeholder credentials and must not be used as a live database credential.

Tests set `APP_ENV=test`, require `TEST_DATABASE_URL`, and refuse non-local hosts or database names without a `test` marker. They never select `DATABASE_URL`. The test fixtures build the schema with the real migrations inside a transaction that is always rolled back, so nothing persists in the test database (see [Run tests](#run-tests)). They do not drop tables or databases.

## Run migrations

Check `APP_ENV=development` and inspect the host and database name in `DATABASE_URL` before migrating. Alembic reads the same Pydantic Settings configuration as the application. From the repository root with the virtual environment active:

```bash
alembic current          # shows the applied revision
alembic upgrade head     # applies pending forward migrations
```

| Revision | Purpose |
| --- | --- |
| `0001_initial_database` | Original single-business schema |
| `0002_preserve_financial_records` | Delete-protection triggers for financial and audit rows |
| `0003_multi_tenant_foundation` | Tenants, shops, memberships, applications, plans, subscriptions, sessions, notifications, platform audit log. Adds `tenant_id`/`shop_id` to every shop-level table. Seeds the `starter` plan (1 shop). |
| `0004_row_level_security` | PostgreSQL row-level security (forced) on all shop-level tables |
| `0005_allow_negative_daily_net` | Lets a daily closing's net total be negative; component totals stay non-negative |

`0003` is non-destructive. If the database already contains pre-SaaS catalog, order or staff data, it is attached to a single approved "Legacy business" tenant with one "Main shop", and staff become members. The downgrade of `0003` refuses to run once any tenant exists. Do not run downgrades against a database containing business data. Add schema changes as new forward migrations, and back up production databases (`pg_dump`) before upgrading.

### Production database roles (recommended)

The application role owns its tables in local development, so migration `0004` uses `FORCE ROW LEVEL SECURITY` to make policies apply to the owner as well. In production, run `alembic upgrade head` as an owner role and serve traffic with a separate login role that has only `SELECT, INSERT, UPDATE` (no `DELETE` on financial tables) and no ownership. RLS then also holds against that role.

## Create the first Superadmin

Public registration never creates platform administrators. Use the bootstrap command. It prompts for the password without echoing it and never accepts it as an argument:

```bash
python -m scripts.create_superadmin --email admin@example.com --name "Platform Admin"
```

For automation, pipe the password on standard input: `... --password-stdin --yes`. To grant the role to an existing account, use `--email user@example.com --promote-existing`. Every grant is recorded in the platform audit log. Sign in at <http://127.0.0.1:8000/superadmin/login>. Superadmin sessions use a separate cookie scoped to `/superadmin` and expire after `ADMIN_SESSION_TTL_MINUTES`.

## Optional fictional development catalog

Catalog rows belong to a shop. After a business has been approved in the local development database, seed its first shop:

```bash
python -m scripts.seed_dev --tenant-slug <business-slug> [--shop-code MAIN]
```

The script only runs with `APP_ENV=development` and rejects test or non-local database targets.

## Start the application

```bash
uvicorn app.main:app --reload
```

| URL | Purpose |
| --- | --- |
| <http://127.0.0.1:8000/register> | Create an account. With `EMAIL_BACKEND=console` (development only), the verification link is printed in the server log. |
| <http://127.0.0.1:8000/dashboard> | Verify status, apply to register a business, see application status and notifications, open the POS |
| <http://127.0.0.1:8000/shops/{shop_id}> | POS screen for an approved business |
| <http://127.0.0.1:8000/superadmin> | Approvals, businesses, shops, users, plans, statistics and audit log |
| <http://127.0.0.1:8000/health>, `/db/ready` | Process health and sanitized database readiness |
| <http://127.0.0.1:8000/docs> | API documentation |

### End-to-end walkthrough

1. Register at `/register` and open the verification link from the server log.
2. Sign in and choose **Register a business**. The business and its first shop are created as *pending approval*, and the POS stays locked.
3. Sign in to `/superadmin` as a Superadmin, open **Applications**, then approve, or reject with a reason.
4. The owner receives an in-app notification and an email. After approval, **Open POS** appears on the dashboard.
5. As the owner, add a category and products under **Manage catalogue**, then ring up a sale.
6. Add staff with `POST /api/shops/{shop_id}/staff` (`{"email": ..., "role": "cashier"}`). The person must have registered and verified their email first.

### Shop operations API

All routes are under `/api/shops/{shop_id}`. Each requires a signed-in member of that shop and the `X-CSRF-Token` header on writes; the token comes from `GET /api/me`.

| Method and path | Who | Purpose |
| --- | --- | --- |
| `POST /orders/{order_id}/receipt` | any staff | Issue the receipt for a fully paid order. Repeating the call returns the same receipt. |
| `GET /orders/{order_id}/receipt` | any staff | Fetch the issued receipt, including its customer link token |
| `POST /expenses`, `GET /expenses?day=YYYY-MM-DD` | owner, manager | Record or list expenses (timezone-aware `spent_at`, never in the future) |
| `POST /daily-closings`, `GET /daily-closings`, `GET /daily-closings/{date}` | owner, manager | Close a business day and freeze its totals; list or read closings |
| `GET /reports/daily-sales?day=` | owner, manager | Live totals for a day, including expenses and whether the day is closed |

Customers open their receipt at `/receipts/{token}` without signing in. It shows only the frozen snapshot taken at issue time and expires after `RECEIPT_LINK_TTL_DAYS`.

A business day can be closed once per shop. After that, the API refuses new payments, refunds and expenses dated that day with `409 Conflict`. The net total may be negative when expenses exceed net sales. Sales, refunds and expenses can never be negative, and the net must always equal sales minus refunds minus expenses.

## Run tests

Make sure PostgreSQL is running and `food_pos_test_db` exists, then run:

```bash
python -m pytest
```

Tests force `APP_ENV=test` and `EMAIL_BACKEND=memory`, use only `TEST_DATABASE_URL`, and refuse non-local hosts or database names without a `test` marker. They never select `DATABASE_URL`.

Each test run opens one connection with a transaction that is never committed. Inside it, the run creates a private schema, applies the real Alembic migrations (so RLS policies and triggers are exercised), runs each test in a savepoint, and finally rolls everything back. The test database is left exactly as it was found; tests create and drop nothing permanently.

Coverage includes registration, email verification, login lockout, sessions and CSRF. It also covers business applications, pending-business restrictions, Superadmin approval, rejection and suspension, owner, manager, cashier and Superadmin permissions, multiple tenants and shops, plan limits, cross-tenant and cross-shop access attempts (HTTP, RLS and composite foreign keys), database constraints, audit-log immutability, the Superadmin CLI, and the migration chain including the legacy backfill. Playwright is installed for browser tests; none are written yet.

## Database model overview

Platform level: `User`, `EmailVerificationToken`, `UserSession`, `PlatformRole` (Superadmin; separate from tenant roles), `Tenant`, `Shop`, `TenantMembership` (owner, manager, cashier), `ShopAssignment` (which shops a cashier may use), `BusinessApplication`, `SubscriptionPlan`, `Subscription`, `PlatformAuditLog`, `Notification`.

Shop level, each row carrying `tenant_id` and `shop_id`: `Category`, `Product`, `Order`, `OrderItem`, `Payment`, `Refund`, `Receipt`, `Expense`, `DailyClosing`, `ShopSetting`, `ShopAuditLog`.

Business approval (`business_applications.status`), tenant lifecycle (`tenants.status`), shop operation (`shops.status`) and billing (`subscriptions.status`) are separate columns. Identifiers such as SKU, order number and idempotency keys are unique per shop. Composite foreign keys keep every child row in the same shop as its parent. Monetary columns use `NUMERIC` with three decimal places for BHD, and Python code uses `Decimal`, never floats. Order totals are always computed server-side. Financial and audit rows cannot be deleted, by the ORM or by SQL.

## Project layout

```text
app/
  core/       Settings and logging
  db/         platform_models.py, models.py (shop level), money, sessions + RLS context
  security/   Argon2 passwords, tokens, auth/CSRF/tenant-scope dependencies
  services/   accounts, businesses (applications, approval, shops, plans), pos, audit, email, notifications
  web/        HTML routers (auth, superadmin), JSON POS API, templating helpers
  static/     CSS and vanilla JavaScript
  templates/  Jinja2 templates
  main.py     FastAPI factory, error handlers, security headers
docs/         Architecture and security notes
migrations/   Alembic environment and versioned migrations
scripts/      create_superadmin (bootstrap), seed_dev (development only)
tests/        Automated tests, factories and database isolation fixtures
```
