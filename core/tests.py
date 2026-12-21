from __future__ import annotations

import io
import json
import re
from contextlib import redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
import urllib.error
from unittest.mock import MagicMock, patch

from django.contrib.messages import constants as message_constants
from django.test import TestCase, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from .forms import OfflineBookingForm, PropertyForm
from .models import PG, Bed, Booking, EmailVerificationCode, Room, User
from .services import (
    BookingMutationService,
    BookingRequestService,
    EmailSendError,
    EmailVerificationService,
    OTPInvalidError,
    OTPRateLimitError,
    OfflineBookingService,
    OwnerBookingActionService,
    PGEligibilityError,
    send_transactional_email,
)


class AuthAndRegistrationFlowTests(TestCase):
    def setUp(self) -> None:
        self.student = User.objects.create_user(
            username="student_one",
            email="student1@example.com",
            password="StrongPassword123!",
            user_type="student",
            first_name="Student",
            last_name="One",
        )

    def test_duplicate_email_rejected_on_register(self) -> None:
        response = self.client.post(
            reverse("register"),
            {
                "username": "another_username",
                "email": "STUDENT1@example.com",
                "first_name": "New",
                "last_name": "User",
                "age": "21",
                "contact_number": "9876543210",
                "user_type": "student",
                "occupation": "student",
                "password1": "StrongPassword123!",
                "password2": "StrongPassword123!",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "An account with this email address already exists.")
        self.assertEqual(User.objects.filter(username="another_username").count(), 0)

    def test_login_accepts_email_or_username(self) -> None:
        resp_email = self.client.post(
            reverse("login"),
            {"username": "STUDENT1@example.com", "password": "StrongPassword123!"},
        )
        self.assertRedirects(resp_email, reverse("home"))
        self.client.logout()

        resp_username = self.client.post(
            reverse("login"),
            {"username": "student_one", "password": "StrongPassword123!"},
        )
        self.assertRedirects(resp_username, reverse("home"))

    def test_logout_requires_post(self) -> None:
        self.client.force_login(self.student)
        get_resp = self.client.get(reverse("logout"))
        self.assertEqual(get_resp.status_code, 405)

        post_resp = self.client.post(reverse("logout"))
        self.assertRedirects(post_resp, reverse("home"))


class BookingAndOwnershipFlowTests(TestCase):
    def setUp(self) -> None:
        self.owner_a = User.objects.create_user(
            username="owner_a",
            email="ownera@example.com",
            password="StrongPassword123!",
            user_type="owner",
        )
        self.owner_b = User.objects.create_user(
            username="owner_b",
            email="ownerb@example.com",
            password="StrongPassword123!",
            user_type="owner",
        )
        self.student = User.objects.create_user(
            username="stu_a",
            email="stua@example.com",
            password="StrongPassword123!",
            user_type="student",
            first_name="Existing",
            last_name="Student",
        )
        self.pg = PG.objects.create(
            owner=self.owner_a,
            pg_name="Sunrise PG",
            address="123 Main St, Bangalore - 560034",
            area="Koramangala",
            amenities="WiFi, AC",
            deposit=Decimal("5000.00"),
            lock_in_period=3,
        )
        self.room = Room.objects.create(
            pg=self.pg,
            room_number="101",
            room_type="2-sharing",
            price_per_bed=Decimal("8500.00"),
        )
        self.bed = Bed.objects.create(room=self.room, bed_identifier="A", is_available=True)

    def test_booking_success_only_accessible_to_booker_and_pg_owner(self) -> None:
        booking = Booking.objects.create(
            user=self.student,
            bed=self.bed,
            booking_type="Online",
            status="pending",
            check_in=timezone.now().date(),
            check_out=timezone.now().date() + timedelta(days=90),
        )
        url = reverse("booking_success", kwargs={"booking_id": booking.id})

        self.client.force_login(self.owner_b)
        resp_other_owner = self.client.get(url)
        self.assertRedirects(resp_other_owner, reverse("owner_dashboard"))

        self.client.force_login(self.owner_a)
        resp_pg_owner = self.client.get(url)
        self.assertEqual(resp_pg_owner.status_code, 200)

        self.client.force_login(self.student)
        resp_student = self.client.get(url)
        self.assertEqual(resp_student.status_code, 200)

    def test_property_form_preserves_existing_amenities_on_edit(self) -> None:
        form = PropertyForm(instance=self.pg, owner=self.owner_a)
        self.assertEqual(form.initial.get("amenities"), ["WiFi", "AC"])

    def test_starting_payment_is_fixed_one_month_rent_plus_deposit(self) -> None:
        self.client.force_login(self.student)
        resp = self.client.get(reverse("booking", kwargs={"bed_id": self.bed.id}))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["monthly_rent"], Decimal("8500.00"))
        self.assertEqual(resp.context["total_amount"], Decimal("13500.00"))
        self.assertContains(resp, "Starting Rent (1 Month)")
        self.assertContains(resp, "Total Rent for Stay")
        self.assertNotContains(resp, "Daily Rent")

    def test_calendar_month_and_partial_month_stay_rent_calculations(self) -> None:
        rent = Decimal("5000.00")
        # 28, 29, 30, and 31-day single calendar months all cost exactly 1x monthly rent
        self.assertEqual(
            BookingRequestService.calculate_stay_summary(rent, date(2026, 2, 1), date(2026, 3, 1)).stay_rent,
            Decimal("5000"),
        )
        self.assertEqual(
            BookingRequestService.calculate_stay_summary(rent, date(2024, 2, 1), date(2024, 3, 1)).stay_rent,
            Decimal("5000"),
        )
        self.assertEqual(
            BookingRequestService.calculate_stay_summary(rent, date(2026, 4, 1), date(2026, 5, 1)).stay_rent,
            Decimal("5000"),
        )
        self.assertEqual(
            BookingRequestService.calculate_stay_summary(rent, date(2026, 1, 1), date(2026, 2, 1)).stay_rent,
            Decimal("5000"),
        )
        # 2 calendar months (Nov 27 -> Jan 27 = 61 days) costs exactly 2x monthly rent
        two_months = BookingRequestService.calculate_stay_summary(rent, date(2026, 11, 27), date(2027, 1, 27))
        self.assertEqual(two_months.stay_rent, Decimal("10000"))
        self.assertEqual(two_months.duration_label, "2 months (61 days)")
        # 1 month + half of Feb (28 days -> 14 days = 0.5 month) = 7500
        partial = BookingRequestService.calculate_stay_summary(rent, date(2026, 1, 1), date(2026, 2, 15))
        self.assertEqual(partial.stay_rent, Decimal("7500"))

    def test_zero_deposit_treated_as_not_applicable(self) -> None:
        self.pg.deposit = Decimal("0.00")
        self.pg.save(update_fields=["deposit"])
        quote = BookingRequestService(self.student).build_quote(self.bed)
        self.assertFalse(quote.deposit_applicable)
        self.assertEqual(quote.security_deposit, Decimal("0"))
        self.assertEqual(quote.total_amount, Decimal("8500.00"))

    def test_expired_active_booking_auto_completes_and_frees_bed(self) -> None:
        today = timezone.now().date()
        self.bed.is_available = False
        self.bed.save(update_fields=["is_available"])
        booking = Booking.objects.create(
            user=self.student,
            bed=self.bed,
            booking_type="Online",
            status="active",
            check_in=today - timedelta(days=40),
            check_out=today - timedelta(days=2),
        )

        new_status = booking.refresh_status(persist=True)
        self.bed.refresh_from_db()
        self.assertEqual(new_status, "completed")
        self.assertTrue(self.bed.is_available)

    def test_completed_booking_cannot_be_cancelled(self) -> None:
        today = timezone.now().date()
        booking = Booking.objects.create(
            user=self.student,
            bed=self.bed,
            booking_type="Online",
            status="completed",
            check_in=today - timedelta(days=40),
            check_out=today - timedelta(days=2),
        )
        self.bed.is_available = False
        self.bed.save(update_fields=["is_available"])

        self.client.force_login(self.student)
        resp = self.client.post(reverse("student_booking_cancel", kwargs={"booking_id": booking.id}))
        self.assertRedirects(resp, reverse("student_bookings"))
        self.bed.refresh_from_db()
        booking.refresh_from_db()
        self.assertEqual(booking.status, "completed")
        self.assertFalse(self.bed.is_available)

    def test_lock_in_booking_allows_valid_date_extension(self) -> None:
        today = timezone.now().date()
        booking = Booking.objects.create(
            user=self.student,
            bed=self.bed,
            booking_type="Online",
            status="upcoming",
            check_in=today + timedelta(days=2),
            check_out=today + timedelta(days=100),
        )
        service = BookingMutationService(self.student)
        form = service.update_dates(
            booking,
            {
                "check_in": (today + timedelta(days=2)).isoformat(),
                "check_out": (today + timedelta(days=140)).isoformat(),
            },
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_offline_booking_rejects_owner_email_and_preserves_student_profile(self) -> None:
        service = OfflineBookingService(self.owner_a)
        with self.assertRaises(ValueError):
            service.resolve_or_create_occupant(
                first_name="Fake",
                last_name="Name",
                email="OwnerA@example.com",
                age=30,
                gender="male",
                occupation="working",
                contact="9876543210",
            )

        occupant = service.resolve_or_create_occupant(
            first_name="Overwritten",
            last_name="Name",
            email="STUA@example.com",
            age=22,
            gender="male",
            occupation="student",
            contact="9876543210",
        )
        self.assertEqual(occupant.id, self.student.id)
        self.assertEqual(occupant.first_name, "Existing")
        self.assertEqual(occupant.contact_number, "9876543210")

    def test_error_message_tag_maps_to_bootstrap_danger(self) -> None:
        from django.conf import settings

        self.assertEqual(settings.MESSAGE_TAGS[message_constants.ERROR], "danger")


class PrivacyBookingRulesAndStaleDataTests(TestCase):
    def setUp(self) -> None:
        self.owner_a = User.objects.create_user(
            username="owner_main",
            email="owner_main@example.com",
            password="StrongPassword123!",
            user_type="owner",
        )
        self.owner_b = User.objects.create_user(
            username="owner_other",
            email="owner_other@example.com",
            password="StrongPassword123!",
            user_type="owner",
        )
        self.male_student = User.objects.create_user(
            username="male_stu",
            email="male@example.com",
            password="StrongPassword123!",
            user_type="student",
            first_name="Arjun",
            last_name="Patel",
            age=22,
            occupation="student",
            gender="male",
        )
        self.female_student = User.objects.create_user(
            username="female_stu",
            email="female@example.com",
            password="StrongPassword123!",
            user_type="student",
            first_name="Riya",
            last_name="Verma",
            age=23,
            occupation="working",
            gender="female",
        )
        self.nb_student = User.objects.create_user(
            username="nb_stu",
            email="nb@example.com",
            password="StrongPassword123!",
            user_type="student",
            gender="non_binary",
        )
        self.unspecified_student = User.objects.create_user(
            username="empty_stu",
            email="empty@example.com",
            password="StrongPassword123!",
            user_type="student",
            gender=None,
        )
        self.boys_pg = PG.objects.create(
            owner=self.owner_a,
            pg_name="Boys Haven",
            address="10 Oak St, Pune - 411001",
            area="Kothrud",
            pg_type="boys",
            amenities="WiFi",
            lock_in_period=0,
        )
        self.girls_pg = PG.objects.create(
            owner=self.owner_a,
            pg_name="Girls Nest",
            address="20 Pine St, Pune - 411001",
            area="Kothrud",
            pg_type="girls",
            amenities="WiFi",
            lock_in_period=0,
        )
        self.coed_pg = PG.objects.create(
            owner=self.owner_a,
            pg_name="Coed Hub",
            address="30 Elm St, Pune - 411001",
            area="Kothrud",
            pg_type="coed",
            amenities="WiFi",
            lock_in_period=0,
        )
        self.boys_room = Room.objects.create(
            pg=self.boys_pg, room_number="B1", room_type="2-sharing", price_per_bed=Decimal("6000.00")
        )
        self.boys_bed_a = Bed.objects.create(room=self.boys_room, bed_identifier="A", is_available=True)
        self.boys_bed_b = Bed.objects.create(room=self.boys_room, bed_identifier="B", is_available=True)

        self.girls_room = Room.objects.create(
            pg=self.girls_pg, room_number="G1", room_type="2-sharing", price_per_bed=Decimal("6500.00")
        )
        self.girls_bed_a = Bed.objects.create(room=self.girls_room, bed_identifier="A", is_available=True)
        self.girls_bed_b = Bed.objects.create(room=self.girls_room, bed_identifier="B", is_available=True)

        self.coed_room = Room.objects.create(
            pg=self.coed_pg, room_number="C1", room_type="2-sharing", price_per_bed=Decimal("7000.00")
        )
        self.coed_bed_a = Bed.objects.create(room=self.coed_room, bed_identifier="A", is_available=True)
        self.coed_bed_b = Bed.objects.create(room=self.coed_room, bed_identifier="B", is_available=True)

    def test_pg_detail_shows_occupants_only_to_pg_owner(self) -> None:
        today = timezone.now().date()
        self.girls_bed_a.is_available = False
        self.girls_bed_a.save(update_fields=["is_available"])
        Booking.objects.create(
            user=self.female_student,
            bed=self.girls_bed_a,
            booking_type="Online",
            status="active",
            check_in=today - timedelta(days=5),
            check_out=today + timedelta(days=25),
        )
        self.girls_bed_b.is_available = False
        self.girls_bed_b.save(update_fields=["is_available"])
        Booking.objects.create(
            user=self.female_student,
            bed=self.girls_bed_b,
            booking_type="Online",
            status="pending",
            check_in=today + timedelta(days=1),
            check_out=today + timedelta(days=30),
        )

        url = reverse("pg_detail", kwargs={"pk": self.girls_pg.id})

        for viewer in (None, self.male_student, self.owner_b):
            self.client.logout()
            if viewer is not None:
                self.client.force_login(viewer)
            resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200)
            self.assertFalse(resp.context["can_view_occupants"])
            self.assertNotContains(resp, "Riya Verma")
            self.assertNotContains(resp, "Age: 23")
            self.assertNotContains(resp, "Working Professional")
            self.assertNotContains(resp, "Current Roommates")
            self.assertNotContains(resp, "Awaiting owner approval for recent booking request.")
            self.assertContains(resp, "Unavailable")

        self.client.force_login(self.owner_a)
        owner_resp = self.client.get(url)
        self.assertEqual(owner_resp.status_code, 200)
        self.assertTrue(owner_resp.context["can_view_occupants"])
        self.assertContains(owner_resp, "Riya Verma")
        self.assertContains(owner_resp, "Age: 23")
        self.assertContains(owner_resp, "Working Professional")
        self.assertContains(owner_resp, "Current Roommates")
        self.assertContains(owner_resp, "Awaiting owner approval for recent booking request.")

    def test_active_stay_cannot_be_shortened_or_set_to_past_checkout(self) -> None:
        today = timezone.now().date()
        original_in = today - timedelta(days=10)
        original_out = today + timedelta(days=30)
        self.boys_bed_a.is_available = False
        self.boys_bed_a.save(update_fields=["is_available"])
        booking = Booking.objects.create(
            user=self.male_student,
            bed=self.boys_bed_a,
            booking_type="Online",
            status="active",
            check_in=original_in,
            check_out=original_out,
        )

        self.client.force_login(self.male_student)
        url = reverse("student_booking_update_dates", kwargs={"booking_id": booking.id})

        # Past check-out must be rejected and must not free the bed.
        resp_past = self.client.post(
            url,
            {"check_in": original_in.isoformat(), "check_out": (today - timedelta(days=1)).isoformat()},
            follow=True,
        )
        self.assertContains(resp_past, "Check-out date cannot be in the past for an active stay.")
        booking.refresh_from_db()
        self.boys_bed_a.refresh_from_db()
        self.assertEqual(booking.status, "active")
        self.assertEqual(booking.check_out, original_out)
        self.assertFalse(self.boys_bed_a.is_available)

        # Future check-out earlier than current check-out must also be rejected.
        resp_shorter = self.client.post(
            url,
            {"check_in": original_in.isoformat(), "check_out": (today + timedelta(days=10)).isoformat()},
            follow=True,
        )
        self.assertContains(resp_shorter, "An active stay cannot be shortened.")
        booking.refresh_from_db()
        self.assertEqual(booking.check_out, original_out)

        # Extending check-out is allowed.
        extended_out = today + timedelta(days=45)
        resp_extend = self.client.post(
            url,
            {"check_in": original_in.isoformat(), "check_out": extended_out.isoformat()},
            follow=True,
        )
        self.assertContains(resp_extend, "Booking dates updated.")
        booking.refresh_from_db()
        self.assertEqual(booking.check_out, extended_out)

    def test_pg_type_gender_restrictions_online_and_offline(self) -> None:
        today = timezone.now().date()
        check_in = today + timedelta(days=1)
        check_out = today + timedelta(days=31)

        # Online booking checks via view and service.
        for user in (self.female_student, self.nb_student, self.unspecified_student):
            self.client.force_login(user)
            resp = self.client.get(reverse("booking", kwargs={"bed_id": self.boys_bed_a.id}), follow=True)
            self.assertContains(resp, "Only Boys PG")
            with self.assertRaises(PGEligibilityError):
                BookingRequestService(user).create_booking(
                    self.boys_bed_a, check_in=check_in, check_out=check_out
                )

        for user in (self.male_student, self.nb_student, self.unspecified_student):
            self.client.force_login(user)
            resp = self.client.get(reverse("booking", kwargs={"bed_id": self.girls_bed_a.id}), follow=True)
            self.assertContains(resp, "Only Girls PG")
            with self.assertRaises(PGEligibilityError):
                BookingRequestService(user).create_booking(
                    self.girls_bed_a, check_in=check_in, check_out=check_out
                )

        # Matching genders succeed online.
        self.client.force_login(self.male_student)
        self.assertEqual(
            self.client.get(reverse("booking", kwargs={"bed_id": self.boys_bed_a.id})).status_code, 200
        )
        male_booking = BookingRequestService(self.male_student).create_booking(
            self.boys_bed_a, check_in=check_in, check_out=check_out
        )
        self.assertEqual(male_booking.status, "pending")

        self.client.force_login(self.female_student)
        female_booking = BookingRequestService(self.female_student).create_booking(
            self.girls_bed_a, check_in=check_in, check_out=check_out
        )
        self.assertEqual(female_booking.status, "pending")

        # Co-ed accepts non-binary and unspecified genders online.
        nb_booking = BookingRequestService(self.nb_student).create_booking(
            self.coed_bed_a, check_in=check_in, check_out=check_out
        )
        empty_booking = BookingRequestService(self.unspecified_student).create_booking(
            self.coed_bed_b, check_in=check_in, check_out=check_out
        )
        self.assertEqual(nb_booking.status, "pending")
        self.assertEqual(empty_booking.status, "pending")

        # Offline booking checks via view (no orphan user created on rejection).
        self.client.force_login(self.owner_a)
        offline_url = reverse("owner_add_offline_booking")
        for bad_gender in ("female", "non_binary", ""):
            resp = self.client.post(
                offline_url,
                {
                    "bed": self.boys_bed_b.id,
                    "first_name": "Test",
                    "last_name": "Guest",
                    "email": f"bad_{bad_gender or 'empty'}@example.com",
                    "gender": bad_gender,
                },
            )
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Only Boys PG")
            self.assertFalse(
                User.objects.filter(email=f"bad_{bad_gender or 'empty'}@example.com").exists()
            )

        # Existing female account cannot be booked offline into a Boys PG even if form says male.
        resp_existing = self.client.post(
            offline_url,
            {
                "bed": self.boys_bed_b.id,
                "first_name": "Riya",
                "last_name": "Verma",
                "email": self.female_student.email,
                "gender": "male",
            },
        )
        self.assertEqual(resp_existing.status_code, 200)
        self.assertContains(resp_existing, "Only Boys PG")

        # Direct OfflineBookingService check also enforces gender.
        with self.assertRaises(PGEligibilityError):
            OfflineBookingService(self.owner_a).create_booking(self.girls_bed_b, self.nb_student)

        # Matching offline booking succeeds.
        resp_ok = self.client.post(
            offline_url,
            {
                "bed": self.boys_bed_b.id,
                "first_name": "Karan",
                "last_name": "Shah",
                "email": "karan@example.com",
                "gender": "male",
            },
        )
        self.assertRedirects(resp_ok, reverse("owner_dashboard"))
        self.boys_bed_b.refresh_from_db()
        self.assertFalse(self.boys_bed_b.is_available)

    def test_bed_toggle_refuses_pending_upcoming_and_active_bookings(self) -> None:
        today = timezone.now().date()
        self.client.force_login(self.owner_a)
        toggle_url = reverse("bed_toggle_api", kwargs={"bed_id": self.boys_bed_a.id})

        for booking_status in ("pending", "upcoming", "active"):
            Booking.objects.filter(bed=self.boys_bed_a).delete()
            self.boys_bed_a.is_available = False
            self.boys_bed_a.save(update_fields=["is_available"])
            check_in = today + timedelta(days=5) if booking_status == "upcoming" else today - timedelta(days=2)
            booking = Booking.objects.create(
                user=self.male_student,
                bed=self.boys_bed_a,
                booking_type="Online",
                status=booking_status,
                check_in=check_in,
                check_out=today + timedelta(days=30),
            )
            resp = self.client.post(
                toggle_url,
                data=json.dumps({"is_available": True}),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 409)
            payload = resp.json()
            self.assertFalse(payload["success"])
            self.assertIn(booking_status, payload["error"])
            self.assertIn(str(booking.id), payload["error"])

            booking.refresh_from_db()
            self.boys_bed_a.refresh_from_db()
            self.assertEqual(booking.status, booking_status)
            self.assertFalse(self.boys_bed_a.is_available)

        # Once a stay has finished, toggling available succeeds and completes the stale booking.
        Booking.objects.filter(bed=self.boys_bed_a).delete()
        expired = Booking.objects.create(
            user=self.male_student,
            bed=self.boys_bed_a,
            booking_type="Online",
            status="active",
            check_in=today - timedelta(days=35),
            check_out=today - timedelta(days=1),
        )
        resp_ok = self.client.post(
            toggle_url,
            data=json.dumps({"is_available": True}),
            content_type="application/json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertTrue(resp_ok.json()["success"])
        expired.refresh_from_db()
        self.boys_bed_a.refresh_from_db()
        self.assertEqual(expired.status, "completed")
        self.assertTrue(self.boys_bed_a.is_available)

    def test_finished_stay_releases_bed_before_availability_and_offline_booking(self) -> None:
        today = timezone.now().date()

        def make_stale_stay():
            Booking.objects.filter(bed=self.boys_bed_a).delete()
            self.boys_bed_a.is_available = False
            self.boys_bed_a.save(update_fields=["is_available"])
            return Booking.objects.create(
                user=self.male_student,
                bed=self.boys_bed_a,
                booking_type="Online",
                status="active",
                check_in=today - timedelta(days=40),
                check_out=today - timedelta(days=2),
            )

        # 1. PG detail shows updated available_beds count on first load.
        stale = make_stale_stay()
        resp_detail = self.client.get(reverse("pg_detail", kwargs={"pk": self.boys_pg.id}))
        self.assertEqual(resp_detail.status_code, 200)
        room = list(resp_detail.context["rooms"])[0]
        self.assertEqual(room.available_beds, 2)
        stale.refresh_from_db()
        self.assertEqual(stale.status, "completed")

        # 2. Owner dashboard stats reflect released bed on first load.
        stale = make_stale_stay()
        self.client.force_login(self.owner_a)
        resp_dash = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(resp_dash.status_code, 200)
        self.assertEqual(resp_dash.context["stats"].occupied_beds, 0)
        stale.refresh_from_db()
        self.assertEqual(stale.status, "completed")

        # 3. Offline booking form and view include and book the released bed immediately.
        stale = make_stale_stay()
        form = OfflineBookingForm(owner=self.owner_a)
        self.assertIn(self.boys_bed_a, list(form.fields["bed"].queryset))
        stale.refresh_from_db()
        self.assertEqual(stale.status, "completed")

        stale = make_stale_stay()
        resp_offline = self.client.post(
            reverse("owner_add_offline_booking"),
            {
                "bed": self.boys_bed_a.id,
                "first_name": "Vikram",
                "last_name": "Rao",
                "email": "vikram@example.com",
                "gender": "male",
            },
        )
        self.assertRedirects(resp_offline, reverse("owner_dashboard"))
        stale.refresh_from_db()
        self.assertEqual(stale.status, "completed")
        self.assertTrue(
            Booking.objects.filter(bed=self.boys_bed_a, booking_type="Offline", status="active").exists()
        )

    def test_expired_pending_request_cannot_be_approved(self) -> None:
        today = timezone.now().date()
        self.boys_bed_a.is_available = False
        self.boys_bed_a.save(update_fields=["is_available"])
        booking = Booking.objects.create(
            user=self.male_student,
            bed=self.boys_bed_a,
            booking_type="Online",
            status="pending",
            check_in=today - timedelta(days=30),
            check_out=today - timedelta(days=1),
        )

        self.client.force_login(self.owner_a)
        dash_resp = self.client.get(reverse("owner_dashboard"))
        self.assertEqual(dash_resp.status_code, 200)
        dash_booking = [b for b in dash_resp.context["bookings"] if b.id == booking.id][0]
        self.assertTrue(dash_booking.is_expired_pending)
        self.assertFalse(dash_booking.can_approve)
        self.assertContains(dash_resp, "Check-out date has passed.")

        outcome = OwnerBookingActionService(self.owner_a).approve(booking)
        self.assertEqual(outcome.level, "error")
        booking.refresh_from_db()
        self.assertEqual(booking.status, "pending")

        post_resp = self.client.post(
            reverse("owner_booking_decision", kwargs={"booking_id": booking.id}),
            {"action": "approve"},
            follow=True,
        )
        self.assertContains(post_resp, "check-out date has already passed")
        booking.refresh_from_db()
        self.assertEqual(booking.status, "pending")


class EmailVerificationCodeTests(TestCase):
    def setUp(self) -> None:
        self.student = User.objects.create_user(
            username="otp_student",
            email="otp_student@example.com",
            password="InitialStrongPassword!9",
            user_type="student",
            is_active=True,
        )
        self.owner = User.objects.create_user(
            username="otp_owner",
            email="otp_owner@example.com",
            password="OwnerStrongPassword!9",
            user_type="owner",
            is_active=True,
        )

    @staticmethod
    def _extract_code(mock_send: MagicMock) -> str:
        text_body = mock_send.call_args.kwargs["text_body"]
        match = re.search(r"\b(\d{6})\b", text_body)
        assert match is not None, f"No 6-digit code found in email body: {text_body}"
        return match.group(1)

    @override_settings(
        BREVO_API_KEY="test-brevo-key",
        BREVO_API_URL="https://api.brevo.com/v3/smtp/email",
        DEFAULT_FROM_EMAIL="noreply@synca.test",
        BREVO_SENDER_NAME="Synca",
    )
    def test_brevo_https_api_sender_payload_and_errors(self) -> None:
        fake_response = MagicMock()
        fake_response.status = 201
        fake_response.__enter__.return_value = fake_response
        fake_response.__exit__.return_value = False

        with patch("core.services.urllib.request.urlopen", return_value=fake_response) as mock_open:
            send_transactional_email(
                to_email="user@example.com",
                subject="Verify",
                text_body="Code 123456",
                html_body="<p>Code 123456</p>",
            )
            req = mock_open.call_args.args[0]
            self.assertEqual(req.full_url, "https://api.brevo.com/v3/smtp/email")
            self.assertEqual(req.get_method(), "POST")
            self.assertEqual(req.headers["Api-key"], "test-brevo-key")
            body = json.loads(req.data.decode("utf-8"))
            self.assertEqual(body["sender"]["email"], "noreply@synca.test")
            self.assertEqual(body["to"], [{"email": "user@example.com"}])
            self.assertEqual(body["subject"], "Verify")
            self.assertEqual(body["textContent"], "Code 123456")

        with patch(
            "core.services.urllib.request.urlopen",
            side_effect=urllib.error.HTTPError(
                url="https://api.brevo.com/v3/smtp/email",
                code=500,
                msg="Server Error",
                hdrs=None,
                fp=io.BytesIO(b"error"),
            ),
        ):
            with self.assertRaises(EmailSendError):
                send_transactional_email(
                    to_email="user@example.com",
                    subject="Verify",
                    text_body="Code 123456",
                )

    @override_settings(BREVO_API_KEY="", DEBUG=True)
    def test_console_fallback_in_debug_without_brevo_key(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            send_transactional_email(
                to_email="dev@example.com",
                subject="Dev OTP",
                text_body="Your code is 654321",
            )
        output = buf.getvalue()
        self.assertIn("dev@example.com", output)
        self.assertIn("654321", output)

    @override_settings(BREVO_API_KEY="", DEBUG=False)
    def test_missing_brevo_key_outside_debug_raises(self) -> None:
        with self.assertRaises(EmailSendError):
            send_transactional_email(
                to_email="prod@example.com",
                subject="OTP",
                text_body="Your code is 654321",
            )

    def test_registration_creates_inactive_user_and_activates_after_code(self) -> None:
        with patch("core.services.send_transactional_email") as mock_send:
            # Weak password rejected by Django validators
            weak_resp = self.client.post(
                reverse("register"),
                {
                    "username": "weak_user",
                    "email": "weak@example.com",
                    "first_name": "Weak",
                    "last_name": "Pass",
                    "age": "21",
                    "contact_number": "9876543210",
                    "user_type": "student",
                    "occupation": "student",
                    "password1": "12345678",
                    "password2": "12345678",
                },
            )
            self.assertEqual(weak_resp.status_code, 200)
            self.assertFalse(User.objects.filter(email="weak@example.com").exists())
            mock_send.assert_not_called()

            # Valid registration creates inactive account and emails code
            reg_resp = self.client.post(
                reverse("register"),
                {
                    "username": "new_verified",
                    "email": "new_verified@example.com",
                    "first_name": "Maya",
                    "last_name": "Singh",
                    "age": "21",
                    "contact_number": "9876543210",
                    "user_type": "student",
                    "occupation": "student",
                    "password1": "Str0ng!Pass#2026",
                    "password2": "Str0ng!Pass#2026",
                },
            )
            self.assertRedirects(reg_resp, reverse("verify_email"))
            user = User.objects.get(email="new_verified@example.com")
            self.assertFalse(user.is_active)

            # Code is hashed only (never plaintext in DB)
            code = self._extract_code(mock_send)
            record = EmailVerificationCode.objects.get(user=user)
            self.assertNotEqual(record.code_hash, code)
            self.assertNotIn(code, record.code_hash)

            # Login blocked before activation
            login_resp = self.client.post(
                reverse("login"),
                {"username": "new_verified@example.com", "password": "Str0ng!Pass#2026"},
            )
            self.assertRedirects(login_resp, reverse("verify_email"))

            # Wrong code rejected
            wrong_code = "000000" if code != "000000" else "111111"
            bad_verify = self.client.post(
                reverse("verify_email"),
                {"action": "verify", "code": wrong_code},
            )
            self.assertEqual(bad_verify.status_code, 200)
            user.refresh_from_db()
            self.assertFalse(user.is_active)

            # Correct code activates user
            ok_verify = self.client.post(
                reverse("verify_email"),
                {"action": "verify", "code": code},
            )
            self.assertRedirects(ok_verify, reverse("login"))
            user.refresh_from_db()
            self.assertTrue(user.is_active)

            # Code cannot be reused
            with self.assertRaises(OTPInvalidError):
                EmailVerificationService.verify_code(
                    email=user.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    code=code,
                )

            # Activated user can now log in
            ok_login = self.client.post(
                reverse("login"),
                {"username": "new_verified@example.com", "password": "Str0ng!Pass#2026"},
            )
            self.assertRedirects(ok_login, reverse("home"))

        # Existing accounts remain active
        self.student.refresh_from_db()
        self.assertTrue(self.student.is_active)

    def test_forgot_password_code_flow_and_no_email_enumeration(self) -> None:
        # Old link-based reset URLs are replaced/removed
        for removed in ("password_reset_done", "password_reset_confirm", "password_reset_complete"):
            with self.assertRaises(NoReverseMatch):
                reverse(removed)

        generic_msg = "If an account exists for that email address, we&#x27;ve sent a 6-digit verification code."

        with patch("core.services.send_transactional_email") as mock_send:
            # Unregistered email gets identical message and no email sent
            resp_unknown = self.client.post(
                reverse("password_reset"),
                {"email": "nobody@example.com"},
                follow=True,
            )
            self.assertRedirects(resp_unknown, reverse("password_reset_verify"))
            self.assertContains(resp_unknown, generic_msg)
            mock_send.assert_not_called()

            # Registered email gets identical message and receives code
            resp_known = self.client.post(
                reverse("password_reset"),
                {"email": self.student.email},
                follow=True,
            )
            self.assertRedirects(resp_known, reverse("password_reset_verify"))
            self.assertContains(resp_known, generic_msg)
            mock_send.assert_called_once()
            code = self._extract_code(mock_send)

            # Verify code -> grants short-lived reset session
            resp_code = self.client.post(
                reverse("password_reset_verify"),
                {"action": "verify", "code": code},
            )
            self.assertRedirects(resp_code, reverse("password_reset_confirm_code"))

            # Weak password rejected by Django validators
            resp_weak = self.client.post(
                reverse("password_reset_confirm_code"),
                {"new_password1": "password", "new_password2": "password"},
            )
            self.assertEqual(resp_weak.status_code, 200)
            self.student.refresh_from_db()
            self.assertTrue(self.student.check_password("InitialStrongPassword!9"))

            # Strong password succeeds
            resp_new = self.client.post(
                reverse("password_reset_confirm_code"),
                {"new_password1": "BrandNew!Pass2026", "new_password2": "BrandNew!Pass2026"},
            )
            self.assertRedirects(resp_new, reverse("login"))
            self.student.refresh_from_db()
            self.assertTrue(self.student.check_password("BrandNew!Pass2026"))

    def test_change_password_requires_current_password_and_code_for_student_and_owner(self) -> None:
        # Student profile form_type=password cannot bypass email code
        self.client.force_login(self.student)
        bypass_resp = self.client.post(
            reverse("student_profile"),
            {
                "form_type": "password",
                "old_password": "InitialStrongPassword!9",
                "new_password1": "Bypassed!Pass2026",
                "new_password2": "Bypassed!Pass2026",
            },
        )
        self.assertRedirects(bypass_resp, reverse("change_password"))
        self.student.refresh_from_db()
        self.assertTrue(self.student.check_password("InitialStrongPassword!9"))

        with patch("core.services.send_transactional_email") as mock_send:
            # Test both student and owner
            for user, current_pw, new_pw, back_url in (
                (self.student, "InitialStrongPassword!9", "StudentNew!Pass2026", "student_profile"),
                (self.owner, "OwnerStrongPassword!9", "OwnerNew!Pass2026", "owner_dashboard"),
            ):
                mock_send.reset_mock()
                self.client.force_login(user)

                # Wrong current password cannot request code
                bad_req = self.client.post(
                    reverse("change_password"),
                    {"action": "send_code", "old_password": "WrongPassword!"},
                )
                self.assertEqual(bad_req.status_code, 200)
                mock_send.assert_not_called()

                # Correct current password sends code
                ok_req = self.client.post(
                    reverse("change_password"),
                    {"action": "send_code", "old_password": current_pw},
                )
                self.assertRedirects(ok_req, reverse("change_password"))
                mock_send.assert_called_once()
                code = self._extract_code(mock_send)

                # Valid code with wrong current password fails
                bad_confirm = self.client.post(
                    reverse("change_password"),
                    {
                        "action": "change",
                        "old_password": "WrongPassword!",
                        "code": code,
                        "new_password1": new_pw,
                        "new_password2": new_pw,
                    },
                )
                self.assertEqual(bad_confirm.status_code, 200)
                user.refresh_from_db()
                self.assertTrue(user.check_password(current_pw))

                # Valid current password + code + strong password succeeds
                ok_confirm = self.client.post(
                    reverse("change_password"),
                    {
                        "action": "change",
                        "old_password": current_pw,
                        "code": code,
                        "new_password1": new_pw,
                        "new_password2": new_pw,
                    },
                )
                self.assertRedirects(ok_confirm, reverse(back_url))
                user.refresh_from_db()
                self.assertTrue(user.check_password(new_pw))

    def test_otp_security_rules_expiry_attempts_purpose_cooldown_rate_limit_and_send_failure(self) -> None:
        with patch("core.services.send_transactional_email") as mock_send:
            # Issue register code
            rec1 = EmailVerificationService.issue_and_send(
                email=self.student.email,
                purpose=EmailVerificationCode.PURPOSE_REGISTER,
                user=self.student,
            )
            code1 = self._extract_code(mock_send)

            # Cross-purpose use must fail
            with self.assertRaises(OTPInvalidError):
                EmailVerificationService.verify_code(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_PASSWORD_RESET,
                    code=code1,
                )

            # 60-second resend cooldown enforced
            with self.assertRaises(OTPRateLimitError):
                EmailVerificationService.issue_and_send(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    user=self.student,
                )

            # Advance created_at beyond cooldown; issuing a new code cancels the old one
            EmailVerificationCode.objects.filter(id=rec1.id).update(
                created_at=timezone.now() - timedelta(seconds=65)
            )
            rec2 = EmailVerificationService.issue_and_send(
                email=self.student.email,
                purpose=EmailVerificationCode.PURPOSE_REGISTER,
                user=self.student,
            )
            code2 = self._extract_code(mock_send)
            rec1.refresh_from_db()
            self.assertIsNotNone(rec1.invalidated_at)

            # 5 wrong attempts invalidate code2 (6th attempt fails even with right code)
            wrong = "000000" if code2 != "000000" else "999999"
            for _ in range(5):
                with self.assertRaises(OTPInvalidError):
                    EmailVerificationService.verify_code(
                        email=self.student.email,
                        purpose=EmailVerificationCode.PURPOSE_REGISTER,
                        code=wrong,
                    )
            rec2.refresh_from_db()
            self.assertEqual(rec2.attempts, 5)
            self.assertIsNotNone(rec2.invalidated_at)
            with self.assertRaises(OTPInvalidError):
                EmailVerificationService.verify_code(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    code=code2,
                )

            # Expired code is rejected
            EmailVerificationCode.objects.filter(id=rec2.id).update(
                created_at=timezone.now() - timedelta(seconds=65)
            )
            rec3 = EmailVerificationService.issue_and_send(
                email=self.student.email,
                purpose=EmailVerificationCode.PURPOSE_REGISTER,
                user=self.student,
            )
            code3 = self._extract_code(mock_send)
            EmailVerificationCode.objects.filter(id=rec3.id).update(
                expires_at=timezone.now() - timedelta(seconds=1)
            )
            with self.assertRaises(OTPInvalidError):
                EmailVerificationService.verify_code(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    code=code3,
                )

            # Hourly per-email rate limit (5 per hour) enforced
            EmailVerificationCode.objects.filter(email=self.student.email).update(
                created_at=timezone.now() - timedelta(minutes=2)
            )
            for idx in range(2):
                EmailVerificationService.issue_and_send(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    user=self.student,
                )
                EmailVerificationCode.objects.filter(email=self.student.email).update(
                    created_at=timezone.now() - timedelta(minutes=2)
                )
            with self.assertRaises(OTPRateLimitError):
                EmailVerificationService.issue_and_send(
                    email=self.student.email,
                    purpose=EmailVerificationCode.PURPOSE_REGISTER,
                    user=self.student,
                )

        # Send failure shows clear error and deletes unsent code so user can resend
        fresh_email = "fail_send@example.com"
        with patch("core.services.send_transactional_email", side_effect=EmailSendError("Could not send the verification email. Please try again.")):
            reg_fail = self.client.post(
                reverse("register"),
                {
                    "username": "fail_send_user",
                    "email": fresh_email,
                    "first_name": "Fail",
                    "last_name": "Send",
                    "age": "22",
                    "contact_number": "9876543210",
                    "user_type": "student",
                    "occupation": "student",
                    "password1": "Str0ng!Pass#2026",
                    "password2": "Str0ng!Pass#2026",
                },
                follow=True,
            )
            self.assertContains(reg_fail, "Could not send the verification email.")
            self.assertEqual(EmailVerificationCode.objects.filter(email=fresh_email).count(), 0)

        # Resend succeeds immediately after failed send (no cooldown block)
        with patch("core.services.send_transactional_email") as mock_resend:
            resend_resp = self.client.post(
                reverse("verify_email"),
                {"action": "resend", "email": fresh_email},
                follow=True,
            )
            self.assertEqual(resend_resp.status_code, 200)
            mock_resend.assert_called_once()
            self.assertEqual(EmailVerificationCode.objects.filter(email=fresh_email).count(), 1)
