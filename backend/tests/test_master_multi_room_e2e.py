"""Master End-to-End Multi-Room, Multi-Product & Error-Matrix Verification Suite.

Covers Sections 4, 5, 6, 9, 10, 11 (Tests 01-25 + 7 generations across 3 rooms), and 13
strictly in an isolated SQLite/test environment with mocked external AI providers and Cloudinary.
"""

import io
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw
import pytest

from app.ai.image.base import GeneratedImage, ImageGenerationUsage, ImageProvider, ImageProviderError
from app.ai.image.factory import get_image_provider
from app.ai.vision.base import VisionAnalysis, VisionUsage
from app.ai.vision.factory import get_vision_provider
from app.core.config import settings
from app.main import app
from app.models.entities import (
    AIUsageLog,
    Category,
    Color,
    Material,
    Product,
    ProductImage,
    ProductStatus,
    RoomDesignGeneration,
    RoomProject,
    RoomType,
    Style,
)
from app.schemas.room_project import RoomAnalysisResult
from app.services.ai_quota_service import AIQuotaService
from app.services.storage_service import ProductImageStorageService, RoomImageStorageService


def make_image_bytes(fmt: str = "PNG", size=(480, 360), color=(235, 230, 220), accent=(180, 140, 100)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", size, color=color)
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, size[0] - 40, size[1] - 40], outline=accent, width=6)
    img.save(buf, format=fmt)
    return buf.getvalue()


class TrackingVisionProvider:
    provider_name = "gemini"
    model_name = "gemini-2.5-flash"

    def __init__(self):
        self.calls = 0

    def analyze_room(self, image_path: Path, content_type: str) -> VisionAnalysis:
        self.calls += 1
        result = RoomAnalysisResult(
            room_type="living-room",
            dominant_colors=[{"name": "Cream", "hex": "#F3EFE8", "percentage": 75}],
            existing_objects=[{"name": "window", "confidence": 0.96}],
            empty_areas=[{"location": "central open floor", "description": "suitable for sofa and table"}],
            lighting={"type": "natural daylight", "direction": "right window", "level": "high"},
            design_characteristics=["modern", "japandi"],
            layout_summary="Spacious room with right-side window daylight.",
            confidence=0.94,
        )
        return VisionAnalysis(
            result=result,
            raw_response=result.model_dump(),
            usage=VisionUsage(input_tokens=120, output_tokens=60, total_tokens=180, estimated_cost=0.0001),
        )


class TrackingCloudflareImageProvider(ImageProvider):
    provider_name = "cloudflare"
    model_name = "@cf/black-forest-labs/flux-2-dev"
    MAX_INPUT_IMAGES = 4

    def __init__(self, fail_mode: str | None = None):
        self.fail_mode = fail_mode
        self.history: list[dict] = []

    def generate_design(self, source_image_path: Path, prompt: str, reference_image_paths=None) -> GeneratedImage:
        refs = list(reference_image_paths or [])
        self.history.append(
            {
                "source_image_path": Path(source_image_path),
                "source_bytes": Path(source_image_path).read_bytes() if Path(source_image_path).is_file() else b"",
                "prompt": prompt,
                "reference_image_paths": [Path(p) for p in refs],
            }
        )
        if self.fail_mode == "429_quota":
            raise ImageProviderError("CLOUDFLARE_IMAGE_QUOTA_ERROR", "Quota exhausted", transient=False)
        if self.fail_mode == "4006":
            raise ImageProviderError("CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED", "4006 Daily 10k neurons exceeded", transient=False)
        if self.fail_mode == "500":
            raise ImageProviderError("CLOUDFLARE_IMAGE_SERVER_ERROR", "HTTP 500 internal provider failure", transient=False)
        if self.fail_mode == "timeout":
            raise ImageProviderError("CLOUDFLARE_IMAGE_REQUEST_FAILED", "Gateway timeout after 60s", transient=True)

        return GeneratedImage(
            data=make_image_bytes("JPEG", (1024, 768), (215, 205, 195)),
            content_type="image/jpeg",
            usage=ImageGenerationUsage(total_tokens=1650, estimated_cost=round(1650 * 0.000011, 6)),
        )


