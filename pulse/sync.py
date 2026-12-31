"""
Pulse sync: refresh the user's liked library from Tidal, then fill the catalog cache
the connection engine needs.

Runs in a background thread of the web process (there is no worker service). That is
safe because the job is resumable by construction: every fetched item is cached in
the DB, so if the process dies mid-run the next sync only fetches what is missing.
Progress lives on PulseState so any gunicorn worker can report it, and a heartbeat
lets a dead job be detected and restarted.

Order of work, so the newest cards are complete first:
  library  favorites -> library blob
  focus    recently liked artists: similar, bio, credits of their records
  people   the people behind those records: who else they worked with; reviews
  catalog  the rest of the library: similar artists + album credits
"""
from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import tidal_auth
from models import PulseState, User, db

from . import catalog
from . import connections as c
from . import library as lib
from . import tidal_source as source

WORKERS = 4                  # concurrent Tidal requests (measured: ~20 req/s, no 429s)
BATCH = 25                   # results per DB commit / progress update
HEARTBEAT_STALE_S = 120      # a "running" job silent for this long is considered dead
LIBRARY_MAX_AGE_S = 600      # reuse the stored library when younger than this
FOCUS_WINDOW_DAYS = 365      # artists liked within this window get the full treatment
FOCUS_LIMIT = 60
MAX_FAILURES = 25            # give up the run after this many failed fetches
EXPECTED_RUN_S = 1800        # start with an access token that outlives the run


# ---- state --------------------------------------------------------------------------

def get_state(user_id: str) -> PulseState:
    state = db.session.get(PulseState, user_id)
    if state is None:
        state = PulseState(user_id=user_id, sync_status="idle", sync_done=0, sync_total=0)
        db.session.add(state)
        db.session.commit()
    return state


def is_running(state: PulseState) -> bool:
    if state.sync_status != "running" or not state.sync_heartbeat_at:
        return False
    return datetime.utcnow() - state.sync_heartbeat_at < timedelta(seconds=HEARTBEAT_STALE_S)


def status_payload(state: PulseState) -> dict:
    library = lib.decode_blob(state.library)
    status = state.sync_status or "idle"
    if status == "running" and not is_running(state):
        status = "interrupted"  # the process running it died; the next sync resumes
    return {
        "library": {
            "built_at": state.library_built_at.isoformat() + "Z" if state.library_built_at else None,
            "truncated": bool(library.get("truncated")),
            **lib.counts(library),
        },
        "sync": {
            "status": status,
            "phase": state.sync_phase,
            "done": state.sync_done or 0,
            "total": state.sync_total or 0,
            "error": state.sync_error,
        },
    }


# ---- start --------------------------------------------------------------------------

def start(app, user: User, *, force: bool = False) -> bool:
    """Start a sync for the user unless one is already running. Returns True if started.

    The claim is a single conditional UPDATE, so two workers receiving the request at
    the same moment cannot both start a job.
    """
    get_state(user.id)  # make sure the row exists
    now = datetime.utcnow()
    stale = now - timedelta(seconds=HEARTBEAT_STALE_S)
    claimed = db.session.execute(
        db.update(PulseState)
        .where(PulseState.user_id == user.id)
        .where(
            db.or_(
                PulseState.sync_status != "running",
                PulseState.sync_heartbeat_at.is_(None),
                PulseState.sync_heartbeat_at < stale,
            )
        )
        .values(
            sync_status="running",
            sync_phase="library",
            sync_done=0,
            sync_total=0,
            sync_error=None,
            sync_heartbeat_at=now,
        )
    )
    db.session.commit()
    if claimed.rowcount != 1:
        return False
    threading.Thread(
        target=_run, args=(app, user.id, force), daemon=True, name=f"pulse-sync-{user.id}"
    ).start()
    return True


# ---- the job ------------------------------------------------------------------------

