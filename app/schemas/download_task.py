"""DownloadTask Pydantic schemas."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field, model_validator

from app.schemas.file_resource import FileResourceResponse


class DownloadTaskResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str | None = None
    file_resource_id: str
    downloader_id: str | None = None
    download_dir: str | None = None
    keep_seeding: bool
    transmission_torrent_id: int | None = None
    status: str
    progress: float
    download_speed: int
    upload_speed: int = 0
    eta: int | None = None
    error_message: str | None = None
    retry_count: int
    max_retries: int
    confirmed_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    file_resource: FileResourceResponse | None = None
    agent: Any | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def auto_delete_on_completion(self) -> bool:
        """Deprecated inverse alias retained for older API clients."""
        return not self.keep_seeding


class ManualTaskCreate(BaseModel):
    """Manual download task creation (bypasses agents)."""

    resource_id: str
    downloader_id: str
    keep_seeding: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def _legacy_auto_delete(cls, data: Any) -> Any:
        from app.schemas.downloader import _translate_legacy_keep_seeding

        return _translate_legacy_keep_seeding(data)


class ManualTorrentUpload(BaseModel):
    """One uploaded .torrent file, base64-encoded inside the JSON payload."""

    filename: str | None = Field(default=None, max_length=255)
    content_base64: str = Field(min_length=1)


class ManualTaskImportRequest(BaseModel):
    """Batch import of raw magnet links and/or uploaded .torrent files."""

    magnet_links: list[str] = Field(default_factory=list)
    torrents: list[ManualTorrentUpload] = Field(default_factory=list)
    keep_seeding: bool | None = None
    # Default on: run the normal metadata/work-link/file-assignment pipeline
    # in the background after the tasks are created.
    parse_metadata: bool = True

    @model_validator(mode="after")
    def _validate_batch_size(self) -> "ManualTaskImportRequest":
        from app.services.manual_task_import import MAX_IMPORT_ITEMS

        total = len(self.magnet_links) + len(self.torrents)
        if total == 0:
            raise ValueError("at least one magnet link or torrent file is required")
        if total > MAX_IMPORT_ITEMS:
            raise ValueError(f"at most {MAX_IMPORT_ITEMS} items per import")
        return self


class ManualTaskImportCreated(BaseModel):
    task_id: str
    resource_id: str
    title: str
    status: str
    metadata_queued: bool = False


class ManualTaskImportFailure(BaseModel):
    kind: str
    name: str
    message: str


class ManualTaskImportResponse(BaseModel):
    created: list[ManualTaskImportCreated] = []
    failed: list[ManualTaskImportFailure] = []


class TaskActionResponse(BaseModel):
    id: str
    status: str
    message: str = ""


class BatchTaskRetryRequest(BaseModel):
    """Batch retry request; ``task_ids=None`` retries all retryable tasks of the agent."""

    task_ids: list[str] | None = None


class BatchTaskRetryResponse(BaseModel):
    processed: int = 0
    retried: int = 0
    failed: int = 0
    errors: list[str] = []
