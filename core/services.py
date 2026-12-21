from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import hashlib
import hmac
import json
import logging
import secrets
from typing import TYPE_CHECKING, Any, Iterable
import urllib.error
import urllib.request

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm
from django.db import transaction
from django.db.models import Avg, Count, Min, Prefetch, Q
from django.utils import timezone
from django.utils.text import slugify

from .forms import (
    AddBedForm,
    AddRoomForm,
    BookingDatesForm,
    StudentBasicForm,
    StudentProfileForm,
)
from .models import (
    Bed,
    Booking,
    EmailVerificationCode,
    PG,
    Review,
    Room,
    StudentProfile,
    add_months,
)

if TYPE_CHECKING:  # pragma: no cover - static type hints only
    from .models import User as UserType

User = get_user_model()
logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared domain helpers
# ---------------------------------------------------------------------------


class PGEligibilityError(ValueError):
    """Raised when a user's gender is not eligible for a PG's type."""


def validate_pg_gender_eligibility(
    pg: PG,
    gender: str | None,
    *,
    for_offline: bool = False,
) -> tuple[bool, str | None]:
    """Validate whether a resident with ``gender`` may book a bed in ``pg``."""

    normalized_gender = (gender or "").strip().lower()
    if pg.pg_type == "boys" and normalized_gender != "male":
        if for_offline:
            return (
                False,
                "This is an Only Boys PG and accepts only male tenants. "
                "Please choose a Co-ed PG for other or unspecified genders.",
            )
        if normalized_gender == "female":
            return (
                False,
                "Only male residents can book an Only Boys PG. Please choose a Girls or Co-ed PG.",
            )
        return (
            False,
            "Only male residents can book an Only Boys PG. "
            "With your current gender setting, you can book Co-ed PGs (or update your gender in your profile).",
        )

    if pg.pg_type == "girls" and normalized_gender != "female":
        if for_offline:
            return (
                False,
                "This is an Only Girls PG and accepts only female tenants. "
                "Please choose a Co-ed PG for other or unspecified genders.",
            )
        if normalized_gender == "male":
            return (
                False,
                "Only female residents can book an Only Girls PG. Please choose a Boys or Co-ed PG.",
            )
        return (
            False,
            "Only female residents can book an Only Girls PG. "
            "With your current gender setting, you can book Co-ed PGs (or update your gender in your profile).",
        )

    return True, None


def release_expired_bookings(*, pg: PG | None = None, owner=None, bed: Bed | None = None) -> int:
    """Complete active/upcoming stays whose check-out date has passed and release their beds."""

    today = timezone.now().date()
    queryset = Booking.objects.select_related("bed").filter(
        status__in=["active", "upcoming"],
        check_out__lt=today,
    )
    if bed is not None:
        queryset = queryset.filter(bed=bed)
    elif pg is not None:
        queryset = queryset.filter(bed__room__pg=pg)
    elif owner is not None:
        queryset = queryset.filter(bed__room__pg__owner=owner)

    completed_count = 0
    for booking in queryset:
        previous_status = booking.status
        if booking.refresh_status(persist=True) == "completed" and previous_status != "completed":
            completed_count += 1
    return completed_count


# ---------------------------------------------------------------------------
# Transactional email (Brevo HTTPS API) & verification codes
# ---------------------------------------------------------------------------


class EmailSendError(RuntimeError):
    """Raised when sending a transactional email fails."""


class OTPError(ValueError):
    """Base error for verification code operations."""


class OTPInvalidError(OTPError):
    """Raised when a verification code is missing, wrong, expired, or locked."""


class OTPRateLimitError(OTPError):
    """Raised when resend cooldown or hourly rate limit is exceeded."""


def send_transactional_email(
    *,
    to_email: str,
    subject: str,
    text_body: str,
    html_body: str | None = None,
) -> None:
    """Send an email via Brevo's HTTPS API, or print to console in local DEBUG without a key."""

    api_key = (getattr(settings, "BREVO_API_KEY", "") or "").strip()
    sender_email = (getattr(settings, "DEFAULT_FROM_EMAIL", "") or "no-reply@synca.local").strip()
    sender_name = (getattr(settings, "BREVO_SENDER_NAME", "") or "Synca").strip()

    if not api_key:
        if getattr(settings, "DEBUG", False):
            print(
                "\n"
                "--- [Synca Dev Email (no BREVO_API_KEY configured)] ---\n"
                f"From: {sender_name} <{sender_email}>\n"
                f"To: {to_email}\n"
                f"Subject: {subject}\n\n"
                f"{text_body}\n"
                "-------------------------------------------------------\n"
            )
            return
        raise EmailSendError("Email delivery is not configured. Please try again later.")

    payload: dict[str, Any] = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [{"email": to_email}],
        "subject": subject,
        "textContent": text_body,
    }
    if html_body:
        payload["htmlContent"] = html_body

    url = getattr(settings, "BREVO_API_URL", "https://api.brevo.com/v3/smtp/email")
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "api-key": api_key,
            "content-type": "application/json",
            "accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            status_code = getattr(response, "status", 200)
            if status_code < 200 or status_code >= 300:
                logger.error("Brevo API returned unexpected HTTP status %s", status_code)
                raise EmailSendError("Could not send the verification email. Please try again.")
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:  # pragma: no cover - defensive read
            detail = str(exc.reason)
        logger.error("Brevo API HTTP %s error: %s", exc.code, detail)
        raise EmailSendError("Could not send the verification email. Please try again.") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.error("Brevo API network error: %s", exc)
        raise EmailSendError("Could not send the verification email. Please try again.") from exc


