from contextlib import contextmanager
from sqlalchemy import create_engine, text, inspect
from sqlalchemy.orm import sessionmaker, Session
from sqlalchemy.pool import NullPool
from backend.config import get_api_settings
from backend.db.models import Base

_engine = None
_SessionLocal = None


def _normalize_database_url(url: str) -> str:
    """Render often gives postgres://; SQLAlchemy + psycopg3 need postgresql+psycopg://."""
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


def _ensure_email_verified_column(engine) -> None:
    """Add users.email_verified for existing DBs; existing rows default to verified."""
    insp = inspect(engine)
    if "users" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("users")}
    if "email_verified" in cols:
        return
    dialect = engine.dialect.name
    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT TRUE"
                )
            )
        else:
            conn.execute(
                text(
                    "ALTER TABLE users ADD COLUMN email_verified BOOLEAN NOT NULL DEFAULT 1"
                )
            )


def _ensure_email_otp_user_id_column(engine) -> None:
    """Add email_otps.user_id for email-change OTP binding."""
    insp = inspect(engine)
    if "email_otps" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("email_otps")}
    if "user_id" in cols:
        return
    dialect = engine.dialect.name
    with engine.begin() as conn:
        if dialect == "postgresql":
            conn.execute(text("ALTER TABLE email_otps ADD COLUMN user_id INTEGER"))
            conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_email_otps_user_id ON email_otps (user_id)"
                )
            )
        else:
            conn.execute(text("ALTER TABLE email_otps ADD COLUMN user_id INTEGER"))


def _ensure_user_settings_max_todos_column(engine) -> None:
    """Add user_settings.max_todos for existing DBs; null means no cap."""
    insp = inspect(engine)
    if "user_settings" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("user_settings")}
    if "max_todos" in cols:
        return
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE user_settings ADD COLUMN max_todos VARCHAR(16)"))


def init_api_db() -> None:
    global _engine, _SessionLocal
    settings = get_api_settings()
    url = _normalize_database_url(settings.api_database_url)
    is_sqlite = url.startswith("sqlite")
    connect_args = {"check_same_thread": False} if is_sqlite else {}
    # NullPool: on Vercel's serverless runtime, pooled connections held across
    # frozen/concurrent containers go stale and get reset by Render mid-handshake.
    # Opening a fresh connection per request avoids that entirely.
    engine_kwargs = {} if is_sqlite else {"poolclass": NullPool}
    _engine = create_engine(url, connect_args=connect_args, **engine_kwargs)
    _SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_engine)
    Base.metadata.create_all(bind=_engine)
    _ensure_email_verified_column(_engine)
    _ensure_email_otp_user_id_column(_engine)
    _ensure_user_settings_max_todos_column(_engine)


def get_db():
    if _SessionLocal is None:
        init_api_db()
    db = _SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def db_session_ctx():
    if _SessionLocal is None:
        init_api_db()
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
