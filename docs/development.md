# Local development

The default setup needs no AI credentials: analysis is deterministic and retrieval uses the
source registry. Address lookup needs a Google Maps key.

## Web

From the repo root:

```
npm install
npm run dev:web
```

It expects the API at `http://localhost:8000`. `npm run build:web` makes a production build.

## API

From `apps/api` (Python 3.11 or newer):

```
python -m venv .venv
.venv\Scripts\activate          # macOS/Linux: source .venv/bin/activate
pip install -e .[dev]
uvicorn app.main:app --reload --port 8000
```

Run the tests with `pytest -q`. They mock external calls and need no `.env`. Don't run them from
a checkout whose `.env` points at a production database.

## Settings

Copy `.env.example` to `.env` in the repo root; it lists the available settings. The API also
reads `.env.local`, `apps/api/.env` and `apps/api/.env.local`. One setting is not in the example:
`ADMIN_USER_EMAILS`, a comma-separated list of emails given the `admin` role on login.