class EmailVerificationService:
    """Issues, emails, and verifies single-use hashed 6-digit verification codes."""

    PURPOSE_SUBJECTS = {
        EmailVerificationCode.PURPOSE_REGISTER: "Verify your Synca account",
        EmailVerificationCode.PURPOSE_PASSWORD_RESET: "Reset your Synca password",
        EmailVerificationCode.PURPOSE_PASSWORD_CHANGE: "Confirm your Synca password change",
    }

    PURPOSE_DESCRIPTIONS = {
        EmailVerificationCode.PURPOSE_REGISTER: "verify your email address and activate your Synca account",
        EmailVerificationCode.PURPOSE_PASSWORD_RESET: "reset your Synca account password",
        EmailVerificationCode.PURPOSE_PASSWORD_CHANGE: "confirm changing your Synca account password",
    }

    @staticmethod
    def normalize_email(email: str | None) -> str:
        return (email or "").strip().lower()

    @staticmethod
    def generate_code() -> str:
        return f"{secrets.randbelow(1_000_000):06d}"

    @classmethod
    def hash_code(cls, *, email: str, purpose: str, code: str) -> str:
        normalized_email = cls.normalize_email(email)
        message = f"{purpose}:{normalized_email}:{code}".encode("utf-8")
        key = settings.SECRET_KEY.encode("utf-8")
        return hmac.new(key, message, hashlib.sha256).hexdigest()

    @classmethod
    def expiry_minutes(cls) -> int:
        return int(getattr(settings, "EMAIL_OTP_EXPIRY_MINUTES", 10))

    @classmethod
    def max_attempts(cls) -> int:
        return int(getattr(settings, "EMAIL_OTP_MAX_ATTEMPTS", 5))

    @classmethod
    def resend_cooldown_seconds(cls) -> int:
        return int(getattr(settings, "EMAIL_OTP_RESEND_COOLDOWN_SECONDS", 60))

    @classmethod
    def max_per_hour(cls) -> int:
        return int(getattr(settings, "EMAIL_OTP_MAX_PER_HOUR", 5))

    @classmethod
    def issue_and_send(
        cls,
        *,
        email: str,
        purpose: str,
        user=None,
    ) -> EmailVerificationCode:
        normalized_email = cls.normalize_email(email)
        if not normalized_email:
            raise OTPError("A valid email address is required.")
        if purpose not in cls.PURPOSE_SUBJECTS:
            raise OTPError("Invalid verification purpose.")

        now = timezone.now()
        one_hour_ago = now - timedelta(hours=1)
        cooldown_seconds = cls.resend_cooldown_seconds()
        cooldown_cutoff = now - timedelta(seconds=cooldown_seconds)
        max_per_hour = cls.max_per_hour()
        expiry_minutes = cls.expiry_minutes()

        with transaction.atomic():
            hourly_count = EmailVerificationCode.objects.filter(
                email=normalized_email,
                created_at__gte=one_hour_ago,
            ).count()
            if hourly_count >= max_per_hour:
                raise OTPRateLimitError(
                    "Too many verification code requests for this email. Please try again in an hour."
                )

            recent_code = (
                EmailVerificationCode.objects.filter(
                    email=normalized_email,
                    purpose=purpose,
                    created_at__gte=cooldown_cutoff,
                )
                .order_by("-created_at")
                .first()
            )
            if recent_code is not None:
                elapsed = (now - recent_code.created_at).total_seconds()
                wait_seconds = max(1, int(cooldown_seconds - elapsed + 0.999))
                raise OTPRateLimitError(
                    f"Please wait {wait_seconds} second{'s' if wait_seconds != 1 else ''} before requesting another code."
                )

            EmailVerificationCode.objects.filter(
                email=normalized_email,
                purpose=purpose,
                used_at__isnull=True,
                invalidated_at__isnull=True,
            ).update(invalidated_at=now)

            raw_code = cls.generate_code()
            code_hash = cls.hash_code(email=normalized_email, purpose=purpose, code=raw_code)
            record = EmailVerificationCode.objects.create(
                user=user,
                email=normalized_email,
                purpose=purpose,
                code_hash=code_hash,
                expires_at=now + timedelta(minutes=expiry_minutes),
                max_attempts=cls.max_attempts(),
            )

        subject = cls.PURPOSE_SUBJECTS[purpose]
        action_text = cls.PURPOSE_DESCRIPTIONS[purpose]
        text_body = (
            f"Your Synca verification code is: {raw_code}\n\n"
            f"Use this 6-digit code to {action_text}.\n"
            f"This code expires in {expiry_minutes} minutes and can only be used once.\n\n"
            "If you did not request this code, you can safely ignore this email."
        )
        html_body = (
            f"<p>Use this 6-digit code to {action_text}:</p>"
            f"<p style=\"font-size:28px;font-weight:700;letter-spacing:6px;margin:16px 0;\">{raw_code}</p>"
            f"<p>This code expires in {expiry_minutes} minutes and can only be used once.</p>"
            "<p style=\"color:#64748b;font-size:13px;\">"
            "If you did not request this code, you can safely ignore this email.</p>"
        )

        try:
            send_transactional_email(
                to_email=normalized_email,
                subject=subject,
                text_body=text_body,
                html_body=html_body,
            )
        except EmailSendError:
            record.delete()
            raise

        return record

    @classmethod
    def verify_code(
        cls,
        *,
        email: str,
        purpose: str,
        code: str,
        consume: bool = True,
    ) -> EmailVerificationCode:
        normalized_email = cls.normalize_email(email)
        submitted = (code or "").strip()
        if len(submitted) != 6 or not submitted.isascii() or not submitted.isdigit():
            raise OTPInvalidError("Enter a valid 6-digit verification code.")

        now = timezone.now()
        error_message: str | None = None
        verified_record: EmailVerificationCode | None = None

        with transaction.atomic():
            record = (
                EmailVerificationCode.objects.select_for_update()
                .filter(
                    email=normalized_email,
                    purpose=purpose,
                    used_at__isnull=True,
                    invalidated_at__isnull=True,
                )
                .order_by("-created_at", "-id")
                .first()
            )
            if record is None:
                error_message = "No active verification code found. Please request a new code."
            elif record.expires_at <= now:
                record.invalidated_at = now
                record.save(update_fields=["invalidated_at"])
                error_message = "This verification code has expired. Please request a new code."
            elif record.attempts >= record.max_attempts:
                record.invalidated_at = now
                record.save(update_fields=["invalidated_at"])
                error_message = "Too many incorrect attempts. Please request a new code."
            else:
                expected_hash = cls.hash_code(email=normalized_email, purpose=purpose, code=submitted)
                if not hmac.compare_digest(record.code_hash, expected_hash):
                    record.attempts += 1
                    update_fields = ["attempts"]
                    if record.attempts >= record.max_attempts:
                        record.invalidated_at = now
                        update_fields.append("invalidated_at")
                        error_message = "Too many incorrect attempts. Please request a new code."
                    else:
                        remaining = record.max_attempts - record.attempts
                        error_message = (
                            f"Invalid verification code. {remaining} attempt"
                            f"{'s' if remaining != 1 else ''} remaining."
                        )
                    record.save(update_fields=update_fields)
                else:
                    if consume:
                        record.used_at = now
                        record.save(update_fields=["used_at"])
                    verified_record = record

        if error_message is not None:
            raise OTPInvalidError(error_message)
        assert verified_record is not None
        return verified_record


