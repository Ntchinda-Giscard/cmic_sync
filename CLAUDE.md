# CLAUDE.md

Middleware ("intergiciel de pénalités d'enlèvement") that reads a customer's pickup-planning tool
(MySQL/MariaDB, read-only) and blocks/unblocks sales orders or customers in **Sage X3** through X3's
SOAP web services while a pickup penalty is due, with a web admin UI. Functional spec, in French,
with the EF-xx / RG-xx ids quoted in the code: [docs/specification.md](docs/specification.md).

## Architecture: two databases, never confuse them

- **`projetyous` is NOT our database.** It belongs to another application (the PHP planning tool).
  We only read it, with a read-only account. Never migrate it, never write to it.
  - Dev: a copy on Neon PostgreSQL, `DATABASE_URL` (pooled) in `.env`, schema `projetyous`. That URL
    is the production branch of the user's *separate* Neon project "CarGo" (`twilight-lab-09889035`,
    db `neondb`). Never touch `public` or `neon_auth`.
  - Prod: the customer's MariaDB 10.4 (XAMPP-style, db `projetyous`). The connection can also be
    entered in the admin UI (it then wins over the env var).
- **Our own database is a SQLite file the app creates itself** (`APP_DB_PATH`, default
  `data/cmic_sync.db`, `/data/cmic_sync.db` in Docker). It is migrated automatically at startup.
  The app is a middleman between the planning tool and X3; this file is its own memory: blocks it
  placed, anomalies, the event log, UI settings (`app_setting`) and admins. Nothing of ours lives on
  Neon (an early `cmic_sync` schema there was dropped on 2026-12-21).
- **Prod deliverable**: a Docker container (the spec says Windows service). `cmic-sync serve` runs the
  admin UI (FastAPI, port 8080) and the processing loop in one process.
- **Sage X3**: generic SOAP web services `CAdxWebServiceXmlCC` (RPC/encoded). Envelopes are built by
  hand in `x3/soap.py`. Do not switch to a WSDL client: they handle RPC/encoded poorly.

## Commands

```bash
uv sync                                         # install (Python 3.13)
uv run pytest                                   # tests: temp SQLite files + fake X3/SMTP, no network
uv run ruff check src tests && uv run ruff format src tests
uv run cmic-sync serve                          # admin UI + loop, http://127.0.0.1:8080
uv run cmic-sync create-admin NAME              # first admin (or ADMIN_USERNAME/ADMIN_PASSWORD env)
uv run cmic-sync gen-secret                     # value for SECRET_KEY
uv run cmic-sync check                          # app SQLite (+ revision), source DB, X3
uv run cmic-sync once                           # one cycle; `run` loops without the UI
uv run cmic-sync dev-load-source projetyous.sql --reset   # dump -> Neon schema projetyous (PG only)
uv run alembic check                            # models vs the SQLite file must report no diff
SECRET_KEY=... docker compose up --build        # MariaDB 10.4 (stand-in for the planning tool) + app
```

## Code map (`src/cmic_sync`)

- `config.py`: pydantic-settings, startup knobs (env vars, see `.env.example`).
- `managed_config.py`: the settings editable in the UI (sections source, x3, processing, smtp,
  alerts). Initial values come from the env (`ManagedConfig.from_env`); a section saved in the UI wins,
  except `Section.env_only` fields (X3 objects, fields and block web services), never shown nor saved.
- `config_store.py`: `app_setting` rows (one JSON per section; `SecretStr` fields stored as `enc:` +
  Fernet token) and internal state (`state.*`: last cycle, last alert email, last purge).
- `security.py`: scrypt password hashing, Fernet cipher from `SECRET_KEY`. `admins.py`: admin users.
- `db/engines.py`: `build_engine` for the source (PG `schema_translate_map`, pooler-safe; MySQL: the
  DB in the URL) and `build_sqlite_engine` for our DB (WAL, busy timeout, shared by web and worker
  threads). `db/migrate.py`: Alembic upgrade in code. `db/types.py`: `UTCDateTime`, `Money` (exact
  Decimal stored as text, since SQLite has no decimal type).
- `db/source_models.py`: read-only mirror of `projetyous.sql` (`livraison`, `config_systeme`).
- `db/app_models.py` + `migrations/`: `x3_block` (registry of blocks we placed; `hold_until` after a
  manual release), `order_anomaly`, `event_log`, `app_setting`, `admin_user`.
- `planning/source.py`: `LivraisonSource` maps `livraison` rows to `domain.PlanningOrder`; `OverdueRule`
  is the blocking rule (due when today > `date_d` + 15 days, `Livré` rows ignored, both editable).
