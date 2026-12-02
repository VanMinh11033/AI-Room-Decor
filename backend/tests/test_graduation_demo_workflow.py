from concurrent.futures import ThreadPoolExecutor
import io
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi import HTTPException
from PIL import Image, ImageDraw

from app.ai.image.base import GeneratedImage, ImageGenerationUsage, ImageProvider, ImageProviderError
from app.ai.image.factory import get_image_provider
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.main import app
from app.models.entities import (
    AIUsageLog,
    Cart,
    Role,
    RoleName,
    RoomAnalysis,
    RoomDesignGeneration,
    RoomPreference,
    RoomProject,
    Style,
    User,
    UserProfile,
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

    def __init__(self, should_fail=False, error_type=None, reported_neurons=1350):
        self.calls = 0
        self.should_fail = should_fail
        self.error_type = error_type
        self.reported_neurons = reported_neurons
        self.prompts = []

    def generate_design(self, source_image_path, prompt, reference_image_paths=None, reference_categories=None):
        self.calls += 1
        self.prompts.append(prompt)
        if self.should_fail:
            if self.error_type == "429_quota":
                raise ImageProviderError("CLOUDFLARE_IMAGE_QUOTA_ERROR", "Rate limit exceeded or quota exhausted")
            elif self.error_type == "4006":
                raise ImageProviderError("CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED", "Daily 10k neurons exceeded")
            else:
                raise ImageProviderError("CLOUDFLARE_IMAGE_SERVER_ERROR", "Internal Cloudflare error")
        return GeneratedImage(
            data=make_png_bytes((64, 64), (180, 160, 140)),
            content_type="image/jpeg",
            usage=ImageGenerationUsage(
                total_tokens=self.reported_neurons,
                estimated_cost=round(self.reported_neurons * 0.000011, 6),
            )
            if self.reported_neurons
            else None,
        )


def setup_env(client, db_session):
    headers, project, catalog, best, lamp, mismatch, inactive = setup_recommendation_case(client, db_session)
    make_valid_room_image(db_session, project)
    create_test_product_image_file(f"{best.slug}.jpg")
    create_test_product_image_file(f"{lamp.slug}.jpg")
    return headers, project, best, lamp


def get_admin_headers(client, db_session) -> dict:
    admin_role = db_session.query(Role).filter(Role.name == RoleName.ADMIN).first()
    if not admin_role:
        admin_role = Role(name=RoleName.ADMIN, description="Admin")
        db_session.add(admin_role)
        db_session.commit()
    admin_email = "admin_demo_test@example.com"
    admin_user = db_session.query(User).filter(User.email == admin_email).first()
    if not admin_user:
        admin_user = User(
            email=admin_email,
            full_name="Admin Test",
            hashed_password=get_password_hash("Password123!"),
            role_id=admin_role.id,
            is_active=True,
        )
        db_session.add(admin_user)
        db_session.flush()
        db_session.add(UserProfile(user_id=admin_user.id))
        db_session.add(Cart(user_id=admin_user.id))
        db_session.commit()
    login = client.post("/api/auth/login", json={"email": admin_email, "password": "Password123!"})
    assert login.status_code == 200, login.text
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


# ==============================================================================
# TEST 1: 5 Sequential Successful Mock Generations on ONE Demo Account
# ==============================================================================
def test_graduation_demo_five_sequential_generations(client, db_session, monkeypatch):
    """
    Test 1: Examiner/Presenter can generate 5 real designs consecutively on ONE demo account.
    All 5 succeed without hitting local per-user limit.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    # Set normal user limit low (1), but enable demo entitlement for this user
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 30)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)

    generated_ids = []
    for i in range(5):
        res = client.post(
            f"/api/room-projects/{project['id']}/design-generations",
            json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers,
        )
        assert res.status_code == 201, f"Generation #{i+1} failed with {res.status_code}: {res.text}"
        data = res.json()
        assert data["status"] == "COMPLETED"
        assert data["provider"] == "cloudflare"
        generated_ids.append(data["id"])

    assert len(generated_ids) == 5
    assert len(set(generated_ids)) == 5, "All 5 generations must have distinct IDs"
    assert mock_cf.calls == 5

    # Verify AIUsageLog records
    logs = (
        db_session.query(AIUsageLog)
        .filter(
            AIUsageLog.user_id == project["user_id"],
            AIUsageLog.provider == "cloudflare",
            AIUsageLog.task_type == "ROOM_DESIGN_GENERATION",
        )
        .all()
    )
    assert len(logs) == 5
    assert all(l.status == "SUCCESS" for l in logs)


# ==============================================================================
# TEST 2: Normal Account Quota Enforcement (Blocked at limit)
# ==============================================================================
def test_normal_account_quota_enforced_strictly(client, db_session, monkeypatch):
    """
    Test 2: A normal account without demo entitlement is blocked on the 2nd generation
    when cloudflare_daily_user_limit = 1.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", 999999)  # Not this user!
    monkeypatch.setattr(settings, "graduation_demo_email", "someoneelse@demo.com")

    # 1st Generation -> SUCCESS
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201, res1.text

    # 2nd Generation -> REJECTED 429
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 429
    detail = res2.json()["detail"]
    assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in detail
    assert "Đã đạt giới hạn tạo ảnh Cloudflare AI của bạn trong ngày" in detail
    assert mock_cf.calls == 1  # Blocked before calling Cloudflare


# ==============================================================================
# TEST 3: Real Global Budget Exhaustion (Protects against overspend)
# ==============================================================================
def test_global_system_budget_exhaustion_stops_demo_account(client, db_session, monkeypatch):
    """
    Test 3: Even with demo entitlement, when system budget is exhausted,
    requests are stopped gracefully to protect Cloudflare/financial quota.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    # Demo daily limit 25, but system limit is only 2
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 2)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)

    # 1st Generation -> SUCCESS
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201

    # 2nd Generation -> SUCCESS (2/2)
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 201

    # 3rd Generation -> REJECTED (system limit 2 reached)
    res3 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res3.status_code == 429
    detail = res3.json()["detail"]
    assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in detail
    assert "toàn hệ thống" in detail
    assert mock_cf.calls == 2


# ==============================================================================
# TEST 4: Concurrency & Double-Click Protection
# ==============================================================================
def test_concurrency_and_double_click_protection(client, db_session, monkeypatch):
    """
    Test 4: When a generation job is currently GENERATING for a room,
    a concurrent double-click returns HTTP 409 DESIGN_GENERATION_IN_PROGRESS.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])

    # Simulate an active in-flight generation
    active_gen = RoomDesignGeneration(
        room_project_id=project["id"],
        user_id=project["user_id"],
        provider="cloudflare",
        model="@cf/black-forest-labs/flux-2-dev",
        status="GENERATING",
        source_image_path="rooms/source.png",
        prompt="Decorate room",
    )
    db_session.add(active_gen)
    db_session.commit()

    # Attempt to start another generation on the same room
    res = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res.status_code == 409
    assert "DESIGN_GENERATION_IN_PROGRESS" in res.json()["detail"]


