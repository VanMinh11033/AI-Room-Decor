import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from PIL import Image, ImageDraw

from app.ai.image.base import GeneratedImage, ImageProvider, ImageProviderError
from app.ai.image.factory import get_image_provider
from app.core.config import settings
from app.main import app
from app.models.entities import (
    AIUsageLog,
    Category,
    Product,
    ProductStatus,
    Role,
    RoleName,
    RoomAnalysis,
    RoomDesignGeneration,
    RoomPreference,
    RoomProject,
    User,
)
from app.services.ai_quota_service import AIQuotaService
from app.services.storage_service import ProductImageStorageService, RoomImageStorageService

from test_recommendations import setup_recommendation_case


def make_png_bytes(size=(16, 16), color=(100, 150, 200)):
    buf = io.BytesIO()
    Image.new("RGB", size, color=color).save(buf, format="PNG")
    return buf.getvalue()


def create_test_product_image_file(filename: str) -> None:
    storage = ProductImageStorageService()
    dest = storage.storage_root / filename
    dest.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (200, 200), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    draw.rectangle([60, 60, 140, 140], fill=(200, 30, 30))
    img.save(dest, format="JPEG")


def make_valid_room_image(db_session, project: dict) -> None:
    storage = RoomImageStorageService()
    relative_path = Path(str(project["user_id"])) / str(project["id"]) / "source.png"
    absolute_path = storage.storage_root / relative_path
    absolute_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (400, 300), (240, 235, 225))
    img.save(absolute_path, format="PNG")

    room_project = db_session.get(RoomProject, project["id"])
    room_project.room_image_url = f"/storage/rooms/{project['user_id']}/{project['id']}/source.png"
    room_project.room_image_path = str(relative_path).replace("\\", "/")
    room_project.image_original_filename = "source.png"
    room_project.image_content_type = "image/png"
    room_project.image_size_bytes = absolute_path.stat().st_size
    room_project.image_checksum = "validroomchecksum"
    room_project.status = "COMPLETED"
    db_session.commit()


class MockCloudflareProvider(ImageProvider):
    provider_name = "cloudflare"
    model_name = "@cf/black-forest-labs/flux-2-dev"
    MAX_INPUT_IMAGES = 4

    def __init__(self, should_fail=False, error_type=None):
        self.calls = 0
        self.should_fail = should_fail
        self.error_type = error_type

    def generate_design(self, source_image_path, prompt, reference_image_paths=None, reference_categories=None):
        self.calls += 1
        if self.should_fail:
            if self.error_type == "429_quota":
                raise ImageProviderError("CLOUDFLARE_IMAGE_QUOTA_ERROR", "Rate limit exceeded or quota exhausted")
            elif self.error_type == "429_busy":
                raise ImageProviderError("CLOUDFLARE_IMAGE_RATE_LIMIT_OR_BUSY", "Code 3040 server busy", transient=True)
            elif self.error_type == "4006":
                raise ImageProviderError("CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED", "Daily 10k neurons exceeded")
            else:
                raise ImageProviderError("CLOUDFLARE_IMAGE_SERVER_ERROR", "Internal Cloudflare error")
        return GeneratedImage(data=make_png_bytes((64, 64), (180, 160, 140)), content_type="image/jpeg")


def setup_env(client, db_session, *args, **kwargs):
    headers, project, catalog, best, lamp, mismatch, inactive = setup_recommendation_case(client, db_session)
    make_valid_room_image(db_session, project)
    create_test_product_image_file(f"{best.slug}.jpg")
    create_test_product_image_file(f"{lamp.slug}.jpg")
    return headers, project, best, lamp


def test_first_generation_succeeds_and_second_succeeds_when_quota_allows(client, db_session, monkeypatch):
    """Scenario 1 & 2: First generation succeeds; second generation succeeds when quota allows >= 2."""
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    # 1st Generation
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201, res1.text
    gen1 = res1.json()
    assert gen1["status"] == "COMPLETED"
    assert gen1["provider"] == "cloudflare"
    assert mock_cf.calls == 1

    # 2nd Generation immediately after
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 201, res2.text
    gen2 = res2.json()
    assert gen2["status"] == "COMPLETED"
    assert gen2["id"] != gen1["id"]
    assert mock_cf.calls == 2


def test_second_generation_rejected_when_user_quota_is_one(client, db_session, monkeypatch):
    """Scenario 3: Second generation is rejected with CLOUDFLARE_IMAGE_QUOTA_ERROR when user quota is 1."""
    headers, project, best, lamp = setup_env(client, db_session, email="block-repeat@example.com")
    mock_cf = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    # User limit strictly 1 (the exact production situation)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    # 1st Generation succeeds (1/1 used)
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201
    assert mock_cf.calls == 1

    # 2nd Generation attempted immediately
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 429
    detail = res2.json()["detail"]
    assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in detail
    assert "1/1 lượt" in detail
    # Rejected before inference
    assert mock_cf.calls == 1


