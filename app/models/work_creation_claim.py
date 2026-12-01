"""Persistent creation claim for identity-free work rows.

Two workers can concurrently miss an existing ``series_group`` shell collection
and each create one for the same show. The claim table serialises that cold
creation portably on both PostgreSQL and Turso/SQLite: the first transaction
inserts the claim and creates the target row, later transactions observe the
claim and reuse the committed target.

The claim is keyed by the normalized collection title (the same value the
two-level title fallback searches), not by an external id: a ``series_group``
shell intentionally has no external identity and must be shared by every
season of the IP.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base
from app.utils.sql_time import UTCNow


class WorkCreationClaim(Base):
    __tablename__ = "work_creation_claims"
    __table_args__ = (
        Index("ix_work_creation_claims_work_id", "work_id"),
    )

    # ``collection:<normalized title>`` today; the prefix keeps the namespace
    # open for future work types without changing the primary key shape.
    claim_key: Mapped[str] = mapped_column(String(512), primary_key=True)
    work_type: Mapped[str] = mapped_column(String(16), nullable=False)
    work_id: Mapped[str] = mapped_column(
        String(36), nullable=False, default=lambda: str(uuid.uuid4())
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=UTCNow(), nullable=False
    )
