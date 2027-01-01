"""A user's shelf of physical records: list, add, edit, remove.

Every function takes the signed-in user and only ever touches that user's rows.
"""
import re
from datetime import datetime

from models import ShelfRecord, db
from shelf.musicbrainz import UUID, cover_urls

MAX_RECORDS = 5000
MEDIUMS = ("vinyl", "cd", "cassette", "other")
DEFAULT_FORMAT = {"vinyl": "Vinyl", "cd": "CD", "cassette": "Cassette"}
EDITABLE = ("title", "artist", "year", "label", "catalog_number", "format", "medium", "country", "notes")
FIRST_YEAR = 1860   # the oldest playable recordings


class ShelfError(Exception):
    code = "bad_record"
    status = 400
    extra = {}


class RecordNotFound(ShelfError):
    code = "record_not_found"
    status = 404


class ShelfFull(ShelfError):
    code = "shelf_full"
    status = 409


class Duplicate(ShelfError):
    code = "duplicate"
    status = 409

    def __init__(self, existing):
        super().__init__("That record is already on your shelf.")
        self.extra = {"existing": existing}


def _text(value, limit):
    if value is None:
        return None
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ShelfError("Text fields must be text.")
    text = re.sub(r"\s+", " ", str(value)).strip()
    return text[:limit] or None


def _notes(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ShelfError("Notes must be text.")
    return value.strip()[:2000] or None


def _year(value):
    if value is None or value == "":
        return None
    try:
        year = int(str(value).strip())
    except (TypeError, ValueError):
        raise ShelfError("The year must be a number, like 1973.")
    if isinstance(value, bool) or not FIRST_YEAR <= year <= datetime.utcnow().year + 1:
        raise ShelfError(f"The year must be between {FIRST_YEAR} and next year.")
    return year


def _medium(value):
    if value is None or value == "":
        return None
    kind = str(value).strip().lower()
    if kind == "digital":
        return "other"
    if kind not in MEDIUMS:
        raise ShelfError("The format must be vinyl, cd, cassette or other.")
    return kind


def _barcode(value):
    digits = re.sub(r"[\s\-]", "", str(value)) if value is not None else ""
    return digits if digits.isdigit() and 8 <= len(digits) <= 14 else None


def _clean(raw, *, partial=False) -> dict:
    """The editable fields of a request, checked. `partial`: only the ones it names."""
    if not isinstance(raw, dict):
        raise ShelfError("Send the record as an object.")
    readers = {
        "title": lambda v: _text(v, 512),
        "artist": lambda v: _text(v, 512),
        "year": _year,
        "label": lambda v: _text(v, 255),
        "catalog_number": lambda v: _text(v, 120),
        "format": lambda v: _text(v, 160),
        "medium": _medium,
        "country": lambda v: _text(v, 8),
        "notes": _notes,
    }
    fields = {name: read(raw.get(name)) for name, read in readers.items() if not partial or name in raw}
    for required in ("title", "artist"):
        if required in fields and not fields[required]:
            raise ShelfError(f"A record needs {'a title' if required == 'title' else 'an artist'}.")
    return fields


def _mine(user, record_id) -> ShelfRecord:
    record = None
    if isinstance(record_id, str) and record_id:
        record = ShelfRecord.query.filter_by(id=record_id, user_id=user.id).first()
    if record is None:
        raise RecordNotFound("That record is not on your shelf.")
    return record


def _same_record(user, source, source_id, fields):
    query = ShelfRecord.query.filter_by(user_id=user.id)
    if source_id:
        return query.filter_by(source=source, source_id=source_id).first()
    wanted = (fields["title"].lower(), fields["artist"].lower(), fields.get("medium"))
    for record in query.filter_by(source="manual").all():
        if (record.title.lower(), record.artist.lower(), record.medium) == wanted:
            return record
    return None


def list_records(user) -> dict:
    records = (ShelfRecord.query.filter_by(user_id=user.id)
               .order_by(ShelfRecord.added_at.desc(), ShelfRecord.id).all())
    return {"records": [record.to_dict() for record in records], "limit": MAX_RECORDS}


def owned_ids(user, source_ids) -> list:
    """Which of these database releases the user already has."""
    ids = [source_id for source_id in source_ids if source_id]
    if not ids:
        return []
    rows = ShelfRecord.query.with_entities(ShelfRecord.source_id).filter(
        ShelfRecord.user_id == user.id, ShelfRecord.source_id.in_(ids)).all()
    return sorted({row[0] for row in rows})


def add(user, raw, *, allow_duplicate=False) -> dict:
    fields = _clean(raw)
    source, source_id, cover, cover_alt = "manual", None, None, None
    if raw.get("source") == "musicbrainz":
        source_id = raw.get("source_id")
        if not isinstance(source_id, str) or not UUID.match(source_id):
            raise ShelfError("That is not a record from the database.")
        source = "musicbrainz"
        group_id = raw.get("release_group_id")
        # Built here, never taken from the request: a cover is always a Cover Art Archive URL.
        cover, cover_alt = cover_urls(source_id, group_id if isinstance(group_id, str) else None)
    if fields.get("medium") and not fields.get("format"):
        fields["format"] = DEFAULT_FORMAT.get(fields["medium"])

    if not allow_duplicate:
        existing = _same_record(user, source, source_id, fields)
        if existing is not None:
            raise Duplicate(existing.to_dict())
    if ShelfRecord.query.filter_by(user_id=user.id).count() >= MAX_RECORDS:
        raise ShelfFull(f"A shelf holds up to {MAX_RECORDS} records.")

    record = ShelfRecord(user_id=user.id, source=source, source_id=source_id, barcode=_barcode(raw.get("barcode")),
                         cover=cover, cover_alt=cover_alt, **fields)
    db.session.add(record)
    db.session.commit()
    return record.to_dict()


def update(user, record_id, raw) -> dict:
    record = _mine(user, record_id)
    fields = _clean(raw, partial=True)
    if not fields:
        raise ShelfError("Nothing to change.")
    if "medium" in fields and "format" not in fields and fields["medium"] != record.medium:
        # The printed format ('12" Vinyl') described the old medium; do not keep it.
        fields["format"] = DEFAULT_FORMAT.get(fields["medium"])
    for name, value in fields.items():
        setattr(record, name, value)
    db.session.commit()
    return record.to_dict()


def remove(user, record_id) -> dict:
    record = _mine(user, record_id)
    removed = {"removed": record.id, "title": record.title}
    db.session.delete(record)
    db.session.commit()
    return removed
