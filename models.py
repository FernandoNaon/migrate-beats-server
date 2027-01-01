"""
Database models for Audiora.
Optimized for free-tier PostgreSQL (minimal storage, JSON caching).
"""
from datetime import datetime
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.dialects.postgresql import JSONB
import uuid

db = SQLAlchemy()


def generate_uuid():
    return str(uuid.uuid4())


# ==================== USERS & AUTH ====================

class User(db.Model):
    """Core user table - internal user, linked to Spotify/Tidal identities."""
    __tablename__ = 'users'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    email = db.Column(db.String(255), unique=True, nullable=True)
    display_name = db.Column(db.String(255))
    avatar_url = db.Column(db.Text)
    tier = db.Column(db.String(20), default='free')  # free, plus, pro
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    last_login_at = db.Column(db.DateTime)

    # Archaeologist feature: gzipped+base64 JSON snapshot blob.
    # We use db.Text (not JSONB) because the payload is already compressed bytes-as-text;
    # storing it raw as JSONB would double the storage by re-decoding/parsing on every read.
    archaeologist_snapshot = db.Column(db.Text, nullable=True)
    archaeologist_snapshot_built_at = db.Column(db.DateTime, nullable=True)

    # Relationships
    identities = db.relationship('UserIdentity', backref='user', lazy='dynamic', cascade='all, delete-orphan')
    activities = db.relationship('UserActivity', backref='user', lazy='dynamic', cascade='all, delete-orphan')
    migrations = db.relationship('Migration', backref='user', lazy='dynamic', cascade='all, delete-orphan')

    def to_dict(self):
        return {
            'id': self.id,
            'email': self.email,
            'display_name': self.display_name,
            'avatar_url': self.avatar_url,
            'tier': self.tier,
            'is_active': self.is_active,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'last_login_at': self.last_login_at.isoformat() if self.last_login_at else None,
        }


