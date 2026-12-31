"""
DB-backed cache of catalog metadata (similar artists, bios, credits, reviews, a
person's other work). Shared by all users: it describes the catalog, not a user.

Read side returns the plain dict shapes pulse.connections expects, where None means
"never fetched" and an empty value means "fetched, Tidal has nothing".
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy.exc import IntegrityError

from models import CatalogAlbum, CatalogArtist, db

PROVIDER = "tidal"
_CHUNK = 500


def _chunks(ids):
    ids = list(ids)
    for start in range(0, len(ids), _CHUNK):
        yield ids[start : start + _CHUNK]


def load_artists(ids) -> dict:
    out = {}
    for chunk in _chunks(ids):
        rows = CatalogArtist.query.filter(
            CatalogArtist.provider == PROVIDER, CatalogArtist.provider_id.in_(chunk)
        )
        for row in rows:
            out[row.provider_id] = {
                "similar": (row.similar or []) if row.similar_fetched_at else None,
                "bio": (row.bio or "") if row.bio_fetched_at else None,
                "works": (row.works or []) if row.works_fetched_at else None,
            }
    return out


def load_albums(ids) -> dict:
    out = {}
    for chunk in _chunks(ids):
        rows = CatalogAlbum.query.filter(
            CatalogAlbum.provider == PROVIDER, CatalogAlbum.provider_id.in_(chunk)
        )
        for row in rows:
            out[row.provider_id] = {
                "credits": (row.credits or []) if row.credits_fetched_at else None,
                "track_count": row.track_count or 0,
                "review": (row.review or "") if row.review_fetched_at else None,
            }
    return out


# ---- write side ---------------------------------------------------------------------

# kind -> (model, how to turn a fetched value into column values)
def _columns(kind: str, value) -> tuple:
    now = datetime.utcnow()
    if kind == "similar":
        return CatalogArtist, {"similar": value, "similar_fetched_at": now}
    if kind == "bio":
        return CatalogArtist, {"bio": value, "bio_fetched_at": now}
    if kind == "works":
        return CatalogArtist, {"works": value, "works_fetched_at": now}
    if kind == "credits":
        return CatalogAlbum, {
            "title": (value.get("title") or "")[:512],
            "track_count": value.get("track_count") or 0,
            "credits": value.get("credits") or [],
            "credits_fetched_at": now,
        }
    if kind == "review":
        return CatalogAlbum, {"review": value, "review_fetched_at": now}
    raise ValueError(kind)


def _apply(kind: str, provider_id: str, value) -> None:
    model, columns = _columns(kind, value)
    row = db.session.get(model, (PROVIDER, provider_id))
    if row is None:
        row = model(provider=PROVIDER, provider_id=provider_id)
        db.session.add(row)
    for column, column_value in columns.items():
        setattr(row, column, column_value)


def save_batch(results: list[tuple]) -> None:
    """Persist [(kind, provider_id, value)]. Safe against another sync writing the same
    catalog row at the same time: on a conflict the batch is replayed row by row."""
    try:
        for kind, provider_id, value in results:
            _apply(kind, provider_id, value)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        for kind, provider_id, value in results:
            try:
                _apply(kind, provider_id, value)
                db.session.commit()
            except IntegrityError:
                db.session.rollback()  # the other writer won; its data is just as good