- `x3/soap.py`: SOAP client. `x3/gateway.py`: `SoapX3Gateway` / `FakeX3Gateway`, built from `X3Config`.
- `sync/engine.py`: one cycle = existence check of every order number (anomalies), then block/unblock
  decisions; targets on hold are skipped. `sync/store.py`: each action + its log entry in one transaction.
- `service.py`: `Service` wires everything; rebuilds the source engine and X3 gateway when their
  settings change; manual release and the connection tests used by the UI.
- `notify.py`: SMTP sending with retry; anomaly digest (frequency, each anomaly reported once, never raises).
- `worker.py`: `run_once` (cycle, then digest + daily log purge) and `WorkerLoop` (thread, "run now").
- `web/`: FastAPI app (`app.py`), routes (`views.py`), settings form specs (`forms.py`), read queries
  (`queries.py`), Jinja templates and static CSS/JS. No external assets.

## Conventions and gotchas

- Our DB is SQLite only. Migrations use `render_as_batch=True`; after a model change, add a revision,
  then run `alembic check`. Use `UTCDateTime` for timestamps (aware UTC in Python) and `Money` for amounts.
- psycopg 3 runs with `prepare_threshold=None` (Neon PgBouncer, transaction mode) for the dev source.
- `dev-load-source` refuses non-PostgreSQL targets, so it can never write to the real MySQL.
- Safe defaults: dry-run on, X3 `fake`. Nothing is written to X3 unless both change (UI or env).
  Dry-run blocks are stored with `simulated=true` and are ignored in real mode.
- Web security: session cookie signed with a key derived from `SECRET_KEY`, CSRF token on every POST,
  login throttling, strict CSP (no inline script/style: put JS in `static/app.js`), `no-store` pages.
  Losing `SECRET_KEY` makes saved passwords unreadable (`SecretKeyError`), so they must be re-entered.
- Domain text, UI, logs and docs are in French (spec language); identifiers are in English.
- `projetyous.sql` holds real customer data and a plaintext tool login. Keep it out of images
  (`.dockerignore`), and keep test data synthetic.

## Open questions (block full behaviour)

1. **Unblocking is undefined**: the customer gave the rule and the X3 call for blocking only. `livraison`
   has no penalty amount or paid status (EF-05), so `LivraisonSource` never returns `PAID` and nothing is
   released automatically; `set_block(blocked=False)` on an order raises `X3NotConfigured`. Needed: the
   event that releases an order and the matching import line.
2. **X3 blocking mechanism**: orders are blocked (customer's decision, `account_target="order"` by default)
   through the standard import web service `AOWSIMPORT`, template `ZYSOH`, JSON input, line
   `E;<order>;;MANUEL;2;<HH:MM local>;<user>|END` (`x3/gateway.py::build_order_block_input`). The call can
   succeed while the import is rejected: `import_error` checks `status`, error messages and `O_STATUS`.
   Blocking customers instead would need a custom subprogram (`build_block_input`, proposed contract).
   The journal records which web service was called (`event_log.web_service`; event types
   `BLOCK_ORDER`/`BLOCK_CUSTOMER`/`UNBLOCK_ORDER`/`UNBLOCK_CUSTOMER`/`X3_FAILED`, plus `CYCLE`
   and `SERVICE` for launches).
3. **To validate on the customer's X3** (V11, HTTP Basic works, pool `SEEDPOOL`): a real `AOWSIMPORT`
   answer (its description lists `O_REQNUM`, `O_STATUS`, `O_MESSA` in `GRP1`), how it answers an unknown
   order number, and, only if the options are used, `SOH`/`SOHNUM`/`BPCORD` read, the wording of the
   "record not found" message, and `BPC`/`BPCTYP` values for a miscellaneous customer.
4. **Order existence check is off by default** (`X3_ORDER_PUBLICATION` empty, the user's decision on
   2026-12-28): the customer only provides `AOWSIMPORT`, and `SOH` isn't published in their test folder
   `SRPCTEST`. EF-14 anomalies then only cover blank numbers; X3 is expected to reject unknown ones.
   If the check is turned on, it costs about 400 uncached reads per cycle.

Data-quality facts from the dump: `Ncde` is typed by hand (`BC*054`, 4- or 6-digit sequences),
`date_d` contains years 0001 / 0026 / 2029, some `Ncde` repeat across rows, and `Client` is a free-text
name, not an X3 customer code, so the customer code must come from the X3 order.