def _run(app, user_id: str, force: bool) -> None:
    with app.app_context():
        try:
            run_sync(user_id, force=force)
        except tidal_auth.TidalNotConnected:
            db.session.rollback()
            _finish(user_id, "error", "tidal_not_connected")
        except source.Throttled:
            db.session.rollback()
            _finish(user_id, "error", "tidal_rate_limited")
        except Exception as exc:  # noqa: BLE001 - a background job must record, not raise
            traceback.print_exc()
            db.session.rollback()
            _finish(user_id, "error", f"{type(exc).__name__}: {exc}"[:500])
        finally:
            db.session.remove()


def _finish(user_id: str, status: str, error: str | None = None) -> None:
    state = get_state(user_id)
    state.sync_status = status
    state.sync_phase = None
    state.sync_error = error
    state.sync_heartbeat_at = datetime.utcnow()
    db.session.commit()


def run_sync(user_id: str, *, force: bool = False) -> None:
    """The whole sync, synchronously. Needs an app context. Raises on failure."""
    user = db.session.get(User, user_id)
    session = tidal_auth.get_session_for_user(user, use_cache=False, min_validity_s=EXPECTED_RUN_S)
    state = get_state(user_id)
    try:
        library = lib.decode_blob(state.library)
        age = (datetime.utcnow() - state.library_built_at).total_seconds() if state.library_built_at else None
        if force or not library or age is None or age > LIBRARY_MAX_AGE_S:
            library = lib.build_library(session)
            state.library = lib.encode_blob(library)
            state.library_built_at = datetime.utcnow()
            state.sync_heartbeat_at = datetime.utcnow()
            db.session.commit()

        outcome = _enrich(session, state, library)
    finally:
        # tidalapi may have refreshed the tokens on its own during a long run
        db.session.rollback()
        tidal_auth.persist_refreshed_tokens(user_id, session)
    _finish(user_id, "error" if outcome else "done", outcome)


def _enrich(session, state: PulseState, library: dict) -> str | None:
    """Fetch whatever the catalog cache is missing for this library.

    Returns None when everything was fetched, else why the run stopped short.
    """
    index = c.index_library(library)
    albums = library.get("albums", {})
    now = datetime.now(timezone.utc)
    focus = c.recent_artist_ids(index, window_days=FOCUS_WINDOW_DAYS, now=now, limit=FOCUS_LIMIT)

    cat_artists = catalog.load_artists(index)
    cat_albums = catalog.load_albums(albums)

    def missing(cache: dict, key: str, field: str) -> bool:
        return (cache.get(key) or {}).get(field) is None

    # -- focus: recently liked artists first
    focus_albums = list(dict.fromkeys(a for artist_id in focus for a in sorted(index[artist_id]["album_ids"]) if a in albums))
    focus_tasks = []
    for artist_id in focus:
        if missing(cat_artists, artist_id, "similar"):
            focus_tasks.append(("similar", artist_id))
        if missing(cat_artists, artist_id, "bio"):
            focus_tasks.append(("bio", artist_id))
    focus_tasks += [("credits", a) for a in focus_albums if missing(cat_albums, a, "credits")]

    # -- catalog: the rest of the library (planned now so the progress total is honest)
    planned = set(focus_tasks)
    catalog_tasks = [("credits", a) for a in albums if missing(cat_albums, a, "credits")]
    catalog_tasks += [("similar", a) for a in index if missing(cat_artists, a, "similar")]
    catalog_tasks = [task for task in catalog_tasks if task not in planned]

    state.sync_total = len(focus_tasks) + len(catalog_tasks)
    budget = _Budget()
    _run_wave(session, state, "focus", focus_tasks, cat_artists, cat_albums, budget)
    if budget.stopped:
        return budget.stopped

    # -- people: needs the credits fetched above
    credit_index = c.build_credit_index(library, cat_albums)
    person_ids = list(dict.fromkeys(
        person["id"] for artist_id in focus for person in c.people_to_follow(index[artist_id], credit_index)
    ))
    cat_artists.update(catalog.load_artists([p for p in person_ids if p not in cat_artists]))
    people_tasks = [("works", p) for p in person_ids if missing(cat_artists, p, "works")]
    for artist_id in focus:
        if (cat_artists.get(artist_id) or {}).get("bio"):
            continue  # a bio is enough to read; reviews only stand in when there is none
        for album_id in [a for a in sorted(index[artist_id]["album_ids"]) if a in albums][:2]:
            if missing(cat_albums, album_id, "review"):
                people_tasks.append(("review", album_id))
    state.sync_total += len(people_tasks)
    _run_wave(session, state, "people", people_tasks, cat_artists, cat_albums, budget)
    if not budget.stopped:
        _run_wave(session, state, "catalog", catalog_tasks, cat_artists, cat_albums, budget)
    return budget.stopped