# ---------------------------------------------------------------------------
# PG catalog and property detail helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PGFilters:
    """Value object holding filter parameters for PG catalog queries."""

    pg_type: str = ""
    area: str = ""
    room_type: str = ""
    max_price: Decimal | None = None


class PGCatalogService:
    """Encapsulates querying logic for the PG catalog."""

    def __init__(self, base_queryset: Iterable[PG] | None = None) -> None:
        self.base_queryset = base_queryset or PG.objects.all()

    def build_filters(self, data: dict[str, str]) -> PGFilters:
        """Return validated filter parameters from raw request data."""

        max_price_raw = (data.get("max_price") or "").strip()
        max_price: Decimal | None = None
        if max_price_raw:
            try:
                max_price = Decimal(max_price_raw)
            except (InvalidOperation, TypeError):
                max_price = None
        return PGFilters(
            pg_type=(data.get("pg_type") or "").strip(),
            area=(data.get("area") or "").strip(),
            room_type=(data.get("room_type") or "").strip(),
            max_price=max_price,
        )

    def get_catalog(self, filters: PGFilters):
        """Apply filters and return the PG catalog queryset."""

        release_expired_bookings()
        queryset = self.base_queryset.annotate(
            min_price=Min("rooms__price_per_bed"),
            average_rating=Avg("reviews__rating"),
        ).prefetch_related("rooms")

        if filters.area:
            queryset = queryset.filter(area__iexact=filters.area)
        if filters.pg_type:
            queryset = queryset.filter(pg_type=filters.pg_type)
        if filters.room_type:
            queryset = queryset.filter(rooms__room_type=filters.room_type)
        if filters.max_price is not None:
            queryset = queryset.filter(rooms__price_per_bed__lte=filters.max_price)

        return queryset.distinct()

    @staticmethod
    def available_areas() -> Iterable[str]:
        return PG.objects.order_by("area").values_list("area", flat=True).distinct()