def test_system_budget_exhaustion_stops_requests(client, db_session, monkeypatch):
    """Scenario 4: When global system quota is exhausted, further generations are blocked with 429."""
    headers, project, best, lamp = setup_env(client, db_session, email="system-quota@example.com")
    mock_cf = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    # System limit set to 1
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 1)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201

    # Second request hits system quota
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 429
    detail = res2.json()["detail"]
    assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in detail
    assert "Hệ thống đã đạt giới hạn" in detail


def test_locks_released_on_success_and_failure(client, db_session, monkeypatch):
    """Scenario 5 & 6: Locks and reservations are properly finalized or released on success and failure."""
    headers, project, best, lamp = setup_env(client, db_session, email="locks-test@example.com")

    # Success case
    mock_cf_ok = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf_ok
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201
    db_session.rollback()
    log1 = db_session.query(AIUsageLog).filter(AIUsageLog.user_id == project["user_id"], AIUsageLog.provider == "cloudflare").first()
    assert log1.status == "SUCCESS"

    # Failure case: Provider raises error
    mock_cf_fail = MockCloudflareProvider(should_fail=True)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf_fail

    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 503
    db_session.rollback()
    logs = (
        db_session.query(AIUsageLog)
        .filter(AIUsageLog.user_id == project["user_id"], AIUsageLog.provider == "cloudflare", AIUsageLog.task_type == "ROOM_DESIGN_GENERATION")
        .order_by(AIUsageLog.id.desc())
        .all()
    )
    assert len(logs) == 3
    success_logs = [l for l in logs if l.status == "SUCCESS"]
    failed_logs = [l for l in logs if l.status == "FAILED"]
    assert len(success_logs) == 1
    assert len(failed_logs) == 2


def test_concurrent_in_flight_blocked_and_stale_job_recovered(client, db_session, monkeypatch):
    """Scenario 7 & 8: Concurrent in-flight request returns 409; stale in-flight job is recovered."""
    quota_svc = AIQuotaService(db_session)
    headers, project, best, lamp = setup_env(client, db_session)

    # Active GENERATING job
    gen = RoomDesignGeneration(
        room_project_id=project["id"],
        user_id=project["user_id"],
        status="GENERATING",
        provider="cloudflare",
        model="@cf/black-forest-labs/flux-2-dev",
        source_image_path="rooms/source.png",
    )
    db_session.add(gen)
    db_session.commit()

    # Concurrent request blocked with 409
    with pytest.raises(HTTPException) as exc_info:
        quota_svc.check_in_flight_concurrency(project["id"], "ROOM_DESIGN_GENERATION")
    assert exc_info.value.status_code == 409
    assert "DESIGN_GENERATION_IN_PROGRESS" in exc_info.value.detail

    # Age the job to simulate stale crash (> 300s)
    gen.created_at = datetime.now(UTC) - timedelta(seconds=350)
    db_session.commit()

    # Check that stale job is recovered to FAILED
    quota_svc.check_in_flight_concurrency(project["id"], "ROOM_DESIGN_GENERATION")
    db_session.refresh(gen)
    assert gen.status == "FAILED"
    assert gen.error_code == "STALE_GENERATION_TIMEOUT"


def test_provider_429_returns_distinct_error_from_quota_exhaustion(client, db_session, monkeypatch):
    """Scenario 9 & 10: Provider 429 vs internal quota exhaustion return clear error codes."""
    headers, project, best, lamp = setup_env(client, db_session, email="provider-429@example.com")
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    # Provider busy / rate limit (Cloudflare error code 3040)
    mock_cf_busy = MockCloudflareProvider(should_fail=True, error_type="429_busy")
    app.dependency_overrides[get_image_provider] = lambda: mock_cf_busy

    res = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res.status_code == 503
    detail = res.json()["detail"]
    assert "CLOUDFLARE_IMAGE_RATE_LIMIT_OR_BUSY" in detail
    assert "3040" in detail


def test_repeated_clicks_while_in_flight_blocks_duplicate(client, db_session, monkeypatch):
    """Scenario 11: Rapid repeated clicks while first job is in-flight trigger 409 Conflict, preventing duplicate jobs."""
    headers, project, best, lamp = setup_env(client, db_session)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    # Simulate an active job created by click 1
    gen = RoomDesignGeneration(
        room_project_id=project["id"],
        user_id=project["user_id"],
        status="GENERATING",
        provider="cloudflare",
        model="@cf/black-forest-labs/flux-2-dev",
        source_image_path="rooms/source.png",
    )
    db_session.add(gen)
    db_session.commit()

    # Click 2 arrives while click 1 is still generating
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 409
    assert "DESIGN_GENERATION_IN_PROGRESS" in res2.json()["detail"]


def test_provider_4006_returns_distinct_daily_quota_exceeded(client, db_session, monkeypatch):
    """Scenario 12: Provider 4006 returns CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED (10,000 neurons)."""
    headers, project, best, lamp = setup_env(client, db_session)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 5)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)

    mock_cf_4006 = MockCloudflareProvider(should_fail=True, error_type="4006")
    app.dependency_overrides[get_image_provider] = lambda: mock_cf_4006

    res = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res.status_code == 503
    detail = res.json()["detail"]
    assert "CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED" in detail
