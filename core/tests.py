from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from django.contrib.messages import constants as message_constants
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .forms import PropertyForm
from .models import PG, Bed, Booking, Room, User
from .services import BookingMutationService, BookingRequestService, OfflineBookingService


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