class PGDetailService:
    """Provides a rich representation of a PG and its rooms."""

    def __init__(self, pg: PG) -> None:
        self.pg = pg

    def get_rooms_with_beds(self, *, include_occupants: bool = False):
        release_expired_bookings(pg=self.pg)

        bed_bookings_prefetch = Prefetch(
            "beds",
            queryset=Bed.objects.prefetch_related(
                Prefetch(
                    "bookings",
                    queryset=Booking.objects.select_related("user").order_by("-booking_date"),
                )
            ).order_by("bed_identifier"),
        )

        rooms = (
            self.pg.rooms.annotate(
                total_beds=Count("beds"),
                available_beds=Count("beds", filter=Q(beds__is_available=True)),
            )
            .prefetch_related(bed_bookings_prefetch)
            .order_by("room_number")
        )

        for room in rooms:
            for bed in room.beds.all():
                bookings = list(bed.bookings.all())
                active_booking = None
                pending_booking = None
                completed_transition = False
                for booking in bookings:
                    prev_status = booking.status
                    booking.refresh_status(persist=True)
                    if prev_status != "completed" and booking.status == "completed":
                        completed_transition = True
                    if booking.status == "pending" and pending_booking is None:
                        pending_booking = booking
                    if booking.status in {"active", "upcoming"} and active_booking is None:
                        active_booking = booking

                if completed_transition:
                    bed.refresh_from_db(fields=["is_available"])

                if include_occupants and not bed.is_available and active_booking:
                    bed.current_booking = active_booking
                    bed.current_occupant = active_booking.user if active_booking.user else None
                else:
                    bed.current_booking = None
                    bed.current_occupant = None

                bed.pending_booking = (
                    pending_booking if include_occupants and pending_booking and not bed.is_available else None
                )

            room.roommate_beds = (
                [
                    bed
                    for bed in room.beds.all()
                    if getattr(bed, "current_occupant", None)
                ]
                if include_occupants
                else []
            )

        return rooms

    def get_reviews(self):
        return self.pg.reviews.select_related("user").order_by("-created_at")

    def calculate_average_rating(self, reviews):
        return reviews.aggregate(avg_rating=Avg("rating"))["avg_rating"]

    def get_amenities(self) -> list[str]:
        if not self.pg.amenities:
            return []
        return [amenity.strip() for amenity in self.pg.amenities.split(",") if amenity.strip()]

    def build_context(self, *, include_occupants: bool = False) -> dict[str, object]:
        reviews = self.get_reviews()
        rooms = self.get_rooms_with_beds(include_occupants=include_occupants)
        gallery_images = list(self.pg.images.all())
        return {
            "reviews": reviews,
            "average_rating": self.calculate_average_rating(reviews),
            "amenities_list": self.get_amenities(),
            "rooms": rooms,
            "lock_in_period": self.pg.lock_in_period,
            "deposit": self.pg.deposit,
            "primary_image": self.pg.primary_photo,
            "gallery_images": gallery_images,
            "can_view_occupants": include_occupants,
        }


# ---------------------------------------------------------------------------
# Review helpers
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReviewEligibility:
    can_review: bool
    reason: str | None = None


class ReviewService:
    """Handle review creation and eligibility around PG stays."""

    def __init__(self, user: "UserType"):
        self.user = user

    def user_review(self, pg: PG) -> Review | None:
        if not getattr(self.user, "is_authenticated", False):
            return None
        return Review.objects.filter(pg=pg, user=self.user).first()

    def eligibility(self, pg: PG) -> ReviewEligibility:
        if not getattr(self.user, "is_authenticated", False):
            return ReviewEligibility(False, "You must be logged in to review this property.")
        if getattr(self.user, "user_type", "") != "student":
            return ReviewEligibility(False, "Only students can review properties.")
        eligible_statuses = {"active", "completed"}
        booking_exists = (
            Booking.objects.filter(user=self.user, bed__room__pg=pg, status__in=eligible_statuses)
            .exclude(bed__isnull=True)
            .exists()
        )
        if not booking_exists:
            return ReviewEligibility(False, "You can review only after staying at this property.")
        return ReviewEligibility(True, None)

    def form(self, pg: PG, data: dict[str, Any] | None = None):
        from .forms import ReviewForm  # local import to avoid circular dependency at module import time

        return ReviewForm(data=data, instance=self.user_review(pg))

    def save(self, pg: PG, data: dict[str, Any]):
        from .forms import ReviewForm  # local import keeps dependency light-weight

        eligibility = self.eligibility(pg)
        if not eligibility.can_review:
            form = self.form(pg, data=data)
            return False, form, None, eligibility
        form = self.form(pg, data=data)
        if not form.is_valid():
            return False, form, None, eligibility
        review = form.save(commit=False)
        review.pg = pg
        review.user = self.user
        review.save()
        return True, form, review, eligibility


# ---------------------------------------------------------------------------
# Owner-facing workflows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class OwnerDashboardStats:
    total_pgs: int
    total_beds: int
    occupied_beds: int
    occupancy_rate: float


@dataclass(frozen=True)
class BookingActionOutcome:
    level: str
    message: str