# ==============================================================================
# TEST 5: Complete Generation History Retention
# ==============================================================================
def test_generation_history_complete_retention(client, db_session, monkeypatch):
    """
    Test 5: All generated designs for the project remain available in project history.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])

    # Generate 3 designs
    for _ in range(3):
        res = client.post(
            f"/api/room-projects/{project['id']}/design-generations",
            json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers,
        )
        assert res.status_code == 201

    # Fetch history via API
    res_history = client.get(
        f"/api/room-projects/{project['id']}/design-generations",
        headers=headers,
    )
    assert res_history.status_code == 200
    history = res_history.json()
    assert history["total"] >= 3
    assert len(history["items"]) >= 3


# ==============================================================================
# TEST 6: Multiple Styles Support Under Same Account & Project (5 Consecutive)
# ==============================================================================
def test_multiple_styles_consecutive_generation(client, db_session, monkeypatch):
    """
    Test 6 (Task 4): One authorized account generates 5 distinct personalized designs
    for the SAME room project across Luxury, Japandi, Modern, Scandinavian, and a 5th style,
    preserving distinct history records, personalization parameters, and budget constraints.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1350)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])

    style_specs = [
        ("Luxury", "luxury", "Sang trong anh kim vang am va da cam thach"),
        ("Japandi", "japandi", "Toi gian am ap go tu nhien kieu Nhat Bac Au"),
        ("Modern", "modern", "Hien dai duong net sac sao trung tinh"),
        ("Scandinavian", "scandinavian", "Bac Au thoang sang go soi nhat"),
        ("Minimalist", "minimalist", "Toi gian tinh gon thu gian khong gian mo"),
    ]

    style_ids: dict[str, int] = {}
    for name, slug, _ in style_specs:
        existing_style = db_session.query(Style).filter(Style.slug == slug).first()
        if not existing_style:
            existing_style = Style(name=name, slug=slug)
            db_session.add(existing_style)
            db_session.commit()
            db_session.refresh(existing_style)
        style_ids[slug] = existing_style.id

    gen_ids: list[int] = []
    for name, slug, note_text in style_specs:
        pref_res = client.put(
            f"/api/room-projects/{project['id']}/preferences",
            json={
                "style_ids": [style_ids[slug]],
                "budget_min": 5000000,
                "budget_max": 35000000,
                "currency": "VND",
                "purpose": f"Defense demo - {name}",
                "notes": note_text,
            },
            headers=headers,
        )
        assert pref_res.status_code == 200, pref_res.text
        pref_body = pref_res.json()
        assert pref_body["notes"] == note_text
        assert any(s["slug"] == slug for s in pref_body["styles"])

        res = client.post(
            f"/api/room-projects/{project['id']}/design-generations",
            json={
                "product_ids": [best.id, lamp.id],
                "generation_mode": "AI_PHOTOREALISTIC_PREVIEW",
                "selection_mode": "MANUAL",
                "force": True,
            },
            headers=headers,
        )
        assert res.status_code == 201, f"Style {name} generation failed: {res.text}"
        data = res.json()
        assert data["status"] == "COMPLETED"
        assert data["user_id"] == project["user_id"]
        assert data["room_project_id"] == project["id"]
        gen_ids.append(data["id"])

    assert len(gen_ids) == 5
    assert len(set(gen_ids)) == 5
    assert mock_cf.calls == 5
    for idx, (name, _, note_text) in enumerate(style_specs):
        assert note_text in mock_cf.prompts[idx] or name.lower() in mock_cf.prompts[idx].lower()

    hist_res = client.get(f"/api/room-projects/{project['id']}/design-generations", headers=headers)
    assert hist_res.status_code == 200
    assert hist_res.json()["total"] == 5


