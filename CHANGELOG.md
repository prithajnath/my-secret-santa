# Changelog

All notable changes to this project will be documented in this file.

## [Unreleased]

### Added

- **Wishlists.** Lists of gift ideas that work without an account (`api/wishlists.py`)
  - Anonymous lists are owned by an edit token (sent as `X-Wishlist-Token`; only its SHA-256 is stored), hold up to 10 items and expire 30 days after the last edit. Expired lists stay claimable for 7 more days
  - Signed-in users own up to 20 lists of 50 items each; `POST /api/wishlists/<slug>/claim` (Bearer + edit token) moves an anonymous list to the account and keeps its slug
  - Visibility is `private` or `link` (default). Separately, owners choose which of their groups' Secret Santa can see each list (`PUT /api/wishlists/<slug>/santa-groups`), even a private one: the santa is whoever drew them in that group's latest draw, worked out on every read, so redraws and members leaving take effect at once and nobody sees it before the draw. The owner is never told who their santa is
  - Santas find those lists on their santee's entry in `GET /api/santa` and at `GET /api/users/<username>/wishlists`, each with the group's budget
  - Pasted links are unfurled server-side (`lib/unfurl.py`): Open Graph, Twitter cards, JSON-LD `Product`/`Offer`/`AggregateOffer` and `itemprop` prices, with a title guessed from the URL when a shop blocks us. Results are cached in Redis for 6 hours
  - `lib/safe_http.py` fetches user-supplied URLs only from public addresses, checking the resolved IP when each connection opens (so every redirect and DNS rebinding are covered), with at most 3 redirects, 5 seconds, ports 80/443 and a size cap
  - Item images and favicons are served through the signed `GET /api/img` proxy (raster images only, no SVG, 5 MB cap)
  - Cloudflare Turnstile on anonymous creation (`TURNSTILE_SECRET_KEY`; required when `ENV=production`) and per-IP rate limits in Redis: 5 creations, 30 unfurls, 120 item writes and 10 reports per hour
  - Private edit links: anonymous owners can open their list on any device with the edit token (`GET /api/wishlists/by-edit-token`) and replace it if it leaks (`POST /api/wishlists/<slug>/edit-token`); the public slug is separate and never reveals it
  - Items can name a built-in frontend illustration in `artwork` (e.g. `headphones`), shown when there's no image; any `^[a-z0-9-]{1,32}$` name is accepted
  - `POST /api/wishlists/<slug>/report` stores reports for review in `/admin`
  - `flask purge-wishlists` deletes lists that were deleted or expired more than 7 days ago; run it daily
  - Error responses can now carry a machine-readable `error.code`, e.g. `anon_item_limit`, `item_limit`, `list_limit`, `list_expired`, `rate_limited`

- **Group budgets.** Admins can set a spending limit per gift when creating a group or later with the new admin-only `PATCH /api/groups/<id>`; `{"budget": null}` removes it
  - Stored as `groups.budget_cents` (minor units, nullable) and `groups.budget_currency` (USD by default; CAD, GBP, EUR, INR and AUD also allowed)
  - Returned as `"budget": {"amount_cents", "currency"}` or `null` on the group list, group detail, group creation and on each santa and santee in `/api/santa`
- Added `marshmallow-sqlalchemy` dependency required by `flask-marshmallow` for `SQLAlchemyAutoSchema`
- **New graph-based pairing method** (`_make_pairs_graph_based`) - Creates pairs using a graph traversal algorithm that:
  - Builds a graph where each user is a node and edges have random weights
  - Uses SQLAlchemy Core to query last year's pairs (most recent pairs for the group) to identify illegal edges
  - Removes illegal edges to ensure users don't get paired with the same person from last year
  - Searches for a cycle through every user, starting from a random node, following the highest-weight edges first and backtracking out of dead ends
  - Ensures randomness while avoiding previous year's pairings

### Removed

- **Retired the server-rendered web app.** This service now only serves `/api` and the Flask-Admin panel at `/admin`; `/` redirects to the frontend and every other old page (`/login`, `/profile`, `/groups`, `/santa`, `/google_oauth`, ...) returns a JSON 404
  - Admins log in at `/admin/login/`; `flask set-password <username>` sets a password for an admin who only had Google sign-in
  - Removed the old templates, `forms.py`, `lib/oauth/`, the Puppeteer/Jest tests, and the `flask-bootstrap`, `maya` and `flask-mail` dependencies
  - Dropped the unused `all_admin_view` materialized view

### Changed

- **Migrated from flask-script to Flask's built-in CLI** - `flask-script` is deprecated and incompatible with Flask 2.x+ (missing `flask._compat` module)
  - Removed `flask-script` dependency from `pyproject.toml`
  - Refactored `commands.py` from `flask-script.Command` classes to Click-based CLI commands
    - `CreateSuperUser` class → `@app.cli.command("createsuperuser")`
    - `SeedDatabase` class → `@app.cli.command("seed")`
  - Simplified `manage.py` (kept for backwards compatibility)
  - Registered CLI commands in `app.py` via `register_commands(app, db)`
  - Updated `dev-entrypoint.sh` and `entrypoint.sh` to use Flask CLI:
    - `python manage.py db migrate` → `flask db migrate`
    - `python manage.py db upgrade` → `flask db upgrade`
  - Regenerated `requirements.txt` without flask-script

### Fixed

- **SQLAlchemy 2.x compatibility fixes**
  - Replaced deprecated `Query.get(id)` with `db.session.get(Model, id)` across all files (app.py, api/*.py)
  - Fixed `select([...])` syntax to `select(...)` in `sql/locks.py`
  - Fixed `onupdate=datetime.now` to `onupdate=func.current_timestamp()` in `models.py` for proper timestamp updates

- **Flask 3.x compatibility fixes**
  - Removed deprecated `CSRF_ENABLED=True` config (CSRF is now controlled via `CSRFProtect` extension)
  - Changed `SQLALCHEMY_TRACK_MODIFICATIONS` to `False` for better performance
  - Replaced `request.json.get()` with safer `request.get_json().get()` pattern in `app.py`

- **Code quality fixes**
  - Removed incorrect `UserMixin` inheritance from non-user models (`GroupsAndUsersAssociation`, `Group`, `GroupMessage`, `Pair`, `Issue`)
  - Removed unused `datetime` import from `models.py`

### Migration Guide

Database migrations and custom commands now use the Flask CLI:

```bash
# Set the Flask app (required for CLI)
export FLASK_APP=app.py

# Database migrations
flask db migrate
flask db upgrade

# Custom commands
flask createsuperuser
flask seed
```