class OwnerInventoryService:
    """Manage room and bed creation helpers for an owner's PGs."""

    def __init__(self, owner):
        self.owner = owner

    def room_form(self, pg: PG, data: Any | None = None) -> AddRoomForm:
        return AddRoomForm(data, pg=pg)

    def bed_form(self, pg: PG, data: Any | None = None) -> AddBedForm:
        return AddBedForm(data, pg=pg)

    def create_room(self, pg: PG, data: Any) -> tuple[bool, AddRoomForm, Any]:
        form = self.room_form(pg, data)
        if form.is_valid():
            room = form.save()
            return True, form, room
        return False, form, None

    def create_bed(self, pg: PG, data: Any) -> tuple[bool, AddBedForm, Any]:
        form = self.bed_form(pg, data)
        if form.is_valid():
            bed = form.save()
            return True, form, bed
        return False, form, None


class OwnerDashboardService:
    """Aggregate data required for the owner dashboard."""

    STATUS_BADGE_MAP = {
        "active": "bg-success-subtle text-success",
        "upcoming": "bg-primary-subtle text-primary",
        "completed": "bg-secondary-subtle text-secondary",
        "cancelled": "bg-secondary-subtle text-secondary",
        "pending": "bg-warning-subtle text-warning",
    }

    def __init__(self, owner, inventory_service: OwnerInventoryService | None = None):
        self.owner = owner
        self.inventory_service = inventory_service or OwnerInventoryService(owner)

    def properties(self) -> Iterable[PG]:
        release_expired_bookings(owner=self.owner)
        queryset = (
            PG.objects.filter(owner=self.owner)
            .annotate(
                room_count=Count("rooms", distinct=True),
                total_beds=Count("rooms__beds", distinct=True),
                occupied_beds=Count(
                    "rooms__beds",
                    filter=Q(rooms__beds__is_available=False),
                    distinct=True,
                ),
                available_beds=Count(
                    "rooms__beds",
                    filter=Q(rooms__beds__is_available=True),
                    distinct=True,
                ),
            )
            .prefetch_related("rooms__beds")
        )
        pgs = list(queryset)
        for pg in pgs:
            pg.room_form = self.inventory_service.room_form(pg)
            pg.bed_form = self.inventory_service.bed_form(pg)
        return pgs

    def bookings(self) -> list[Booking]:
        today = timezone.now().date()
        booking_qs = (
            Booking.objects.filter(bed__room__pg__owner=self.owner)
            .select_related("bed__room__pg", "user")
            .order_by("-booking_date")
        )
        bookings: list[Booking] = []
        for booking in booking_qs:
            booking.refresh_status(persist=True)
            booking.status_label = booking.get_status_display()
            booking.status_badge_class = self.STATUS_BADGE_MAP.get(booking.status, "bg-light text-muted")
            booking.card_state = "booking-cancelled" if booking.status == "cancelled" else ""
            booking.is_expired_pending = bool(
                booking.status == "pending" and booking.check_out and booking.check_out < today
            )
            booking.can_approve = booking.status == "pending" and not booking.is_expired_pending
            booking.can_cancel = booking.status in {"pending", "active", "upcoming"}
            bookings.append(booking)
        return bookings

    def stats(self, properties: Iterable[PG]) -> OwnerDashboardStats:
        pgs = list(properties)
        total_pgs = len(pgs)
        total_beds = sum(pg.total_beds for pg in pgs)
        occupied_beds = sum(pg.occupied_beds for pg in pgs)
        occupancy_rate = round((occupied_beds / total_beds) * 100, 2) if total_beds else 0.0
        return OwnerDashboardStats(
            total_pgs=total_pgs,
            total_beds=total_beds,
            occupied_beds=occupied_beds,
            occupancy_rate=occupancy_rate,
        )