def register_and_login(client, email: str, password: str = "Password123!", full_name: str = "Demo Examiner"):
    reg = client.post("/api/auth/register", json={"email": email, "password": password, "full_name": full_name})
    assert reg.status_code == 201, reg.text
    data = reg.json()
    return {"Authorization": f"Bearer {data['access_token']}"}, data["user"], password


def seed_multi_room_catalog(db_session):
    """Create rich real-style catalog for Living Room, Bedroom, and Study Room."""
    cat_sofa = Category(name="Sofa", slug="sofa")
    cat_table = Category(name="Table", slug="table")
    cat_lighting = Category(name="Lighting", slug="lighting")
    cat_bed = Category(name="Bedding", slug="bedding")
    cat_storage = Category(name="Storage", slug="storage")
    cat_desk = Category(name="Desk", slug="desk")
    cat_chair = Category(name="Chair", slug="chair")
    db_session.add_all([cat_sofa, cat_table, cat_lighting, cat_bed, cat_storage, cat_desk, cat_chair])

    st_modern = Style(name="Modern", slug="modern")
    st_japandi = Style(name="Japandi", slug="japandi")
    st_luxury = Style(name="Luxury", slug="luxury")
    st_scandi = Style(name="Scandinavian", slug="scandinavian")
    db_session.add_all([st_modern, st_japandi, st_luxury, st_scandi])

    col_cream = Color(name="Cream", slug="cream")
    col_oak = Color(name="Oak", slug="oak")
    col_gold = Color(name="Gold", slug="gold")
    db_session.add_all([col_cream, col_oak, col_gold])

    mat_fabric = Material(name="Fabric", slug="fabric")
    mat_wood = Material(name="Wood", slug="wood")
    mat_brass = Material(name="Brass", slug="brass")
    db_session.add_all([mat_fabric, mat_wood, mat_brass])

    rt_living = RoomType(name="Living Room", slug="living-room")
    rt_bedroom = RoomType(name="Bedroom", slug="bedroom")
    rt_study = RoomType(name="Study Room", slug="study-room")
    db_session.add_all([rt_living, rt_bedroom, rt_study])
    db_session.commit()

    prod_storage = ProductImageStorageService()

    def make_product(name, slug, cat, price, styles, room_types, dims=(210, 82, 95), active=True, stock=10, color_rgb=(170, 140, 110)):
        p = Product(
            name=name,
            slug=slug,
            category_id=cat.id,
            price=Decimal(str(price)),
            width=Decimal(str(dims[0])),
            height=Decimal(str(dims[1])),
            depth=Decimal(str(dims[2])),
            stock_quantity=stock,
            is_active=active,
            status=ProductStatus.ACTIVE if active else ProductStatus.INACTIVE,
            styles=styles,
            colors=[col_cream],
            materials=[mat_wood, mat_fabric],
            room_types=room_types,
        )
        db_session.add(p)
        db_session.commit()
        db_session.refresh(p)

        fname = f"e2e_{slug}.png"
        fpath = prod_storage.storage_root / fname
        fpath.parent.mkdir(parents=True, exist_ok=True)
        # Isolated white background product cutout
        img = Image.new("RGB", (240, 240), (255, 255, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([50, 50, 190, 190], fill=color_rgb)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        fpath.write_bytes(buf.getvalue())

        db_session.add(ProductImage(product_id=p.id, image_url=f"/storage/products/{fname}", is_primary=True, sort_order=0))
        db_session.commit()
        db_session.refresh(p)
        return p

    items = {
        "sofa_a": make_product("Sofa A Boucle", "sofa-a-boucle", cat_sofa, 12000000, [st_japandi, st_modern], [rt_living], (220, 75, 95), color_rgb=(210, 200, 185)),
        "sofa_b": make_product("Sofa B Modular", "sofa-b-modular", cat_sofa, 15000000, [st_modern, st_luxury], [rt_living], (240, 78, 100), color_rgb=(120, 130, 140)),
        "table_a": make_product("Coffee Table A Oak", "coffee-table-a-oak", cat_table, 4500000, [st_japandi, st_modern], [rt_living], (120, 42, 65), color_rgb=(180, 130, 80)),
        "lamp_a": make_product("Floor Lamp A Brass", "floor-lamp-a-brass", cat_lighting, 2800000, [st_modern, st_luxury], [rt_living, rt_bedroom], (35, 165, 35), color_rgb=(200, 165, 65)),
        "bed_a": make_product("Bed A Linen", "bed-a-linen", cat_bed, 16000000, [st_scandi, st_japandi], [rt_bedroom], (200, 105, 180), color_rgb=(140, 155, 135)),
        "wardrobe_a": make_product("Wardrobe A Minimal", "wardrobe-a-minimal", cat_storage, 14000000, [st_scandi, st_modern], [rt_bedroom], (160, 210, 60), color_rgb=(220, 220, 215)),
        "desk_a": make_product("Desk A Oak", "desk-a-oak", cat_desk, 6500000, [st_modern, st_scandi], [rt_study], (140, 75, 70), color_rgb=(175, 125, 75)),
        "chair_a": make_product("Chair A Ergonomic", "chair-a-ergo", cat_chair, 3900000, [st_modern], [rt_study], (62, 95, 60), color_rgb=(65, 70, 75)),
        "inactive_item": make_product("Archived Chair", "archived-chair", cat_chair, 1000000, [st_modern], [rt_living], active=False),
        "out_of_stock": make_product("Sold Out Lamp", "sold-out-lamp", cat_lighting, 1000000, [st_modern], [rt_living], stock=0),
    }
    return {
        "styles": {"modern": st_modern, "japandi": st_japandi, "luxury": st_luxury, "scandi": st_scandi},
        "colors": {"cream": col_cream, "oak": col_oak, "gold": col_gold},
        "materials": {"fabric": mat_fabric, "wood": mat_wood, "brass": mat_brass},
        "categories": {"sofa": cat_sofa, "table": cat_table, "lighting": cat_lighting, "bed": cat_bed, "storage": cat_storage, "desk": cat_desk, "chair": cat_chair},
        "products": items,
    }


def _create_and_prepare_room(client, headers, title: str, room_type: str, style_id: int, img_color: tuple, budget_max: int):
    # Create project
    p_res = client.post("/api/room-projects", json={"title": title, "room_type": room_type}, headers=headers)
    assert p_res.status_code == 201, p_res.text
    proj = p_res.json()

    # Upload distinct original room image
    img_bytes = make_image_bytes("PNG", (640, 480), color=img_color)
    up_res = client.post(
        f"/api/room-projects/{proj['id']}/image",
        files={"file": (f"{room_type}.png", img_bytes, "image/png")},
        headers=headers,
    )
    assert up_res.status_code == 200, up_res.text
    proj_after_upload = up_res.json()

    # Analyze room
    an_res = client.post(f"/api/room-projects/{proj['id']}/analyze", headers=headers)
    assert an_res.status_code == 200, an_res.text

    # Save preferences
    pref_res = client.put(
        f"/api/room-projects/{proj['id']}/preferences",
        json={
            "style_ids": [style_id],
            "budget_min": 1000000,
            "budget_max": budget_max,
            "currency": "VND",
            "purpose": f"Decor for {title}",
            "notes": f"Style target for {title}",
        },
        headers=headers,
    )
    assert pref_res.status_code == 200, pref_res.text
    return proj_after_upload, img_bytes


def test_master_multi_room_multi_product_and_7_generations_e2e(client, db_session, monkeypatch):
    """
    Covers TESTS 01..18, 21..23, 25 + 7 total generations (Room A: 3, Room B: 2, Room C: 2)
    under ONE authenticated account, including logout/login persistence & User B ownership isolation.
    """
    catalog = seed_multi_room_catalog(db_session)
    prods = catalog["products"]
    styles = catalog["styles"]

    vision_mock = TrackingVisionProvider()
    flux_mock = TrackingCloudflareImageProvider()
    app.dependency_overrides[get_vision_provider] = lambda: vision_mock
    app.dependency_overrides[get_image_provider] = lambda: flux_mock

    headers, user, password = register_and_login(client, "master-examiner@example.com")

    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", user["id"])
    monkeypatch.setattr(settings, "graduation_demo_daily_limit", 25)
    monkeypatch.setattr(settings, "cloudflare_workers_paid_enabled", True)
    monkeypatch.setattr(settings, "cloudflare_daily_neuron_budget", 45000)
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 25)
    monkeypatch.setattr(settings, "cloudflare_daily_user_limit", 1)

    # TESTS 01-04: One account creates Room A, Room B, Room C with distinct original images
    room_a, bytes_a = _create_and_prepare_room(client, headers, "Room A - Living Room", "living-room", styles["japandi"].id, (240, 235, 225), 40000000)
    room_b, bytes_b = _create_and_prepare_room(client, headers, "Room B - Bedroom", "bedroom", styles["scandi"].id, (220, 230, 240), 40000000)
    room_c, bytes_c = _create_and_prepare_room(client, headers, "Room C - Study Room", "study-room", styles["modern"].id, (230, 240, 225), 25000000)

    db_session.rollback()
    checksums = {db_session.get(RoomProject, r["id"]).image_checksum for r in (room_a, room_b, room_c)}
    assert len(checksums) == 3
    assert len({room_a["room_image_url"], room_b["room_image_url"], room_c["room_image_url"]}) == 3

    # TEST 23: MCDA recommendations respect room type, budget, style & catalog availability
    rec_a = client.get(f"/api/room-projects/{room_a['id']}/recommendations?limit=50", headers=headers)
    assert rec_a.status_code == 200
    rec_ids_a = [item["product"]["id"] for item in rec_a.json()["items"]]
    assert prods["inactive_item"].id not in rec_ids_a
    assert prods["out_of_stock"].id not in rec_ids_a
    assert prods["sofa_a"].id in rec_ids_a

    # TEST 06: Backend rejects invalid/inactive products
    bad_prod = client.post(
        f"/api/room-projects/{room_a['id']}/design-generations",
        json={"product_ids": [prods["inactive_item"].id], "selection_mode": "MANUAL"},
        headers=headers,
    )
    assert bad_prod.status_code == 400
    assert bad_prod.json()["detail"] == "INVALID_PRODUCT_IDS"

    # TESTS 05, 07, 08, 09: Room A Design A1 (Sofa A + Coffee Table A + Floor Lamp A)
    res_a1 = client.post(
        f"/api/room-projects/{room_a['id']}/design-generations",
        json={
            "product_ids": [prods["sofa_a"].id, prods["table_a"].id, prods["lamp_a"].id],
            "selection_mode": "MANUAL",
            "generation_mode": "AI_PHOTOREALISTIC_PREVIEW",
            "force": True,
        },
        headers=headers,
    )
    assert res_a1.status_code == 201, res_a1.text
    a1 = res_a1.json()
    call_a1 = flux_mock.history[-1]
    assert call_a1["source_bytes"] == bytes_a  # Original Room A photo
    assert len(call_a1["reference_image_paths"]) == 3
    assert all(p.is_file() for p in call_a1["reference_image_paths"])
    assert [p["id"] for p in a1["products"]] == [prods["sofa_a"].id, prods["table_a"].id, prods["lamp_a"].id]

    # TEST 22: Returned catalog details preserve dimensions, images, category, styles
    det_a1 = client.get(f"/api/room-projects/{room_a['id']}/design-generations/{a1['id']}", headers=headers)
    assert det_a1.status_code == 200
    det_prods = det_a1.json()["products"]
    assert det_prods[0]["width"] == "220.00"
    assert len(det_prods[0]["images"]) >= 1
    assert det_prods[0]["category"]["slug"] == "sofa"
    assert len(det_prods[0]["styles"]) >= 1

    # TESTS 10, 11, 12: Replace Sofa A -> Sofa B, keep Coffee Table A & Lamp A -> Generate A2
    res_a2 = client.post(
        f"/api/room-projects/{room_a['id']}/design-generations",
        json={
            "product_ids": [prods["sofa_b"].id, prods["table_a"].id, prods["lamp_a"].id],
            "selection_mode": "MANUAL",
            "generation_mode": "AI_PHOTOREALISTIC_PREVIEW",
            "force": True,
        },
        headers=headers,
    )
    assert res_a2.status_code == 201
    a2 = res_a2.json()
    call_a2 = flux_mock.history[-1]
    assert call_a2["source_bytes"] == bytes_a, "Product replacement MUST use original Room A image, not Design A1!"
    assert a2["id"] != a1["id"]
    assert [p["id"] for p in a2["products"]] == [prods["sofa_b"].id, prods["table_a"].id, prods["lamp_a"].id]

    # Room A 3rd design (A3)
    res_a3 = client.post(
        f"/api/room-projects/{room_a['id']}/design-generations",
        json={"product_ids": [prods["sofa_b"].id, prods["table_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert res_a3.status_code == 201

    # TESTS 13, 14: Room B gets 2 designs (B1, B2) and Room C gets 2 designs (C1, C2) -> Total 7!
    for pid_set in ([prods["bed_a"].id, prods["wardrobe_a"].id, prods["lamp_a"].id], [prods["bed_a"].id, prods["wardrobe_a"].id]):
        rb = client.post(
            f"/api/room-projects/{room_b['id']}/design-generations",
            json={"product_ids": pid_set, "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers,
        )
        assert rb.status_code == 201
        assert flux_mock.history[-1]["source_bytes"] == bytes_b

    for pid_set in ([prods["desk_a"].id, prods["chair_a"].id, prods["lamp_a"].id], [prods["desk_a"].id, prods["chair_a"].id]):
        rc = client.post(
            f"/api/room-projects/{room_c['id']}/design-generations",
            json={"product_ids": pid_set, "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
            headers=headers,
        )
        assert rc.status_code == 201
        assert flux_mock.history[-1]["source_bytes"] == bytes_c

    # Verify history counts across rooms & TEST 25 honest FLUX labeling
    hist_a = client.get(f"/api/room-projects/{room_a['id']}/design-generations", headers=headers).json()
    hist_b = client.get(f"/api/room-projects/{room_b['id']}/design-generations", headers=headers).json()
    hist_c = client.get(f"/api/room-projects/{room_c['id']}/design-generations", headers=headers).json()
    assert hist_a["total"] == 3
    assert hist_b["total"] == 2
    assert hist_c["total"] == 2
    all_gens = hist_a["items"] + hist_b["items"] + hist_c["items"]
    assert len({g["id"] for g in all_gens}) == 7
    assert all(g["user_id"] == user["id"] for g in all_gens)
    assert all(g["provider"] == "cloudflare" and g["is_ai_preview"] is True for g in all_gens)

    # Confirm Room Vision analysis did NOT block or inflate ROOM_DESIGN_GENERATION quota checks
    user_design_used, sys_all_used = AIQuotaService(db_session).get_daily_usage(user["id"], "cloudflare", task_type="ROOM_DESIGN_GENERATION")
    assert user_design_used == 7 and sys_all_used == 7

    # TEST 16: Logout & re-login preserves projects & all 7 designs
    assert client.post("/api/auth/logout").status_code == 200
    login_res = client.post("/api/auth/login", json={"email": user["email"], "password": password})
    assert login_res.status_code == 200
    new_headers = {"Authorization": f"Bearer {login_res.json()['access_token']}"}
    assert client.get("/api/room-projects", headers=new_headers).json()["total"] == 3
    assert client.get(f"/api/room-projects/{room_a['id']}/design-generations", headers=new_headers).json()["total"] == 3

    # TEST 17: Ownership isolation — User B cannot access or mutate User A's projects
    headers_b, _, _ = register_and_login(client, "attacker-user-b@example.com")
    assert client.get(f"/api/room-projects/{room_a['id']}", headers=headers_b).status_code == 404
    assert client.get(f"/api/room-projects/{room_a['id']}/design-generations", headers=headers_b).status_code == 404
    assert client.post(
        f"/api/room-projects/{room_a['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL"},
        headers=headers_b,
    ).status_code == 404
    assert client.delete(f"/api/room-projects/{room_a['id']}", headers=headers_b).status_code == 404

    # Archive Room C works cleanly for owner User A without affecting Room A/B
    assert client.delete(f"/api/room-projects/{room_c['id']}", headers=new_headers).status_code == 200
    assert client.get("/api/room-projects", headers=new_headers).json()["total"] == 2


def test_cloudinary_ephemeral_restart_source_image_resolution(client, db_session, tmp_path, monkeypatch):
    """
    TEST 24 + Minimal Repair #1:
    When room image is stored on Cloudinary (room_image_url = https://...) and ephemeral
    local file on disk disappears after Render restart, generation fetches from room_image_url.
    """
    catalog = seed_multi_room_catalog(db_session)
    prods = catalog["products"]
    headers, user, _ = register_and_login(client, "cloudinary-e2e@example.com")
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", user["id"])
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 10)

    flux_mock = TrackingCloudflareImageProvider()
    app.dependency_overrides[get_vision_provider] = lambda: TrackingVisionProvider()
    app.dependency_overrides[get_image_provider] = lambda: flux_mock

    cloud_url = "https://res.cloudinary.com/demo-cloud/image/upload/v999/ai_room_decor/rooms/1/1/cloudroom.png"
    cloud_design_url = "https://res.cloudinary.com/demo-cloud/image/upload/v999/ai_room_decor/generated/out.jpg"
    room_bytes = make_image_bytes("PNG", (640, 480), (242, 238, 232))

    proj = client.post("/api/room-projects", json={"title": "Cloud Room", "room_type": "living-room"}, headers=headers).json()
    with patch.object(settings, "storage_backend", "cloudinary"), \
         patch.object(settings, "cloudinary_cloud_name", "demo-cloud"), \
         patch("cloudinary.uploader.upload", side_effect=[{"secure_url": cloud_url}, {"secure_url": cloud_design_url}]):
        up = client.post(
            f"/api/room-projects/{proj['id']}/image",
            files={"file": ("cloudroom.png", room_bytes, "image/png")},
            headers=headers,
        )
        assert up.status_code == 200
        assert up.json()["room_image_url"] == cloud_url

        # Delete local cached room file to simulate Render container restart
        db_session.rollback()
        storage_path = db_session.get(RoomProject, proj["id"]).room_image_path
        local_room_file = RoomImageStorageService().storage_root / storage_path
        if local_room_file.exists():
            local_room_file.unlink()

        cached_file = tmp_path / "fetched_cloud_room.png"
        cached_file.write_bytes(room_bytes)
        with patch("app.services.storage_service.fetch_and_cache_remote_image", return_value=cached_file) as mock_fetch:
            assert client.post(f"/api/room-projects/{proj['id']}/analyze", headers=headers).status_code == 200
            client.put(
                f"/api/room-projects/{proj['id']}/preferences",
                json={"style_ids": [catalog["styles"]["modern"].id], "budget_max": 30000000},
                headers=headers,
            )

            gen_res = client.post(
                f"/api/room-projects/{proj['id']}/design-generations",
                json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW"},
                headers=headers,
            )
            assert gen_res.status_code == 201, gen_res.text
            assert gen_res.json()["generated_image_url"] == cloud_design_url
            mock_fetch.assert_called_with(cloud_url)


def test_error_handling_matrix_complete(client, db_session, monkeypatch):
    """
    Covers Section 13 Error Handling Matrix:
    missing photo, unsupported file, invalid product ID, empty list, >3 under skill bridge,
    failed Cloudinary upload, provider 429/500/timeout, failed job doesn't corrupt history.
    """
    catalog = seed_multi_room_catalog(db_session)
    prods = catalog["products"]
    headers, user, _ = register_and_login(client, "error-matrix@example.com")
    monkeypatch.setattr(settings, "enable_cloud_ai", True)
    monkeypatch.setattr(settings, "enable_graduation_demo", True)
    monkeypatch.setattr(settings, "graduation_demo_user_id", user["id"])
    monkeypatch.setattr(settings, "cloudflare_daily_system_limit", 20)

    proj = client.post("/api/room-projects", json={"title": "Err Room", "room_type": "living-room"}, headers=headers).json()

    # 1. Missing room photo -> 409 ROOM_IMAGE_REQUIRED
    assert client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id]},
        headers=headers,
    ).json()["detail"] == "ROOM_IMAGE_REQUIRED"

    # 2. Unsupported / corrupted room file -> 400
    bad_up = client.post(
        f"/api/room-projects/{proj['id']}/image",
        files={"file": ("malware.exe", b"MZ...", "application/octet-stream")},
        headers=headers,
    )
    assert bad_up.status_code == 400

    # Upload real image & prepare project
    assert client.post(
        f"/api/room-projects/{proj['id']}/image",
        files={"file": ("room.png", make_image_bytes("PNG"), "image/png")},
        headers=headers,
    ).status_code == 200
    app.dependency_overrides[get_vision_provider] = lambda: TrackingVisionProvider()
    assert client.post(f"/api/room-projects/{proj['id']}/analyze", headers=headers).status_code == 200
    client.put(
        f"/api/room-projects/{proj['id']}/preferences",
        json={"style_ids": [catalog["styles"]["modern"].id], "budget_max": 50000000},
        headers=headers,
    )

    # 3. Empty product selection -> 422
    assert client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": []},
        headers=headers,
    ).status_code == 422

    # 4. Too many products (>3) under Skill Bridge -> 409 CAPABILITY_MISMATCH
    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider()
    with patch.object(settings, "room_decor_skill_enabled", True):
        too_many = client.post(
            f"/api/room-projects/{proj['id']}/design-generations",
            json={
                "product_ids": [prods["sofa_a"].id, prods["sofa_b"].id, prods["table_a"].id, prods["lamp_a"].id],
                "selection_mode": "MANUAL",
            },
            headers=headers,
        )
        assert too_many.status_code == 409
        assert "CAPABILITY_MISMATCH" in too_many.json()["detail"]

    # Create one COMPLETED baseline generation first (to confirm failures below never corrupt it)
    baseline = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert baseline.status_code == 201
    baseline_id = baseline.json()["id"]

    # 5. Provider 500 -> 503 CLOUDFLARE_IMAGE_SERVER_ERROR
    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider(fail_mode="500")
    r500 = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert r500.status_code == 503
    assert "CLOUDFLARE_IMAGE_SERVER_ERROR" in r500.json()["detail"]

    # 6. Provider Timeout -> 504
    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider(fail_mode="timeout")
    rto = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert rto.status_code == 504

    # 7. Invalid / non-existent product ID rejected cleanly (TEST 14 negative)
    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider()
    bad_prod = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [999999], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert bad_prod.status_code in (400, 404, 422)

    # 8. Double-click / in-flight GENERATING job -> 409 DESIGN_GENERATION_IN_PROGRESS (TEST 18)
    db_session.rollback()
    proj_row = db_session.get(RoomProject, proj["id"])
    in_flight = RoomDesignGeneration(
        room_project_id=proj["id"],
        user_id=user["id"],
        status="GENERATING",
        provider="cloudflare",
        model="@cf/black-forest-labs/flux-2-dev",
        prompt_version="v1",
        source_image_path=proj_row.room_image_path or "rooms/in_flight.png",
        prompt="in flight test",
    )
    db_session.add(in_flight)
    db_session.commit()
    dbl = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert dbl.status_code == 409
    assert "DESIGN_GENERATION_IN_PROGRESS" in dbl.json()["detail"]
    in_flight.status = "FAILED"
    db_session.commit()

    # 9. Provider 429 quota / 4006 daily limit -> graceful error & fail-closed latch (TEST 19)
    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider(fail_mode="429_quota")
    r429 = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert r429.status_code in (429, 503)

    app.dependency_overrides[get_image_provider] = lambda: TrackingCloudflareImageProvider(fail_mode="4006")
    r4006 = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert r4006.status_code in (429, 503)

    follow_after_4006 = client.post(
        f"/api/room-projects/{proj['id']}/design-generations",
        json={"product_ids": [prods["sofa_a"].id], "selection_mode": "MANUAL", "generation_mode": "AI_PHOTOREALISTIC_PREVIEW", "force": True},
        headers=headers,
    )
    assert follow_after_4006.status_code == 429

    # 10. Baseline COMPLETED design still retrievable and intact (TEST 20)
    assert client.get(f"/api/room-projects/{proj['id']}/design-generations/{baseline_id}", headers=headers).json()["status"] == "COMPLETED"
    hist = client.get(f"/api/room-projects/{proj['id']}/design-generations", headers=headers).json()
    completed = [g for g in hist["items"] if g["status"] == "COMPLETED"]
    assert len(completed) == 1 and completed[0]["id"] == baseline_id

    # 11. Failed Cloudinary upload does not mutate project room_image_url
    from fastapi.testclient import TestClient

    db_session.rollback()
    orig_url = db_session.get(RoomProject, proj["id"]).room_image_url
    with patch.object(settings, "storage_backend", "cloudinary"), \
         patch.object(settings, "cloudinary_cloud_name", "demo-cloud"), \
         patch("cloudinary.uploader.upload", side_effect=RuntimeError("Cloudinary outage")):
        with TestClient(app, raise_server_exceptions=False) as err_client:
            bad_cloud_up = err_client.post(
                f"/api/room-projects/{proj['id']}/image",
                files={"file": ("cloud_fail.png", make_image_bytes("PNG"), "image/png")},
                headers=headers,
            )
            assert bad_cloud_up.status_code == 500
    db_session.rollback()
    assert db_session.get(RoomProject, proj["id"]).room_image_url == orig_url
