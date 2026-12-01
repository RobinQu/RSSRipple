"""Portable claim primitives for cold work creation.

PostgreSQL and Turso/SQLite both support ``INSERT ... ON CONFLICT DO NOTHING``;
using the unique primary key for coordination keeps the fix backend-neutral.
The claim row lives in the same transaction as the created work, so a failed
creation rolls the claim back with it.
"""
from __future__ import annotations

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.work_creation_claim import WorkCreationClaim
from app.services.text_normalizer import normalize_title


def collection_claim_key(title: str | None) -> str | None:
    """Stable claim key for an auto-created collection title.

    Returns ``None`` when the title has no normalized content; such a row has
    no reliable identity and keeps the old (claim-free) creation path.
    """
    normalized = normalize_title(title)
    if not normalized:
        return None
    return f"collection:{normalized}"[:512]


async def claim_work_creation(
    db: AsyncSession,
    *,
    claim_key: str,
    work_type: str,
    work_id: str,
) -> bool:
    """Atomically reserve ``claim_key`` for ``work_id``.

    Returns True when this transaction inserted the claim (it owns creation),
    False when another committed transaction already owns the key. On
    PostgreSQL the conflicting insert waits for the owner; on Turso MVCC the
    concurrent write can instead surface as a retryable write-write conflict,
    which the existing metadata transaction retry re-enters.
    """
    dialect = db.get_bind().dialect.name
    values = {
        "claim_key": claim_key,
        "work_type": work_type,
        "work_id": work_id,
    }
    if dialect == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as dialect_insert  # pragma: no cover - PG integration path
    elif dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as dialect_insert
    else:  # pragma: no cover - only PG and Turso are supported deployments
        dialect_insert = None

    if dialect_insert is None:  # pragma: no cover - defensive fallback
        existing = await db.get(WorkCreationClaim, claim_key)
        if existing is not None:
            return False
        db.add(WorkCreationClaim(**values))
        await db.flush()
        return True

    statement = (
        dialect_insert(WorkCreationClaim)
        .values(**values)
        .on_conflict_do_nothing(index_elements=[WorkCreationClaim.claim_key])
    )
    result = await db.execute(statement)
    return result.rowcount == 1


async def get_work_creation_claim(
    db: AsyncSession, claim_key: str
) -> WorkCreationClaim | None:
    return await db.get(WorkCreationClaim, claim_key, populate_existing=True)


async def release_work_creation_claims(
    db: AsyncSession, work_ids: list[str] | tuple[str, ...] | set[str]
) -> int:
    """Drop claims pointing at rows that are being deleted/absorbed."""
    ids = [work_id for work_id in dict.fromkeys(work_ids) if work_id]
    if not ids:
        return 0
    result = await db.execute(
        delete(WorkCreationClaim).where(WorkCreationClaim.work_id.in_(ids))
    )
    return int(result.rowcount or 0)


async def release_work_creation_claim(
    db: AsyncSession, claim_key: str
) -> None:
    await db.execute(
        delete(WorkCreationClaim).where(WorkCreationClaim.claim_key == claim_key)
    )
