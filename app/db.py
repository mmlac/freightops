from sqlalchemy import text
from sqlmodel import SQLModel, create_engine, Session
from .settings import settings

engine = create_engine(settings.db_url, echo=False)

# ---------------------------------------------------------------------------
# Column-level migrations for existing databases.
# SQLModel's create_all adds new *tables* but not new columns on existing ones.
# Each entry is (table, column, column_definition).  We attempt the ALTER and
# swallow the OperationalError SQLite raises when the column already exists.
# ---------------------------------------------------------------------------
_COLUMN_MIGRATIONS: list[tuple[str, str, str]] = [
    ("shipmentdocument", "received_by", "TEXT"),
]


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    with engine.connect() as conn:
        for table, column, col_def in _COLUMN_MIGRATIONS:
            try:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}"))
                conn.commit()
            except Exception:
                pass  # column already exists


def get_session():
    with Session(engine) as session:
        yield session
