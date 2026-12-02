"""Graduation Defense Access Control (DEFENSE_ONLY / PUBLIC_TRIAL / DISABLED) & Defense Workflow Tests.

Covers Tasks 6 & 7:
- Persistent DB-backed access policy modes (DEFENSE_ONLY, PUBLIC_TRIAL, DISABLED)
- Strict HTTP 403 AI_GENERATION_DEFENSE_RESTRICTED for non-presenter accounts
- No spoofing via headers, payloads, profile text, or non-presenter Admin roles
- PUBLIC_TRIAL strict per-user daily quota (e.g., 1/day) + global Neuron ceiling
- DISABLED blocking new cloud jobs without corrupting COMPLETED or GENERATING rows
- Admin-only switching + audit trail + persistence across fresh DB sessions + DB fail-closed
- Multi-room presenter defense workflow (Room A/B/C, A1 -> replace -> A2, B1, C1, relogin history check)
- Preservation of catalog, cart/COD checkout, and admin endpoints during DEFENSE_ONLY
"""

from concurrent.futures import ThreadPoolExecutor
import io
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest

from app.ai.image.base import GeneratedImage, ImageGenerationUsage, ImageProvider
from app.ai.image.factory import get_image_provider
from app.ai.vision.base import VisionAnalysis, VisionUsage
from app.ai.vision.factory import get_vision_provider
from app.core.config import settings
from app.core.security import get_password_hash
from app.main import app
from app.models.entities import (
    AdminAuditLog,
    Cart,
    Category,
    Color,
    Material,
    Product,
    ProductImage,
    ProductStatus,
    Role,
    RoleName,
    RoomDesignGeneration,
    RoomProject,
    RoomType,
    Style,
    User,
    UserProfile,
)
from app.schemas.room_project import RoomAnalysisResult
from app.services.ai_quota_service import AIQuotaService
from app.services.storage_service import ProductImageStorageService, RoomImageStorageService
from conftest import TestingSessionLocal