class UserIdentity(db.Model):
    """Links users to external providers (Spotify, Tidal) and stores their OAuth tokens.

    SECURITY: access_token is short-lived (1h) so stored plaintext; refresh_token is
    long-lived and stored Fernet-encrypted (see crypto.py).
    """
    __tablename__ = 'user_identities'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    provider = db.Column(db.String(20), nullable=False)  # spotify, tidal
    provider_user_id = db.Column(db.String(255), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    # OAuth token storage (added for session-based auth refactor)
    access_token = db.Column(db.Text, nullable=True)            # short-lived; plaintext OK
    refresh_token = db.Column(db.Text, nullable=True)           # long-lived; Fernet-encrypted
    token_expires_at = db.Column(db.DateTime, nullable=True)    # when access_token expires
    token_scope = db.Column(db.Text, nullable=True)             # granted scope string

    __table_args__ = (
        db.UniqueConstraint('provider', 'provider_user_id', name='uix_provider_user'),
    )


class Session(db.Model):
    """Opaque server-side session. The client holds the raw token; we store only its hash.

    SECURITY: this replaces sending the Spotify OAuth code as a de-facto password on every
    request. The raw token never touches the DB — a DB leak can't resurrect live sessions.
    """
    __tablename__ = 'sessions'

    token_hash = db.Column(db.String(64), primary_key=True)  # sha256 hex of the raw token
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    last_used_at = db.Column(db.DateTime, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False)

    __table_args__ = (
        db.Index('idx_session_user', 'user_id'),
    )


class UserActivity(db.Model):
    """Structured activity log for analytics and debugging."""
    __tablename__ = 'user_activities'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    action = db.Column(db.String(50), nullable=False)  # login, migration, fetch_playlists, etc.
    details = db.Column(JSONB, default={})  # Flexible activity details
    success = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    __table_args__ = (
        db.Index('idx_activity_user_time', 'user_id', 'created_at'),
    )


# ==================== MIGRATIONS ====================

class Migration(db.Model):
    """Tracks migration jobs from Spotify to Tidal."""
    __tablename__ = 'migrations'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    source_provider = db.Column(db.String(20), default='spotify')
    target_provider = db.Column(db.String(20), default='tidal')
    source_playlist_id = db.Column(db.String(255))
    source_playlist_name = db.Column(db.String(255))
    target_playlist_id = db.Column(db.String(255))
    target_playlist_name = db.Column(db.String(255))
    migration_type = db.Column(db.String(20))  # playlist, liked_songs, custom
    total_tracks = db.Column(db.Integer, default=0)
    migrated_tracks = db.Column(db.Integer, default=0)
    skipped_tracks = db.Column(db.Integer, default=0)
    not_found_tracks = db.Column(JSONB, default=[])  # Store first 10 not found
    status = db.Column(db.String(20), default='pending')  # pending, in_progress, completed, failed
    error_message = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    completed_at = db.Column(db.DateTime)

    __table_args__ = (
        db.Index('idx_migrations_user', 'user_id'),
        db.Index('idx_migrations_status', 'status'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'source_provider': self.source_provider,
            'target_provider': self.target_provider,
            'source_playlist_name': self.source_playlist_name,
            'target_playlist_name': self.target_playlist_name,
            'migration_type': self.migration_type,
            'total_tracks': self.total_tracks,
            'migrated_tracks': self.migrated_tracks,
            'skipped_tracks': self.skipped_tracks,
            'status': self.status,
            'created_at': self.created_at.isoformat() if self.created_at else None,
            'completed_at': self.completed_at.isoformat() if self.completed_at else None,
        }


# ==================== API USAGE / RATE LIMITING ====================

class ApiUsage(db.Model):
    """Tracks API usage per user for rate limiting and analytics."""
    __tablename__ = 'api_usage'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    action = db.Column(db.String(50), nullable=False)  # migration, fetch_liked, etc.
    count = db.Column(db.Integer, default=0)
    tracks_count = db.Column(db.Integer, default=0)  # Total tracks processed
    window_start = db.Column(db.Date, nullable=False)  # Daily window

    __table_args__ = (
        db.UniqueConstraint('user_id', 'action', 'window_start', name='uix_user_action_window'),
        db.Index('idx_usage_user_window', 'user_id', 'window_start'),
    )


# ==================== PULSE (discovery from new likes) ====================

class CatalogArtist(db.Model):
    """Shared cache of catalog metadata about an artist. Not user data: one row per
    provider artist, reused by every user whose library touches that artist.

    A NULL *_fetched_at means "never asked"; a set one with an empty value means the
    provider was asked and had nothing, so we don't ask again.
    """
    __tablename__ = 'catalog_artists'

    provider = db.Column(db.String(20), primary_key=True)
    provider_id = db.Column(db.String(64), primary_key=True)
    name = db.Column(db.String(512))
    image = db.Column(db.Text)
    similar = db.Column(db.JSON)   # [{id, name, image}]
    similar_fetched_at = db.Column(db.DateTime)
    bio = db.Column(db.Text)
    bio_fetched_at = db.Column(db.DateTime)
    # For people credited on records: who else they worked with (see tidal_source).
    works = db.Column(db.JSON)     # [{artist, tracks, roles, albums}]
    works_fetched_at = db.Column(db.DateTime)


class CatalogAlbum(db.Model):
    """Shared cache of an album's credits (who produced / mixed / played on it)."""
    __tablename__ = 'catalog_albums'

    provider = db.Column(db.String(20), primary_key=True)
    provider_id = db.Column(db.String(64), primary_key=True)
    title = db.Column(db.String(512))
    track_count = db.Column(db.Integer)
    credits = db.Column(db.JSON)   # [{name, id, roles: [str], track_ids, artists?}]
    credits_fetched_at = db.Column(db.DateTime)
    review = db.Column(db.Text)
    review_fetched_at = db.Column(db.DateTime)


class PulseState(db.Model):
    """Per-user Pulse data: the liked-library blob and the progress of its sync job.

    Lives outside `users` on purpose: the session gate loads the user row on every
    request, and this blob must not ride along.
    """
    __tablename__ = 'pulse_states'

    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), primary_key=True)
    library = db.Column(db.Text)             # gzip+base64 JSON, see pulse/library.py
    library_built_at = db.Column(db.DateTime)
    sync_status = db.Column(db.String(20), default='idle')  # idle, running, done, error
    sync_phase = db.Column(db.String(40))
    sync_done = db.Column(db.Integer, default=0)
    sync_total = db.Column(db.Integer, default=0)
    sync_error = db.Column(db.Text)
    sync_heartbeat_at = db.Column(db.DateTime)


# ==================== RECORD SHELF (physical collection) ====================