class _Budget:
    """Why (if at all) the run must stop fetching: Tidal throttled us, or too much failed."""

    def __init__(self):
        self.failures = 0
        self.stopped: str | None = None

    def record(self, error: Exception) -> None:
        self.failures += 1
        if isinstance(error, source.Throttled):
            self.stopped = "tidal_rate_limited"
        elif self.failures >= MAX_FAILURES:
            self.stopped = "tidal_unavailable"


_FETCHERS = {
    "similar": source.fetch_similar,
    "bio": source.fetch_bio,
    "works": source.fetch_contributor_works,
    "credits": source.fetch_album_credits,
    "review": source.fetch_album_review,
}


def _run_wave(
    session, state: PulseState, phase: str, tasks: list, cat_artists: dict, cat_albums: dict, budget: _Budget
) -> None:
    """Fetch tasks [(kind, id)] concurrently; persist and report progress in batches.

    Network happens in the pool, every DB write here in the job's own thread.
    A failed fetch is not cached, so a later sync retries it.
    """
    state.sync_phase = phase
    state.sync_heartbeat_at = datetime.utcnow()
    db.session.commit()
    if not tasks:
        return

    def fetch(task):
        kind, key = task
        if budget.stopped:
            return kind, key, None, _Skipped()
        try:
            return kind, key, _FETCHERS[kind](session, key), None
        except Exception as exc:  # noqa: BLE001 - reported to the caller, not raised
            return kind, key, None, exc

    batch: list[tuple] = []

    def flush(processed: int) -> None:
        catalog.save_batch(batch)
        batch.clear()
        state.sync_done = (state.sync_done or 0) + processed
        state.sync_heartbeat_at = datetime.utcnow()
        db.session.commit()

    processed = 0
    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="pulse-fetch") as pool:
        for kind, key, value, error in pool.map(fetch, tasks):
            if isinstance(error, _Skipped):
                continue
            processed += 1
            if error is not None:
                print(f"[PULSE] fetch failed {kind} {key}: {error}", flush=True)
                budget.record(error)
            else:
                batch.append((kind, key, value))
                target = cat_albums if kind in ("credits", "review") else cat_artists
                entry = target.setdefault(key, {})
                if kind == "credits":
                    entry["credits"] = value["credits"]
                    entry["track_count"] = value["track_count"]
                else:
                    entry[kind] = value
            if processed >= BATCH:
                flush(processed)
                processed = 0
    flush(processed)


class _Skipped(Exception):
    """Marks a task that was not attempted because the run was already stopping."""


# ---- read side ----------------------------------------------------------------------

def feed_for(user: User, *, window_days: int, limit: int) -> dict | None:
    """Build the feed from what is stored. None when the library was never synced."""
    state = get_state(user.id)
    library = lib.decode_blob(state.library)
    if not library:
        return None

    index = c.index_library(library)
    cat_albums = catalog.load_albums(library.get("albums", {}))
    credit_index = c.build_credit_index(library, cat_albums)
    now = datetime.now(timezone.utc)
    shown = c.recent_artist_ids(index, window_days=window_days, now=now, limit=limit)
    person_ids = {
        person["id"] for artist_id in shown for person in c.people_to_follow(index[artist_id], credit_index)
    }
    cat_artists = catalog.load_artists(set(index) | person_ids)
    return c.build_feed(library, cat_artists, cat_albums, window_days=window_days, now=now, limit=limit)