class OfflineBookingService:
    """Creates offline bookings on behalf of property owners."""

    def __init__(self, owner):
        self.owner = owner

    def ensure_bed_available(self, bed: Bed) -> bool:
        release_expired_bookings(bed=bed)
        bed.refresh_from_db(fields=["is_available"])
        return bed.is_available

    def resolve_or_create_occupant(
        self,
        *,
        first_name: str,
        last_name: str,
        email: str,
        age: int | None,
        gender: str | None,
        occupation: str | None,
        contact: str | None,
    ) -> Any:
        normalized_email = (email or "").strip().lower()
        occupant = User.objects.filter(email__iexact=normalized_email).first() if normalized_email else None
        if occupant is not None:
            if getattr(occupant, "user_type", "") == "owner":
                raise ValueError("This email belongs to an owner account and cannot be assigned as a tenant.")
            updated_fields: list[str] = []
            if not occupant.first_name and first_name:
                occupant.first_name = first_name
                updated_fields.append("first_name")
            if not occupant.last_name and last_name:
                occupant.last_name = last_name
                updated_fields.append("last_name")
            if occupant.age is None and age is not None:
                occupant.age = age
                updated_fields.append("age")
            if not occupant.gender and gender:
                occupant.gender = gender
                updated_fields.append("gender")
            if not occupant.occupation and occupation:
                occupant.occupation = occupation
                updated_fields.append("occupation")
            if not occupant.contact_number and contact:
                occupant.contact_number = contact
                updated_fields.append("contact_number")
            if updated_fields:
                occupant.save(update_fields=updated_fields)
            return occupant

        base_username = slugify_username(first_name, last_name, normalized_email)
        username = base_username
        counter = 1
        while User.objects.filter(username=username).exists():
            username = f"{base_username}{counter}"
            counter += 1
        occupant = User(
            username=username,
            email=normalized_email,
            first_name=first_name,
            last_name=last_name,
            user_type="student",
            age=age,
            gender=gender,
            occupation=occupation,
            contact_number=contact or "",
        )
        occupant.set_unusable_password()
        occupant.save()
        return occupant

    def create_booking(self, bed: Bed, occupant: Any) -> Booking:
        today: date = timezone.now().date()
        lock_in_months = bed.room.pg.lock_in_period or 0
        checkout_date = add_months(today, lock_in_months or 1)
        with transaction.atomic():
            locked_bed = Bed.objects.select_for_update().select_related("room__pg").get(pk=bed.pk)
            release_expired_bookings(bed=locked_bed)
            locked_bed.refresh_from_db(fields=["is_available"])
            allowed, reason = validate_pg_gender_eligibility(
                locked_bed.room.pg,
                getattr(occupant, "gender", None),
                for_offline=True,
            )
            if not allowed:
                raise PGEligibilityError(reason or "Tenant is not eligible for this PG type.")
            if not locked_bed.is_available:
                raise ValueError("Selected bed has already been booked.")
            booking = Booking.objects.create(
                user=occupant,
                bed=locked_bed,
                booking_type="Offline",
                status="active",
                check_in=today,
                check_out=checkout_date,
            )
            locked_bed.is_available = False
            locked_bed.save(update_fields=["is_available"])
            bed.is_available = False
        return booking


class OwnerBookingActionService:
    """Approve or cancel bookings while enforcing ownership rules."""

    def __init__(self, owner):
        self.owner = owner

    def _owns_booking(self, booking: Booking) -> bool:
        bed = booking.bed
        return bool(bed and bed.room.pg.owner_id == self.owner.id)

    def approve(self, booking: Booking) -> BookingActionOutcome:
        if not self._owns_booking(booking):
            raise PermissionError("Cannot modify bookings for another owner.")
        if booking.status != "pending":
            return BookingActionOutcome("info", "This booking is no longer awaiting approval.")
        today = timezone.now().date()
        if booking.check_out and booking.check_out < today:
            return BookingActionOutcome(
                "error",
                "Cannot approve this booking request because its check-out date has already passed.",
            )
        booking.mark_active()
        if booking.bed:
            booking.bed.is_available = False
            booking.bed.save(update_fields=["is_available"])
        return BookingActionOutcome("success", "Booking approved and activated.")

    def cancel(self, booking: Booking) -> BookingActionOutcome:
        if not self._owns_booking(booking):
            raise PermissionError("Cannot modify bookings for another owner.")
        if booking.status == "cancelled":
            return BookingActionOutcome("info", "This booking is already cancelled.")
        booking.mark_cancelled()
        if booking.bed:
            booking.bed.is_available = True
            booking.bed.save(update_fields=["is_available"])
        return BookingActionOutcome("success", "Booking request cancelled.")


def slugify_username(first_name: str, last_name: str, email: str | None) -> str:
    raw = " ".join(part for part in (first_name, last_name) if part)
    base = slugify(raw) if raw else ""
    if not base and email:
        base = slugify(email.split("@")[0])
    return base or "tenant"


# ---------------------------------------------------------------------------
# Student-facing workflows
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StaySummary:
    total_days: int | None
    months: int
    remaining_days: int
    stay_rent: Decimal | None
    duration_label: str


@dataclass(frozen=True)
class BookingQuote:
    monthly_rent: Decimal
    security_deposit: Decimal
    total_amount: Decimal
    deposit_applicable: bool
    lock_in_period: int | None