# ==============================================================================
# TEST 7: Failed-Job Quota Refunds
# ==============================================================================
def test_failed_job_quota_refund(client, db_session, monkeypatch):
    """
    Test 7: When a generation job fails at the provider, its reservation is marked FAILED,
    releasing the quota so the user is NOT penalized for provider downtime.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    failing_cf = MockCloudflareProvider(should_fail=True, error_type="server_error")
    app.dependency_overrides[get_image_provider] = lambda: failing_cf

    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 2)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", False)  # Normal user

    # 1. Attempt generation -> Provider fails
    res_fail = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    # Service maps provider failure to FAILED generation status or error
    failed_log = (
        db_session.query(AIUsageLog)
        .filter(
            AIUsageLog.user_id == project["user_id"],
            AIUsageLog.provider == "cloudflare",
            AIUsageLog.task_type == "ROOM_DESIGN_GENERATION",
        )
        .order_by(AIUsageLog.id.desc())
        .first()
    )
    assert failed_log is not None
    assert failed_log.status == "FAILED"
    assert failed_log.error_code is not None

    # Verify that quota count for user is still 0 (refunded/released)
    quota_service = AIQuotaService(db_session)
    user_used, _ = quota_service.get_daily_usage(project["user_id"], "cloudflare", task_type="ROOM_DESIGN_GENERATION")
    assert user_used == 0, f"Expected user_used to be 0 after failed job refund, but got {user_used}"


# ==============================================================================
# TEST 8: Admin Emergency Switch & Budget Monitoring (Multi-Worker / Restart Safe)
# ==============================================================================
def test_admin_emergency_switch_and_monitoring(client, db_session, monkeypatch):
    """
    Test 8: Admin can view real-time budget stats, toggle the DB-persisted emergency disable switch,
    and unprivileged users are prevented from modifying demo settings.
    Verifies both env-disabled fail-closed behavior and multi-instance/restart persistence.
    """
    admin_headers = get_admin_headers(client, db_session)
    headers, project, best, lamp = setup_env(client, db_session)

    # 0. When ENABLE_GRADUATION_DEMO=false (default), Admin cannot flip it ON via API alone
    monkeypatch.setattr(settings, "enable_graduation_demo", False)
    res_env_locked = client.post(
        "/api/admin/graduation-demo-switch",
        json={"enabled": True},
        headers=admin_headers,
    )
    assert res_env_locked.status_code == 409
    assert "GRADUATION_DEMO_ENV_DISABLED" in res_env_locked.json()["detail"]

    # Now enable env flag for defense session
    monkeypatch.setattr(settings, "enable_graduation_demo", True)

    # 1. Admin reads AI usage dashboard
    res_usage = client.get("/api/admin/ai-usage", headers=admin_headers)
    assert res_usage.status_code == 200
    summary = res_usage.json()["summary"]
    assert summary["graduation_demo_enabled"] is True
    assert summary["cloudflare_neurons_estimated_daily_limit"] == 9500
    assert summary["cloudflare_workers_paid_enabled"] is False
    assert "cloudflare_neurons_estimated_remaining" in summary

    # 2. Admin inspects demo switch endpoint
    res_switch_get = client.get("/api/admin/graduation-demo-switch", headers=admin_headers)
    assert res_switch_get.status_code == 200
    assert res_switch_get.json()["enabled"] is True
    assert res_switch_get.json()["persistent"] is True

    # 3. Non-admin user tries to toggle switch -> FORBIDDEN (403)
    res_forbidden = client.post(
        "/api/admin/graduation-demo-switch",
        json={"enabled": False},
        headers=headers,
    )
    assert res_forbidden.status_code == 403

    # 4. Admin toggles emergency switch to FALSE (persisted in AdminAuditLog, NOT process-local)
    res_toggle_off = client.post(
        "/api/admin/graduation-demo-switch",
        json={"enabled": False},
        headers=admin_headers,
    )
    assert res_toggle_off.status_code == 200
    assert res_toggle_off.json()["enabled"] is False
    assert res_toggle_off.json()["source"] == "ADMIN_EMERGENCY_DISABLED"
    assert settings.enable_graduation_demo is True  # env setting unchanged in memory; DB controls state!

    # Simulate second worker / restarted instance opening fresh DB session
    from tests.conftest import TestingSessionLocal
    worker2_db = TestingSessionLocal()
    try:
        worker2_quota = AIQuotaService(worker2_db)
        assert worker2_quota.is_graduation_demo_user(project["user_id"]) is False
        w2_enabled, _, w2_source = worker2_quota.get_graduation_demo_switch_status(worker2_db)
        assert w2_enabled is False
        assert w2_source == "ADMIN_EMERGENCY_DISABLED"
    finally:
        worker2_db.close()

    # 5. With demo switch OFF, demo user is immediately throttled to standard limit
    mock_cf = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])

    # 1st generation succeeds
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res1.status_code == 201

    # 2nd generation is blocked because demo switch is disabled in DB!
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res2.status_code == 429
    assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in res2.json()["detail"]

    # 6. Admin re-enables demo switch -> persisted across workers
    res_toggle_on = client.post(
        "/api/admin/graduation-demo-switch",
        json={"enabled": True},
        headers=admin_headers,
    )
    assert res_toggle_on.status_code == 200
    assert res_toggle_on.json()["enabled"] is True
    assert res_toggle_on.json()["source"] == "ADMIN_ENABLED"

    worker3_db = TestingSessionLocal()
    try:
        assert AIQuotaService(worker3_db).is_graduation_demo_user(project["user_id"]) is True
    finally:
        worker3_db.close()


# ==============================================================================
# TEST 9: Default Disabled, RBAC Compatibility & Strict Unauthorized Prevention
# ==============================================================================
def test_default_demo_disabled_rbac_and_no_privilege_escalation(client, db_session, monkeypatch):
    """
    Test 9:
    - ENABLE_GRADUATION_DEMO defaults to False.
    - RoleName contains strictly CUSTOMER & ADMIN (no DB schema enum drift for TiDB).
    - Even if user sends custom headers, payload flags, or updates UserProfile,
      normal users cannot escalate to demo quota.
    - When both user_id and email are configured, BOTH must match.
    """
    from app.core.config import Settings
    fresh_settings = Settings(jwt_secret_key="x", _env_file=None)
    assert fresh_settings.enable_graduation_demo is False
    assert fresh_settings.cloudflare_workers_paid_enabled is False
    assert [r.value for r in RoleName] == ["CUSTOMER", "ADMIN"]

    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 10)
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    # Default disabled -> even if user_id matches, demo mode MUST be OFF
    monkeypatch.setattr(settings, "enable_graduation_demo", False)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])

    # Normal user updates profile attempting privilege-like text and sends spoofing headers
    client.put(
        "/api/users/me/profile",
        json={"preferred_style": "GRADUATION_DEMO ADMIN"},
        headers=headers,
    )
    res1 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers={**headers, "X-Graduation-Demo": "true"},
    )
    assert res1.status_code == 201
    res2 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers={**headers, "X-Graduation-Demo": "true"},
    )
    assert res2.status_code == 429

    # Even with demo enabled, if user_id matches but configured email mismatches -> denied!
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])
    monkeypatch.setattr(settings, "graduation_demo_email", "different-verified-account@example.com")
    assert AIQuotaService(db_session).is_graduation_demo_user(project["user_id"]) is False


# ==============================================================================
# TEST 10: Cloudflare Neuron Budget Guard Prevents Unfunded SYSTEM_LIMIT=30
# ==============================================================================
def test_cloudflare_neuron_budget_guard_prevents_unfunded_limit_30(client, db_session, monkeypatch):
    """
    Test 10:
    - Setting CLOUDFLARE_DAILY_SYSTEM_LIMIT=30 while CLOUDFLARE_WORKERS_PAID_ENABLED=False
      must NOT authorize 30 expensive FLUX images!
    - It enforces Free Tier Neuron ceiling (9,500 Neurons => max 5 designs @ 1,800 Neurons)
      and rejects request #6 with CLOUDFLARE_PROVIDER_BUDGET_EXCEEDED.
    - Cloudflare ROOM_IMAGE_ANALYSIS logs deduct from Cloudflare system Neuron budget,
      while NOT reducing the demo user's ROOM_DESIGN_GENERATION quota.
    """
    headers, project, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider(reported_neurons=1800)
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project["user_id"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 30)  # Misconfigured high limit!
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", False)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 9500)
    monkeypatch.setattr(settings, "cloudflare_estimated_neurons_per_design", 1800)

    # Clear pre-existing cloudflare logs from fixture so exact budget accounting is tested
    db_session.query(AIUsageLog).filter(AIUsageLog.provider == "cloudflare").delete()
    # Add 2 Cloudflare Vision calls (2 * 25 = 50 neurons) -> still leaves 9,450 neurons (= 5 designs)
    for _ in range(2):
        db_session.add(
            AIUsageLog(
                user_id=project["user_id"],
                room_project_id=project["id"],
                provider="cloudflare",
                model="@cf/meta/llama-3.2-11b-vision-instruct",
                task_type="ROOM_IMAGE_ANALYSIS",
                status="SUCCESS",
                estimated_cost=25.0,
            )
        )
    db_session.commit()

    # Effective system limit capped at 5 even though CLOUDFLARE_DAILY_SYSTEM_LIMIT=30!
    assert AIQuotaService(db_session).get_effective_cloudflare_system_limit() == 5

    # Generate 5 designs -> all 5 succeed (5 * 1800 + 50 = 9,050 <= 9,500)
    for idx in range(5):
        res = client.post(
            f"/api/room-projects/{project['id']}/design-generations",
            json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers,
        )
        assert res.status_code == 201, f"Design {idx+1} failed: {res.text}"

    # 6th request MUST fail with CLOUDFLARE_PROVIDER_BUDGET_EXCEEDED (Free Tier 9,500 Neuron ceiling)
    res6 = client.post(
        f"/api/room-projects/{project['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res6.status_code == 429
    assert "CLOUDFLARE_PROVIDER_BUDGET_EXCEEDED" in res6.json()["detail"]
    assert mock_cf.calls == 5

    # Verify demo user's ROOM_DESIGN_GENERATION usage is 5 (Vision calls did NOT inflate user design count!)
    u_design_count, sys_all_count = AIQuotaService(db_session).get_daily_usage(
        project["user_id"], "cloudflare", task_type="ROOM_DESIGN_GENERATION"
    )
    assert u_design_count == 5
    assert sys_all_count == 7  # 2 vision + 5 designs both included in system accounting!


# ==============================================================================
# TEST 11: Normal Account Isolation & Honest FLUX vs COMPOSITE_FALLBACK Labeling
# ==============================================================================
def test_normal_account_isolation_and_fallback_labeling(client, db_session, monkeypatch):
    """
    Test 11:
    - Demo account activity never unlocks quota for another normal customer.
    - Genuine FLUX output sets is_ai_preview=True, api_used=True, provider='cloudflare'.
    - COMPOSITE_FALLBACK sets is_ai_preview=False, api_used=False, verification_status='COMPOSITE_FALLBACK',
      never mislabeled as FLUX diffusion generation.
    - Frontend recommendations & generation detail pages contain truthful error/fallback copy.
    """
    headers_demo, project_demo, best, lamp = setup_env(client, db_session)
    mock_cf = MockCloudflareProvider()
    app.dependency_overrides[get_image_provider] = lambda: mock_cf

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", project_demo["user_id"])
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 10)
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", True)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 30000)

    # Demo user generates 2 real FLUX images
    for _ in range(2):
        res = client.post(
            f"/api/room-projects/{project_demo['id']}/design-generations",
            json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers_demo,
        )
        assert res.status_code == 201
        body = res.json()
        assert body["provider"] == "cloudflare"
        assert body["is_ai_preview"] is True
        assert body["verification_details"]["api_used"] is True
        assert body["verification_status"] == "NEEDS_REVIEW"

    # Separate normal user registers -> must STILL obey cloudflare_daily_user_limit=1
    reg = client.post(
        "/api/auth/register",
        json={"email": "normal-isolated@example.com", "password": "Password123!", "full_name": "Normal User"},
    )
    assert reg.status_code == 201
    norm_headers = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    norm_user_id = reg.json()["user"]["id"]

    norm_proj_resp = client.post(
        "/api/room-projects",
        json={"title": "Normal Living Room", "room_type": "living_room"},
        headers=norm_headers,
    )
    assert norm_proj_resp.status_code == 201
    norm_proj = norm_proj_resp.json()
    make_valid_room_image(db_session, norm_proj)
    db_session.add(
        RoomAnalysis(
            room_project_id=norm_proj["id"],
            user_id=norm_user_id,
            image_checksum="validroomchecksum",
            status="COMPLETED",
            provider="local_fallback",
            model="deterministic-v1",
            room_type="living_room",
            confidence=Decimal("0.9"),
            dominant_colors=[],
            existing_objects=[],
        )
    )
    db_session.add(
        RoomPreference(
            room_project_id=norm_proj["id"],
            user_id=norm_user_id,
            budget_min=Decimal("100000"),
            budget_max=Decimal("50000000"),
        )
    )
    db_session.commit()

    # Normal user 1st AI request succeeds
    norm1 = client.post(
        f"/api/room-projects/{norm_proj['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "selection_mode": "MANUAL", "force": True},
        headers=norm_headers,
    )
    assert norm1.status_code == 201
    assert norm1.json()["provider"] == "cloudflare"

    # Normal user 2nd AI request in strict mode is rejected (quota=1)
    norm2 = client.post(
        f"/api/room-projects/{norm_proj['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "selection_mode": "MANUAL", "force": True},
        headers=norm_headers,
    )
    assert norm2.status_code == 429

    # Normal user 2nd request in default fallback mode produces honest COMPOSITE_FALLBACK (NOT labeled FLUX!)
    norm_fb = client.post(
        f"/api/room-projects/{norm_proj['id']}/design-generations",
        json={"product_ids": [best.id, lamp.id], "selection_mode": "MANUAL", "force": True},
        headers=norm_headers,
    )
    assert norm_fb.status_code == 201
    fb_body = norm_fb.json()
    assert fb_body["provider"] == "composite"
    assert fb_body["verification_status"] == "COMPOSITE_FALLBACK"
    assert fb_body["is_ai_preview"] is False
    assert fb_body["verification_details"]["api_used"] is False
    assert "Không phải ảnh AI Photorealistic" in fb_body["verification_details"]["source_label"]

    # Frontend truthful copy & non-FLUX fallback distinction verification
    repo_root = Path(__file__).resolve().parents[2]
    rec_tsx = (repo_root / "frontend/app/room-projects/[id]/recommendations/page.tsx").read_text(encoding="utf-8")
    gen_tsx = (repo_root / "frontend/app/room-projects/[id]/design-generations/[generationId]/page.tsx").read_text(encoding="utf-8")
    assert "Studio hiện đang điều phối hàng đợi tạo ảnh" not in rec_tsx
    assert "CLOUDFLARE_PROVIDER_BUDGET_EXCEEDED" in rec_tsx
    assert "Không phải AI FLUX" in gen_tsx


# ==============================================================================
# TEST 12: Dynamic Neuron Accounting, In-Flight Reservations, Concurrency & Fail-Closed
# ==============================================================================
def test_dynamic_neuron_accounting_concurrency_and_fail_closed(db_session, monkeypatch):
    """
    Task 2 Verification:
    - Does not assume fixed 1,800 Neurons: uses actual per-image Neurons (e.g. 975 or 1350) when recorded.
    - Accounts for RESERVED in-flight reservations toward Neuron budget.
    - Concurrent threads competing for remaining Neuron budget cannot exceed limit.
    - External Cloudflare 4006 marks usage unreliable & blocks claiming unused free tier headroom.
    - DB error during Neuron lookup fails closed (0 remaining, reservation denied).
    """
    from tests.conftest import TestingSessionLocal

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", False)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 4000)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 50)
    monkeypatch.setattr(settings, "cloudflare_estimated_neurons_per_design", 1800)

    role = db_session.query(Role).filter(Role.name == RoleName.CUSTOMER).one()
    users = []
    projects = []
    for i in range(6):
        u = User(email=f"neuron-race-{i}@example.com", full_name=f"N{i}", hashed_password="pw", role_id=role.id)
        db_session.add(u)
        db_session.flush()
        p = RoomProject(user_id=u.id, title=f"NProj {i}", room_type="bedroom")
        db_session.add(p)
        db_session.flush()
        users.append(u.id)
        projects.append(p.id)
    db_session.commit()

    # 1. Dynamic reservation & accounting (975 Neurons each, NOT fixed 1,800)
    svc = AIQuotaService(db_session)
    r1 = svc.reserve_quota(users[0], projects[0], "cloudflare", "@cf/black-forest-labs/flux-2-dev", "ROOM_DESIGN_GENERATION", estimated_neurons=975)
    assert r1 is not None and r1.total_tokens == 975
    eff, used, rem, _, reliable, _ = svc.get_cloudflare_neuron_budget_status()
    assert eff == 4000
    assert used == 975  # in-flight RESERVED reservation counted accurately!
    assert rem == 3025
    assert reliable is True

    # Finalize r1 with lower actual usage (975)
    svc.finalize_success(r1, latency_ms=200, total_tokens=975, estimated_cost=0.010725)

    # Reserve 1200 more concurrently across 5 users -> max 2 more fit (975 + 1200 + 1200 = 3375 <= 4000; 3rd = 4575 > 4000)
    def reserve_worker(idx: int) -> bool:
        wdb = TestingSessionLocal()
        try:
            res = AIQuotaService(wdb).reserve_quota(
                users[idx], projects[idx], "cloudflare", "@cf/black-forest-labs/flux-2-dev", "ROOM_DESIGN_GENERATION", estimated_neurons=1200
            )
            return res is not None
        finally:
            wdb.close()

    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(reserve_worker, range(1, 6)))
    assert sum(1 for r in results if r) == 2

    # 2. Simulate Cloudflare 4006 reported today -> fail closed, reliable=False, remaining=0
    db_session.rollback()
    db_session.add(
        AIUsageLog(
            user_id=users[0],
            room_project_id=projects[0],
            provider="cloudflare",
            model="@cf/black-forest-labs/flux-2-dev",
            task_type="ROOM_DESIGN_GENERATION",
            status="FAILED",
            error_code="CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED",
        )
    )
    db_session.commit()
    eff, used, rem, max_d, reliable, reason = AIQuotaService(db_session).get_cloudflare_neuron_budget_status()
    assert reliable is False
    assert reason == "EXTERNAL_4006_REPORTED"
    assert rem == 0 and max_d == 0
    assert AIQuotaService(db_session).reserve_quota(users[5], projects[5], "cloudflare", "@cf/black-forest-labs/flux-2-dev", "ROOM_DESIGN_GENERATION", estimated_neurons=975) is None

    # 3. DB failure during Neuron lookup -> fails safely (remaining=0, reliable=False)
    with patch.object(db_session, "query", side_effect=RuntimeError("Simulated TiDB outage")):
        eff_err, used_err, rem_err, max_err, rel_err, err_reason = AIQuotaService(db_session).get_cloudflare_neuron_budget_status()
        assert rel_err is False
        assert rem_err == 0 and max_err == 0
        assert err_reason == "USAGE_DB_UNAVAILABLE_FAIL_CLOSED"


# ==============================================================================
# TEST 13: Emergency Switch Concurrency, Atomic Resolution & DB Outage Behavior
# ==============================================================================
def test_emergency_switch_concurrency_and_db_unavailable(client, db_session, monkeypatch):
    """
    Task 3 Verification:
    - Concurrent Admin toggles execute safely under advisory lock with deterministic final state.
    - When DB is temporarily unavailable, switch reads FAIL CLOSED (False) and writes return 503.
    """
    from tests.conftest import TestingSessionLocal

    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    admin_headers = get_admin_headers(client, db_session)
    admin_user = db_session.query(User).filter(User.email == "admin_demo_test@example.com").one()

    # 1. Concurrent toggles across multiple worker DB sessions
    def toggle_worker(flag: bool) -> bool:
        wdb = TestingSessionLocal()
        try:
            adm = wdb.get(User, admin_user.id)
            enabled, _, _ = AIQuotaService.set_graduation_demo_switch_status(wdb, adm, flag)
            return enabled
        finally:
            wdb.close()

    with ThreadPoolExecutor(max_workers=6) as ex:
        list(ex.map(toggle_worker, [False, True, False, True, False, False]))

    # Resolve deterministically via latest AdminAuditLog.id
    final_enabled, _, _ = AIQuotaService.get_graduation_demo_switch_status(db_session)
    from app.models.entities import AdminAuditLog
    import json as _json
    latest_row = db_session.query(AdminAuditLog).filter(AdminAuditLog.action == "GRADUATION_DEMO_SWITCH").order_by(AdminAuditLog.id.desc()).first()
    assert latest_row is not None
    assert final_enabled is _json.loads(latest_row.metadata_json)["enabled"]

    # 2. DB temporarily unavailable during read -> Fail closed (False)
    with patch.object(db_session, "query", side_effect=RuntimeError("TiDB read timeout")):
        read_enabled, _, read_reason = AIQuotaService.get_graduation_demo_switch_status(db_session)
        assert read_enabled is False
        assert read_reason == "DB_ERROR_FAIL_CLOSED"
        assert AIQuotaService(db_session).is_graduation_demo_user(admin_user.id) is False

    # 3. DB temporarily unavailable during Admin POST toggle -> returns 503 DATABASE_UNAVAILABLE
    with patch.object(db_session, "commit", side_effect=RuntimeError("TiDB write timeout")):
        with pytest.raises(HTTPException) as exc_info:
            AIQuotaService.set_graduation_demo_switch_status(db_session, admin_user, False)
        assert exc_info.value.status_code == 503
        assert "DATABASE_UNAVAILABLE" in exc_info.value.detail


def test_cloudflare_provider_dynamic_neuron_estimation(tmp_path):
    """
    Verify CloudflareImageProvider computes dynamic Neurons by resolution/inputs
    (not a hardcoded 1,800) and honors actual result.usage.neurons when returned.
    """
    from app.ai.image.cloudflare_provider import CloudflareImageProvider

    provider = CloudflareImageProvider(
        account_id="acc",
        api_token="tok",
        model_name="@cf/black-forest-labs/flux-2-dev",
    )
    # 1024x1024 (4 tiles) + 4 inputs (room + 3 refs) @ 8 steps => 1,800 Neurons
    assert provider._estimate_flux_neurons(steps=8, input_tiles=4, target_w=1024, target_h=1024) == 1800
    # 1024x512 (2 tiles) + 2 inputs (room + 1 ref) @ 8 steps => 900 Neurons
    assert provider._estimate_flux_neurons(steps=8, input_tiles=2, target_w=1024, target_h=512) == 900
    # Room-image helper uses actual aspect ratio and ref count
    wide_room = tmp_path / "wide.png"
    Image.new("RGB", (800, 400), (220, 220, 220)).save(wide_room, format="PNG")
    assert AIQuotaService.estimate_cloudflare_design_neurons(wide_room, reference_count=1) == 900
    square_room = tmp_path / "square.png"
    Image.new("RGB", (512, 512), (220, 220, 220)).save(square_room, format="PNG")
    assert AIQuotaService.estimate_cloudflare_design_neurons(square_room, reference_count=3) == 1800


