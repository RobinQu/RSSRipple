"""Organize-refresh enqueue helper tests."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services import resource_organize_refresh as service


async def test_enqueue_resource_organize_refresh(monkeypatch):
    enqueue = AsyncMock(return_value={"job_id": "synthetic"})
    monkeypatch.setattr(
        "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue)
    )
    assert await service.enqueue_resource_organize_refresh("rid") is True
    enqueue.assert_awaited_once_with(
        "refresh_resource_organize",
        "resource-organize:rid",
        {"resource_id": "rid"},
    )


async def test_enqueue_failure_is_best_effort(monkeypatch):
    enqueue = AsyncMock(side_effect=ConnectionError("queue unavailable"))
    monkeypatch.setattr(
        "app.services.task_queue.task_queue", SimpleNamespace(enqueue=enqueue)
    )
    assert await service.enqueue_resource_organize_refresh("rid") is False
