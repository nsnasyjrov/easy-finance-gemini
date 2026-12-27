# Architecture

## Phase 1 boundary

The connector runs locally on Windows. The application has no backend, telemetry, MCP endpoint, or live retail-bank API. Official statement files are imported by the user into a local SQLite database. A `BankProvider` interface allows a future approved provider, while `TBankRetailProvider` fails closed for live reads until an official supported interface is established.

```text
Typer CLI ──> services ──> BankProvider interface
                  │             └── TBankRetailProvider (manual auth only; no data calls)
                  ├── CSV importer ──> domain models
                  └── repository ──> local SQLite
```

## Modules

- `models`: Pydantic domain types and Decimal money.
- `providers.base`: provider contract; `providers.tbank`: safe disabled retail connector.
- `auth`: isolated, persistent Playwright context; user completes all authentication. Status is `unknown` when a profile exists because no supported session-check contract was confirmed.
- `storage`: SQLite schema, transactions, idempotent imports and deduplication.
- `services.importer`: CSV normalization and conservative category/direction mapping.
- `security`: secret-safe diagnostics and local profile path handling.
- `cli`: local commands for auth, imported records, sync status, doctor, and JSON export.

## Data decisions

- Amounts use `Decimal`; transaction identity uses bank operation ID when present and a stable content hash otherwise.
- Local storage keeps only data needed for finance views. The importer masks account identifiers in display output and never logs source rows.
- `sync` reports that live synchronization is unavailable. It never silently substitutes synthetic or imported records for a live sync result.
- No HTTP client, endpoint strings, browser network interception, DOM scraping, transfer action, or payment action is included.

