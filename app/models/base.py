"""Registry shared only by the existing Gate ORM models."""

from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base class for Gate ORM models."""
