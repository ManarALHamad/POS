# POS

A lightweight web-based point of sale foundation for a small food business. This phase provides a FastAPI application, server-rendered welcome page, environment configuration, logging, and automated checks. It intentionally does not include authentication, database models, or POS workflows.

## Requirements

- Python 3.12 (recommended; Python 3.13 is also supported by these dependencies)
- pip
- Git (optional, for cloning the repository)

The runtime dependency list is kept to the technologies planned for the application. `SQLAlchemy` is pinned to the 2.0 series, and Psycopg 3 uses its bundled binary distribution for straightforward local development. Test and browser automation packages are in `requirements-dev.txt`.

## macOS setup

From the repository root:

```bash
python3.12 --version
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
cp .env.example .env
```

If your Python 3.12 executable is named `python3` instead, substitute `python3` for `python3.12` in the first two commands.

## Windows setup (PowerShell)

From the repository root:

```powershell
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
Copy-Item .env.example .env
```

If PowerShell blocks activation due to the current execution policy, use a Command Prompt instead:

```bat
py -3.12 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
python -m pip install -r requirements-dev.txt
copy .env.example .env
```

## Configure and start

The example `.env` sets harmless local defaults. Settings can also be supplied as environment variables; variable names are case-insensitive. No database connection is made in this foundation phase.

Start the development server from the repository root with the virtual environment active:

```bash
uvicorn app.main:app --reload
```

Open <http://127.0.0.1:8000/> to view the welcome page. The health check is at <http://127.0.0.1:8000/health>, and interactive API documentation is at <http://127.0.0.1:8000/docs>.

For a production-style local process, omit `--reload`:

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## Run automated checks

```bash
python -m pytest
```

The initial tests cover application configuration, the rendered welcome page, the health endpoint, and static file serving. Playwright is included for browser-level testing in later phases; these foundation tests use HTTPX through FastAPI's test client.

## Project layout

```text
app/
  core/       Settings and logging
  static/     CSS and other static assets
  templates/  Jinja2 HTML templates
  main.py     FastAPI application factory and routes
tests/        Automated tests
```

## Configuration

Copy `.env.example` to `.env` for local development. `.env` is ignored by Git. Current settings:

| Variable | Default | Purpose |
| --- | --- | --- |
| `APP_NAME` | `POS` | Application title and welcome heading |
| `APP_ENV` | `development` | Environment label in startup logs |
| `LOG_LEVEL` | `INFO` | Python logging level |

## Production direction

The application is structured for later additions such as database wiring and Alembic migrations. Before deployment, configure secrets and environment variables in the hosting provider, add a PostgreSQL health/readiness strategy, and run the application behind the platform's process and HTTPS setup. No cloud services or deployment are configured by this phase.
