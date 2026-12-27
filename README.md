# Easy Finance

A local-first personal finance application with a desktop interface, bank data ingestion, an SQLite store and optional MCP and Telegram integrations.

## Development

Python 3.12 or newer is required. From the repository root:

```powershell
cd bank-connector
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\python -m ruff check .
.\.venv\Scripts\python -m mypy
```

The test suite includes integrations that may require optional local facilities. Review the tests and configuration before running them. Never use real credentials or financial records in tests.

## Layout

- `bank-connector/src/easy_finance/` contains the application.
- `bank-connector/tests/` contains tests and synthetic fixtures.
- `docs/` contains architecture, security and an example MCP configuration.
- `scripts/` contains reusable development and launch scripts.

See `PUBLIC_MIRROR_SCOPE.md` for the scope of this snapshot.