class BookingRequestService:
    """Builds booking quotes and orchestrates booking submissions."""

    def __init__(self, user):
        self.user = user

    def build_quote(self, bed: Bed) -> BookingQuote:
        monthly_rent = bed.room.price_per_bed or Decimal("0")
        raw_deposit = bed.room.pg.deposit
        deposit_applicable = bool(raw_deposit and raw_deposit > 0)
        security_deposit = raw_deposit if deposit_applicable else Decimal("0")
        lock_in_period = bed.room.pg.lock_in_period or None
        total_amount = monthly_rent + security_deposit
        return BookingQuote(
            monthly_rent=monthly_rent,
            security_deposit=security_deposit,
            total_amount=total_amount,
            deposit_applicable=deposit_applicable,
            lock_in_period=lock_in_period,
        )

    @staticmethod
    def calculate_stay_summary(
        monthly_rent: Decimal,
        check_in: date | None,
        check_out: date | None,
    ) -> StaySummary:
        """Compute calendar duration and full-stay rent using exact calendar months."""

        if not check_in or not check_out or check_out <= check_in:
            return StaySummary(None, 0, 0, None, "—")

        total_days = (check_out - check_in).days
        months = 0
        while add_months(check_in, months + 1) <= check_out:
            months += 1

        anchor = add_months(check_in, months)
        remaining_days = (check_out - anchor).days

        parts: list[str] = []
        if months:
            parts.append(f"{months} month{'s' if months != 1 else ''}")
        if remaining_days:
            parts.append(f"{remaining_days} day{'s' if remaining_days != 1 else ''}")
        duration_text = ", ".join(parts)
        duration_label = f"{duration_text} ({total_days} days)" if months else duration_text

        rent = Decimal(months) * monthly_rent
        if remaining_days:
            next_anchor = add_months(check_in, months + 1)
            month_days = max(1, (next_anchor - anchor).days)
            rent += (monthly_rent * Decimal(remaining_days)) / Decimal(month_days)
        rent = rent.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

        return StaySummary(
            total_days=total_days,
            months=months,
            remaining_days=remaining_days,
            stay_rent=rent,
            duration_label=duration_label,
        )

    def create_booking(self, bed: Bed, *, check_in: date, check_out: date) -> Booking:
        with transaction.atomic():
            locked_bed = Bed.objects.select_for_update().select_related("room__pg").get(pk=bed.pk)
            release_expired_bookings(bed=locked_bed)
            locked_bed.refresh_from_db(fields=["is_available"])
            allowed, reason = validate_pg_gender_eligibility(
                locked_bed.room.pg,
                getattr(self.user, "gender", None),
            )
            if not allowed:
                raise PGEligibilityError(reason or "You are not eligible to book this PG type.")
            if not locked_bed.is_available:
                raise ValueError("Selected bed has already been booked.")

            booking = Booking.objects.create(
                user=self.user,
                bed=locked_bed,
                booking_type="Online",
                status="pending",
                check_in=check_in,
                check_out=check_out,
            )
            locked_bed.is_available = False
            locked_bed.save(update_fields=["is_available"])
            bed.is_available = False
        return booking


class BookingSuccessService:
    """Enriches booking confirmation details for the success page."""

    def __init__(self, booking: Booking):
        self.booking = booking
        self._quote_service = BookingRequestService(booking.user)

    def quote(self) -> BookingQuote:
        return self._quote_service.build_quote(self.booking.bed)

    def roommates(self) -> Iterable[Booking]:
        return (
            Booking.objects
            .select_related("user", "bed")
            .filter(bed__room=self.booking.bed.room, status__in=["active", "upcoming"])
            .exclude(id=self.booking.id)
            .order_by("bed__bed_identifier")
        )

    def awaiting_owner(self) -> bool:
        return self.booking.status == "pending"


class StudentBookingsService:
    """Provides booking history grouped by status for students."""

    placeholder_image = "https://images.unsplash.com/photo-1522708323590-d24dbb6b0267?w=800"

    STATUS_BADGE_MAP = {
        "pending": "warning",
        "active": "success",
        "upcoming": "primary",
        "completed": "secondary",
        "cancelled": "danger",
    }

    def __init__(self, user):
        self.user = user

    def bookings(self) -> list[Booking]:
        booking_qs = (
            Booking.objects
            .filter(user=self.user)
            .select_related("bed__room__pg")
            .order_by("-booking_date")
        )

        bookings: list[Booking] = []
        for booking in booking_qs:
            booking.refresh_status(persist=True)
            booking.pg = booking.bed.room.pg
            booking.room = booking.bed.room
            if not booking.check_in:
                booking.check_in = booking.booking_date.date()
            if not booking.check_out and booking.check_in:
                lock_in_months = getattr(booking.pg, "lock_in_period", 0) or 0
                booking.check_out = add_months(booking.check_in, lock_in_months or 1)
            booking.badge_class = self.STATUS_BADGE_MAP.get(booking.status, "secondary")
            booking.status_label = booking.get_status_display()
            primary_photo = getattr(booking.pg, "primary_photo", None)
            image_field = primary_photo if primary_photo else booking.pg.image
            image_url = None
            if image_field:
                try:
                    image_url = image_field.url
                except ValueError:
                    image_url = None
            booking.image_url = image_url or self.placeholder_image
            booking.monthly_rent = booking.room.price_per_bed or Decimal("0")
            booking.dates_form = BookingDatesForm(instance=booking)
            bookings.append(booking)
        return bookings

    def grouped_bookings(self, bookings: Iterable[Booking]) -> dict[str, list[Booking]]:
        grouped: dict[str, list[Booking]] = {
            "pending": [],
            "active": [],
            "upcoming": [],
            "completed": [],
            "cancelled": [],
        }
        for booking in bookings:
            if booking.status in grouped:
                grouped[booking.status].append(booking)
        return grouped

    def status_counts(self, bookings: Iterable[Booking]) -> dict[str, int]:
        grouped = self.grouped_bookings(bookings)
        counts = {key: len(value) for key, value in grouped.items()}
        counts["all"] = sum(counts.values())
        return counts


