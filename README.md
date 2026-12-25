# Training record

A web app to explore your Polar training sessions: a filterable list with a map of each route, the competitions with their results, and a heatmap of every route. Each user signs up, connects their Polar account and gets their history imported through Polar's AccessLink API.

It is a Flask app with a SQLite database and a plain JavaScript frontend, deployed on Fly.io.

## Setup

The Docker image runs Python 3.14.

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
python -m training.db init
```

Then fill in `.env`, where each setting is explained:

- `TRAINING_SECRET_KEY` is required.
- `POLAR_CLIENT_ID` and `POLAR_CLIENT_SECRET` are needed to connect Polar. Create a client at <https://admin.polaraccesslink.com> with `http://localhost:8000/polar/callback` as a redirect URL.
- `TRAINING_MAPBOX_TOKEN` is optional.

Start the app, open <http://localhost:8000>, sign up and connect Polar.

## Commands

Run them from the project root with the virtualenv active. `NAME` is a username in the app.

### Web app

| Command | What it does |
| --- | --- |
| `python -m training.web` | Serve the app on <http://localhost:8000> |
| `flask --app training.web run --port 8000 --debug` | Same, reloading on code changes |

### Database

| Command | What it does |
| --- | --- |
| `python -m training.db init` | Create the tables, or add the missing ones |
| `python -m training.db backup FILE` | Copy the live database to `FILE` |
| `python -m training.db restore FILE` | Replace the database's contents with `FILE`'s |

Backup and restore are safe while the app is running.

### Users

Both prompt for the password.

| Command | What it does |
| --- | --- |
| `python -m training.auth add-user NAME` | Create a user |
| `python -m training.auth set-password NAME` | Change a user's password |

### Polar

| Command | What it does |
| --- | --- |
| `python -m training.sync` | Sync recent sessions (about a week) and every missing route for everyone who connected Polar |
| `python -m training.polar_token check NAME [--days N]` | Check that a user's stored token works by listing their recent sessions (default: 30 days) |
| `python -m training.flow_ids NAME [--dry-run]` | Fill in missing Polar Flow ids, which the links to Flow need |

`training.sync` options:

| Option | Effect |
| --- | --- |
| `--since YYYY-MM-DD` | Sync from this date |
| `--all` | Sync the whole history (not with `--since`) |
| `--user NAME` | Only this user |
| `--dry-run` | Report what would change, write nothing |
| `--no-geocode` | Skip looking up the place names |

> [!WARNING]
> Syncing the days of sessions corrected by hand in the database, as `--all` does, undoes the corrections.

`training.flow_ids` needs the `Cookie` header of a logged-in flow.polar.com browser session. It prompts for it, or reads it from `POLAR_COOKIE`, and never stores it.

> [!WARNING]
> Polar replaces the refresh token each time it is used, so only one database should hold a live token for an account. Syncing from a copy of the database disconnects the original.

### Copying data between Fly.io and local

These need the `fly` CLI, logged in. They copy sessions, places, routes and competitions (their details and results files), never accounts or Polar tokens. Users are matched by username and must exist on both sides.

Of a competition's details edited on both sides, the last edit wins. Unflagging a session as a competition is not copied: do it on both sides, or the next copy brings it back.

| Command | What it does |
| --- | --- |
| `python -m training.fly_import download [FILE]` | Save a dump of the Fly database (default: `data/fly-<date>.sqlite3`) |
| `python -m training.fly_import import [FILE]` | Merge a dump into the local database (default: the latest in `data/`) |
| `python -m training.fly_export push` | Merge the local data into the Fly database, after backing it up on the volume |

`import` and `push` accept `--dry-run` and `--user NAME` (repeatable). `push` also deletes from Fly the sessions that are in the latest dump but no longer in the local database, so try `--dry-run` first.

`push` runs `fly_export apply FILE` on the Fly machine; you don't need to call it yourself.

### Deployment

The app runs on a single Fly.io machine, with the database on a volume mounted at `/data`. The settings are in `fly.toml`; the secrets from `.env` are set with `fly secrets set`.

| Command | What it does |
| --- | --- |
| `fly deploy` | Build and deploy |
| `fly logs` | Follow the logs |
| `fly ssh console --pty -C "python -m training.flow_ids NAME"` | Run one of the commands above on the machine |
