from __future__ import annotations

import json
from decimal import Decimal
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import DetailView, FormView, RedirectView, TemplateView

from .decorators import owner_required, student_required
from .forms import (
    AMENITY_CHOICES,
    BookingRequestDatesForm,
    ChangePasswordCodeRequestForm,
    ChangePasswordConfirmForm,
    EmailOrUsernameAuthenticationForm,
    ForgotPasswordRequestForm,
    OfflineBookingForm,
    PropertyForm,
    RegisterForm,
    SetNewPasswordForm,
    VerificationCodeForm,
    VerifyEmailForm,
)
from .models import Bed, Booking, EmailVerificationCode, PG, Room, User, add_months
from .services import (
    BedAvailabilityService,
    BookingMutationService,
    BookingRequestService,
    BookingSuccessService,
    EmailSendError,
    EmailVerificationService,
    OTPInvalidError,
    OTPRateLimitError,
    OfflineBookingService,
    OwnerBookingActionService,
    OwnerDashboardService,
    OwnerInventoryService,
    PGCatalogService,
    PGDetailService,
    PGEligibilityError,
    ReviewService,
    StudentBookingsService,
    StudentProfileService,
    release_expired_bookings,
    validate_pg_gender_eligibility,
)


@method_decorator(student_required, name="dispatch")
class BookingRequestView(TemplateView):
    template_name = "booking/request.html"
    service_class = BookingRequestService

    def dispatch(self, request, *args, **kwargs):
        self.bed = self.get_bed(kwargs["bed_id"])
        release_expired_bookings(bed=self.bed)
        self.bed.refresh_from_db(fields=["is_available"])
        allowed, reason = validate_pg_gender_eligibility(
            self.bed.room.pg,
            getattr(request.user, "gender", None),
        )
        if not allowed:
            messages.error(request, reason or "You are not eligible to book this PG type.")
            return redirect("pg_detail", pk=self.bed.room.pg.id)
        return super().dispatch(request, *args, **kwargs)

    def get_bed(self, bed_id: int) -> Bed:
        return get_object_or_404(Bed.objects.select_related("room__pg"), id=bed_id)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.service_class(self.request.user)
        quote = service.build_quote(self.bed)
        dates_form = kwargs.get("dates_form")
        if dates_form is None:
            dates_form = BookingRequestDatesForm(bed=self.bed)

        check_in = dates_form.initial.get("check_in")
        check_out = dates_form.initial.get("check_out")
        if dates_form.is_bound and dates_form.is_valid():
            check_in = dates_form.cleaned_data.get("check_in")
            check_out = dates_form.cleaned_data.get("check_out")
        stay_summary = service.calculate_stay_summary(quote.monthly_rent, check_in, check_out)
        context.update(
            {
                "bed": self.bed,
                "monthly_rent": quote.monthly_rent,
                "requested_days": stay_summary.total_days,
                "stay_duration_label": stay_summary.duration_label,
                "stay_rent": stay_summary.stay_rent,
                "security_deposit": quote.security_deposit,
                "total_amount": quote.total_amount,
                "deposit_applicable": quote.deposit_applicable,
                "lock_in_period": quote.lock_in_period,
                "dates_form": dates_form,
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        self.bed.refresh_from_db(fields=["is_available"])
        service = self.service_class(request.user)

        dates_form = BookingRequestDatesForm(request.POST, bed=self.bed)
        if not dates_form.is_valid():
            context = self.get_context_data(dates_form=dates_form)
            return self.render_to_response(context)

        try:
            booking = service.create_booking(
                self.bed,
                check_in=dates_form.cleaned_data["check_in"],
                check_out=dates_form.cleaned_data["check_out"],
            )
        except PGEligibilityError as exc:
            messages.error(request, str(exc))
            return redirect("pg_detail", pk=self.bed.room.pg.id)
        except ValueError:
            messages.error(request, "Sorry, this bed has already been booked.")
            return redirect("pg_detail", pk=self.bed.room.pg.id)
        messages.success(request, "Booking request sent! The owner will review and respond soon.")
        return redirect("booking_success", booking_id=booking.id)


class BookingSuccessView(TemplateView):
    template_name = "booking/success.html"
    service_class = BookingSuccessService

    def dispatch(self, request, *args, **kwargs):
        self.booking = get_object_or_404(
            Booking.objects.select_related("bed__room__pg", "user"),
            id=kwargs["booking_id"],
        )
        if not request.user.is_authenticated:
            messages.error(request, "You do not have access to this booking.")
            return redirect("home")
        is_pg_owner = (
            getattr(request.user, "user_type", None) == "owner"
            and self.booking.bed.room.pg.owner_id == request.user.id
        )
        if self.booking.user_id != request.user.id and not is_pg_owner:
            messages.error(request, "You do not have access to this booking.")
            if getattr(request.user, "user_type", None) == "owner":
                return redirect("owner_dashboard")
            return redirect("home")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.service_class(self.booking)
        quote = service.quote()
        context.update(
            {
                "booking": self.booking,
                "monthly_rent": quote.monthly_rent,
                "security_deposit": quote.security_deposit,
                "total_amount": quote.total_amount,
                "deposit_applicable": quote.deposit_applicable,
                "lock_in_period": quote.lock_in_period,
                "roommates": service.roommates(),
                "awaiting_owner": service.awaiting_owner(),
            }
        )
        return context


@method_decorator(student_required, name="dispatch")
class StudentProfileView(TemplateView):
    template_name = "student/profile.html"
    service_class = StudentProfileService

    def dispatch(self, request, *args, **kwargs):
        self.service = self.service_class(request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        user_form = kwargs.get("user_form") or self.service.user_form()
        profile_form = kwargs.get("profile_form") or self.service.profile_form()
        password_form = kwargs.get("password_form") or self.service.password_form()
        context.update(
            {
                "user_form": user_form,
                "profile_form": profile_form,
                "password_form": password_form,
                "profile": self.service.profile,
                "recent_bookings": self.service.recent_bookings(),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        form_type = request.POST.get("form_type", "profile")
        if form_type == "profile":
            success, user_form, profile_form = self.service.update_profile(request.POST, request.FILES)
            password_form = self.service.password_form()
            if success:
                messages.success(request, "Profile updated successfully.")
                return redirect("student_profile")
            messages.error(request, "Please correct the highlighted errors and try again.")
        elif form_type == "password":
            messages.info(request, "Password changes require email verification. Please continue below.")
            return redirect("change_password")
        else:
            user_form = self.service.user_form()
            profile_form = self.service.profile_form()
            password_form = self.service.password_form()

        context = self.get_context_data(
            user_form=user_form,
            profile_form=profile_form,
            password_form=password_form,
        )
        return self.render_to_response(context)


@method_decorator(student_required, name="dispatch")
class StudentBookingsView(TemplateView):
    template_name = "student/bookings.html"
    service_class = StudentBookingsService

    def get_service(self) -> StudentBookingsService:
        return self.service_class(self.request.user)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.get_service()
        bookings = service.bookings()
        grouped = service.grouped_bookings(bookings)
        context.update(
            {
                "bookings": bookings,
                "bookings_by_status": grouped,
                "status_counts": service.status_counts(bookings),
            }
        )
        return context


@method_decorator(student_required, name="dispatch")
class StudentBookingUpdateDatesView(View):
    service_class = BookingMutationService

    def post(self, request, booking_id):
        booking = get_object_or_404(
            Booking.objects.select_related("bed__room__pg"),
            id=booking_id,
            user=request.user,
        )
        service = self.service_class(request.user)
        form = service.update_dates(booking, request.POST)
        if form.is_valid():
            messages.success(request, "Booking dates updated.")
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
        return redirect("student_bookings")


@method_decorator(student_required, name="dispatch")
class StudentBookingCancelView(View):
    service_class = BookingMutationService

    def post(self, request, booking_id):
        booking = get_object_or_404(
            Booking.objects.select_related("bed"),
            id=booking_id,
            user=request.user,
        )
        booking.refresh_status(persist=True)
        if booking.status == "cancelled":
            messages.info(request, "This booking is already cancelled.")
            return redirect("student_bookings")
        if booking.status == "completed":
            messages.error(request, "Completed bookings cannot be cancelled.")
            return redirect("student_bookings")

        service = self.service_class(request.user)
        service.cancel_booking(booking)
        messages.success(request, "Booking cancelled successfully.")
        return redirect("student_bookings")


@method_decorator(owner_required, name="dispatch")
class BedAvailabilityToggleView(View):
    http_method_names = ["post"]
    service_class = BedAvailabilityService

    def post(self, request, bed_id):
        bed = get_object_or_404(Bed.objects.select_related("room__pg"), id=bed_id)
        if bed.room.pg.owner != request.user:
            return JsonResponse({"success": False, "error": "You can only modify your own beds"}, status=403)

        try:
            payload = json.loads(request.body or "{}")
        except json.JSONDecodeError:
            return JsonResponse({"success": False, "error": "Invalid JSON payload"}, status=400)

        if "is_available" not in payload or not isinstance(payload["is_available"], bool):
            return JsonResponse({"success": False, "error": "is_available must be provided as a boolean"}, status=400)

        service = self.service_class(request.user)
        try:
            service.toggle(bed, is_available=payload["is_available"])
        except ValueError as exc:
            return JsonResponse({"success": False, "error": str(exc)}, status=409)
        return JsonResponse({"success": True, "is_available": bed.is_available})


@method_decorator(owner_required, name="dispatch")
class OwnerDashboardView(TemplateView):
    template_name = "owner/dashboard.html"
    service_class = OwnerDashboardService

    def get_service(self) -> OwnerDashboardService:
        inventory_service = OwnerInventoryService(self.request.user)
        return self.service_class(self.request.user, inventory_service=inventory_service)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.get_service()
        properties = service.properties()
        context.update(
            {
                "pgs": properties,
                "stats": service.stats(properties),
                "bookings": service.bookings(),
            }
        )
        return context


@method_decorator(owner_required, name="dispatch")
class OwnerPropertyCreateView(FormView):
    template_name = "owner/add_property.html"
    form_class = PropertyForm
    success_url = reverse_lazy("owner_dashboard")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["owner"] = self.request.user
        return kwargs

    def form_valid(self, form):
        form.save()
        messages.success(self.request, "Property submitted successfully.")
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, "Please review the errors below.")
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get("form")
        if form is not None:
            context["amenity_choices"] = form.fields["amenities"].choices
        else:
            context["amenity_choices"] = AMENITY_CHOICES
        return context


@method_decorator(owner_required, name="dispatch")
class OwnerPropertyUpdateView(FormView):
    template_name = "owner/edit_property.html"
    form_class = PropertyForm
    success_url = reverse_lazy("owner_dashboard")

    def dispatch(self, request, *args, **kwargs):
        self.pg = get_object_or_404(PG, id=kwargs["pg_id"], owner=request.user)
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["owner"] = self.request.user
        kwargs["instance"] = self.pg
        return kwargs

    def form_valid(self, form):
        form.save()
        messages.success(self.request, f"{self.pg.pg_name} updated successfully.")
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, "Please correct the highlighted errors before saving.")
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["pg"] = self.pg
        context["existing_images"] = self.pg.images.order_by("created_at", "id")
        form = context.get("form")
        context["show_delete_images"] = bool(form and "delete_images" in form.fields)
        return context


@method_decorator(owner_required, name="dispatch")
class OwnerBookingDecisionView(View):
    http_method_names = ["post"]
    service_class = OwnerBookingActionService

    def get_service(self) -> OwnerBookingActionService:
        return self.service_class(self.request.user)

    def post(self, request, booking_id):
        booking = get_object_or_404(
            Booking.objects.select_related("bed__room__pg", "bed"),
            id=booking_id,
        )
        action = request.POST.get("action")
        if action not in {"approve", "cancel"}:
            messages.error(request, "Invalid action requested.")
            return redirect("owner_dashboard")

        service = self.get_service()
        try:
            outcome = service.approve(booking) if action == "approve" else service.cancel(booking)
        except PermissionError:
            messages.error(request, "You can only manage bookings for your own properties.")
            return redirect("owner_dashboard")

        notifier = getattr(messages, outcome.level, messages.info)
        notifier(request, outcome.message)
        return redirect("owner_dashboard")


@method_decorator(owner_required, name="dispatch")
class OwnerRoomCreateView(View):
    http_method_names = ["post"]
    service_class = OwnerInventoryService

    def get_service(self) -> OwnerInventoryService:
        return self.service_class(self.request.user)

    def post(self, request, pg_id):
        pg = get_object_or_404(PG, id=pg_id, owner=request.user)
        service = self.get_service()
        success, form, room = service.create_room(pg, request.POST)
        if success:
            capacity = room.share_capacity
            if capacity:
                messages.success(
                    request,
                    f"Room {room.room_number} added to {pg.pg_name} with {capacity} bed"
                    f"{'s' if capacity != 1 else ''} automatically configured.",
                )
            else:
                messages.success(request, f"Room {room.room_number} added to {pg.pg_name}.")
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
        return redirect("owner_dashboard")


@method_decorator(owner_required, name="dispatch")
class OwnerBedCreateView(View):
    http_method_names = ["post"]
    service_class = OwnerInventoryService

    def get_service(self) -> OwnerInventoryService:
        return self.service_class(self.request.user)

    def post(self, request, pg_id):
        pg = get_object_or_404(PG, id=pg_id, owner=request.user)
        service = self.get_service()
        success, form, bed = service.create_bed(pg, request.POST)
        if success:
            messages.success(request, f"Bed {bed.bed_identifier} added to Room {bed.room.room_number}.")
        else:
            for errors in form.errors.values():
                for error in errors:
                    messages.error(request, error)
        return redirect("owner_dashboard")


@method_decorator(owner_required, name="dispatch")
class OwnerOfflineBookingView(FormView):
    template_name = "owner/offline_booking.html"
    form_class = OfflineBookingForm
    success_url = reverse_lazy("owner_dashboard")
    service_class = OfflineBookingService

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["owner"] = self.request.user
        return kwargs

    def get_service(self) -> OfflineBookingService:
        return self.service_class(self.request.user)

    def form_valid(self, form):
        service = self.get_service()
        bed = form.cleaned_data["bed"]
        if not service.ensure_bed_available(bed):
            form.add_error("bed", "Selected bed has already been booked.")
            return self.form_invalid(form)

        try:
            occupant = service.resolve_or_create_occupant(
                first_name=form.cleaned_data["first_name"],
                last_name=form.cleaned_data["last_name"],
                email=form.cleaned_data["email"],
                age=form.cleaned_data.get("age"),
                gender=form.cleaned_data.get("gender") or None,
                occupation=form.cleaned_data.get("occupation") or None,
                contact=form.cleaned_data.get("contact_number"),
            )
        except ValueError as exc:
            form.add_error("email", str(exc))
            return self.form_invalid(form)

        try:
            booking = service.create_booking(bed, occupant)
        except PGEligibilityError as exc:
            form.add_error("gender", str(exc))
            return self.form_invalid(form)
        except ValueError:
            form.add_error("bed", "Selected bed has already been booked.")
            return self.form_invalid(form)
        messages.success(
            self.request,
            f"Offline booking created for {booking.user.get_full_name() or booking.user.username}.",
        )
        return super().form_valid(form)

    def form_invalid(self, form):
        messages.error(self.request, "Unable to create offline booking. Please correct the errors below.")
        return super().form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = context.get("form")
        if form is not None:
            context["has_available_beds"] = form.fields["bed"].queryset.exists()
        else:
            context["has_available_beds"] = False
        return context


class SplashView(TemplateView):
    template_name = "public/splash.html"


class HomeView(TemplateView):
    template_name = "public/home.html"
    catalog_service_class = PGCatalogService

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and getattr(request.user, "user_type", "") == "owner":
            return redirect("owner_dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get_catalog_service(self) -> PGCatalogService:
        return self.catalog_service_class()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        service = self.get_catalog_service()
        filters = service.build_filters(self.request.GET)
        context.update(
            {
                "pgs": service.get_catalog(filters),
                "areas": service.available_areas(),
                "pg_type_choices": PG.PG_TYPE_CHOICES,
                "selected_pg_type": filters.pg_type,
                "room_type_choices": Room.ROOM_TYPE_CHOICES,
                "selected_room_type": filters.room_type,
            }
        )
        context["selected_area"] = filters.area
        context["selected_max_price"] = (
            str(filters.max_price) if filters.max_price is not None else self.request.GET.get("max_price", "")
        )
        return context


class AboutView(TemplateView):
    template_name = "public/about.html"


class ContactView(TemplateView):
    template_name = "public/contact.html"


class LoginView(FormView):
    template_name = "auth/login.html"
    form_class = EmailOrUsernameAuthenticationForm
    success_url = reverse_lazy("home")

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["request"] = self.request
        return kwargs

    def get_success_url(self):
        redirect_to = self.request.POST.get("next") or self.request.GET.get("next")
        user = getattr(self.request, "user", None)
        is_owner = bool(user and user.is_authenticated and getattr(user, "user_type", "") == "owner")
        if redirect_to and url_has_allowed_host_and_scheme(redirect_to, allowed_hosts={self.request.get_host()}):
            if is_owner:
                target_path = urlsplit(redirect_to).path or redirect_to
                home_path = str(reverse_lazy("home"))
                home_variants = {home_path, home_path.lstrip("/")}
                home_variants.add(home_path.strip("/"))
                allowed_paths = {"", "/"}
                allowed_paths.update(home_variants)
                if target_path not in allowed_paths:
                    return redirect_to
                return str(reverse_lazy("owner_dashboard"))
            return redirect_to
        if is_owner:
            return str(reverse_lazy("owner_dashboard"))
        return super().get_success_url()

    def form_valid(self, form):
        login(self.request, form.get_user())
        return super().form_valid(form)

    def form_invalid(self, form):
        if getattr(form, "inactive_user", None) is not None:
            self.request.session["pending_verification_email"] = form.inactive_user.email.strip().lower()
            messages.warning(
                self.request,
                "Please verify your email address before logging in.",
            )
            return redirect("verify_email")
        messages.error(self.request, "Invalid username or password.")
        return self.render_to_response(self.get_context_data(form=form))


class LogoutView(RedirectView):
    pattern_name = "home"
    http_method_names = ["post"]

    def post(self, request, *args, **kwargs):
        logout(request)
        return super().post(request, *args, **kwargs)


class RegisterView(FormView):
    template_name = "auth/register.html"
    form_class = RegisterForm
    success_url = reverse_lazy("verify_email")

    def form_valid(self, form):
        user = form.save()
        self.request.session["pending_verification_email"] = user.email.strip().lower()
        try:
            EmailVerificationService.issue_and_send(
                email=user.email,
                purpose=EmailVerificationCode.PURPOSE_REGISTER,
                user=user,
            )
        except EmailSendError as exc:
            messages.error(
                self.request,
                f"{exc} Your account was created — click Resend code once email delivery is ready.",
            )
        except OTPRateLimitError as exc:
            messages.warning(self.request, str(exc))
        else:
            messages.success(
                self.request,
                "We sent a 6-digit verification code to your email. Enter it below to activate your account.",
            )
        return redirect("verify_email")

    def form_invalid(self, form):
        messages.error(self.request, "Please correct the highlighted errors.")
        return self.render_to_response(self.get_context_data(form=form))


class VerifyEmailView(TemplateView):
    template_name = "auth/verify_email.html"
    SESSION_KEY = "pending_verification_email"

    def _session_email(self) -> str:
        return (self.request.session.get(self.SESSION_KEY) or "").strip().lower()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        email = self._session_email()
        form = kwargs.get("form")
        if form is None:
            form = VerifyEmailForm(require_email=not email, initial={"email": email})
        context.update({"form": form, "verification_email": email})
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action", "verify")
        session_email = self._session_email()
        submitted_email = (request.POST.get("email") or "").strip().lower()
        email = session_email or submitted_email

        if action == "resend":
            if not email:
                messages.error(request, "Please enter the email address you registered with.")
                return redirect("verify_email")
            request.session[self.SESSION_KEY] = email
            user = User.objects.filter(email__iexact=email, is_active=False).first()
            if user is not None:
                try:
                    EmailVerificationService.issue_and_send(
                        email=user.email,
                        purpose=EmailVerificationCode.PURPOSE_REGISTER,
                        user=user,
                    )
                except EmailSendError as exc:
                    messages.error(request, str(exc))
                    return redirect("verify_email")
                except OTPRateLimitError as exc:
                    messages.warning(request, str(exc))
                    return redirect("verify_email")
            messages.success(
                request,
                "If an unverified account exists for that email, a new verification code has been sent.",
            )
            return redirect("verify_email")

        form = VerifyEmailForm(request.POST, require_email=not session_email)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        target_email = session_email or form.cleaned_data.get("email") or ""
        try:
            record = EmailVerificationService.verify_code(
                email=target_email,
                purpose=EmailVerificationCode.PURPOSE_REGISTER,
                code=form.cleaned_data["code"],
                consume=True,
            )
        except OTPInvalidError as exc:
            form.add_error("code", str(exc))
            return self.render_to_response(self.get_context_data(form=form))

        user = record.user or User.objects.filter(email__iexact=target_email).first()
        if user is None:
            form.add_error("code", "Unable to activate this account. Please register again.")
            return self.render_to_response(self.get_context_data(form=form))

        if not user.is_active:
            user.is_active = True
            user.save(update_fields=["is_active"])
        request.session.pop(self.SESSION_KEY, None)
        messages.success(request, "Your email is verified! You can now log in.")
        return redirect("login")


FORGOT_PASSWORD_GENERIC_MESSAGE = (
    "If an account exists for that email address, we've sent a 6-digit verification code."
)


class ForgotPasswordRequestView(FormView):
    template_name = "auth/password_reset.html"
    form_class = ForgotPasswordRequestForm
    success_url = reverse_lazy("password_reset_verify")

    def form_valid(self, form):
        email = form.cleaned_data["email"]
        self.request.session["password_reset_email"] = email
        self.request.session.pop("password_reset_verified", None)

        user = User.objects.filter(email__iexact=email, is_active=True).first()
        if user is not None:
            try:
                EmailVerificationService.issue_and_send(
                    email=user.email,
                    purpose=EmailVerificationCode.PURPOSE_PASSWORD_RESET,
                    user=user,
                )
            except EmailSendError as exc:
                messages.error(self.request, f"{exc} You can try resending the code below.")
                return redirect("password_reset_verify")
            except OTPRateLimitError:
                # Keep the response identical to avoid leaking whether the email is registered.
                pass

        messages.success(self.request, FORGOT_PASSWORD_GENERIC_MESSAGE)
        return redirect("password_reset_verify")


class ForgotPasswordVerifyCodeView(TemplateView):
    template_name = "auth/password_reset_verify.html"
    EMAIL_SESSION_KEY = "password_reset_email"
    VERIFIED_SESSION_KEY = "password_reset_verified"

    def dispatch(self, request, *args, **kwargs):
        self.reset_email = (request.session.get(self.EMAIL_SESSION_KEY) or "").strip().lower()
        if not self.reset_email:
            messages.info(request, "Please enter your email address first.")
            return redirect("password_reset")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = kwargs.get("form") or VerificationCodeForm()
        context.update({"form": form, "reset_email": self.reset_email})
        return context

    def post(self, request, *args, **kwargs):
        if request.POST.get("action") == "resend":
            user = User.objects.filter(email__iexact=self.reset_email, is_active=True).first()
            if user is not None:
                try:
                    EmailVerificationService.issue_and_send(
                        email=user.email,
                        purpose=EmailVerificationCode.PURPOSE_PASSWORD_RESET,
                        user=user,
                    )
                except EmailSendError as exc:
                    messages.error(request, str(exc))
                    return redirect("password_reset_verify")
                except OTPRateLimitError:
                    pass
            messages.success(request, FORGOT_PASSWORD_GENERIC_MESSAGE)
            return redirect("password_reset_verify")

        form = VerificationCodeForm(request.POST)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        try:
            record = EmailVerificationService.verify_code(
                email=self.reset_email,
                purpose=EmailVerificationCode.PURPOSE_PASSWORD_RESET,
                code=form.cleaned_data["code"],
                consume=True,
            )
        except OTPInvalidError as exc:
            form.add_error("code", str(exc))
            return self.render_to_response(self.get_context_data(form=form))

        user = record.user or User.objects.filter(email__iexact=self.reset_email, is_active=True).first()
        if user is None:
            form.add_error("code", "Invalid verification code. Please request a new code.")
            return self.render_to_response(self.get_context_data(form=form))

        request.session[self.VERIFIED_SESSION_KEY] = {
            "user_id": user.id,
            "email": self.reset_email,
            "verified_at": int(timezone.now().timestamp()),
        }
        messages.success(request, "Code verified. Choose a new password below.")
        return redirect("password_reset_confirm_code")


class ForgotPasswordSetNewView(TemplateView):
    template_name = "auth/password_reset_new.html"
    EMAIL_SESSION_KEY = "password_reset_email"
    VERIFIED_SESSION_KEY = "password_reset_verified"

    def _get_verified_user(self):
        grant = self.request.session.get(self.VERIFIED_SESSION_KEY)
        if not isinstance(grant, dict):
            return None
        verified_at = grant.get("verified_at")
        max_age = int(getattr(settings, "EMAIL_OTP_EXPIRY_MINUTES", 10)) * 60
        if not isinstance(verified_at, int) or int(timezone.now().timestamp()) - verified_at > max_age:
            return None
        user_id = grant.get("user_id")
        if not user_id:
            return None
        return User.objects.filter(id=user_id, is_active=True).first()

    def dispatch(self, request, *args, **kwargs):
        self.reset_user = self._get_verified_user()
        if self.reset_user is None:
            request.session.pop(self.VERIFIED_SESSION_KEY, None)
            messages.error(request, "Your reset session expired. Please request a new verification code.")
            return redirect("password_reset")
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        form = kwargs.get("form") or SetNewPasswordForm(user=self.reset_user)
        context.update({"form": form})
        return context

    def post(self, request, *args, **kwargs):
        form = SetNewPasswordForm(request.POST, user=self.reset_user)
        if not form.is_valid():
            return self.render_to_response(self.get_context_data(form=form))

        self.reset_user.set_password(form.cleaned_data["new_password1"])
        self.reset_user.save(update_fields=["password"])
        request.session.pop(self.VERIFIED_SESSION_KEY, None)
        request.session.pop(self.EMAIL_SESSION_KEY, None)
        messages.success(request, "Your password has been reset. You can now log in.")
        return redirect("login")


@method_decorator(login_required(login_url="login"), name="dispatch")
class ChangePasswordCodeView(TemplateView):
    template_name = "auth/change_password.html"
    SESSION_KEY = "password_change_code_sent"

    def _back_url_name(self) -> str:
        return "owner_dashboard" if getattr(self.request.user, "user_type", "") == "owner" else "student_profile"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        code_sent = bool(self.request.session.get(self.SESSION_KEY))
        request_form = kwargs.get("request_form") or ChangePasswordCodeRequestForm(user=self.request.user)
        confirm_form = kwargs.get("confirm_form") or ChangePasswordConfirmForm(user=self.request.user)
        context.update(
            {
                "code_sent": code_sent,
                "request_form": request_form,
                "confirm_form": confirm_form,
                "back_url_name": self._back_url_name(),
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action", "send_code")
        if action in {"send_code", "resend"}:
            if action == "resend":
                if not request.session.get(self.SESSION_KEY):
                    messages.error(request, "Please confirm your current password first.")
                    return redirect("change_password")
            else:
                request_form = ChangePasswordCodeRequestForm(request.POST, user=request.user)
                if not request_form.is_valid():
                    return self.render_to_response(self.get_context_data(request_form=request_form))

            if not request.user.email:
                messages.error(request, "No email address is set on your account.")
                return redirect("change_password")

            try:
                EmailVerificationService.issue_and_send(
                    email=request.user.email,
                    purpose=EmailVerificationCode.PURPOSE_PASSWORD_CHANGE,
                    user=request.user,
                )
            except EmailSendError as exc:
                request.session[self.SESSION_KEY] = True
                messages.error(request, f"{exc} Please click Resend code to try again.")
                return redirect("change_password")
            except OTPRateLimitError as exc:
                request.session[self.SESSION_KEY] = True
                messages.warning(request, str(exc))
                return redirect("change_password")

            request.session[self.SESSION_KEY] = True
            messages.success(
                request,
                f"We sent a 6-digit verification code to {request.user.email}.",
            )
            return redirect("change_password")

        confirm_form = ChangePasswordConfirmForm(request.POST, user=request.user)
        if not confirm_form.is_valid():
            request.session[self.SESSION_KEY] = True
            return self.render_to_response(self.get_context_data(confirm_form=confirm_form))

        try:
            EmailVerificationService.verify_code(
                email=request.user.email,
                purpose=EmailVerificationCode.PURPOSE_PASSWORD_CHANGE,
                code=confirm_form.cleaned_data["code"],
                consume=True,
            )
        except OTPInvalidError as exc:
            confirm_form.add_error("code", str(exc))
            request.session[self.SESSION_KEY] = True
            return self.render_to_response(self.get_context_data(confirm_form=confirm_form))

        request.user.set_password(confirm_form.cleaned_data["new_password1"])
        request.user.save(update_fields=["password"])
        update_session_auth_hash(request, request.user)
        request.session.pop(self.SESSION_KEY, None)
        messages.success(request, "Your password has been updated successfully.")
        return redirect(self._back_url_name())


class PGDetailView(DetailView):
    template_name = "pg/detail.html"
    model = PG
    context_object_name = "pg"
    service_class = PGDetailService

    def get_queryset(self):
        return super().get_queryset().prefetch_related("images")

    def get_review_service(self) -> ReviewService:
        return ReviewService(self.request.user)

    def get_context_data(self, **kwargs):
        review_form = kwargs.pop("review_form", None)
        user_review = kwargs.pop("user_review", None)
        review_eligibility = kwargs.pop("review_eligibility", None)

        context = super().get_context_data(**kwargs)
        user = self.request.user
        is_pg_owner = bool(
            user.is_authenticated
            and getattr(user, "user_type", None) == "owner"
            and self.object.owner_id == user.id
        )
        service = self.service_class(self.object)
        context.update(service.build_context(include_occupants=is_pg_owner))

        review_service = self.get_review_service()
        if review_eligibility is None:
            review_eligibility = review_service.eligibility(self.object)
        if user_review is None:
            user_review = review_service.user_review(self.object)

        if review_eligibility.can_review:
            review_form = review_form or review_service.form(self.object)
        else:
            review_form = None

        context.update(
            {
                "review_form": review_form,
                "user_review": user_review,
                "user_can_review": review_eligibility.can_review,
                "review_eligibility_reason": review_eligibility.reason,
            }
        )
        return context

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        review_service = self.get_review_service()
        existing_review = review_service.user_review(self.object)
        success, form, review, eligibility = review_service.save(self.object, request.POST)

        if success:
            if existing_review:
                messages.success(request, "Your review has been updated.")
            else:
                messages.success(request, "Thanks for reviewing this property!")
            return redirect(request.path)

        if not eligibility.can_review:
            if eligibility.reason:
                messages.error(request, eligibility.reason)
            else:
                messages.error(request, "You are not allowed to review this property.")
            return redirect(request.path)

        context = self.get_context_data(
            review_form=form,
            user_review=existing_review,
            review_eligibility=eligibility,
        )
        return self.render_to_response(context)


__all__ = [
    "BookingRequestView",
    "BookingSuccessView",
    "StudentProfileView",
    "StudentBookingsView",
    "StudentBookingUpdateDatesView",
    "StudentBookingCancelView",
    "BedAvailabilityToggleView",
    "OwnerDashboardView",
    "OwnerPropertyCreateView",
    "OwnerPropertyUpdateView",
    "OwnerBookingDecisionView",
    "OwnerRoomCreateView",
    "OwnerBedCreateView",
    "OwnerOfflineBookingView",
    "SplashView",
    "HomeView",
    "AboutView",
    "ContactView",
    "LoginView",
    "LogoutView",
    "RegisterView",
    "VerifyEmailView",
    "ForgotPasswordRequestView",
    "ForgotPasswordVerifyCodeView",
    "ForgotPasswordSetNewView",
    "ChangePasswordCodeView",
    "PGDetailView",
]