class StudentProfileService:
    """Handles profile forms and recent booking summaries for students."""

    RECENT_BOOKINGS_LIMIT = 3

    def __init__(self, user):
        self.user = user
        self.profile, _ = StudentProfile.objects.get_or_create(user=user)

    def user_form(self) -> StudentBasicForm:
        return StudentBasicForm(instance=self.user)

    def profile_form(self) -> StudentProfileForm:
        return StudentProfileForm(instance=self.profile)

    def password_form(self) -> PasswordChangeForm:
        form = PasswordChangeForm(self.user)
        self._style_password_form(form)
        return form

    def _style_password_form(self, form: PasswordChangeForm) -> None:
        for field in form.fields.values():
            existing_class = field.widget.attrs.get("class", "")
            form_class = f"{existing_class} form-control".strip()
            field.widget.attrs["class"] = form_class

    def update_profile(self, data, files=None) -> tuple[bool, StudentBasicForm, StudentProfileForm]:
        user_form = StudentBasicForm(data, files, instance=self.user)
        profile_form = StudentProfileForm(data, instance=self.profile)
        if user_form.is_valid() and profile_form.is_valid():
            user = user_form.save()
            remove_photo = user_form.cleaned_data.get("remove_profile_photo")
            uploaded_photo = user_form.cleaned_data.get("profile_photo")
            if remove_photo and not uploaded_photo:
                if user.profile_photo:
                    user.profile_photo.delete(save=False)
                user.profile_photo = None
                user.save(update_fields=["profile_photo"])
            profile_form.save()
            return True, user_form, profile_form
        return False, user_form, profile_form

    def update_password(self, data) -> tuple[bool, PasswordChangeForm, Any]:
        form = PasswordChangeForm(self.user, data)
        self._style_password_form(form)
        if form.is_valid():
            user = form.save()
            return True, form, user
        return False, form, None

    def recent_bookings(self) -> list[Booking]:
        bookings = (
            Booking.objects
            .filter(user=self.user)
            .select_related("bed__room__pg")
            .order_by("-booking_date")[: self.RECENT_BOOKINGS_LIMIT]
        )
        badge_map = {
            "active": "success",
            "upcoming": "primary",
            "completed": "secondary",
            "cancelled": "danger",
            "pending": "warning",
        }
        for booking in bookings:
            booking.refresh_status(persist=True)
            booking.badge_class = badge_map.get(booking.status, "secondary")
        return list(bookings)


class BookingMutationService:
    """Updates or cancels student bookings with validation."""

    def __init__(self, user):
        self.user = user

    def update_dates(self, booking: Booking, data) -> BookingDatesForm:
        booking.refresh_status(persist=True)
        form = BookingDatesForm(data, instance=booking)
        if booking.status in {"cancelled", "completed"}:
            form.add_error(None, f"Cannot modify dates for a {booking.status} booking.")
            return form
        if form.is_valid():
            updated_booking = form.save()
            updated_booking.refresh_status()
        return form

    def cancel_booking(self, booking: Booking) -> None:
        booking.refresh_status(persist=True)
        if booking.status in {"cancelled", "completed"}:
            return
        booking.mark_cancelled()
        if booking.bed_id:
            has_other_hold = (
                Booking.objects.filter(
                    bed_id=booking.bed_id,
                    status__in=["active", "upcoming", "pending"],
                )
                .exclude(id=booking.id)
                .exists()
            )
            if not has_other_hold and booking.bed:
                booking.bed.is_available = True
                booking.bed.save(update_fields=["is_available"])


class BedAvailabilityService:
    """Toggles bed availability on behalf of an owner."""

    def __init__(self, owner):
        self.owner = owner

    def toggle(self, bed: Bed, *, is_available: bool) -> None:
        with transaction.atomic():
            locked_bed = Bed.objects.select_for_update().get(pk=bed.pk)
            if is_available:
                release_expired_bookings(bed=locked_bed)
                blocking_booking = (
                    Booking.objects.filter(
                        bed=locked_bed,
                        status__in=["pending", "upcoming", "active"],
                    )
                    .order_by("-booking_date")
                    .first()
                )
                if blocking_booking:
                    raise ValueError(
                        f"Cannot mark this bed available because it has a {blocking_booking.status} booking "
                        f"(Booking #{blocking_booking.id}). Cancel the booking first."
                    )
            locked_bed.is_available = is_available
            locked_bed.save(update_fields=["is_available"])
            bed.is_available = is_available


__all__ = [
    "EmailSendError",
    "OTPError",
    "OTPInvalidError",
    "OTPRateLimitError",
    "send_transactional_email",
    "EmailVerificationService",
    "PGEligibilityError",
    "validate_pg_gender_eligibility",
    "release_expired_bookings",
    "PGFilters",
    "PGCatalogService",
    "PGDetailService",
    "ReviewEligibility",
    "ReviewService",
    "OwnerDashboardStats",
    "BookingActionOutcome",
    "OwnerInventoryService",
    "OwnerDashboardService",
    "OfflineBookingService",
    "OwnerBookingActionService",
    "slugify_username",
    "BookingQuote",
    "BookingRequestService",
    "BookingSuccessService",
    "StudentBookingsService",
    "StudentProfileService",
    "BookingMutationService",
    "BedAvailabilityService",
]
