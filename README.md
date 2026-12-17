# POS

A lightweight web-based point of sale foundation for a small food business. Phase 1 provides FastAPI, Jinja2, static assets, settings, and logging. Phase 2 adds the PostgreSQL data model, connection/session management, Alembic migration, and isolated test database safeguards. Authentication and POS workflows are not implemented yet.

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

Tests set `APP_ENV=test`, require `TEST_DATABASE_URL`, and refuse non-local hosts or database names without a `test` marker. They never select `DATABASE_URL`. The test fixture creates missing tables in the dedicated test database and wraps each test's data changes in a rollback. It does not drop tables or databases.

## Run migrations

Check `APP_ENV=development` and inspect the host and database name in `DATABASE_URL` before migrating. Alembic reads the same Pydantic Settings configuration as the application. From the repository root with the virtual environment active:

```bash
alembic upgrade head
```

This applies the versioned schema migration and creates the Alembic version table. Do not run migration downgrade commands against a database containing business data. Schema changes should be added as new forward migrations.

## Optional fictional development catalog

After migrating the verified local development database, you can insert a small fictional catalog. The script only runs with `APP_ENV=development` and rejects test or non-local database targets:

```bash
python -m scripts.seed_dev
```

## Start the application

```bash
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/> for the welcome page, <http://127.0.0.1:8000/health> for process health, and <http://127.0.0.1:8000/db/ready> for a sanitized database readiness result. Database readiness returns only `ready` or `unavailable`, never connection details. API docs are at <http://127.0.0.1:8000/docs>.

## Run tests

Make sure PostgreSQL is running and `food_pos_test_db` exists, then run:

```bash
python -m pytest
```

The tests cover Phase 1 routes, model relationships and historical item snapshots, uniqueness/check constraints, Decimal arithmetic, Bahrain business dates, and transaction rollback. Playwright is included for later browser-level tests; no POS interface exists yet.

## Database model overview

- `User` records staff actors; no authentication flow is included.
- `Category` has many `Product` records; SKU and category names are unique.
- `Order` has `OrderItem`, `Payment`, and one `Receipt`; order/payment idempotency keys and receipt/order/number constraints prevent duplicates.
- `OrderItem` stores the product name, unit price, quantity, and line total as an immutable purchase snapshot.
- `Payment` supports manually recorded `cash`, `card`, and `benefitpay`; `Refund` records refunds against payments.
- `Expense`, `DailyClosing`, `AuditLog`, and `BusinessSetting` support future operational reporting and configuration.

Fulfillment and payment status are separate. Foreign keys restrict deletion of referenced financial records, and there are no ORM delete cascades. Timestamps use timezone-aware PostgreSQL values; `business_date()` converts aware timestamps to Asia/Bahrain before reporting. Receipt rows store a JSON receipt snapshot and a high-entropy random access token, not PDF bytes.

## Project layout

```text
app/
  core/       Settings and logging
  db/         Models, money helpers, engine/sessions, business time
  static/     CSS and other static assets
  templates/  Jinja2 templates
  main.py     FastAPI factory and routes
migrations/   Alembic environment and versioned migrations
scripts/      Optional development-only seed script
tests/        Automated tests and database isolation fixture
```