class ShelfRecord(db.Model):
    """One physical record a user owns: found in a record database by barcode or search,
    or typed in by hand. A user may own two copies of the same pressing, so nothing here
    is unique."""
    __tablename__ = 'shelf_records'

    id = db.Column(db.String(36), primary_key=True, default=generate_uuid)
    user_id = db.Column(db.String(36), db.ForeignKey('users.id', ondelete='CASCADE'), nullable=False)
    source = db.Column(db.String(20), nullable=False, default='manual')  # musicbrainz, manual
    source_id = db.Column(db.String(64))      # the release id in that database
    barcode = db.Column(db.String(32))
    title = db.Column(db.String(512), nullable=False)
    artist = db.Column(db.String(512), nullable=False)
    year = db.Column(db.Integer)
    label = db.Column(db.String(255))
    catalog_number = db.Column(db.String(120))
    format = db.Column(db.String(160))        # as shown: '12" Vinyl', '2×CD'
    medium = db.Column(db.String(20))         # vinyl, cd, cassette, other
    country = db.Column(db.String(8))
    cover = db.Column(db.Text)                # this pressing's cover
    cover_alt = db.Column(db.Text)            # any pressing's cover, when this one has none
    notes = db.Column(db.Text)
    added_at = db.Column(db.DateTime, default=datetime.utcnow, nullable=False)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (
        db.Index('ix_shelf_user_added', 'user_id', 'added_at'),
    )

    def to_dict(self):
        return {
            'id': self.id,
            'source': self.source,
            'source_id': self.source_id,
            'barcode': self.barcode,
            'title': self.title,
            'artist': self.artist,
            'year': self.year,
            'label': self.label,
            'catalog_number': self.catalog_number,
            'format': self.format,
            'medium': self.medium,
            'country': self.country,
            'cover': self.cover,
            'cover_alt': self.cover_alt,
            'notes': self.notes,
            'added_at': self.added_at.isoformat() + 'Z' if self.added_at else None,
        }


class ShelfLookup(db.Model):
    """Shared cache of record-database answers (not user data), so the same barcode is
    not asked twice. The database allows about one request per second."""
    __tablename__ = 'shelf_lookups'

    key = db.Column(db.String(255), primary_key=True)   # 'barcode:<digits>' or 'search:<text>'
    results = db.Column(db.JSON)                        # [release], empty when nothing matched
    fetched_at = db.Column(db.DateTime, nullable=False)


# ==================== HELPER FUNCTIONS ====================

def get_or_create_user(spotify_user_id: str, email: str = None, display_name: str = None, avatar_url: str = None):
    """Get existing user or create new one from Spotify login."""
    # Check if identity exists
    identity = UserIdentity.query.filter_by(
        provider='spotify',
        provider_user_id=spotify_user_id
    ).first()

    if identity:
        user = identity.user
        # Update last login
        user.last_login_at = datetime.utcnow()
        if display_name:
            user.display_name = display_name
        if avatar_url:
            user.avatar_url = avatar_url
        db.session.commit()
        return user, False  # user, is_new

    # Create new user
    user = User(
        email=email,
        display_name=display_name,
        avatar_url=avatar_url,
        last_login_at=datetime.utcnow()
    )
    db.session.add(user)
    db.session.flush()  # Get user.id

    # Create identity link
    identity = UserIdentity(
        user_id=user.id,
        provider='spotify',
        provider_user_id=spotify_user_id
    )
    db.session.add(identity)
    db.session.commit()
    return user, True  # user, is_new


def log_activity(user_id: str, action: str, details: dict = None, success: bool = True):
    """Log user activity."""
    activity = UserActivity(
        user_id=user_id,
        action=action,
        details=details or {},
        success=success
    )
    db.session.add(activity)
    db.session.commit()
    return activity


def check_rate_limit(user_id: str, action: str, daily_limit: int = 100) -> tuple:
    """Check if user has exceeded daily rate limit. Returns (allowed, remaining)."""
    from datetime import date
    today = date.today()

    usage = ApiUsage.query.filter_by(
        user_id=user_id,
        action=action,
        window_start=today
    ).first()

    if not usage:
        return True, daily_limit

    remaining = daily_limit - usage.count
    return remaining > 0, max(0, remaining)


def increment_usage(user_id: str, action: str, tracks_count: int = 0):
    """Increment usage counter for rate limiting."""
    from datetime import date
    today = date.today()

    usage = ApiUsage.query.filter_by(
        user_id=user_id,
        action=action,
        window_start=today
    ).first()

    if usage:
        usage.count += 1
        usage.tracks_count += tracks_count
    else:
        usage = ApiUsage(
            user_id=user_id,
            action=action,
            window_start=today,
            count=1,
            tracks_count=tracks_count
        )
        db.session.add(usage)

    db.session.commit()
    return usage