def make_png_bytes(size=(360, 270), color=(230, 225, 215)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([20, 20, size[0] - 20, size[1] - 20], outline=(140, 120, 100), width=4)
    img.save(buf, format="PNG")
    return buf.getvalue()


class MockVisionProvider:
    provider_name = "gemini"
    model_name = "gemini-2.5-flash"

    def analyze_room(self, image_path: Path, content_type: str) -> VisionAnalysis:
        result = RoomAnalysisResult(
            room_type="living-room",
            dominant_colors=[{"name": "Cream", "hex": "#F3EFE8", "percentage": 75}],
            existing_objects=[{"name": "window", "confidence": 0.95}],
            empty_areas=[{"location": "center", "description": "open floor"}],
            lighting={"type": "natural", "level": "high"},
            design_characteristics=["modern", "minimal"],
            layout_summary="Bright natural daylight room.",
            confidence=0.93,
        )
        return VisionAnalysis(
            result=result,
            raw_response=result.model_dump(),
            usage=VisionUsage(input_tokens=100, output_tokens=50, total_tokens=150, estimated_cost=0.0001),
        )


class MockFluxProvider(ImageProvider):
    provider_name = "cloudflare"
    model_name = "@cf/black-forest-labs/flux-2-dev"
    MAX_INPUT_IMAGES = 4

    def __init__(self, neurons: int = 1600):
        self.neurons = neurons
        self.calls: list[dict] = []

    def generate_design(self, source_image_path: Path, prompt: str, reference_image_paths=None) -> GeneratedImage:
        self.calls.append(
            {
                "source": Path(source_image_path),
                "source_bytes": Path(source_image_path).read_bytes() if Path(source_image_path).is_file() else b"",
                "prompt": prompt,
                "refs": [Path(p) for p in (reference_image_paths or [])],
            }
        )
        return GeneratedImage(
            data=make_png_bytes((768, 576), (205, 195, 185)),
            content_type="image/jpeg",
            usage=ImageGenerationUsage(total_tokens=self.neurons, estimated_cost=round(self.neurons * 0.000011, 6)),
        )


def register_user(client, email: str, full_name: str = "User"):
    res = client.post("/api/auth/register", json={"email": email, "password": "Password123!", "full_name": full_name})
    assert res.status_code == 201, res.text
    body = res.json()
    return {"Authorization": f"Bearer {body['access_token']}"}, body["user"]


def login_user(client, email: str):
    res = client.post("/api/auth/login", json={"email": email, "password": "Password123!"})
    assert res.status_code == 200, res.text
    return {"Authorization": f"Bearer {res.json()['access_token']}"}


def make_admin(client, db_session, email: str = "defense-admin@example.com"):
    role = db_session.query(Role).filter(Role.name == RoleName.ADMIN).first()
    if not role:
        role = Role(name=RoleName.ADMIN, description="Admin")
        db_session.add(role)
        db_session.commit()
    user = User(email=email, full_name="Defense Admin", hashed_password=get_password_hash("Password123!"), role_id=role.id, is_active=True)
    db_session.add(user)
    db_session.flush()
    db_session.add_all([UserProfile(user_id=user.id), Cart(user_id=user.id)])
    db_session.commit()
    return login_user(client, email), user


def seed_catalog(db_session):
    cats = {
        k: Category(name=k.title(), slug=k)
        for k in ["sofa", "table", "lighting", "bedding", "storage", "desk", "chair"]
    }
    styles = {
        k: Style(name=k.title(), slug=k)
        for k in ["modern", "japandi", "luxury", "scandinavian"]
    }
    rts = {
        k: RoomType(name=k.replace("-", " ").title(), slug=k)
        for k in ["living-room", "bedroom", "study-room"]
    }
    col = Color(name="Warm Beige", slug="warm-beige")
    mat = Material(name="Oak Wood", slug="oak-wood")
    db_session.add_all([*cats.values(), *styles.values(), *rts.values(), col, mat])
    db_session.flush()

    storage = ProductImageStorageService()
    prods = {}

    def add_p(key, name, cat_key, rt_key, price, color_rgb):
        p = Product(
            category_id=cats[cat_key].id,
            name=name,
            slug=f"def-{key}",
            description=f"{name} real catalog item",
            price=Decimal(str(price)),
            stock_quantity=10,
            status=ProductStatus.ACTIVE,
            is_active=True,
        )
        p.styles = list(styles.values())
        p.colors = [col]
        p.materials = [mat]
        p.room_types = [rts[rt_key]]
        db_session.add(p)
        db_session.flush()
        fname = f"def_{key}.png"
        dest = storage.storage_root / fname
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(make_png_bytes((160, 160), color_rgb))
        db_session.add(ProductImage(product_id=p.id, image_url=f"/storage/products/{fname}", is_primary=True, sort_order=0))
        prods[key] = p

    add_p("sofa_a", "Sofa A Japandi", "sofa", "living-room", 9500000, (220, 210, 195))
    add_p("sofa_b", "Sofa B Modular", "sofa", "living-room", 12500000, (190, 185, 175))
    add_p("table_a", "Table A Oak", "table", "living-room", 3200000, (170, 130, 90))
    add_p("lamp_a", "Lamp A Brass", "lighting", "living-room", 1900000, (205, 175, 95))
    add_p("bed_a", "Bed A Platform", "bedding", "bedroom", 14000000, (185, 160, 130))
    add_p("wardrobe_a", "Wardrobe A White", "storage", "bedroom", 7500000, (240, 240, 238))
    add_p("desk_a", "Desk A Minimal", "desk", "study-room", 4800000, (160, 130, 100))
    add_p("chair_a", "Chair A Ergo", "chair", "study-room", 2900000, (60, 65, 70))
    db_session.commit()
    return {"products": prods, "styles": styles}


def prepare_room(client, headers, title: str, room_type: str, style_id: int, room_color=(235, 230, 220)):
    p = client.post("/api/room-projects", json={"title": title, "room_type": room_type}, headers=headers)
    assert p.status_code == 201, p.text
    proj = p.json()
    img_bytes = make_png_bytes((480, 360), room_color)
    up = client.post(
        f"/api/room-projects/{proj['id']}/image",
        files={"file": (f"{room_type}.png", img_bytes, "image/png")},
        headers=headers,
    )
    assert up.status_code == 200, up.text
    an = client.post(f"/api/room-projects/{proj['id']}/analyze", headers=headers)
    assert an.status_code == 200, an.text
    pref = client.put(
        f"/api/room-projects/{proj['id']}/preferences",
        json={"style_ids": [style_id], "budget_max": 45000000},
        headers=headers,
    )
    assert pref.status_code == 200, pref.text
    return proj, img_bytes


def test_defense_only_access_control_and_workflow(client, db_session, monkeypatch):
    """
    Covers Task 6 (Room A/B/C workflow + product replacement + logout/login history persistence)
    and Task 7 cases 1, 2, 3, 7, 8, 12, 14, 15, 16.
    """
    catalog = seed_catalog(db_session)
    prods = catalog["products"]
    styles = catalog["styles"]

    presenter_headers, presenter = register_user(client, "presenter@defense.edu", "Presenter")
    normal_headers, normal_user = register_user(client, "attendee@defense.edu", "Attendee")
    admin_headers, admin_user = make_admin(client, db_session, "admin@defense.edu")

    flux = MockFluxProvider(neurons=1600)
    app.dependency_overrides[get_vision_provider] = lambda: MockVisionProvider()
    app.dependency_overrides[get_image_provider] = lambda: flux

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "ai_generation_access_mode", "DEFENSE_ONLY")
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", presenter["id"])
    monkeypatch.setattr(settings, "graduation_demo_email", presenter["email"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", True)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 40000)

    try:
        # Prepare Room A, Room B, Room C for Presenter + 1 room with pre-existing completed design for Normal User
        room_a, bytes_a = prepare_room(client, presenter_headers, "Room A Living", "living-room", styles["japandi"].id, (245, 240, 232))
        room_b, bytes_b = prepare_room(client, presenter_headers, "Room B Bedroom", "bedroom", styles["scandinavian"].id, (225, 232, 242))
        room_c, bytes_c = prepare_room(client, presenter_headers, "Room C Study", "study-room", styles["modern"].id, (232, 242, 230))
        norm_room, _ = prepare_room(client, normal_headers, "Attendee Room", "living-room", styles["modern"].id, (215, 215, 215))

        existing_norm_gen = RoomDesignGeneration(
            room_project_id=norm_room["id"],
            user_id=normal_user["id"],
            status="COMPLETED",
            provider="cloudflare",
            model="@cf/black-forest-labs/flux-2-dev",
            prompt_version="v1",
            source_image_path=db_session.get(RoomProject, norm_room["id"]).room_image_path,
            generated_image_url="/storage/generated-room-designs/existing-norm.jpg",
            prompt="historic design",
        )
        # Also create an existing in-flight active job on another room to confirm mode transitions don't cancel existing jobs (Test 14)
        active_job = RoomDesignGeneration(
            room_project_id=room_c["id"],
            user_id=presenter["id"],
            status="PROCESSING_KEEP_ALIVE_TEST",
            provider="cloudflare",
            model="@cf/black-forest-labs/flux-2-dev",
            prompt_version="v1",
            source_image_path=db_session.get(RoomProject, room_c["id"]).room_image_path,
            prompt="active pre-existing job",
        )
        db_session.add_all([existing_norm_gen, active_job])
        db_session.commit()

        # TEST 1 & Task 6: Presenter generates A1, replaces Sofa A -> Sofa B -> A2, B1, C1 under DEFENSE_ONLY
        a1 = client.post(
            f"/api/room-projects/{room_a['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id, prods["table_a"].id, prods["lamp_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=presenter_headers,
        )
        assert a1.status_code == 201, a1.text
        a1_id = a1.json()["id"]

        a2 = client.post(
            f"/api/room-projects/{room_a['id']}/design-generations",
            json={"product_ids": [prods["sofa_b"].id, prods["table_a"].id, prods["lamp_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=presenter_headers,
        )
        assert a2.status_code == 201, a2.text
        a2_id = a2.json()["id"]
        assert a2_id != a1_id

        b1 = client.post(
            f"/api/room-projects/{room_b['id']}/design-generations",
            json={"product_ids": [prods["bed_a"].id, prods["wardrobe_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=presenter_headers,
        )
        assert b1.status_code == 201, b1.text

        c1 = client.post(
            f"/api/room-projects/{room_c['id']}/design-generations",
            json={"product_ids": [prods["desk_a"].id, prods["chair_a"].id, prods["lamp_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=presenter_headers,
        )
        assert c1.status_code == 201, c1.text

        assert len(flux.calls) == 4
        assert flux.calls[0]["source_bytes"] == bytes_a
        assert flux.calls[1]["source_bytes"] == bytes_a  # Replacement still uses Room A original photo
        assert flux.calls[2]["source_bytes"] == bytes_b
        assert flux.calls[3]["source_bytes"] == bytes_c

        # TEST 2 & Anti-Spoofing: Normal user + non-presenter Admin receive 403 AI_GENERATION_DEFENSE_RESTRICTED (never reaching FLUX)
        client.put("/api/users/me/profile", json={"preferred_style": "GRADUATION_DEMO PRESENTER"}, headers=normal_headers)
        blocked_norm = client.post(
            f"/api/room-projects/{norm_room['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers={**normal_headers, "X-Presenter-Override": "true"},
        )
        assert blocked_norm.status_code == 403
        assert "AI_GENERATION_DEFENSE_RESTRICTED" in blocked_norm.json()["detail"]

        # Even an Admin account whose email/id != presenter cannot consume presenter generation slot in DEFENSE_ONLY
        admin_room, _ = prepare_room(client, admin_headers, "Admin Room", "living-room", styles["modern"].id)
        blocked_admin = client.post(
            f"/api/room-projects/{admin_room['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=admin_headers,
        )
        assert blocked_admin.status_code == 403
        assert len(flux.calls) == 4

        # TEST 3 & TEST 15: Normal user can still browse catalog, create rooms, read own completed design; blocked from presenter's room (404)
        assert client.get("/api/products", headers=normal_headers).status_code == 200
        assert client.get(f"/api/room-projects/{norm_room['id']}/design-generations", headers=normal_headers).json()["total"] == 1
        assert client.get(f"/api/room-projects/{norm_room['id']}/design-generations/{existing_norm_gen.id}", headers=normal_headers).status_code == 200
        assert client.get(f"/api/room-projects/{room_a['id']}", headers=normal_headers).status_code == 404

        # TEST 16: COD checkout & cart remain functional during DEFENSE_ONLY
        assert client.post("/api/cart/items", json={"product_id": prods["sofa_b"].id, "quantity": 1}, headers=normal_headers).status_code == 201
        order = client.post(
            "/api/orders",
            json={
                "recipient_name": "Nguyen Van B",
                "recipient_phone": "0901234567",
                "province": "TP. Hồ Chí Minh",
                "ward": "Phường Bến Nghé",
                "street_address": "123 Lê Lợi",
                "payment_method": "COD",
            },
            headers=normal_headers,
        )
        assert order.status_code == 201

        # TEST 8: Non-admin cannot access or switch /api/admin/ai-access-mode
        assert client.get("/api/admin/ai-access-mode", headers=normal_headers).status_code == 403
        assert client.post("/api/admin/ai-access-mode", json={"mode": "PUBLIC_TRIAL"}, headers=normal_headers).status_code == 403
        assert client.post("/api/admin/ai-access-mode", json={"mode": "PUBLIC_TRIAL"}, headers=presenter_headers).status_code == 403

        # Re-login Presenter & confirm all 4 designs across 3 rooms survived intact
        relogin_headers = login_user(client, "presenter@defense.edu")
        hist_a = client.get(f"/api/room-projects/{room_a['id']}/design-generations", headers=relogin_headers).json()
        assert hist_a["total"] == 2
        assert {item["id"] for item in hist_a["items"]} == {a1_id, a2_id}
        by_id_a = {item["id"]: item for item in hist_a["items"]}
        assert [p["id"] for p in by_id_a[a1_id]["products"]] == [prods["sofa_a"].id, prods["table_a"].id, prods["lamp_a"].id]
        assert [p["id"] for p in by_id_a[a2_id]["products"]] == [prods["sofa_b"].id, prods["table_a"].id, prods["lamp_a"].id]
        assert client.get(f"/api/room-projects/{room_b['id']}/design-generations", headers=relogin_headers).json()["total"] == 1
        assert len([g for g in client.get(f"/api/room-projects/{room_c['id']}/design-generations", headers=relogin_headers).json()["items"] if g["status"] == "COMPLETED"]) == 1

        # Confirm pre-existing job was NOT canceled across DEFENSE_ONLY operations
        db_session.rollback()
        assert db_session.get(RoomDesignGeneration, active_job.id).status == "PROCESSING_KEEP_ALIVE_TEST"
    finally:
        app.dependency_overrides.pop(get_vision_provider, None)
        app.dependency_overrides.pop(get_image_provider, None)


def test_public_trial_disabled_persistence_and_budget_safety(client, db_session, monkeypatch):
    """
    Covers Task 7 cases 4, 5, 6, 7, 9, 10, 11, 12, 13:
    - Admin switch PUBLIC_TRIAL -> normal user 1/day quota enforced
    - DISABLED blocks all new jobs including presenter while preserving historical designs
    - Persistence across fresh DB session/instance + Admin audit metadata
    - DB outage -> fail-closed DISABLED
    - Presenter & concurrent threads stopped cleanly by Cloudflare Neuron budget
    """
    catalog = seed_catalog(db_session)
    prods = catalog["products"]
    styles = catalog["styles"]

    presenter_headers, presenter = register_user(client, "presenter2@defense.edu", "Presenter 2")
    normal_headers, _ = register_user(client, "publicuser@defense.edu", "Public User")
    admin_headers, admin_user = make_admin(client, db_session, "switchadmin@defense.edu")

    flux = MockFluxProvider(neurons=1800)
    app.dependency_overrides[get_vision_provider] = lambda: MockVisionProvider()
    app.dependency_overrides[get_image_provider] = lambda: flux

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "ai_generation_access_mode", "DEFENSE_ONLY")
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", presenter["id"])
    monkeypatch.setattr(settings, "graduation_demo_email", presenter["email"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 5)
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", False)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 5400)  # Exactly 3 x 1800

    try:
        p_room, _ = prepare_room(client, presenter_headers, "Presenter Room", "living-room", styles["modern"].id)
        u_room, _ = prepare_room(client, normal_headers, "Public Room", "living-room", styles["modern"].id)

        # TEST 7 & 10: Admin explicitly switches DEFENSE_ONLY -> PUBLIC_TRIAL (persisted across worker DB sessions)
        sw = client.post("/api/admin/ai-access-mode", json={"mode": "PUBLIC_TRIAL"}, headers=admin_headers)
        assert sw.status_code == 200, sw.text
        sw_body = sw.json()
        assert sw_body["mode"] == "PUBLIC_TRIAL"
        assert sw_body["source"] == "ADMIN_POLICY_PUBLIC_TRIAL"
        assert sw_body["updated_by_email"] == admin_user.email
        assert sw_body["updated_at"] is not None

        # Multi-instance / restart check: clear settings fallback to DISABLED and verify DB policy still wins on a fresh session
        monkeypatch.setattr(settings, "ai_generation_access_mode", "DISABLED")
        worker_db = TestingSessionLocal()
        try:
            info = AIQuotaService.get_ai_generation_access_mode_info(worker_db)
            assert info["mode"] == "PUBLIC_TRIAL"
            assert info["updated_by_email"] == admin_user.email
        finally:
            worker_db.close()

        # TEST 4 & 5: Under PUBLIC_TRIAL, normal user generates 1st image -> 201, blocked on 2nd -> 429 (quota 1/day)
        u_gen1 = client.post(
            f"/api/room-projects/{u_room['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=normal_headers,
        )
        assert u_gen1.status_code == 201, u_gen1.text
        u_gen2 = client.post(
            f"/api/room-projects/{u_room['id']}/design-generations",
            json={"product_ids": [prods["table_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=normal_headers,
        )
        assert u_gen2.status_code == 429
        assert "CLOUDFLARE_IMAGE_QUOTA_ERROR" in u_gen2.json()["detail"]

        # TEST 11: DB outage during policy lookup fails closed -> DISABLED
        with patch.object(db_session, "query", side_effect=RuntimeError("TiDB offline")):
            fail_info = AIQuotaService.get_ai_generation_access_mode_info(db_session)
            assert fail_info["mode"] == "DISABLED"
            assert fail_info["source"] == "DB_ERROR_FAIL_CLOSED"

        # TEST 6: Admin sets DISABLED -> blocks presenter too (503 AI_GENERATION_DISABLED), existing designs remain readable
        dis = client.post("/api/admin/ai-access-mode", json={"mode": "DISABLED"}, headers=admin_headers)
        assert dis.status_code == 200
        assert dis.json()["mode"] == "DISABLED"

        blocked_pres = client.post(
            f"/api/room-projects/{p_room['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=presenter_headers,
        )
        assert blocked_pres.status_code == 503
        assert "AI_GENERATION_DISABLED" in blocked_pres.json()["detail"]
        assert client.get(f"/api/room-projects/{u_room['id']}/design-generations/{u_gen1.json()['id']}", headers=normal_headers).status_code == 200

        # Admin restores DEFENSE_ONLY -> Presenter respects global Neuron budget (1 used = 1800; remaining 3600 = 2 slots)
        res_def = client.post("/api/admin/ai-access-mode", json={"mode": "DEFENSE_ONLY"}, headers=admin_headers)
        assert res_def.status_code == 200 and res_def.json()["mode"] == "DEFENSE_ONLY"

        # TEST 12 & 13: Concurrent Neuron reservations cannot exceed 5400 total budget
        def try_reserve():
            sess = TestingSessionLocal()
            try:
                return AIQuotaService(sess).reserve_quota(
                    user_id=presenter["id"],
                    project_id=p_room["id"],
                    provider="cloudflare",
                    model="@cf/black-forest-labs/flux-2-dev",
                    task_type="ROOM_DESIGN_GENERATION",
                    estimated_neurons=1800,
                )
            finally:
                sess.close()

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(try_reserve) for _ in range(4)]
            res_list = [f.result() for f in futures]
        granted = [r for r in res_list if r is not None]
        assert len(granted) == 2  # 1800 (u_gen1) + 2*1800 (presenter) == 5400 budget ceiling!
    finally:
        app.dependency_overrides.pop(get_vision_provider, None)
        app.dependency_overrides.pop(get_image_provider, None)


def test_production_initial_mode_defaults_to_defense_only_and_fails_closed_without_presenter(client, db_session, monkeypatch):
    """Pre-Flight #7 & Release Policy: Production starts in DEFENSE_ONLY with no DB entry and blocks all when presenter unconfigured."""
    catalog = seed_catalog(db_session)
    prods = catalog["products"]
    styles = catalog["styles"]

    user_headers, _ = register_user(client, "prodcheck@example.com", "Prod Check")
    app.dependency_overrides[get_vision_provider] = lambda: MockVisionProvider()
    app.dependency_overrides[get_image_provider] = lambda: MockFluxProvider()

    monkeypatch.setattr(settings, "app_env", "production")
    monkeypatch.setattr(settings, "ai_generation_access_mode", None)
    monkeypatch.setattr(settings, "graduation_demo_user_id", None)
    monkeypatch.setattr(settings, "graduation_demo_email", None)
    monkeypatch.setattr(settings, "enable_graduation_demo", False)

    try:
        room, _ = prepare_room(client, user_headers, "Prod Check Room", "living-room", styles["modern"].id)
        info = AIQuotaService.get_ai_generation_access_mode_info(db_session)
        assert info["mode"] == "DEFENSE_ONLY"
        assert info["source"] == "PRODUCTION_SAFE_DEFAULT"

        res = client.post(
            f"/api/room-projects/{room['id']}/design-generations",
            json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=user_headers,
        )
        assert res.status_code == 403
        assert "AI_GENERATION_DEFENSE_RESTRICTED" in res.json()["detail"]
    finally:
        app.dependency_overrides.pop(get_vision_provider, None)
        app.dependency_overrides.pop(get_image_provider, None)
