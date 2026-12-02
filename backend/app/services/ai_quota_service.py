import contextlib
from datetime import UTC, datetime, timedelta
import json
import logging
import math
from pathlib import Path
import threading

from fastapi import HTTPException, status
from PIL import Image
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.entities import AdminAuditLog, AIUsageLog, RoomAnalysis, RoomDesignGeneration, User

logger = logging.getLogger(__name__)

CLOUD_PROVIDERS = {"gemini", "cloudflare", "openai", "qwencloud"}

_local_locks: dict[str, threading.Lock] = {}
_local_lock_guard = threading.Lock()


def _get_threading_lock(name: str) -> threading.Lock:
    with _local_lock_guard:
        if name not in _local_locks:
            _local_locks[name] = threading.Lock()
        return _local_locks[name]


class AIQuotaService:
    def __init__(self, db: Session) -> None:
        self.db = db

    @contextlib.contextmanager
    def _advisory_lock(self, lock_name: str, timeout_seconds: int = 5):
        """
        Khóa đồng bộ đa tầng: Threading Lock cho các request trong cùng process,
        kết hợp MySQL GET_LOCK trên dedicated connection để đảm bảo tính nguyên tử tuyệt đối
        và không bao giờ bị rò rỉ khóa khi session commit/close.
        """
        is_mysql = False
        try:
            bind = self.db.get_bind()
            if bind and "mysql" in bind.dialect.name:
                is_mysql = True
        except Exception:
            pass

        safe_name = f"ai_lock_{lock_name}"[:64]
        thread_lock = _get_threading_lock(safe_name)
        thread_acquired = thread_lock.acquire(timeout=timeout_seconds)
        if not thread_acquired:
            logger.warning("Failed to acquire thread lock for %s within %ss", safe_name, timeout_seconds)
            yield False
            return

        conn = None
        mysql_acquired = False
        if is_mysql:
            try:
                engine = self.db.get_bind()
                conn = engine.connect()
                res = conn.execute(
                    text("SELECT GET_LOCK(:lock_name, :timeout)"),
                    {"lock_name": safe_name, "timeout": timeout_seconds},
                ).scalar()
                mysql_acquired = (res == 1)
                if not mysql_acquired:
                    logger.warning("Failed to acquire MySQL GET_LOCK for %s within %ss", safe_name, timeout_seconds)
            except Exception as exc:
                logger.error("Error executing GET_LOCK for %s: %s", safe_name, exc)
                mysql_acquired = False

        acquired = mysql_acquired if is_mysql else thread_acquired
        try:
            yield acquired
        finally:
            if conn is not None:
                try:
                    if mysql_acquired:
                        conn.execute(
                            text("SELECT RELEASE_LOCK(:lock_name)"),
                            {"lock_name": safe_name},
                        )
                except Exception as exc:
                    logger.error("Error releasing MySQL lock %s: %s", safe_name, exc)
                finally:
                    try:
                        conn.execute(text("SELECT RELEASE_ALL_LOCKS()"))
                    except Exception:
                        pass
                    conn.close()
            if thread_acquired:
                thread_lock.release()

    @contextlib.contextmanager
    def project_lock(self, project_id: int, timeout_seconds: int = 5):
        """Khóa dự án trong thời gian ngắn (vài ms) khi kiểm tra và tạo in-flight task."""
        lock_name = f"project_{project_id}"
        with self._advisory_lock(lock_name, timeout_seconds=timeout_seconds) as acquired:
            yield acquired

    def is_cloud_ai_enabled(self) -> bool:
        """Kiểm tra công tắc ngắt khẩn cấp (Emergency Kill Switch)."""
        return bool(settings.enable_cloud_ai)

    def check_in_flight_concurrency(self, project_id: int, task_type: str) -> None:
        """
        Chặn các yêu cầu AI trùng lặp hoặc chạy đồng thời trên cùng một dự án phòng.
        Tự động phục hồi nếu có yêu cầu cũ bị treo quá thời gian cho phép (stale in-flight).
        """
        now = datetime.now(UTC)
        timeout_threshold = now - timedelta(seconds=settings.ai_in_flight_timeout_seconds)

        if task_type == "ROOM_IMAGE_ANALYSIS":
            active_analysis = (
                self.db.query(RoomAnalysis)
                .filter(
                    RoomAnalysis.room_project_id == project_id,
                    RoomAnalysis.status == "ANALYZING",
                )
                .order_by(RoomAnalysis.created_at.desc())
                .first()
            )
            if active_analysis is not None:
                # Kiểm tra xem yêu cầu có còn trong ngưỡng timeout hay đã bị treo (stale)
                created_at = active_analysis.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=UTC)

                if created_at >= timeout_threshold:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="AI_ANALYSIS_IN_PROGRESS: Yêu cầu phân tích phòng đang được xử lý, vui lòng chờ.",
                    )
                else:
                    # Yêu cầu cũ bị treo/crash -> chuyển sang FAILED để không chặn yêu cầu mới
                    logger.warning(
                        "Recovering stale in-flight analysis id=%s for project_id=%s",
                        active_analysis.id,
                        project_id,
                    )
                    active_analysis.status = "FAILED"
                    active_analysis.error_code = "STALE_ANALYSIS_TIMEOUT"
                    active_analysis.error_message = "Quá thời gian xử lý cho phép (Stale lock recovered)."
                    self.db.commit()

        elif task_type == "ROOM_DESIGN_GENERATION":
            active_generation = (
                self.db.query(RoomDesignGeneration)
                .filter(
                    RoomDesignGeneration.room_project_id == project_id,
                    RoomDesignGeneration.status == "GENERATING",
                )
                .order_by(RoomDesignGeneration.created_at.desc())
                .first()
            )
            if active_generation is not None:
                created_at = active_generation.created_at
                if created_at.tzinfo is None:
                    created_at = created_at.replace(tzinfo=UTC)

                if created_at >= timeout_threshold:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="DESIGN_GENERATION_IN_PROGRESS: Yêu cầu tạo thiết kế đang được xử lý, vui lòng chờ.",
                    )
                else:
                    logger.warning(
                        "Recovering stale in-flight design generation id=%s for project_id=%s",
                        active_generation.id,
                        project_id,
                    )
                    active_generation.status = "FAILED"
                    active_generation.error_code = "STALE_GENERATION_TIMEOUT"
                    active_generation.error_message = "Quá thời gian tạo ảnh cho phép (Stale lock recovered)."
                    self.db.commit()

    DEMO_SWITCH_ACTION = "GRADUATION_DEMO_SWITCH"
    DEMO_SWITCH_ENTITY = "SYSTEM_FEATURE"
    ACCESS_MODE_ACTION = "AI_GENERATION_ACCESS_MODE"
    ACCESS_MODE_ENTITY = "SYSTEM_FEATURE"
    VALID_ACCESS_MODES = ("DEFENSE_ONLY", "PUBLIC_TRIAL", "DISABLED")

    @classmethod
    def get_ai_generation_access_mode_info(cls, db: Session) -> dict:
        """
        Đọc chế độ kiểm soát quyền tạo ảnh AI (DEFENSE_ONLY | PUBLIC_TRIAL | DISABLED).
        - Ưu tiên trạng thái quản trị lưu bền vững trong bảng `admin_audit_logs`
          (đồng bộ đa worker/instance và bền vững qua restart container).
        - Nếu DB lỗi hoặc bản ghi bị hỏng -> Fail closed về DISABLED.
        - Nếu chưa có bản ghi DB -> dùng biến môi trường AI_GENERATION_ACCESS_MODE.
        """
        try:
            latest = (
                db.query(AdminAuditLog)
                .filter(
                    AdminAuditLog.action == cls.ACCESS_MODE_ACTION,
                    AdminAuditLog.entity_type == cls.ACCESS_MODE_ENTITY,
                )
                .order_by(AdminAuditLog.id.desc())
                .first()
            )
        except Exception as exc:
            logger.error("Failed to load AI generation access mode from DB (failing closed): %s", exc)
            return {
                "mode": "DISABLED",
                "source": "DB_ERROR_FAIL_CLOSED",
                "persistent": True,
                "updated_at": None,
                "updated_by_email": None,
            }

        if latest is not None:
            try:
                meta = json.loads(latest.metadata_json or "{}")
                db_mode = str(meta.get("mode") or "").strip().upper()
                if db_mode in cls.VALID_ACCESS_MODES:
                    updated_at = meta.get("updated_at") or (latest.created_at.isoformat() if latest.created_at else None)
                    return {
                        "mode": db_mode,
                        "source": f"ADMIN_POLICY_{db_mode}",
                        "persistent": True,
                        "updated_at": updated_at,
                        "updated_by_email": meta.get("updated_by_email"),
                    }
            except Exception:
                pass
            logger.error("Corrupted AI_GENERATION_ACCESS_MODE record; failing closed to DISABLED.")
            return {
                "mode": "DISABLED",
                "source": "DB_STATE_INVALID_FAIL_CLOSED",
                "persistent": True,
                "updated_at": None,
                "updated_by_email": None,
            }

        raw_env_mode = getattr(settings, "ai_generation_access_mode", None)
        if raw_env_mode is not None and str(raw_env_mode).strip():
            env_mode = str(raw_env_mode).strip().upper()
            if env_mode in cls.VALID_ACCESS_MODES:
                return {
                    "mode": env_mode,
                    "source": "ENV_DEFAULT",
                    "persistent": True,
                    "updated_at": None,
                    "updated_by_email": None,
                }
            return {
                "mode": "DISABLED",
                "source": "ENV_INVALID_FAIL_CLOSED",
                "persistent": True,
                "updated_at": None,
                "updated_by_email": None,
            }

        is_prod = str(getattr(settings, "app_env", "") or "").strip().lower() == "production"
        default_mode = "DEFENSE_ONLY" if is_prod else "PUBLIC_TRIAL"
        return {
            "mode": default_mode,
            "source": "PRODUCTION_SAFE_DEFAULT" if is_prod else "NON_PROD_DEFAULT",
            "persistent": True,
            "updated_at": None,
            "updated_by_email": None,
        }

    @classmethod
    def set_ai_generation_access_mode(cls, db: Session, admin_user: User, mode: str) -> dict:
        """
        Cập nhật nguyên tử và lưu bền vững chế độ quyền tạo ảnh AI xuống DB dưới advisory lock.
        Mọi chuyển đổi đều được ghi nhật ký Audit của Admin thay đổi.
        """
        normalized = (mode or "").strip().upper()
        if normalized not in cls.VALID_ACCESS_MODES:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"INVALID_AI_ACCESS_MODE: Chế độ '{mode}' không hợp lệ.",
            )

        quota_svc = cls(db)
        with quota_svc._advisory_lock("ai_generation_access_mode", timeout_seconds=5) as acquired:
            if not acquired:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="ACCESS_MODE_LOCK_BUSY: Hệ thống đang xử lý cập nhật quyền tạo ảnh khác, vui lòng thử lại.",
                )
            try:
                db.expire_all()
                now_iso = datetime.now(UTC).isoformat()
                audit = AdminAuditLog(
                    admin_user_id=admin_user.id,
                    action=cls.ACCESS_MODE_ACTION,
                    entity_type=cls.ACCESS_MODE_ENTITY,
                    entity_id=None,
                    metadata_json=json.dumps(
                        {
                            "mode": normalized,
                            "updated_by_user_id": admin_user.id,
                            "updated_by_email": admin_user.email,
                            "updated_at": now_iso,
                        },
                        ensure_ascii=False,
                    ),
                )
                db.add(audit)
                db.commit()
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("Failed to persist AI generation access mode: %s", exc)
                try:
                    db.rollback()
                except Exception:
                    pass
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="DATABASE_UNAVAILABLE: Không thể lưu chế độ quyền tạo ảnh AI xuống cơ sở dữ liệu.",
                ) from exc

        return cls.get_ai_generation_access_mode_info(db)

    def is_configured_presenter(self, user_id: int | None) -> bool:
        """
        Kiểm tra user có khớp chính xác tài khoản thuyết trình cấu hình phía server hay không.
        - Không dùng role mới trong DB (tương thích 100% TiDB ENUM('CUSTOMER','ADMIN')).
        - Không bao giờ tin payload request, header hoặc UserProfile.
        - Nếu cấu hình cả graduation_demo_user_id và graduation_demo_email, bắt buộc khớp CẢ HAI.
        """
        if not user_id:
            return False

        demo_uid = getattr(settings, "graduation_demo_user_id", None)
        demo_email_raw = getattr(settings, "graduation_demo_email", None)
        demo_email = demo_email_raw.strip().lower() if isinstance(demo_email_raw, str) and demo_email_raw.strip() else None

        if not demo_uid and not demo_email:
            return False

        user = self.db.query(User).filter(User.id == user_id, User.is_active.is_(True)).first()
        if not user:
            return False

        if demo_uid and user.id != demo_uid:
            return False
        if demo_email and (not user.email or user.email.strip().lower() != demo_email):
            return False

        return True

    def enforce_generation_access_policy(self, user_id: int | None) -> tuple[str, bool]:
        """
        Kiểm tra chính sách quyền tạo ảnh AI trước khi đặt chỗ quota hay gọi AI provider.
        - DISABLED (hoặc lỗi DB fail-closed) -> HTTP 503 AI_GENERATION_DISABLED.
        - DEFENSE_ONLY -> Chỉ tài khoản thuyết trình được ủy quyền mới phép tạo; tài khoản khác nhận HTTP 403 AI_GENERATION_DEFENSE_RESTRICTED.
        - PUBLIC_TRIAL -> Cho phép tài khoản đã xác thực theo hạn mức user + ngân sách hệ thống.
        """
        info = self.get_ai_generation_access_mode_info(self.db)
        mode = info["mode"]
        is_presenter = self.is_configured_presenter(user_id)

        if mode == "DISABLED":
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="AI_GENERATION_DISABLED: Tính năng tạo ảnh AI hiện đang tạm khóa bởi quản trị viên. Các phương án thiết kế đã lưu vẫn xem bình thường.",
            )
        if mode == "DEFENSE_ONLY" and not is_presenter:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="AI_GENERATION_DEFENSE_RESTRICTED: Hệ thống đang ở chế độ bảo vệ đồ án (DEFENSE_ONLY). Chỉ tài khoản thuyết trình được ủy quyền mới có thể tạo ảnh AI lúc này.",
            )
        return mode, is_presenter

    @classmethod
    def get_graduation_demo_switch_status(cls, db: Session) -> tuple[bool, bool, str]:
        """
        Kiểm tra trạng thái bật/tắt công tắc Demo tốt nghiệp.
        - Công tắc gốc env `ENABLE_GRADUATION_DEMO` mặc định là False (an toàn khi deploy thường ngày).
        - Khi env bật True, trạng thái ghi nhận trong bảng `admin_audit_logs` được dùng làm nguồn chân lý chung
          trên toàn bộ worker, instance và bền vững qua restart container mà không cần migration bảng mới.
        """
        if not bool(getattr(settings, "enable_graduation_demo", False)):
            return False, False, "ENV_DISABLED"

        try:
            latest = (
                db.query(AdminAuditLog)
                .filter(
                    AdminAuditLog.action == cls.DEMO_SWITCH_ACTION,
                    AdminAuditLog.entity_type == cls.DEMO_SWITCH_ENTITY,
                )
                .order_by(AdminAuditLog.id.desc())
                .first()
            )
        except Exception as exc:
            logger.error("Failed to read persistent graduation demo switch state: %s", exc)
            return False, False, "DB_ERROR_FAIL_CLOSED"

        if latest is None:
            return True, True, "ENV_ENABLED_DEFAULT"

        try:
            meta = json.loads(latest.metadata_json or "{}")
            db_enabled = meta.get("enabled")
            if db_enabled is False:
                return False, False, "ADMIN_EMERGENCY_DISABLED"
            if db_enabled is True:
                return True, True, "ADMIN_ENABLED"
        except Exception:
            logger.error("Corrupted GRADUATION_DEMO_SWITCH metadata_json; failing closed.")
            return False, False, "DB_STATE_INVALID_FAIL_CLOSED"

        return False, False, "DB_STATE_UNKNOWN_FAIL_CLOSED"

    @classmethod
    def set_graduation_demo_switch_status(cls, db: Session, admin_user: User, enabled: bool) -> tuple[bool, bool, str]:
        """
        Ghi nhận trạng thái công tắc khẩn cấp xuống DB dùng chung một cách nguyên tử (atomic) dưới advisory lock:
        - Hỗ trợ đa worker, đa instance, và bền vững sau restart.
        - Nếu env `ENABLE_GRADUATION_DEMO=false` và Admin cố tình bật `enabled=true`, từ chối 409.
        - Nếu DB tạm thời mất kết nối hoặc lock bận, trả 503 SERVICE_UNAVAILABLE (không giả mạo thành công).
        """
        if enabled and not bool(getattr(settings, "enable_graduation_demo", False)):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "GRADUATION_DEMO_ENV_DISABLED: Biến môi trường ENABLE_GRADUATION_DEMO hiện đang đặt là false. "
                    "Vui lòng bật ENABLE_GRADUATION_DEMO=true trên cấu hình máy chủ trước khi mở lại bằng công tắc Admin."
                ),
            )

        quota_svc = cls(db)
        with quota_svc._advisory_lock("graduation_demo_switch", timeout_seconds=5) as acquired:
            if not acquired:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="EMERGENCY_SWITCH_LOCK_BUSY: Hệ thống đang xử lý cập nhật công tắc khác, vui lòng thử lại.",
                )
            try:
                db.expire_all()
                audit = AdminAuditLog(
                    admin_user_id=admin_user.id,
                    action=cls.DEMO_SWITCH_ACTION,
                    entity_type=cls.DEMO_SWITCH_ENTITY,
                    entity_id=None,
                    metadata_json=json.dumps(
                        {
                            "enabled": bool(enabled),
                            "updated_by_user_id": admin_user.id,
                            "updated_by_email": admin_user.email,
                            "updated_at": datetime.now(UTC).isoformat(),
                        },
                        ensure_ascii=False,
                    ),
                )
                db.add(audit)
                db.commit()
            except HTTPException:
                raise
            except Exception as exc:
                logger.error("Failed to persist graduation demo switch state: %s", exc)
                try:
                    db.rollback()
                except Exception:
                    pass
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="DATABASE_UNAVAILABLE: Không thể lưu trạng thái công tắc khẩn cấp xuống cơ sở dữ liệu.",
                ) from exc

        return cls.get_graduation_demo_switch_status(db)

    def is_graduation_demo_user(self, user_id: int | None) -> bool:
        """
        Kiểm tra quyền GRADUATION_DEMO thuần túy dựa trên cấu hình máy chủ và trạng thái công tắc DB.
        """
        if not user_id:
            return False

        effective_enabled, _, _ = self.get_graduation_demo_switch_status(self.db)
        if not effective_enabled:
            return False

        return self.is_configured_presenter(user_id)

    @staticmethod
    def estimate_cloudflare_design_neurons(
        source_image_path: Path | str | None = None,
        reference_count: int = 0,
        steps: int = 8,
    ) -> int:
        """
        Ước lượng Neurons cho 1 tác vụ FLUX.2 Dev dựa trên kích thước ảnh phòng & số lượng ảnh tham chiếu thực tế:
        - Input: 18.75 Neurons / tile 512x512 / step (ảnh phòng + tối đa 3 sản phẩm <= 511px = 1..4 tiles)
        - Output: 37.50 Neurons / tile 512x512 / step (theo target dimensions giới hạn cạnh dài 1024px)
        Không mặc định cố định 1.800 Neurons cho mọi bức ảnh.
        """
        default_per_design = max(1, getattr(settings, "cloudflare_estimated_neurons_per_design", 1800))
        if source_image_path is None:
            return default_per_design
        try:
            path = Path(source_image_path)
            if not path.is_file():
                return default_per_design
            with Image.open(path) as img:
                orig_w, orig_h = img.size
            if orig_w <= 0 or orig_h <= 0:
                return default_per_design
            aspect = orig_w / orig_h
            if aspect >= 1.0:
                target_w = 1024
                target_h = max(256, min(1024, int(round((1024.0 / aspect) / 16.0) * 16)))
            else:
                target_h = 1024
                target_w = max(256, min(1024, int(round((1024.0 * aspect) / 16.0) * 16)))
            out_tiles = max(1, math.ceil(target_w / 512)) * max(1, math.ceil(target_h / 512))
            in_tiles = 1 + max(0, min(int(reference_count), 3))
            return int(math.ceil(steps * (in_tiles * 18.75 + out_tiles * 37.50)))
        except Exception:
            return default_per_design

    def get_cloudflare_neuron_budget_status(self) -> tuple[int, int, int, int, bool, str]:
        """
        Tính toán ngân sách Neurons thực tế trong ngày (UTC) cho Cloudflare Workers AI với đầy đủ trạng thái tin cậy:
        Trả về (effective_neuron_budget, used_neurons, remaining_neurons, max_additional_designs, usage_reliable, reason).
        - Nếu DB lỗi hoặc không đọc được dữ liệu sử dụng -> Fail Closed (remaining=0, reliable=False).
        - Nếu hôm nay đã xuất hiện lỗi Cloudflare 4006 (hết 10k Free Tier) khi paid_enabled=False -> Fail Closed (remaining=0, reliable=False).
        - Tính cả RESERVED (in-flight), SUCCESS (theo Neurons thực tế đã ghi nhận trong total_tokens hoặc ước lượng fallback) và TIMEOUT_SUSPECTED.
        """
        free_cap = max(0, getattr(settings, "cloudflare_free_tier_daily_neurons", 10000) - 500)
        configured_budget = max(0, getattr(settings, "cloudflare_daily_neuron_budget", 9500))
        paid_enabled = bool(getattr(settings, "cloudflare_workers_paid_enabled", False))
        effective_budget = configured_budget if paid_enabled else min(configured_budget, free_cap)

        per_design = max(1, getattr(settings, "cloudflare_estimated_neurons_per_design", 1800))
        per_vision = max(1, getattr(settings, "cloudflare_estimated_neurons_per_vision", 25))

        now = datetime.now(UTC)
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        stale_threshold = now - timedelta(seconds=settings.ai_in_flight_timeout_seconds)

        try:
            # Nếu hôm nay Cloudflare API đã báo lỗi 4006/3036 (hết 10,000 Neurons Free Tier trên toàn account)
            # và hệ thống chưa bật Workers Paid -> Không bao giờ tự nhận là còn dư Free Tier quota!
            if not paid_enabled:
                external_4006 = (
                    self.db.query(AIUsageLog.id)
                    .filter(
                        AIUsageLog.provider == "cloudflare",
                        AIUsageLog.created_at >= today_start,
                        AIUsageLog.error_code == "CLOUDFLARE_IMAGE_DAILY_QUOTA_EXCEEDED",
                    )
                    .first()
                )
                if external_4006 is not None:
                    return effective_budget, effective_budget, 0, 0, False, "EXTERNAL_4006_REPORTED"

            rows = (
                self.db.query(AIUsageLog.task_type, AIUsageLog.total_tokens, AIUsageLog.estimated_cost)
                .filter(
                    AIUsageLog.provider == "cloudflare",
                    AIUsageLog.created_at >= today_start,
                    (AIUsageLog.status == "SUCCESS")
                    | ((AIUsageLog.status == "RESERVED") & (AIUsageLog.created_at >= stale_threshold))
                    | (AIUsageLog.status == "TIMEOUT_SUSPECTED"),
                )
                .all()
            )
        except Exception as exc:
            logger.error("Failed to determine Cloudflare Neuron usage (fail-closed): %s", exc)
            return effective_budget, effective_budget, 0, 0, False, "USAGE_DB_UNAVAILABLE_FAIL_CLOSED"

        used_neurons = 0
        for row_task_type, row_tokens, row_cost in rows:
            try:
                tok = int(row_tokens or 0)
            except (TypeError, ValueError):
                logger.error("Corrupted AIUsageLog total_tokens value (fail-closed)")
                return effective_budget, effective_budget, 0, 0, False, "CORRUPTED_USAGE_FAIL_CLOSED"
            if row_task_type == "ROOM_DESIGN_GENERATION":
                used_neurons += tok if tok > 0 else per_design
            else:
                try:
                    cost_n = int(float(row_cost or 0))
                except (TypeError, ValueError):
                    cost_n = 0
                used_neurons += max(tok, cost_n, per_vision)

        remaining_neurons = max(0, effective_budget - used_neurons)
        max_additional_designs = remaining_neurons // per_design
        return effective_budget, used_neurons, remaining_neurons, max_additional_designs, True, "OK"

    def get_cloudflare_neuron_budget(self) -> tuple[int, int, int, int]:
        """Wrapper trả về (effective_neuron_budget, used_neurons, remaining_neurons, max_additional_designs)."""
        eff_budget, used, remaining, max_designs, _, _ = self.get_cloudflare_neuron_budget_status()
        return eff_budget, used, remaining, max_designs

    def get_effective_cloudflare_system_limit(self) -> int:
        """
        Trả về trần số lượt gọi thiết kế Cloudflare thực sự còn khả thi trong ngày:
        bằng min giữa CLOUDFLARE_DAILY_SYSTEM_LIMIT và (lượt thiết kế đã dùng + số lượt tối đa ngân sách Neurons còn lại).
        """
        eff_budget, used_neurons, remaining_neurons, max_additional_designs, reliable, _ = self.get_cloudflare_neuron_budget_status()
        now = datetime.now(UTC)
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        stale_threshold = now - timedelta(seconds=settings.ai_in_flight_timeout_seconds)

        try:
            used_designs = (
                self.db.query(func.count(AIUsageLog.id))
                .filter(
                    AIUsageLog.provider == "cloudflare",
                    AIUsageLog.task_type == "ROOM_DESIGN_GENERATION",
                    AIUsageLog.created_at >= today_start,
                    (AIUsageLog.status == "SUCCESS")
                    | ((AIUsageLog.status == "RESERVED") & (AIUsageLog.created_at >= stale_threshold))
                    | (AIUsageLog.status == "TIMEOUT_SUSPECTED"),
                )
                .scalar()
                or 0
            )
        except Exception as exc:
            logger.error("Failed to count used Cloudflare designs (fail-closed): %s", exc)
            return 0
        if not reliable:
            return min(settings.cloudflare_daily_system_limit, used_designs)
        return min(settings.cloudflare_daily_system_limit, used_designs + max_additional_designs)

    def get_quota_limits(self, provider: str) -> tuple[int, int]:
        """
        Trả về (user_limit, system_limit) cấu hình theo provider từ environment settings.
        Lưu ý: đối với Cloudflare, reserve_quota kiểm tra ĐỒNG THỜI cả system_limit (số lượt)
        VÀ get_cloudflare_neuron_budget() (ngân sách Neurons thực tế trên tất cả tác vụ Cloudflare).
        """
        prov = (provider or "").strip().lower()
        if prov == "gemini":
            return settings.gemini_daily_user_limit, settings.gemini_daily_system_limit
        if prov == "cloudflare":
            return settings.cloudflare_daily_user_limit, settings.cloudflare_daily_system_limit
        # Provider Cloud khác (OpenAI, QwenCloud...)
        return 5, 20

    def get_daily_usage(self, user_id: int | None, provider: str, task_type: str | None = None) -> tuple[int, int]:
        """
        Đếm số lượt đã tiêu thụ hoặc đang giữ chỗ trong ngày hôm nay (UTC).
        - Đối với System quota: Đếm TẤT CẢ các tác vụ của provider (bao gồm cả ROOM_IMAGE_ANALYSIS và ROOM_DESIGN_GENERATION),
          gồm SUCCESS, RESERVED (chưa stale) và TIMEOUT_SUSPECTED để bảo vệ tuyệt đối tổng ngân sách provider.
        - Đối với User quota: Chỉ đếm tác vụ cùng task_type (mặc định ROOM_DESIGN_GENERATION nếu được chỉ định),
          đảm bảo ROOM_IMAGE_ANALYSIS không bao giờ ăn vào hạn mức tạo ảnh thiết kế của người dùng!
        """
        now = datetime.now(UTC)
        today_start = datetime(now.year, now.month, now.day, tzinfo=UTC)
        stale_threshold = now - timedelta(seconds=settings.ai_in_flight_timeout_seconds)

        prov = (provider or "").strip().lower()

        is_mysql = False
        try:
            bind = self.db.get_bind()
            if bind and "mysql" in bind.dialect.name:
                is_mysql = True
        except Exception:
            pass

        # System query: đếm TẤT CẢ các task của provider (toàn cục) để chặn thủng ngân sách
        system_count = (
            self.db.query(func.count(AIUsageLog.id))
            .filter(
                AIUsageLog.provider == prov,
                AIUsageLog.created_at >= today_start,
                (AIUsageLog.status == "SUCCESS")
                | ((AIUsageLog.status == "RESERVED") & (AIUsageLog.created_at >= stale_threshold))
                | (AIUsageLog.status == "TIMEOUT_SUSPECTED"),
            )
            .scalar()
            or 0
        )

        user_count = 0
        if user_id is not None:
            # User query: chỉ đếm đúng task_type được kiểm tra (nếu có chỉ định)
            user_filters = [
                AIUsageLog.user_id == user_id,
                AIUsageLog.provider == prov,
                AIUsageLog.created_at >= today_start,
                (AIUsageLog.status == "SUCCESS")
                | ((AIUsageLog.status == "RESERVED") & (AIUsageLog.created_at >= stale_threshold)),
            ]
            if task_type:
                user_filters.append(AIUsageLog.task_type == task_type)

            user_count = (
                self.db.query(func.count(AIUsageLog.id))
                .filter(*user_filters)
                .scalar()
                or 0
            )

        return user_count, system_count

    def reserve_quota(
        self,
        user_id: int,
        project_id: int,
        provider: str,
        model: str,
        task_type: str,
        estimated_neurons: int | None = None,
    ) -> AIUsageLog | None:
        """
        Kiểm tra và đặt chỗ quota nguyên tử trước khi gọi Cloud AI provider.
        - Sử dụng advisory lock trong thời gian ngắn (vài ms) để kiểm tra hạn mức.
        - Refresh transaction snapshot sau khi lấy lock để nhìn thấy các đặt chỗ vừa commit từ worker khác.
        - Commit ngay bản ghi RESERVED xuống DB để các transaction khác nhìn thấy trước khi release lock.
        - Giải phóng lock ngay lập tức TRƯỚC KHI gọi Cloud AI.
        - Trả về đối tượng AIUsageLog nếu thành công, None nếu hết quota hoặc tắt Kill switch.
        """
        prov = (provider or "").strip().lower()
        if prov not in CLOUD_PROVIDERS:
            # Các provider offline (local_fallback, composite) không bị tính quota Cloud
            return None

        if not self.is_cloud_ai_enabled():
            logger.info("Cloud AI is disabled via kill switch (ENABLE_CLOUD_AI=false).")
            return None

        lock_name = f"quota_{prov}"
        with self._advisory_lock(lock_name, timeout_seconds=5) as acquired:
            if not acquired:
                logger.warning("Could not acquire quota lock for provider=%s, rejecting reservation.", prov)
                return None

            # Expire session state để truy vấn dữ liệu quota mới nhất từ các transaction khác
            try:
                self.db.expire_all()
            except Exception:
                pass

            try:
                user_limit, system_limit = self.get_quota_limits(prov)
                user_used, system_used = self.get_daily_usage(user_id, prov, task_type=task_type)
            except Exception as exc:
                logger.error("Failed to query daily AI usage (fail-closed) for provider=%s: %s", prov, exc)
                return None

            # Kiểm tra entitlement GRADUATION_DEMO cho tác vụ tạo thiết kế phòng
            is_demo = self.is_graduation_demo_user(user_id) if task_type == "ROOM_DESIGN_GENERATION" else False
            effective_user_limit = getattr(settings, "graduation_demo_daily_limit", 25) if is_demo else user_limit

            if user_used >= effective_user_limit:
                logger.warning(
                    "Daily AI quota reached for user_id=%s (is_demo=%s) on provider=%s (%s/%s)",
                    user_id,
                    is_demo,
                    prov,
                    user_used,
                    effective_user_limit,
                )
                return None

            if system_used >= system_limit:
                logger.warning(
                    "System daily AI quota reached on provider=%s (%s/%s)",
                    prov,
                    system_used,
                    system_limit,
                )
                return None

            reserved_tokens = 0
            if prov == "cloudflare":
                eff_budget, used_neurons, _, _, reliable, budget_reason = self.get_cloudflare_neuron_budget_status()
                default_required = (
                    getattr(settings, "cloudflare_estimated_neurons_per_design", 1800)
                    if task_type == "ROOM_DESIGN_GENERATION"
                    else getattr(settings, "cloudflare_estimated_neurons_per_vision", 25)
                )
                required_neurons = int(estimated_neurons) if (estimated_neurons and estimated_neurons > 0) else default_required
                if not reliable or (used_neurons + required_neurons > eff_budget):
                    logger.warning(
                        "Cloudflare Neuron budget blocked (reason=%s, reliable=%s): used=%s + required=%s > budget=%s (paid=%s)",
                        budget_reason,
                        reliable,
                        used_neurons,
                        required_neurons,
                        eff_budget,
                        getattr(settings, "cloudflare_workers_paid_enabled", False),
                    )
                    return None
                reserved_tokens = required_neurons

            # Đặt chỗ nguyên tử và commit ngay lập tức TRƯỚC KHI giải phóng advisory lock
            try:
                reservation = AIUsageLog(
                    user_id=user_id,
                    room_project_id=project_id,
                    provider=prov,
                    model=model,
                    task_type=task_type,
                    status="RESERVED",
                    total_tokens=reserved_tokens,
                )
                self.db.add(reservation)
                self.db.commit()
                self.db.refresh(reservation)
                return reservation
            except Exception as exc:
                logger.error("Failed to commit AI reservation for provider=%s: %s", prov, exc, exc_info=True)
                try:
                    self.db.rollback()
                except Exception:
                    pass
                return None

    def finalize_success(
        self,
        reservation: AIUsageLog,
        latency_ms: int,
        input_tokens: int = 0,
        output_tokens: int = 0,
        total_tokens: int = 0,
        estimated_cost: float = 0.0,
    ) -> None:
        """Chuyển trạng thái đặt chỗ thành công (SUCCESS) và cập nhật thông số tiêu thụ thực tế."""
        reservation.status = "SUCCESS"
        reservation.latency_ms = latency_ms
        reservation.input_tokens = input_tokens
        reservation.output_tokens = output_tokens
        if total_tokens > 0 or not reservation.total_tokens:
            reservation.total_tokens = total_tokens
        if estimated_cost > 0:
            reservation.estimated_cost = estimated_cost
        elif reservation.provider == "cloudflare" and (reservation.total_tokens or 0) > 0:
            reservation.estimated_cost = round(float(reservation.total_tokens) * 0.000011, 6)
        self.db.commit()

    def release_reservation(
        self,
        reservation: AIUsageLog,
        error_code: str | None = None,
        error_message: str | None = None,
        status: str = "FAILED",
        is_timeout: bool = False,
    ) -> None:
        """
        Giải phóng chỗ đặt khi Cloud API thất bại hoặc chuyển sang Fallback.
        - Nếu is_timeout=True (không xác định kết quả phía provider): gán TIMEOUT_SUSPECTED để tính vào System quota.
        - Mặc định: FAILED (giải phóng quota).
        """
        final_status = "TIMEOUT_SUSPECTED" if is_timeout else status
        reservation.status = final_status
        reservation.error_code = error_code
        reservation.error_message = error_message
        self.db.commit()

