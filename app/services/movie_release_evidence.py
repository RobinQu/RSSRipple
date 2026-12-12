"""Guard single-film auto-links when a source supplies its release year late."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.download_task import DownloadTask
from app.models.file_resource import FileResource
from app.models.movie import Movie
from app.services.listing_identity import has_manual_mapping
from app.services.metadata_resource_meta import ResourceMetadata
from app.services.metadata_service import _data_year, _year_mismatch, find_existing_movie_for_external
from app.services.resource_parser import extract_title_year
from app.services.resource_publication import publish_resource
from app.utils.time import utcnow


def verified_movie_year(resource: FileResource) -> int | None:
    """Require agreement between the original release and the sole video."""
    year = getattr(resource, "title_year", None)
    if not year or getattr(resource, "is_batch", False) or getattr(resource, "episode_confidence", None) == "manual":
        return None
    videos = [
        row for row in vars(resource).get("file_assignments") or []
        if (row.file_role or "episode") == "episode"
    ]
    if len(videos) != 1 or videos[0].source != "auto":
        return None
    filename = videos[0].file_path.replace("\\", "/").rsplit("/", 1)[-1]
    if extract_title_year(resource.title_raw) == year == extract_title_year(filename):
        return year
    return None


async def movie_year_conflicts(db: AsyncSession, resource: FileResource, entity: dict) -> bool:
    """Use the same evidence for background matching and the metadata drawer."""
    if not getattr(resource, "title_year", None) or getattr(resource, "is_batch", False):
        return False
    # The detail API normally needs only the links. Avoid loading an entire
    # manifest for already linked works or non-film candidates.
    if isinstance(resource, FileResource) and "file_assignments" not in vars(resource):
        await db.refresh(resource, ["file_assignments"])
    year = verified_movie_year(resource)
    if year is None:
        return False
    if _year_mismatch(year, _data_year(entity)):
        return True
    owner = await find_existing_movie_for_external(db, dict(entity))
    return owner is not None and _year_mismatch(year, owner.release_date)


async def check_movie_candidate(
    db: AsyncSession, resource: FileResource, meta: ResourceMetadata,
) -> ResourceMetadata:
    """Check cached or newly identified films before mutating any work."""
    if not meta.found or meta.content_type != "movie" or meta.is_batch or not meta.matched_entity:
        return meta
    if not await movie_year_conflicts(db, resource, meta.matched_entity):
        return meta
    return ResourceMetadata(
        clean_title=getattr(resource, "search_title", None) or resource.title_raw, content_type="movie",
        found=False, reason="movie release date conflicts with title and video year",
    )


async def recheck_movie_links(
    db: AsyncSession, movie: Movie, *, resource_id: str | None = None,
) -> list[str]:
    """Return disproved auto-links to normal matching without touching tasks.

    Called when a missing release date is first filled, or explicitly for
    one audited resource. Keep the movie and the complete file manifest.
    """
    if not movie.release_date or movie.manually_edited_fields:
        return []
    stmt = (
        select(FileResource)
        .where(
            FileResource.movie_id == movie.id,
            FileResource.is_batch.is_(False),
            FileResource.collection_id.is_(None),
            FileResource.metadata_matched_at.is_not(None),
            FileResource.confirmation_ignored_at.is_(None),
            ~FileResource.title_year.between(movie.release_date.year - 1, movie.release_date.year + 1),
            ~select(DownloadTask.id).where(DownloadTask.file_resource_id == FileResource.id).exists(),
        )
        .options(selectinload(FileResource.work_links), selectinload(FileResource.file_assignments))
        .order_by(FileResource.channel_id, FileResource.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if resource_id is not None:
        stmt = stmt.where(FileResource.id == resource_id)
    changed = []
    for resource in await db.scalars(stmt):
        if (
            not verified_movie_year(resource)
            or not resource.work_links
            or any(
                row.source != "auto" or row.series_id or row.movie_id not in (None, movie.id)
                for row in [*resource.work_links, *resource.file_assignments]
            )
            or await has_manual_mapping(db, resource)
        ):
            continue
        resource.movie_id = None
        resource.work_links.clear()
        for assignment in resource.file_assignments:
            assignment.movie_id = None
        resource.metadata_matched_at = None
        resource.metadata_failure_type = "not_found"
        resource.last_metadata_attempt_at = utcnow()
        changed.append(resource.id)
    for rid in changed:
        await publish_resource(db, rid, kind="metadata")
    return changed
