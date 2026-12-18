# Tinyledger

Tinyledger is a small, offline billing library and CLI. It uses only Python
3.10+ and the standard library. Amounts are integer minor units; date-sensitive
library calls take an explicit date or clock.

## Run locally

From this directory:

```sh
python3 -m unittest discover -s tests -t .
python3 -m tinyledger export --format csv --output /tmp/invoices.csv
python3 -m tinyledger report revenue
python3 -m tinyledger report aging --as-of 2025-04-01
python3 -m tinyledger refund inv_001 --amount 500 --reason credit --idempotency-key example --on 2025-04-01
```

By default, each CLI invocation creates an in-memory ledger with two fictional
accounts and three invoices. `inv_001` is paid; `inv_002` and `inv_003` are open.
The default export has three records; `--status paid` selects one. This data
never uses the current time or the network.

Use the global `--database PATH` option before a subcommand to open a persistent
SQLite ledger instead. Persistent ledgers are initialized with an empty schema
and are **not** seeded. Library callers populate them through `LedgerStore`.
Export options include `--customer-id`, `--status`, and `--include-void`.

## Code map

- `models.py`, `money.py`: validated domain records and exact arithmetic.
- `config/`: settings adapters and normalized configuration snapshots.
- `retry.py`: effective retry policies and injected sleep support.
- `storage.py`, `seed.py`: SQLite persistence and offline sample records.
- `pagination.py`, `api.py`: transport-neutral list and detail handlers.
- `discounts.py`, `refunds.py`: coupon rules and idempotent refund processing.
- `reports.py`: flat export rows, revenue totals, aging, and statements.
- `export.py`, `cli.py`: serialization, atomic export replacement, and commands.

CLI configuration is loaded once per invocation. `--config PATH` selects an INI
file; no home-directory files are discovered. For example:

```ini
[export]
format = json
include_void = false

[ledger]
page_size = 20
```

SQLite is the only backend; the API module is a library, not a running HTTP
server. The simple reporting implementation favors readability over query
efficiency. Coupon rules have intentionally sparse direct test coverage.
