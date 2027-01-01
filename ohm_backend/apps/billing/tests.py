from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.constants import ROLE_CUSTOMER
from apps.accounts.models import User, UserDocument
from apps.billing.constants import (
    BookingEntity,
    BookingStatus,
    BookingType,
    InvoiceStatus,
    InvoiceType,
    PaymentMethod,
    PeriodChoices,
    Uom,
)
from apps.billing.models import (
    Invoice,
    InvoiceItem,
    Package,
    Patient,
    PatientDocument,
    Payment,
    PrimaryOrder,
    SecondaryOrder,
)
from apps.catalog.models import Resource, ResourceVariant, Venue


class CustomerOwnRecordIsolationTests(TenantTestCase):
    """Ensure Customer group users can access and manage only their own records."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Customer Isolation Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.customer_group = Group.objects.get(name=ROLE_CUSTOMER)

        self.admin = User.objects.create_superuser(
            email="clinic-admin@example.com",
            password="Password123!",
        )
        self.customer1 = User.objects.create_user(
            email="cust1@example.com",
            password="Password123!",
            first_name="Alice",
            last_name="One",
            mobile_number="9876543210",
        )
        self.customer2 = User.objects.create_user(
            email="cust2@example.com",
            password="Password123!",
            first_name="Bob",
            last_name="Two",
            mobile_number="9876543211",
        )
        self.customer1.groups.add(self.customer_group)
        self.customer2.groups.add(self.customer_group)
        self.customer1 = User.objects.get(pk=self.customer1.pk)
        self.customer2 = User.objects.get(pk=self.customer2.pk)

        self.venue = Venue.objects.create(name="Care Home A")
        self.package = Package.objects.create(
            name="Monthly Care",
            price=Decimal("1000.00"),
            package_type=BookingType.IN_HOUSE,
            period=PeriodChoices.MONTHLY,
        )

        self.patient1 = Patient.objects.create(
            registered_by=self.customer1,
            first_name="Pat",
            last_name="One",
            phone="9111111111",
            address="123 Main St",
            emergency_contact="Alice One",
            emergency_phone="9876543210",
            gender="female",
        )
        self.patient2 = Patient.objects.create(
            registered_by=self.customer2,
            first_name="Pat",
            last_name="Two",
            phone="9222222222",
            address="456 Side St",
            emergency_contact="Bob Two",
            emergency_phone="9876543211",
            gender="male",
        )

        now = timezone.now()
        self.order1 = PrimaryOrder.objects.create(
            user=self.customer1,
            patient=self.patient1,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
        )
        self.secondary1 = SecondaryOrder.objects.create(
            primary_order=self.order1,
            package=self.package,
            venue=self.venue,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
            status=BookingStatus.BOOKED,
        )
        self.order2 = PrimaryOrder.objects.create(
            user=self.customer2,
            patient=self.patient2,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
        )
        self.secondary2 = SecondaryOrder.objects.create(
            primary_order=self.order2,
            package=self.package,
            venue=self.venue,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
            status=BookingStatus.BOOKED,
        )

        self.invoice1 = Invoice.objects.create(
            user=self.customer1,
            patient=self.patient1,
            secondary_order=self.secondary1,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            remaining_amount=Decimal("1000.00"),
            status=InvoiceStatus.ISSUED,
        )
        self.invoice2 = Invoice.objects.create(
            user=self.customer2,
            patient=self.patient2,
            secondary_order=self.secondary2,
            subtotal=Decimal("2000.00"),
            total_amount=Decimal("2000.00"),
            remaining_amount=Decimal("2000.00"),
            status=InvoiceStatus.ISSUED,
        )

        self.payment1 = Payment.objects.create(
            invoice=self.invoice1,
            patient=self.patient1,
            amount=Decimal("500.00"),
            method=PaymentMethod.UPI,
            recorded_by=self.customer1,
        )
        self.payment2 = Payment.objects.create(
            invoice=self.invoice2,
            patient=self.patient2,
            amount=Decimal("700.00"),
            method=PaymentMethod.UPI,
            recorded_by=self.customer2,
        )

        self.pdoc1 = PatientDocument.objects.create(
            patient=self.patient1,
            title="Report One",
            uploaded_by=self.customer1,
        )
        self.pdoc2 = PatientDocument.objects.create(
            patient=self.patient2,
            title="Report Two",
            uploaded_by=self.customer2,
        )
        self.udoc1 = UserDocument.objects.create(
            user=self.customer1,
            title="ID One",
            uploaded_by=self.customer1,
        )
        self.udoc2 = UserDocument.objects.create(
            user=self.customer2,
            title="ID Two",
            uploaded_by=self.customer2,
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_profile_and_account_endpoints_restricted_to_own_user(self):
        self.client.force_authenticate(user=self.customer1)

        # Own profile endpoints succeed
        self.assertEqual(self.client.get("/api/auth/profile/", **self.headers).status_code, 200)
        self.assertEqual(
            self.client.put("/api/auth/profile/", {"first_name": "AliceUpdated"}, format="json", **self.headers).status_code,
            200,
        )
        self.assertEqual(
            self.client.patch("/api/auth/settings/profile/", {"last_name": "Updated"}, format="json", **self.headers).status_code,
            200,
        )

        # CustomerViewSet and UserViewSet only expose own user
        cust_list = self.client.get("/api/auth/customers/", **self.headers)
        self.assertEqual(cust_list.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(cust_list)], [self.customer1.pk])
        self.assertEqual(self.client.get(f"/api/auth/customers/{self.customer1.pk}/", **self.headers).status_code, 200)
        self.assertEqual(self.client.get(f"/api/auth/customers/{self.customer2.pk}/", **self.headers).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/auth/customers/{self.customer2.pk}/", {"first_name": "Hack"}, format="json", **self.headers).status_code,
            404,
        )

        user_list = self.client.get("/api/auth/users/", **self.headers)
        self.assertEqual(user_list.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(user_list)], [self.customer1.pk])
        self.assertEqual(self.client.get(f"/api/auth/users/{self.customer2.pk}/", **self.headers).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/auth/users/{self.customer1.pk}/", {"groups": []}, format="json", **self.headers).status_code,
            403,
        )

        # Staff/admin user endpoints and RBAC management are denied
        for url in (
            "/api/auth/employees/",
            "/api/auth/ops-admins/",
            "/api/auth/owner/",
            "/api/auth/owner/me/",
            "/api/auth/groups/",
            "/api/auth/permissions/",
        ):
            self.assertEqual(self.client.get(url, **self.headers).status_code, 403, url)

    def test_patients_and_availability_restricted_to_own_records(self):
        self.client.force_authenticate(user=self.customer1)

        res = self.client.get("/api/billing/patients/", **self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(res)], [self.patient1.pk])

        self.assertEqual(self.client.get(f"/api/billing/patients/{self.patient1.pk}/", **self.headers).status_code, 200)
        self.assertEqual(self.client.get(f"/api/billing/patients/{self.patient2.pk}/", **self.headers).status_code, 404)
        self.assertEqual(
            self.client.patch(f"/api/billing/patients/{self.patient2.pk}/", {"first_name": "Hack"}, format="json", **self.headers).status_code,
            404,
        )
        self.assertEqual(
            self.client.patch(
                f"/api/billing/patients/{self.patient1.pk}/",
                {"registered_by": self.customer2.pk},
                format="json",
                **self.headers,
            ).status_code,
            403,
        )
        self.assertEqual(self.client.delete(f"/api/billing/patients/{self.patient1.pk}/", **self.headers).status_code, 403)

        # Availability endpoint
        now = timezone.localdate()
        self.assertEqual(
            self.client.get(
                f"/api/billing/availability/?patient_id={self.patient1.pk}&month={now.month}&year={now.year}",
                **self.headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.get(
                f"/api/billing/availability/?patient_id={self.patient2.pk}&month={now.month}&year={now.year}",
                **self.headers,
            ).status_code,
            404,
        )

    def test_documents_restricted_to_own_records(self):
        self.client.force_authenticate(user=self.customer1)

        # Patient documents
        pdoc_list = self.client.get("/api/billing/patient-documents/", **self.headers)
        self.assertEqual(pdoc_list.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(pdoc_list)], [self.pdoc1.pk])
        self.assertEqual(self.client.get(f"/api/billing/patient-documents/{self.pdoc2.pk}/", **self.headers).status_code, 404)

        sample_file = SimpleUploadedFile("report.txt", b"hello", content_type="text/plain")
        create_own_pdoc = self.client.post(
            "/api/billing/patient-documents/",
            {"patient": self.patient1.pk, "title": "My Report", "files": sample_file},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(create_own_pdoc.status_code, 201, create_own_pdoc.data)

        other_file = SimpleUploadedFile("other.txt", b"hello", content_type="text/plain")
        create_other_pdoc = self.client.post(
            "/api/billing/patient-documents/",
            {"patient": self.patient2.pk, "title": "Other Report", "files": other_file},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(create_other_pdoc.status_code, 403)

        # User documents
        udoc_list = self.client.get("/api/auth/user-documents/", **self.headers)
        self.assertEqual(udoc_list.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(udoc_list)], [self.udoc1.pk])
        self.assertEqual(self.client.get(f"/api/auth/user-documents/{self.udoc2.pk}/", **self.headers).status_code, 404)

        ufile_other = SimpleUploadedFile("id.txt", b"hello", content_type="text/plain")
        create_other_udoc = self.client.post(
            "/api/auth/user-documents/",
            {"user": self.customer2.pk, "title": "Other ID", "files": ufile_other},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(create_other_udoc.status_code, 403)

    def test_bookings_restricted_to_own_records(self):
        self.client.force_authenticate(user=self.customer1)

        res = self.client.get("/api/billing/bookings/", **self.headers)
        self.assertEqual(res.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(res)], [self.order1.pk])
        self.assertEqual(self.client.get(f"/api/billing/bookings/{self.order2.pk}/", **self.headers).status_code, 404)

        start = (timezone.now() + timedelta(days=2)).isoformat()
        end = (timezone.now() + timedelta(days=32)).isoformat()
        patch_own = self.client.patch(
            f"/api/billing/bookings/{self.order1.pk}/",
            {"notes": "Updated", "start_datetime": start, "end_datetime": end},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_own.status_code, 200, patch_own.data)
        self.assertEqual(
            self.client.patch(
                f"/api/billing/bookings/{self.order2.pk}/",
                {"notes": "Hack", "start_datetime": start, "end_datetime": end},
                format="json",
                **self.headers,
            ).status_code,
            404,
        )
        self.assertEqual(self.client.delete(f"/api/billing/bookings/{self.order1.pk}/", **self.headers).status_code, 403)

        # Can create booking for own patient, cannot create for another customer's patient
        create_own = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient1.pk,
                "package": self.package.pk,
                "venue": self.venue.pk,
                "start_datetime": start,
                "end_datetime": end,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_own.status_code, 201, create_own.data)

        create_other = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient2.pk,
                "package": self.package.pk,
                "venue": self.venue.pk,
                "start_datetime": start,
                "end_datetime": end,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_other.status_code, 403)

        # Cannot access staff-only booking state transitions or secondary writes
        self.assertEqual(
            self.client.patch(
                f"/api/billing/bookings/{self.order1.pk}/change_status/",
                {"status": BookingStatus.BOOKED},
                format="json",
                **self.headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                f"/api/billing/lobby/{self.order1.pk}/bulk-action/",
                {"ids": [self.secondary1.pk], "action": "APPROVE"},
                format="json",
                **self.headers,
            ).status_code,
            403,
        )
        sec_list = self.client.get("/api/billing/secondary-bookings/", **self.headers)
        self.assertEqual(sec_list.status_code, 200)
        sec_ids = [row["id"] for row in self._results(sec_list)]
        self.assertIn(self.secondary1.pk, sec_ids)
        self.assertNotIn(self.secondary2.pk, sec_ids)
        self.assertEqual(
            self.client.patch(
                f"/api/billing/secondary-bookings/{self.secondary1.pk}/",
                {"status": BookingStatus.BOOKED},
                format="json",
                **self.headers,
            ).status_code,
            403,
        )

    def test_invoices_and_payments_restricted_to_own_records(self):
        self.client.force_authenticate(user=self.customer1)

        # Invoices (grouped list + detail + dropdown)
        inv_list = self.client.get("/api/billing/invoices/", **self.headers)
        self.assertEqual(inv_list.status_code, 200)
        listed_invoice_ids = [
            inv["id"]
            for group in self._results(inv_list)
            for inv in group["invoices"]
        ]
        self.assertEqual(listed_invoice_ids, [self.invoice1.pk])

        dropdown = self.client.get("/api/billing/invoices/dropdown/", **self.headers)
        self.assertEqual(dropdown.status_code, 200)
        self.assertEqual([row["id"] for row in dropdown.data], [self.invoice1.pk])

        self.assertEqual(self.client.get(f"/api/billing/invoices/{self.invoice1.pk}/", **self.headers).status_code, 200)
        self.assertEqual(self.client.get(f"/api/billing/invoices/{self.invoice2.pk}/", **self.headers).status_code, 404)
        self.assertEqual(self.client.post("/api/billing/invoices/", {}, format="json", **self.headers).status_code, 403)
        self.assertEqual(self.client.patch(f"/api/billing/invoices/{self.invoice1.pk}/", {}, format="json", **self.headers).status_code, 403)
        self.assertEqual(self.client.delete(f"/api/billing/invoices/{self.invoice1.pk}/", **self.headers).status_code, 403)

        # Payments
        pay_list = self.client.get("/api/billing/payments/", **self.headers)
        self.assertEqual(pay_list.status_code, 200)
        self.assertEqual([row["id"] for row in self._results(pay_list)], [self.payment1.pk])
        self.assertEqual(self.client.get(f"/api/billing/payments/{self.payment1.pk}/", **self.headers).status_code, 200)
        self.assertEqual(self.client.get(f"/api/billing/payments/{self.payment2.pk}/", **self.headers).status_code, 404)

        # Creating payment on own invoice cannot self-verify; on another customer's invoice returns 404
        pay_own = self.client.post(
            "/api/billing/payments/",
            {"invoice_id": self.invoice1.pk, "amount": "100.00", "method": PaymentMethod.UPI, "is_verified": True},
            format="json",
            **self.headers,
        )
        self.assertEqual(pay_own.status_code, 201, pay_own.data)
        self.assertFalse(pay_own.data["is_verified"])

        pay_other = self.client.post(
            "/api/billing/payments/",
            {"invoice_id": self.invoice2.pk, "amount": "100.00", "method": PaymentMethod.UPI},
            format="json",
            **self.headers,
        )
        self.assertEqual(pay_other.status_code, 404)

        # Staff-only payment actions denied
        self.assertEqual(
            self.client.post("/api/billing/payments/create-unmapped/", {"amount": "100.00", "method": PaymentMethod.UPI}, format="json", **self.headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.post("/api/billing/payments/auto-map/", {"preview": True}, format="json", **self.headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.patch("/api/billing/payments/bulk-map-payments/", [], format="json", **self.headers).status_code,
            403,
        )

    def test_unrelated_modules_and_analytics_denied(self):
        self.client.force_authenticate(user=self.customer1)

        for url in (
            "/api/analytics/dashboard-kpis/",
            "/api/analytics/payment-master/month-wise-performance/",
            "/api/analytics/invoices/",
            "/api/billing/quotes/",
            "/api/billing/packages/",
            "/api/billing/locations/",
            "/api/billing/contact-bookings/",
            "/api/catalog/venues/",
            "/api/wallet/",
            "/api/payroll/reports/",
            "/api/notifications/",
        ):
            self.assertEqual(self.client.get(url, **self.headers).status_code, 403, url)


class LocationIncorporationTests(TenantTestCase):
    """Verify location_type, locality, and location across booking, invoices, and payments."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Location Billing Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="loc-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

        from apps.billing.models import Location, TernaryOrder
        from apps.catalog.models import Service

        self.loc_indira = Location.objects.create(
            user=self.admin,
            location_type=BookingType.IN_HOUSE,
            building_name="Sunrise Tower",
            address_line1="100 Feet Road",
            locality="Indiranagar",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560038",
        )
        self.loc_kora = Location.objects.create(
            user=self.admin,
            location_type=BookingType.OPD,
            building_name="Oak Clinic",
            address_line1="80 Feet Road",
            locality="Koramangala",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560034",
        )
        self.venue_indira = Venue.objects.create(
            name="Sunrise Center",
            location=self.loc_indira,
        )
        self.venue_kora = Venue.objects.create(
            name="Oak Center",
            location=self.loc_kora,
        )
        self.service = Service.objects.create(
            name="Physiotherapy",
            service_type=BookingType.OPD,
            city="Bengaluru",
        )
        self.service.venue.add(self.venue_kora)

        self.package_inhouse = Package.objects.create(
            name="In-House Monthly",
            price=Decimal("10000.00"),
            package_type=BookingType.IN_HOUSE,
            period=PeriodChoices.MONTHLY,
        )
        self.package_opd = Package.objects.create(
            name="OPD Daily",
            price=Decimal("500.00"),
            package_type=BookingType.OPD,
            period=PeriodChoices.DAILY,
        )
        self.patient = Patient.objects.create(
            registered_by=self.admin,
            first_name="Rohan",
            last_name="Sharma",
            phone="9888888888",
            address="Bengaluru",
            emergency_contact="Meera",
            emergency_phone="9777777777",
            gender="male",
        )

        now = timezone.now()
        self.primary = PrimaryOrder.objects.create(
            user=self.admin,
            patient=self.patient,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
        )
        self.secondary = SecondaryOrder.objects.create(
            primary_order=self.primary,
            package=self.package_inhouse,
            venue=self.venue_indira,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=1),
            end_datetime=now + timedelta(days=31),
            status=BookingStatus.BOOKED,
        )
        self.ternary = TernaryOrder.objects.create(
            secondary_order=self.secondary,
            package=self.package_opd,
            service=self.service,
            venue=self.venue_kora,
            booking_entity=BookingEntity.SERVICE,
            booking_type=BookingType.OPD,
            start_datetime=now + timedelta(days=2),
            end_datetime=now + timedelta(days=3),
            status=BookingStatus.BOOKED,
        )
        self.invoice_sec = Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            secondary_order=self.secondary,
            subtotal=Decimal("10000.00"),
            total_amount=Decimal("10000.00"),
            remaining_amount=Decimal("10000.00"),
            status=InvoiceStatus.ISSUED,
        )
        self.invoice_tern = Invoice.objects.get(ternary_order=self.ternary)
        self.payment_sec = Payment.objects.create(
            invoice=self.invoice_sec,
            patient=self.patient,
            amount=Decimal("5000.00"),
            method=PaymentMethod.UPI,
            recorded_by=self.admin,
        )
        self.payment_tern = Payment.objects.create(
            invoice=self.invoice_tern,
            patient=self.patient,
            amount=Decimal("500.00"),
            method=PaymentMethod.CASH,
            recorded_by=self.admin,
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_patients_and_bookings_expose_and_filter_location_fields(self):
        # Patient list + create (unannotated instance) + filters
        pat_res = self.client.get("/api/billing/patients/?location_type=IN_HOUSE&booking_locality=Indiranagar", **self.headers)
        self.assertEqual(pat_res.status_code, 200, pat_res.data)
        rows = self._results(pat_res)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["location_type"], BookingType.IN_HOUSE)
        self.assertEqual(rows[0]["booking_locality"], "Indiranagar")
        self.assertIn("emr_count", rows[0])
        self.assertIn("onboading_date", rows[0])

        create_pat = self.client.post(
            "/api/billing/patients/",
            {
                "first_name": "Anita",
                "last_name": "Verma",
                "phone": "9666666666",
                "address": "HSR Layout",
                "emergency_contact": "Raj",
                "emergency_phone": "9555555555",
                "gender": "female",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_pat.status_code, 201, create_pat.data)
        self.assertIsNone(create_pat.data["location_type"])

        # Primary bookings
        booking_res = self.client.get("/api/billing/bookings/?locality=Indiranagar&booking_type=IN_HOUSE", **self.headers)
        self.assertEqual(booking_res.status_code, 200, booking_res.data)
        b_rows = self._results(booking_res)
        self.assertEqual(len(b_rows), 1)
        self.assertEqual(b_rows[0]["booking_type"], BookingType.IN_HOUSE)
        self.assertEqual(b_rows[0]["locality"], "Indiranagar")
        self.assertEqual(b_rows[0]["location"], self.loc_indira.full_address())

        # Secondary bookings + search by locality (previously broken)
        sec_res = self.client.get("/api/billing/secondary-bookings/?search=Indiranagar", **self.headers)
        self.assertEqual(sec_res.status_code, 200, sec_res.data)
        sec_rows = self._results(sec_res)
        self.assertEqual(len(sec_rows), 1)
        self.assertEqual(sec_rows[0]["locality"], "Indiranagar")
        self.assertEqual(sec_rows[0]["booking_type"], BookingType.IN_HOUSE)
        self.assertEqual(sec_rows[0]["location"], self.loc_indira.full_address())
        self.assertEqual(sec_rows[0]["ternary_orders"][0]["locality"], "Koramangala")
        self.assertEqual(sec_rows[0]["ternary_orders"][0]["booking_type"], BookingType.OPD)

        # Availability endpoint
        start_dt = self.secondary.start_datetime
        avail_res = self.client.get(
            f"/api/billing/availability/?patient_id={self.patient.pk}&month={start_dt.month}&year={start_dt.year}",
            **self.headers,
        )
        self.assertEqual(avail_res.status_code, 200, avail_res.data)
        occupied = [d for d in avail_res.data["calendar"] if not d["is_available"]]
        self.assertTrue(occupied)
        self.assertEqual(occupied[0]["bookings"][0]["locality"], "Indiranagar")

    def test_invoices_and_payments_expose_and_filter_location_fields(self):
        # Invoice detail + recalculate + filters
        inv_detail = self.client.get(f"/api/billing/invoices/{self.invoice_sec.pk}/", **self.headers)
        self.assertEqual(inv_detail.status_code, 200, inv_detail.data)
        self.assertEqual(inv_detail.data["booking_type"], BookingType.IN_HOUSE)
        self.assertEqual(inv_detail.data["locality"], "Indiranagar")
        self.assertEqual(inv_detail.data["location"], self.loc_indira.full_address())
        self.assertEqual(inv_detail.data["booking"]["locality"], "Indiranagar")
        self.assertEqual(inv_detail.data["booking"]["booking_type"], BookingType.IN_HOUSE)

        recalc = self.client.get(f"/api/billing/invoices/{self.invoice_sec.pk}/recalculate/", **self.headers)
        self.assertEqual(recalc.status_code, 200, recalc.data)

        inv_filter = self.client.get("/api/billing/invoices/?locality=Koramangala&booking_type=OPD", **self.headers)
        self.assertEqual(inv_filter.status_code, 200, inv_filter.data)
        inv_ids = [inv["id"] for grp in self._results(inv_filter) for inv in grp["invoices"]]
        self.assertEqual(inv_ids, [self.invoice_tern.pk])

        # Payment list + filters
        pay_res = self.client.get("/api/billing/payments/?locality=Indiranagar&booking_type=IN_HOUSE", **self.headers)
        self.assertEqual(pay_res.status_code, 200, pay_res.data)
        pay_rows = self._results(pay_res)
        self.assertEqual([r["id"] for r in pay_rows], [self.payment_sec.pk])
        self.assertEqual(pay_rows[0]["booking_type"], BookingType.IN_HOUSE)
        self.assertEqual(pay_rows[0]["locality"], "Indiranagar")
        self.assertEqual(pay_rows[0]["location"], self.loc_indira.full_address())

        pay_tern_res = self.client.get(f"/api/billing/payments/?location={self.loc_kora.pk}", **self.headers)
        self.assertEqual(pay_tern_res.status_code, 200, pay_tern_res.data)
        self.assertEqual([r["id"] for r in self._results(pay_tern_res)], [self.payment_tern.pk])

    def test_packages_crud_without_owner(self):
        create_res = self.client.post(
            "/api/billing/packages/",
            {
                "name": "Weekly Rehab",
                "package_type": BookingType.IN_HOUSE,
                "period": PeriodChoices.WEEKLY,
                "price": "3500.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        self.assertNotIn("owner", create_res.data)
        self.assertNotIn("owner_name", create_res.data)

        list_res = self.client.get("/api/billing/packages/?package_type=IN_HOUSE", **self.headers)
        self.assertEqual(list_res.status_code, 200, list_res.data)
        rows = self._results(list_res)
        self.assertTrue(any(r["id"] == create_res.data["id"] for r in rows))
        for row in rows:
            self.assertNotIn("owner", row)
            self.assertNotIn("owner_name", row)


class BookingLobbyAndAcceptanceTests(TenantTestCase):
    """Ensure bookings default to LOBBY on creation and update accordingly on acceptance."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Booking Lobby Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="lobby-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

        from apps.billing.models import TernaryOrder
        from apps.catalog.models import Service

        self.TernaryOrder = TernaryOrder
        self.venue = Venue.objects.create(name="Lobby Care Center")
        self.service = Service.objects.create(
            name="Nursing Care",
            service_type=BookingType.IN_HOUSE,
        )
        self.monthly_pkg = Package.objects.create(
            name="Monthly Lobby Care",
            price=Decimal("9000.00"),
            registration_fees=Decimal("500.00"),
            package_type=BookingType.IN_HOUSE,
            period=PeriodChoices.MONTHLY,
        )
        self.daily_pkg = Package.objects.create(
            name="Daily Lobby Care",
            price=Decimal("400.00"),
            package_type=BookingType.IN_HOUSE,
            period=PeriodChoices.DAILY,
        )
        self.patient = Patient.objects.create(
            registered_by=self.admin,
            first_name="Kiran",
            last_name="Patel",
            phone="9333333333",
            address="MG Road",
            emergency_contact="Maya Patel",
            emergency_phone="9444444444",
            gender="male",
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_all_bookings_default_to_lobby_on_creation_and_update(self):
        now = timezone.now()

        # Ongoing primary booking with registration fee
        ongoing_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now - timedelta(days=1)).isoformat(),
                "end_datetime": (now + timedelta(days=20)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(ongoing_res.status_code, 201, ongoing_res.data)
        self.assertEqual(ongoing_res.data["status"], BookingStatus.LOBBY)

        ongoing_order = PrimaryOrder.objects.get(pk=ongoing_res.data["id"])
        self.assertEqual(ongoing_order.status, BookingStatus.LOBBY)
        self.assertTrue(ongoing_order.secondary_orders.exists())
        for sec in ongoing_order.secondary_orders.all():
            self.assertEqual(sec.status, BookingStatus.LOBBY)

        # Updating dates before approval keeps periods in LOBBY
        patch_res = self.client.patch(
            f"/api/billing/bookings/{ongoing_order.pk}/",
            {
                "start_datetime": (now - timedelta(days=1)).isoformat(),
                "end_datetime": (now + timedelta(days=25)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(patch_res.data["status"], BookingStatus.LOBBY)
        for sec in ongoing_order.secondary_orders.filter(is_registration_fee=False):
            self.assertEqual(sec.status, BookingStatus.LOBBY)

        # Daily booking using raw_dates in the past also defaults to LOBBY
        past_date = (timezone.localdate() - timedelta(days=3)).isoformat()
        raw_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "raw_dates": [past_date],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(raw_res.status_code, 201, raw_res.data)
        self.assertEqual(raw_res.data["status"], BookingStatus.LOBBY)
        raw_order = PrimaryOrder.objects.get(pk=raw_res.data["id"])
        self.assertEqual(list(raw_order.secondary_orders.values_list("status", flat=True)), [BookingStatus.LOBBY])

        # Direct SecondaryOrder API & ORM creation default to LOBBY
        sec_primary = PrimaryOrder.objects.create(
            user=self.admin,
            patient=self.patient,
            booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE,
            start_datetime=now + timedelta(days=30),
            end_datetime=now + timedelta(days=40),
        )
        self.assertEqual(sec_primary.status, BookingStatus.LOBBY)

        sec_api_res = self.client.post(
            "/api/billing/secondary-bookings/",
            {
                "primary_order": sec_primary.pk,
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now + timedelta(days=31)).isoformat(),
                "end_datetime": (now + timedelta(days=32)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(sec_api_res.status_code, 201, sec_api_res.data)
        self.assertEqual(sec_api_res.data["status"], BookingStatus.LOBBY)

        sec_orm = SecondaryOrder.objects.create(
            primary_order=sec_primary,
            package=self.daily_pkg,
            venue=self.venue,
            start_datetime=now + timedelta(days=33),
            end_datetime=now + timedelta(days=34),
        )
        self.assertEqual(sec_orm.status, BookingStatus.LOBBY)

        # TernaryOrder API & ORM creation default to LOBBY
        ternary_api_res = self.client.post(
            f"/api/billing/bookings/{ongoing_order.pk}/create-ternary-service/",
            {
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "service": self.service.pk,
                "start_datetime": (now + timedelta(days=2)).isoformat(),
                "end_datetime": (now + timedelta(days=3)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(ternary_api_res.status_code, 201, ternary_api_res.data)
        self.assertEqual(ternary_api_res.data["status"], BookingStatus.LOBBY)

        ternary_orm = self.TernaryOrder.objects.create(
            secondary_order=sec_orm,
            package=self.daily_pkg,
            venue=self.venue,
            service=self.service,
            start_datetime=now + timedelta(days=33, hours=1),
            end_datetime=now + timedelta(days=33, hours=5),
        )
        self.assertEqual(ternary_orm.status, BookingStatus.LOBBY)

    def test_patch_auto_continue_without_dates(self):
        now = timezone.now()
        create_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now + timedelta(days=1)).isoformat(),
                "end_datetime": (now + timedelta(days=30)).isoformat(),
                "auto_continue": False,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        order_id = create_res.data["id"]
        secondary_ids_before = list(
            SecondaryOrder.objects.filter(primary_order_id=order_id).order_by("id").values_list("id", flat=True)
        )

        patch_res = self.client.patch(
            f"/api/billing/bookings/{order_id}/",
            {"auto_continue": True},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertTrue(patch_res.data["auto_continue"])

        order = PrimaryOrder.objects.get(pk=order_id)
        self.assertTrue(order.auto_continue)
        self.assertEqual(
            list(SecondaryOrder.objects.filter(primary_order_id=order_id).order_by("id").values_list("id", flat=True)),
            secondary_ids_before,
        )

        # Updating only raw_dates-backed booking's auto_continue also succeeds
        past_date = (timezone.localdate() + timedelta(days=5)).isoformat()
        raw_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "raw_dates": [past_date],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(raw_res.status_code, 201, raw_res.data)
        raw_patch = self.client.patch(
            f"/api/billing/bookings/{raw_res.data['id']}/",
            {"auto_continue": True},
            format="json",
            **self.headers,
        )
        self.assertEqual(raw_patch.status_code, 200, raw_patch.data)
        self.assertTrue(raw_patch.data["auto_continue"])

        # Clearing dates explicitly on a non-raw_dates booking still fails validation
        clear_res = self.client.patch(
            f"/api/billing/bookings/{order_id}/",
            {"start_datetime": None, "end_datetime": None},
            format="json",
            **self.headers,
        )
        self.assertEqual(clear_res.status_code, 400)

    def test_acceptance_api_updates_statuses_accordingly(self):
        from apps.billing.models import bulk_update_status

        now = timezone.now()

        # 1. Future booking -> YET_TO_START upon APPROVE
        future_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now + timedelta(days=2)).isoformat(),
                "end_datetime": (now + timedelta(days=10)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(future_res.status_code, 201, future_res.data)
        future_order = PrimaryOrder.objects.get(pk=future_res.data["id"])
        future_sec_ids = list(
            future_order.secondary_orders.filter(is_registration_fee=False).values_list("pk", flat=True)
        )

        # Add a nested ternary service (also in LOBBY)
        self.client.post(
            f"/api/billing/bookings/{future_order.pk}/create-ternary-service/",
            {
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "service": self.service.pk,
                "start_datetime": (now + timedelta(days=3)).isoformat(),
                "end_datetime": (now + timedelta(days=4)).isoformat(),
            },
            format="json",
            **self.headers,
        )

        # Before approval, bulk_update_status must leave LOBBY untouched
        self.assertEqual(bulk_update_status(SecondaryOrder.objects.filter(pk__in=future_sec_ids), SecondaryOrder), 0)
        lobby_ids = [row["id"] for row in self._results(self.client.get("/api/billing/lobby/", **self.headers))]
        self.assertIn(future_order.pk, lobby_ids)

        # HOLD then APPROVE
        hold_res = self.client.post(
            f"/api/billing/lobby/{future_order.pk}/bulk-action/",
            {"ids": future_sec_ids, "action": "HOLD"},
            format="json",
            **self.headers,
        )
        self.assertEqual(hold_res.status_code, 200, hold_res.data)
        self.assertEqual(hold_res.data["status"], BookingStatus.HOLD)

        approve_future = self.client.post(
            f"/api/billing/lobby/{future_order.pk}/bulk-action/",
            {"ids": future_sec_ids, "action": "APPROVE"},
            format="json",
            **self.headers,
        )
        self.assertEqual(approve_future.status_code, 200, approve_future.data)
        self.assertEqual(approve_future.data["status"], BookingStatus.YET_TO_START)
        future_sec = SecondaryOrder.objects.get(pk=future_sec_ids[0])
        self.assertEqual(future_sec.status, BookingStatus.YET_TO_START)
        self.assertFalse(future_sec.status_locked)
        future_tern = future_sec.ternary_orders.first()
        self.assertEqual(future_tern.status, BookingStatus.YET_TO_START)
        self.assertFalse(future_tern.status_locked)

        # Should no longer appear in lobby (even though registration fee row exists)
        lobby_ids_after = [row["id"] for row in self._results(self.client.get("/api/billing/lobby/", **self.headers))]
        self.assertNotIn(future_order.pk, lobby_ids_after)

        # 2. Ongoing booking -> IN_PROGRESS upon APPROVE
        ongoing_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now - timedelta(days=1)).isoformat(),
                "end_datetime": (now + timedelta(days=5)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(ongoing_res.status_code, 201, ongoing_res.data)
        ongoing_order = PrimaryOrder.objects.get(pk=ongoing_res.data["id"])
        ongoing_sec_ids = list(
            ongoing_order.secondary_orders.filter(is_registration_fee=False).values_list("pk", flat=True)
        )
        approve_ongoing = self.client.post(
            f"/api/billing/lobby/{ongoing_order.pk}/bulk-action/",
            {"ids": ongoing_sec_ids, "action": "APPROVE"},
            format="json",
            **self.headers,
        )
        self.assertEqual(approve_ongoing.status_code, 200, approve_ongoing.data)
        self.assertEqual(approve_ongoing.data["status"], BookingStatus.IN_PROGRESS)
        self.assertEqual(SecondaryOrder.objects.get(pk=ongoing_sec_ids[0]).status, BookingStatus.IN_PROGRESS)

        # 3. Past booking -> FULFILLED upon APPROVE and syncs invoice
        past_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now - timedelta(days=10)).isoformat(),
                "end_datetime": (now - timedelta(days=2)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(past_res.status_code, 201, past_res.data)
        past_order = PrimaryOrder.objects.get(pk=past_res.data["id"])
        past_sec_ids = list(
            past_order.secondary_orders.filter(is_registration_fee=False).values_list("pk", flat=True)
        )
        approve_past = self.client.post(
            f"/api/billing/lobby/{past_order.pk}/bulk-action/",
            {"ids": past_sec_ids, "action": "APPROVE"},
            format="json",
            **self.headers,
        )
        self.assertEqual(approve_past.status_code, 200, approve_past.data)
        self.assertEqual(approve_past.data["status"], BookingStatus.FULFILLED)
        past_sec = SecondaryOrder.objects.get(pk=past_sec_ids[0])
        self.assertEqual(past_sec.status, BookingStatus.FULFILLED)
        self.assertTrue(past_sec.invoices.exists())

        # 4. REJECT action -> CANCELLED
        reject_res_create = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.daily_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now + timedelta(days=15)).isoformat(),
                "end_datetime": (now + timedelta(days=16)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(reject_res_create.status_code, 201, reject_res_create.data)
        reject_order = PrimaryOrder.objects.get(pk=reject_res_create.data["id"])
        reject_sec_ids = list(
            reject_order.secondary_orders.filter(is_registration_fee=False).values_list("pk", flat=True)
        )
        reject_res = self.client.post(
            f"/api/billing/lobby/{reject_order.pk}/bulk-action/",
            {"ids": reject_sec_ids, "action": "REJECT"},
            format="json",
            **self.headers,
        )
        self.assertEqual(reject_res.status_code, 200, reject_res.data)
        self.assertEqual(reject_res.data["status"], BookingStatus.CANCELLED)

    def test_upfront_payment_succeeds_on_first_attempt(self):
        now = timezone.now()
        booking_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": (now + timedelta(days=1)).isoformat(),
                "end_datetime": (now + timedelta(days=20)).isoformat(),
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(booking_res.status_code, 201, booking_res.data)
        order = PrimaryOrder.objects.get(pk=booking_res.data["id"])
        self.assertEqual(order.total_bill, Decimal("9500.00"))
        self.assertFalse(Invoice.objects.filter(secondary_order__primary_order=order).exists())

        # Overpayment fails cleanly and rolls back invoice creation
        overpay_res = self.client.post(
            "/api/billing/payments/upfront-payment/",
            {
                "primary_order_id": order.pk,
                "amount": "99999.00",
                "method": PaymentMethod.CASH,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(overpay_res.status_code, 400, overpay_res.data)
        self.assertEqual(overpay_res.data["total_remaining"], "9500.00")
        self.assertFalse(Invoice.objects.filter(secondary_order__primary_order=order).exists())

        # Exact upfront payment succeeds on the very first attempt
        pay_res = self.client.post(
            "/api/billing/payments/upfront-payment/",
            {
                "primary_order_id": order.pk,
                "amount": "9500.00",
                "method": PaymentMethod.UPI,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(pay_res.status_code, 201, pay_res.data)
        self.assertEqual(pay_res.data["total_paid"], "9500.00")
        for inv in Invoice.objects.filter(secondary_order__primary_order=order):
            self.assertEqual(inv.total_amount, inv.subtotal)
            self.assertEqual(inv.paid_amount, inv.subtotal)
            self.assertEqual(inv.remaining_amount, Decimal("0.00"))
            self.assertEqual(inv.status, InvoiceStatus.PAID)

    def test_registration_fee_hidden_from_secondary_views_and_marked_paid(self):
        # Dec 16 -> Jan 16 booking with package registration fee
        booking_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": "2026-12-16T00:00:00+05:30",
                "end_datetime": "2027-01-16T00:00:00+05:30",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(booking_res.status_code, 201, booking_res.data)
        self.assertEqual(booking_res.data["secondary_orders_count"], 1)

        order = PrimaryOrder.objects.get(pk=booking_res.data["id"])
        self.assertEqual(order.total_bill, Decimal("9500.00"))
        self.assertEqual(order.secondary_orders.filter(is_registration_fee=True).count(), 1)
        self.assertEqual(order.secondary_orders.filter(is_registration_fee=False).count(), 1)

        # Secondary bookings list hides registration-fee rows by default
        sec_list = self.client.get(
            f"/api/billing/secondary-bookings/?primary_order={order.pk}",
            **self.headers,
        )
        self.assertEqual(sec_list.status_code, 200, sec_list.data)
        sec_rows = self._results(sec_list)
        self.assertEqual(len(sec_rows), 1)
        self.assertFalse(sec_rows[0]["is_registration_fee"])

        # Explicit filter still allows inspecting registration-fee rows if requested
        reg_list = self.client.get(
            f"/api/billing/secondary-bookings/?primary_order={order.pk}&is_registration_fee=true",
            **self.headers,
        )
        self.assertEqual(reg_list.status_code, 200, reg_list.data)
        reg_rows = self._results(reg_list)
        self.assertEqual(len(reg_rows), 1)
        self.assertTrue(reg_rows[0]["is_registration_fee"])

        # Availability calendar on Dec 16 only shows the service period, not the registration fee row
        avail_res = self.client.get(
            f"/api/billing/availability/?patient_id={self.patient.pk}&month=12&year=2026",
            **self.headers,
        )
        self.assertEqual(avail_res.status_code, 200, avail_res.data)
        dec_16 = next(d for d in avail_res.data["calendar"] if d["date"] == "2026-12-16")
        self.assertEqual(len(dec_16["bookings"]), 1)

        # Second booking for same patient does not duplicate an active registration-fee row
        second_res = self.client.post(
            "/api/billing/bookings/",
            {
                "patient": self.patient.pk,
                "package": self.monthly_pkg.pk,
                "venue": self.venue.pk,
                "start_datetime": "2027-02-01T00:00:00+05:30",
                "end_datetime": "2027-03-01T00:00:00+05:30",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(second_res.status_code, 201, second_res.data)
        second_order = PrimaryOrder.objects.get(pk=second_res.data["id"])
        self.assertEqual(second_order.total_bill, Decimal("9000.00"))
        self.assertFalse(second_order.secondary_orders.filter(is_registration_fee=True).exists())

        # Paying the registration-fee invoice marks patient.is_registration_fees_paid = True
        pay_res = self.client.post(
            "/api/billing/payments/upfront-payment/",
            {
                "primary_order_id": order.pk,
                "amount": "9500.00",
                "method": PaymentMethod.CASH,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(pay_res.status_code, 201, pay_res.data)
        self.patient.refresh_from_db()
        self.assertTrue(self.patient.is_registration_fees_paid)


class DailyResourceBulkImportTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Daily import clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="daily-import-admin@example.com", password="Password123!"
        )
        self.patient = Patient.objects.create(
            registered_by=self.admin, first_name="Ananth", last_name="Shetty",
            phone="9000011111", address="Bengaluru",
            emergency_contact="Contact", emergency_phone="9000022222",
        )
        self.resource = Resource.objects.create(name="Underpad Svaach Eco")
        ResourceVariant.objects.create(resource=self.resource, option_values={}, price=100)
        self.client.force_authenticate(user=self.admin)
        self.row = {
            "date": "2026-12-16", "patient_id": self.patient.pk,
            "patient_name": "Ananth Shetty", "resource_name": self.resource.name,
            "variant": None, "quantity": 2,
        }

    def test_import_creates_monthly_invoice_items(self):
        response = self.client.post(
            "/api/billing/patient-resources/bulk-import/",
            [self.row, {**self.row, "date": "2026-12-17"}],
            format="json", **self.headers,
        )
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["created_count"], 2)
        self.assertEqual(response.data["results"][0]["invoice"], response.data["results"][1]["invoice"])

    def test_invalid_row_rolls_back_batch(self):
        response = self.client.post(
            "/api/billing/patient-resources/bulk-import/",
            [self.row, {**self.row, "resource_name": "Missing"}],
            format="json", **self.headers,
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(InvoiceItem.objects.filter(resource=self.resource).exists())


class PatientResourceMappingAndMonthEndInvoiceTests(TenantTestCase):
    """Verify resource-to-patient mappings via Invoice/InvoiceItem and month-end aggregate retrieval."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Resource Billing Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.customer_group = Group.objects.get(name=ROLE_CUSTOMER)

        self.admin = User.objects.create_superuser(
            email="res-bill-admin@example.com",
            password="Password123!",
        )
        self.cust1 = User.objects.create_user(
            email="res-cust1@example.com",
            password="Password123!",
        )
        self.cust1.groups.add(self.customer_group)
        self.cust2 = User.objects.create_user(
            email="res-cust2@example.com",
            password="Password123!",
        )
        self.cust2.groups.add(self.customer_group)

        self.patient1 = Patient.objects.create(
            registered_by=self.cust1,
            first_name="Asha",
            last_name="Rao",
            phone="9000011111",
            address="Bengaluru",
            emergency_contact="Ravi",
            emergency_phone="9000022222",
            gender="female",
        )
        self.patient2 = Patient.objects.create(
            registered_by=self.cust2,
            first_name="Vikram",
            last_name="Nair",
            phone="9000033333",
            address="Bengaluru",
            emergency_contact="Meera",
            emergency_phone="9000044444",
            gender="male",
        )

        # Resource without variants (default {} variant holds unit price)
        self.cotton = Resource.objects.create(
            name="Cotton Roll",
            brand="MedSoft",
            category="Consumables",
            total_quantity=50,
            available_quantity=50,
        )
        ResourceVariant.objects.create(
            resource=self.cotton,
            option_values={},
            price=Decimal("100.00"),
            total_quantity=50,
            available_quantity=50,
        )

        # Resource with variants
        self.gloves = Resource.objects.create(
            name="Examination Gloves",
            brand="SafeTouch",
            category="PPE",
            total_quantity=0,
            available_quantity=0,
        )
        self.gloves_latex = ResourceVariant.objects.create(
            resource=self.gloves,
            option_values={"Type": "Latex - Blue", "Quantity": "Box of 100s"},
            price=Decimal("400.00"),
            total_quantity=20,
            available_quantity=20,
        )

        # Rental resource
        self.wheelchair = Resource.objects.create(
            name="Wheelchair",
            brand="Karma",
            category="Mobility",
            rent_price_per_unit_per_day=Decimal("250.00"),
            total_quantity=5,
            available_quantity=5,
        )

        self.client.force_authenticate(user=self.admin)

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_resource_mapping_crud_and_month_end_aggregation(self):
        # 1. Create mappings across Dec 2026 for patient1
        m1 = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-02",
                "resource": self.cotton.pk,
                "quantity": "2.00",
                "uom": Uom.ROL,
                "gst_rate": "0.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(m1.status_code, 201, m1.data)
        self.assertEqual(m1.data["unit_price"], "100.00")
        self.assertEqual(m1.data["amount"], "200.00")
        self.assertTrue(m1.data["invoice_number"].startswith("RESINV"))

        # Second entry of same resource in Dec 2026 attaches to same monthly invoice
        m2 = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-10",
                "resource": self.cotton.pk,
                "quantity": "3.00",
                "uom": Uom.ROL,
                "gst_rate": "0.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(m2.status_code, 201, m2.data)
        self.assertEqual(m2.data["invoice"], m1.data["invoice"])

        # Variant resource mapping
        m3 = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-12",
                "resource": self.gloves.pk,
                "resource_variant": self.gloves_latex.pk,
                "quantity": "1.00",
                "uom": Uom.BOX,
                "gst_rate": "18.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(m3.status_code, 201, m3.data)
        self.assertEqual(m3.data["invoice"], m1.data["invoice"])
        self.assertEqual(m3.data["unit_price"], "400.00")
        self.assertEqual(m3.data["amount"], "472.00")

        # Rental mapping using DAY UOM
        m4 = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-15",
                "resource": self.wheelchair.pk,
                "quantity": "4.00",
                "uom": Uom.DAY,
                "gst_rate": "0.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(m4.status_code, 201, m4.data)
        self.assertEqual(m4.data["unit_price"], "250.00")
        self.assertEqual(m4.data["amount"], "1000.00")

        # Retrieve month-end invoice via dedicated resource-invoice & patient-resource endpoints
        for url in (
            f"/api/billing/resource-invoices/month-end/?patient={self.patient1.pk}&year=2026&month=12",
            f"/api/billing/patient-resources/month-end-invoice/?patient={self.patient1.pk}&billing_month=2026-12",
            f"/api/billing/resource-invoices/{m1.data['invoice']}/",
        ):
            res = self.client.get(url, **self.headers)
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["id"], m1.data["invoice"])
            self.assertEqual(res.data["status"], InvoiceStatus.DRAFT)
            self.assertEqual(res.data["issue_date"], "2026-12-31")
            self.assertEqual(res.data["total_amount"], "1972.00")
            self.assertEqual(len(res.data["items"]), 4)
            self.assertEqual(len(res.data["aggregated_items"]), 3)
            cotton_agg = next(
                row for row in res.data["aggregated_items"] if row["resource"] == self.cotton.pk
            )
            self.assertEqual(cotton_agg["total_quantity"], "5.00")
            self.assertEqual(cotton_agg["total_amount"], "500.00")
            self.assertEqual(cotton_agg["dates"], ["2026-12-02", "2026-12-10"])
            self.assertEqual(cotton_agg["entry_count"], 2)

        # Isolation check: resource-mapping invoices must NOT appear in primary/secondary /api/billing/invoices/
        std_inv_list = self.client.get("/api/billing/invoices/", **self.headers)
        self.assertEqual(std_inv_list.status_code, 200)
        self.assertEqual(self._results(std_inv_list), [])
        std_summary = self.client.get("/api/billing/invoices/summary/", **self.headers)
        self.assertEqual(std_summary.status_code, 200)
        self.assertEqual(std_summary.data["generated_invoices"], 0)

        # Resource invoice list & summary endpoints DO show the resource invoice
        res_inv_list = self.client.get("/api/billing/resource-invoices/", **self.headers)
        self.assertEqual(res_inv_list.status_code, 200)
        self.assertEqual([r["id"] for r in self._results(res_inv_list)], [m1.data["invoice"]])
        res_summary = self.client.get("/api/billing/resource-invoices/summary/", **self.headers)
        self.assertEqual(res_summary.status_code, 200)
        self.assertEqual(res_summary.data["generated_invoices"], 1)

        # Move m4 to Jan 2027 via PATCH -> updates both Dec 2026 and Jan 2027 invoices
        patch_res = self.client.patch(
            f"/api/billing/patient-resources/{m4.data['id']}/",
            {"date": "2027-01-05"},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertNotEqual(patch_res.data["invoice"], m1.data["invoice"])

        dec_after = self.client.get(
            f"/api/billing/resource-invoices/month-end/?patient={self.patient1.pk}&year=2026&month=12",
            **self.headers,
        )
        self.assertEqual(dec_after.data["total_amount"], "972.00")

        # Delete Jan 2027 item -> Jan 2027 invoice recalculates to 0.00
        del_res = self.client.delete(
            f"/api/billing/patient-resources/{m4.data['id']}/",
            **self.headers,
        )
        self.assertEqual(del_res.status_code, 204)
        jan_inv = Invoice.objects.get(pk=patch_res.data["invoice"])
        self.assertEqual(jan_inv.total_amount, Decimal("0.00"))

        # Issue Dec 2026 month-end invoice via POST and record payment on /resource-invoices/{id}/add_payment/
        issue_res = self.client.post(
            "/api/billing/resource-invoices/month-end/",
            {"patient": self.patient1.pk, "billing_month": "2026-12"},
            format="json",
            **self.headers,
        )
        self.assertEqual(issue_res.status_code, 200, issue_res.data)
        self.assertEqual(issue_res.data["status"], InvoiceStatus.ISSUED)

        pay_res = self.client.post(
            f"/api/billing/resource-invoices/{m1.data['invoice']}/add_payment/",
            {"amount": "972.00", "method": PaymentMethod.CASH},
            format="json",
            **self.headers,
        )
        self.assertEqual(pay_res.status_code, 201, pay_res.data)
        dec_paid = self.client.get(
            f"/api/billing/resource-invoices/{m1.data['invoice']}/",
            **self.headers,
        )
        self.assertEqual(dec_paid.data["status"], InvoiceStatus.PAID)

    def test_resource_mapping_validation_and_customer_isolation(self):
        # Missing variant on varianted resource fails
        bad_var = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-03",
                "resource": self.gloves.pk,
                "quantity": "1.00",
                "uom": Uom.BOX,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(bad_var.status_code, 400)
        self.assertIn("resource_variant", bad_var.data)

        # Mismatched variant fails
        mismatch = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-03",
                "resource": self.cotton.pk,
                "resource_variant": self.gloves_latex.pk,
                "quantity": "1.00",
                "uom": Uom.ROL,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(mismatch.status_code, 400)

        # Create valid mapping for patient1
        self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-03",
                "resource": self.cotton.pk,
                "quantity": "1.00",
                "uom": Uom.ROL,
            },
            format="json",
            **self.headers,
        )

        # Customer 1 can read own patient's mappings and month-end invoice, cannot write or read cust2
        self.client.force_authenticate(user=self.cust1)
        own_list = self.client.get("/api/billing/patient-resources/", **self.headers)
        self.assertEqual(own_list.status_code, 200)
        self.assertEqual(len(self._results(own_list)), 1)

        own_me = self.client.get(
            f"/api/billing/resource-invoices/month-end/?patient={self.patient1.pk}&year=2026&month=12",
            **self.headers,
        )
        self.assertEqual(own_me.status_code, 200)

        other_me = self.client.get(
            f"/api/billing/resource-invoices/month-end/?patient={self.patient2.pk}&year=2026&month=12",
            **self.headers,
        )
        self.assertEqual(other_me.status_code, 403)

        write_denied = self.client.post(
            "/api/billing/patient-resources/",
            {
                "patient": self.patient1.pk,
                "date": "2026-12-04",
                "resource": self.cotton.pk,
                "quantity": "1.00",
                "uom": Uom.ROL,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(write_denied.status_code, 403)

    def test_invoice_summary_endpoints_include_overdue_count(self):
        for status_val in (
            InvoiceStatus.ISSUED,
            InvoiceStatus.UNPAID,
            InvoiceStatus.PARTIALLY_PAID,
            InvoiceStatus.PAID,
            InvoiceStatus.OVERDUE,
        ):
            Invoice.objects.create(
                user=self.admin,
                patient=self.patient1,
                invoice_type_tag=InvoiceType.STANDARD,
                subtotal=Decimal("1000.00"),
                total_amount=Decimal("1000.00"),
                remaining_amount=Decimal("1000.00") if status_val != InvoiceStatus.PAID else Decimal("0.00"),
                paid_amount=Decimal("1000.00") if status_val == InvoiceStatus.PAID else Decimal("0.00"),
                status=status_val,
            )
            Invoice.objects.create(
                user=self.admin,
                patient=self.patient1,
                invoice_type_tag=InvoiceType.RESOURCE,
                booking_entity=BookingEntity.RESOURCE,
                subtotal=Decimal("500.00"),
                total_amount=Decimal("500.00"),
                remaining_amount=Decimal("500.00") if status_val != InvoiceStatus.PAID else Decimal("0.00"),
                paid_amount=Decimal("500.00") if status_val == InvoiceStatus.PAID else Decimal("0.00"),
                status=status_val,
            )

        for url in (
            "/api/billing/invoices/summary/",
            "/api/billing/resource-invoices/summary/",
        ):
            res = self.client.get(url, **self.headers)
            self.assertEqual(res.status_code, 200, res.data)
            self.assertEqual(res.data["generated_invoices"], 5)
            self.assertEqual(res.data["unpaid_count"], 2)
            self.assertEqual(res.data["partially_paid_count"], 1)
            self.assertEqual(res.data["paid_count"], 1)
            self.assertEqual(res.data["overdue_count"], 1)

    def test_update_invoices_of_all_statuses(self):
        for status_val, _ in InvoiceStatus.choices:
            invoice = Invoice.objects.create(
                user=self.admin,
                patient=self.patient1,
                invoice_type_tag=InvoiceType.STANDARD,
                subtotal=Decimal("1000.00"),
                total_amount=Decimal("1000.00"),
                remaining_amount=Decimal("1000.00"),
                status=status_val,
            )
            res = self.client.patch(
                f"/api/billing/invoices/{invoice.pk}/",
                {
                    "notes": f"Updated {status_val}",
                    "items": [
                        {
                            "description": "Updated Item",
                            "quantity": "2.00",
                            "unit_price": "500.00",
                            "discount_percent": "0.00",
                            "gst_rate": "0.00",
                        }
                    ],
                },
                format="json",
                **self.headers,
            )
            self.assertEqual(res.status_code, 200, res.data)
            invoice.refresh_from_db()
            self.assertEqual(invoice.notes, f"Updated {status_val}")
            self.assertEqual(invoice.total_amount, Decimal("1000.00"))

    def test_invoice_premium_and_discount_update_total_amount_non_itemized(self):
        invoice = Invoice.objects.create(
            user=self.admin,
            patient=self.patient1,
            invoice_type_tag=InvoiceType.STANDARD,
            subtotal=Decimal("1000.00"),
            total_amount=Decimal("1000.00"),
            paid_amount=Decimal("1000.00"),
            remaining_amount=Decimal("0.00"),
            status=InvoiceStatus.PAID,
        )

        # Adding premium increases total_amount and remaining_amount and updates status
        res = self.client.patch(
            f"/api/billing/invoices/{invoice.pk}/",
            {"premium_amount": "250.00"},
            format="json",
            **self.headers,
        )
        self.assertEqual(res.status_code, 200, res.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.total_amount, Decimal("1250.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("250.00"))
        self.assertEqual(invoice.status, InvoiceStatus.PARTIALLY_PAID)

        # Adding discount decreases total_amount and remaining_amount and restores PAID status
        res = self.client.patch(
            f"/api/billing/invoices/{invoice.pk}/",
            {"discount_amount": "250.00"},
            format="json",
            **self.headers,
        )
        self.assertEqual(res.status_code, 200, res.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.total_amount, Decimal("1000.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("0.00"))
        self.assertEqual(invoice.status, InvoiceStatus.PAID)

        # Removing premium & updating discount directly via save() also updates total_amount
        invoice.premium_amount = Decimal("100.00")
        invoice.discount_amount = Decimal("50.00")
        invoice.save()
        invoice.refresh_from_db()
        self.assertEqual(invoice.total_amount, Decimal("1050.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("50.00"))

        # Creating a non-itemized invoice via API with premium and discount computes total_amount
        create_res = self.client.post(
            "/api/billing/invoices/",
            {
                "patient": self.patient1.pk,
                "invoice_type_tag": InvoiceType.STANDARD,
                "subtotal": "2000.00",
                "premium_amount": "300.00",
                "discount_amount": "100.00",
                "tax_amount": "50.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        self.assertEqual(Decimal(create_res.data["total_amount"]), Decimal("2250.00"))
        self.assertEqual(Decimal(create_res.data["remaining_amount"]), Decimal("2250.00"))

    def test_invoice_premium_and_discount_update_total_amount_itemized(self):
        create_res = self.client.post(
            "/api/billing/invoices/",
            {
                "patient": self.patient1.pk,
                "invoice_type_tag": InvoiceType.STANDARD,
                "premium_amount": "200.00",
                "discount_amount": "50.00",
                "items": [
                    {
                        "description": "Service",
                        "quantity": "1.00",
                        "unit_price": "1000.00",
                        "discount_percent": "0.00",
                        "gst_rate": "0.00",
                    }
                ],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)
        inv_id = create_res.data["id"]
        self.assertEqual(Decimal(create_res.data["total_amount"]), Decimal("1150.00"))
        self.assertEqual(Decimal(create_res.data["discount_amount"]), Decimal("50.00"))

        # Patch only premium_amount and discount_amount without resending items
        patch_res = self.client.patch(
            f"/api/billing/invoices/{inv_id}/",
            {"premium_amount": "300.00", "discount_amount": "100.00"},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(Decimal(patch_res.data["total_amount"]), Decimal("1200.00"))
        self.assertEqual(Decimal(patch_res.data["remaining_amount"]), Decimal("1200.00"))

        # Line-item discount_percent should not be double-subtracted when adding premium_amount
        line_disc_res = self.client.patch(
            f"/api/billing/invoices/{inv_id}/",
            {
                "premium_amount": "100.00",
                "discount_amount": "0.00",
                "items": [
                    {
                        "description": "Discounted Service",
                        "quantity": "1.00",
                        "unit_price": "1000.00",
                        "discount_percent": "10.00",
                        "gst_rate": "0.00",
                    }
                ],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(line_disc_res.status_code, 200, line_disc_res.data)
        self.assertEqual(Decimal(line_disc_res.data["discount_amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(line_disc_res.data["total_amount"]), Decimal("1000.00"))

        # Updating only premium_amount on an invoice with line-item discounts preserves line discount
        patch_prem_res = self.client.patch(
            f"/api/billing/invoices/{inv_id}/",
            {"premium_amount": "250.00"},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_prem_res.status_code, 200, patch_prem_res.data)
        self.assertEqual(Decimal(patch_prem_res.data["discount_amount"]), Decimal("100.00"))
        self.assertEqual(Decimal(patch_prem_res.data["total_amount"]), Decimal("1150.00"))

        # Recalculate endpoint also updates total_amount
        Invoice.objects.filter(pk=inv_id).update(total_amount=Decimal("0.00"), remaining_amount=Decimal("0.00"))
        recalc_res = self.client.get(f"/api/billing/invoices/{inv_id}/recalculate/", **self.headers)
        self.assertEqual(recalc_res.status_code, 200, recalc_res.data)
        self.assertEqual(Decimal(recalc_res.data["total_amount"]), Decimal("1150.00"))
        self.assertEqual(Decimal(recalc_res.data["remaining_amount"]), Decimal("1150.00"))


class InvoiceWhatsAppAPITests(TenantTestCase):
    """Tests for sending invoices via Fast2SMS WhatsApp API."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "O-hm Senior Care"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="wa-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)
        self.patient = Patient.objects.create(
            registered_by=self.admin,
            first_name="Asha",
            last_name="Verma",
            phone="9876543210",
            address="12 MG Road",
            emergency_contact="Ravi Verma",
            emergency_phone="9876543211",
            gender="female",
        )
        self.invoice = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            customer_name="Asha | Verma",
            subtotal=Decimal("1250.00"),
            total_amount=Decimal("1250.00"),
            remaining_amount=Decimal("1250.00"),
            status=InvoiceStatus.ISSUED,
        )
        self.resource_invoice = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            customer_name="Rohan Rao",
            subtotal=Decimal("500.00"),
            total_amount=Decimal("500.00"),
            remaining_amount=Decimal("500.00"),
            status=InvoiceStatus.ISSUED,
            invoice_type_tag=InvoiceType.RESOURCE,
            booking_entity=BookingEntity.RESOURCE,
        )

    def _mock_response(self, payload, status_code=200):
        from unittest.mock import MagicMock

        mock_resp = MagicMock()
        mock_resp.status_code = status_code
        mock_resp.json.return_value = payload
        mock_resp.raise_for_status.return_value = None
        return mock_resp

    def test_send_whatsapp_success_with_uploaded_pdf_file(self):
        from unittest.mock import patch
        from django.test import override_settings

        pdf_bytes = b"%PDF-1.4\n%test invoice\n%%EOF"
        uploaded_pdf = SimpleUploadedFile(
            "patient invoice.pdf",
            pdf_bytes,
            content_type="application/pdf",
        )
        with (
            override_settings(
                FAST2SMS_AUTH_KEY="test-key",
                FAST2SMS_WHATSAPP_PHONE_NUMBER_ID="579519398574288",
                FAST2SMS_WHATSAPP_API_VERSION="v26.0",
                FAST2SMS_INVOICE_TEMPLATE_NAME="send_invoice",
                FAST2SMS_INVOICE_TEMPLATE_LANGUAGE="en",
            ),
            patch("apps.billing.services.requests.post") as mock_post,
        ):
            mock_post.side_effect = [
                self._mock_response({"id": "1037543291543636"}),
                self._mock_response(
                    {
                        "messaging_product": "whatsapp",
                        "messages": [{"id": "wamid.HBgM123", "message_status": "accepted"}],
                    }
                ),
            ]
            res = self.client.post(
                f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
                {"phone": "+91 98765-43210", "file": uploaded_pdf},
                format="multipart",
                **self.headers,
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["phone"], "9876543210")
        self.assertEqual(res.data["media_id"], "1037543291543636")
        self.assertEqual(res.data["request_id"], "wamid.HBgM123")
        self.assertEqual(res.data["message_status"], "accepted")
        self.assertEqual(res.data["document_filename"], "patient-invoice.pdf")
        self.assertEqual(
            res.data["variables"],
            {
                "full_name": "Asha Verma",
                "invoice_number": self.invoice.invoice_number,
                "amount": "1,250.00",
                "tenant_name": "O-hm Senior Care",
            },
        )
        self.assertEqual(mock_post.call_count, 2)

        upload_args, upload_kwargs = mock_post.call_args_list[0]
        self.assertEqual(
            upload_args[0],
            "https://www.fast2sms.com/dev/whatsapp/v26.0/579519398574288/media",
        )
        self.assertEqual(upload_kwargs["headers"]["authorization"], "test-key")
        self.assertEqual(upload_kwargs["data"]["messaging_product"], "whatsapp")
        self.assertEqual(upload_kwargs["files"]["file"], ("patient-invoice.pdf", pdf_bytes, "application/pdf"))

        msg_args, msg_kwargs = mock_post.call_args_list[1]
        self.assertEqual(
            msg_args[0],
            "https://www.fast2sms.com/dev/whatsapp/v26.0/579519398574288/messages",
        )
        self.assertEqual(msg_kwargs["headers"]["authorization"], "test-key")
        self.assertEqual(msg_kwargs["json"]["to"], "919876543210")
        self.assertEqual(msg_kwargs["json"]["template"]["name"], "send_invoice")
        self.assertEqual(msg_kwargs["json"]["template"]["language"]["code"], "en")
        self.assertEqual(
            msg_kwargs["json"]["template"]["components"],
            [
                {
                    "type": "header",
                    "parameters": [
                        {
                            "type": "document",
                            "document": {
                                "id": "1037543291543636",
                                "filename": "patient-invoice.pdf",
                            },
                        }
                    ],
                },
                {
                    "type": "body",
                    "parameters": [
                        {"type": "text", "parameter_name": "full_name", "text": "Asha Verma"},
                        {"type": "text", "parameter_name": "invoice_number", "text": self.invoice.invoice_number},
                        {"type": "text", "parameter_name": "amount", "text": "1,250.00"},
                        {"type": "text", "parameter_name": "tenant_name", "text": "O-hm Senior Care"},
                    ],
                },
            ],
        )
        self.invoice.refresh_from_db()
        self.assertIsNotNone(self.invoice.sent_at)

    def test_send_whatsapp_resource_invoice_falls_back_to_stored_invoice_pdf(self):
        from unittest.mock import MagicMock, patch
        from django.test import override_settings

        pdf_bytes = b"%PDF-1.4\n%stored invoice\n%%EOF"
        Invoice.objects.filter(pk=self.resource_invoice.pk).update(pdf="invoices/stored-res.pdf")

        mock_open_cm = MagicMock()
        mock_open_cm.__enter__.return_value.read.return_value = pdf_bytes
        mock_open_cm.__exit__.return_value = False

        with (
            override_settings(
                FAST2SMS_AUTH_KEY="test-key",
                FAST2SMS_WHATSAPP_PHONE_NUMBER_ID="579519398574288",
            ),
            patch("django.db.models.fields.files.FieldFile.open", return_value=mock_open_cm),
            patch("apps.billing.services.requests.post") as mock_post,
        ):
            mock_post.side_effect = [
                self._mock_response({"id": "99887766"}),
                self._mock_response({"messages": [{"id": "wamid.RES999", "message_status": "accepted"}]}),
            ]
            res = self.client.post(
                f"/api/billing/resource-invoices/{self.resource_invoice.pk}/send-whatsapp/",
                {"phone": "919876543210"},
                format="multipart",
                **self.headers,
            )

        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["media_id"], "99887766")
        self.assertEqual(res.data["request_id"], "wamid.RES999")
        self.assertEqual(res.data["document_filename"], "stored-res.pdf")
        _, upload_kwargs = mock_post.call_args_list[0]
        self.assertEqual(upload_kwargs["files"]["file"], ("stored-res.pdf", pdf_bytes, "application/pdf"))

    def test_send_whatsapp_validation_and_error_cases(self):
        from unittest.mock import patch
        from django.test import override_settings
        import requests

        valid_pdf = SimpleUploadedFile("inv.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")

        # Missing phone
        res = self.client.post(
            f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
            {},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("phone", res.data)

        # Invalid phone
        res = self.client.post(
            f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
            {"phone": "12345"},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("phone", res.data)

        # Non-PDF file rejected
        bad_file = SimpleUploadedFile("notes.txt", b"hello", content_type="text/plain")
        res = self.client.post(
            f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
            {"phone": "9876543210", "file": bad_file},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res.status_code, 400)
        self.assertIn("file", res.data)

        # Missing config -> 503
        with override_settings(FAST2SMS_AUTH_KEY="", FAST2SMS_WHATSAPP_PHONE_NUMBER_ID=""):
            res = self.client.post(
                f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
                {"phone": "9876543210", "file": valid_pdf},
                format="multipart",
                **self.headers,
            )
        self.assertEqual(res.status_code, 503)

        # Missing file and invoice.pdf -> 400
        with override_settings(FAST2SMS_AUTH_KEY="test-key", FAST2SMS_WHATSAPP_PHONE_NUMBER_ID="579519398574288"):
            res = self.client.post(
                f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
                {"phone": "9876543210"},
                format="multipart",
                **self.headers,
            )
        self.assertEqual(res.status_code, 400)
        self.assertIn("No PDF", res.data["detail"])

        # Fast2SMS rejects media upload -> 400 with error message
        upload_pdf_1 = SimpleUploadedFile("inv.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")
        with (
            override_settings(FAST2SMS_AUTH_KEY="test-key", FAST2SMS_WHATSAPP_PHONE_NUMBER_ID="579519398574288"),
            patch("apps.billing.services.requests.post") as mock_post,
        ):
            mock_post.return_value = self._mock_response(
                {"error": {"message": "Invalid phone number id"}},
                status_code=400,
            )
            res = self.client.post(
                f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
                {"phone": "9876543210", "file": upload_pdf_1},
                format="multipart",
                **self.headers,
            )
        self.assertEqual(res.status_code, 400)
        self.assertIn("invalid phone number id", res.data["detail"].lower())

        # Network error -> 502
        upload_pdf_2 = SimpleUploadedFile("inv.pdf", b"%PDF-1.4\n%%EOF", content_type="application/pdf")
        with (
            override_settings(FAST2SMS_AUTH_KEY="test-key", FAST2SMS_WHATSAPP_PHONE_NUMBER_ID="579519398574288"),
            patch("apps.billing.services.requests.post", side_effect=requests.Timeout("timed out")),
        ):
            res = self.client.post(
                f"/api/billing/invoices/{self.invoice.pk}/send-whatsapp/",
                {"phone": "9876543210", "file": upload_pdf_2},
                format="multipart",
                **self.headers,
            )
        self.assertEqual(res.status_code, 502)


class InvoicePaymentDoubleCountFixTests(TenantTestCase):
    """Regression tests preventing paid_amount from doubling total_amount."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Payment Integrity Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="pay-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)
        self.patient = Patient.objects.create(
            registered_by=self.admin,
            first_name="Kiran",
            last_name="Rao",
            phone="9876543210",
            address="10 Church St",
            emergency_contact="Meera Rao",
            emergency_phone="9876543211",
            gender="male",
        )

    def test_recalculate_payments_does_not_double_count_amount_received_with_payments(self):
        invoice = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            subtotal=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            amount_received=Decimal("75000.00"),
            remaining_amount=Decimal("75000.00"),
            status=InvoiceStatus.ISSUED,
        )
        Payment.objects.create(
            invoice=invoice,
            patient=self.patient,
            amount=Decimal("75000.00"),
            method=PaymentMethod.BANK,
            is_verified=True,
        )

        invoice.refresh_from_db()
        self.assertEqual(invoice.paid_amount, Decimal("75000.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("0.00"))
        self.assertEqual(invoice.status, InvoiceStatus.PAID)

    def test_invoice_serializer_ignores_writable_amount_received(self):
        res = self.client.post(
            "/api/billing/invoices/",
            {
                "patient": self.patient.pk,
                "invoice_type_tag": InvoiceType.STANDARD,
                "subtotal": "75000.00",
                "amount_received": "75000.00",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(Decimal(res.data["amount_received"]), Decimal("0.00"))
        self.assertEqual(Decimal(res.data["paid_amount"]), Decimal("0.00"))

    def test_add_payment_and_payment_create_reject_overpayment_and_duplicate_reference(self):
        invoice = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            subtotal=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            remaining_amount=Decimal("75000.00"),
            status=InvoiceStatus.ISSUED,
        )

        res1 = self.client.post(
            f"/api/billing/invoices/{invoice.pk}/add_payment/",
            {"amount": "50000.00", "method": PaymentMethod.UPI, "reference": "UTR-123"},
            format="json",
            **self.headers,
        )
        self.assertEqual(res1.status_code, 201, res1.data)

        # Same external reference on same invoice is rejected
        dup_ref = self.client.post(
            f"/api/billing/invoices/{invoice.pk}/add_payment/",
            {"amount": "10000.00", "method": PaymentMethod.UPI, "reference": "UTR-123"},
            format="json",
            **self.headers,
        )
        self.assertEqual(dup_ref.status_code, 400)

        # Amount exceeding remaining balance is rejected
        overpay = self.client.post(
            "/api/billing/payments/",
            {"invoice_id": invoice.pk, "amount": "50000.00", "method": PaymentMethod.CASH},
            format="json",
            **self.headers,
        )
        self.assertEqual(overpay.status_code, 400)

        # Settling remaining 25,000 succeeds and blocks further payments
        res2 = self.client.post(
            "/api/billing/payments/",
            {"invoice_id": invoice.pk, "amount": "25000.00", "method": PaymentMethod.CASH},
            format="json",
            **self.headers,
        )
        self.assertEqual(res2.status_code, 201, res2.data)

        already_paid = self.client.post(
            f"/api/billing/invoices/{invoice.pk}/add_payment/",
            {"amount": "1000.00", "method": PaymentMethod.CASH},
            format="json",
            **self.headers,
        )
        self.assertEqual(already_paid.status_code, 400)

        invoice.refresh_from_db()
        self.assertEqual(invoice.paid_amount, Decimal("75000.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("0.00"))
        self.assertEqual(invoice.status, InvoiceStatus.PAID)

    def test_verify_razorpay_is_idempotent_for_same_payment_id(self):
        import hashlib
        import hmac
        from unittest.mock import MagicMock, patch
        from django.test import override_settings

        invoice = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            subtotal=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            remaining_amount=Decimal("75000.00"),
            status=InvoiceStatus.ISSUED,
        )
        order_id = "order_test_123"
        payment_id = "pay_test_123"
        secret = "rzp_test_secret"
        sig = hmac.new(
            secret.encode(),
            f"{order_id}|{payment_id}".encode(),
            hashlib.sha256,
        ).hexdigest()

        mock_rzp = MagicMock()
        mock_rzp.payment.fetch.return_value = {"amount": 7500000}

        with (
            override_settings(RAZORPAY_KEY_SECRET=secret),
            patch("apps.billing.views.RAZORPAY_CLIENT", mock_rzp, create=True),
        ):
            first = self.client.post(
                f"/api/billing/invoices/{invoice.pk}/verify_razorpay/",
                {
                    "razorpay_order_id": order_id,
                    "razorpay_payment_id": payment_id,
                    "razorpay_signature": sig,
                },
                format="json",
                **self.headers,
            )
            second = self.client.post(
                f"/api/billing/invoices/{invoice.pk}/verify_razorpay/",
                {
                    "razorpay_order_id": order_id,
                    "razorpay_payment_id": payment_id,
                    "razorpay_signature": sig,
                },
                format="json",
                **self.headers,
            )

        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(first.data["id"], second.data["id"])
        invoice.refresh_from_db()
        self.assertEqual(invoice.payments.count(), 1)
        self.assertEqual(invoice.paid_amount, Decimal("75000.00"))
        self.assertEqual(invoice.remaining_amount, Decimal("0.00"))

    def test_fix_duplicate_invoice_payments_command_repairs_data(self):
        from io import StringIO
        from django.core.management import call_command

        inv_a = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            subtotal=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            amount_received=Decimal("75000.00"),
            paid_amount=Decimal("150000.00"),
            remaining_amount=Decimal("0.00"),
            status=InvoiceStatus.PAID,
        )
        Payment.objects.create(
            invoice=inv_a,
            patient=self.patient,
            amount=Decimal("75000.00"),
            method=PaymentMethod.BANK,
            reference="REF-A1",
            is_verified=True,
        )
        Invoice.objects.filter(pk=inv_a.pk).update(paid_amount=Decimal("150000.00"))

        inv_b = Invoice.objects.create(
            patient=self.patient,
            user=self.admin,
            subtotal=Decimal("75000.00"),
            total_amount=Decimal("75000.00"),
            remaining_amount=Decimal("75000.00"),
            status=InvoiceStatus.ISSUED,
        )
        Payment.objects.create(
            invoice=inv_b,
            patient=self.patient,
            amount=Decimal("75000.00"),
            method=PaymentMethod.RAZORPAY,
            reference="pay_dup_999",
            is_verified=True,
        )
        Payment.objects.create(
            invoice=inv_b,
            patient=self.patient,
            amount=Decimal("75000.00"),
            method=PaymentMethod.RAZORPAY,
            reference="pay_dup_999",
            is_verified=True,
        )

        # Dry run makes no changes
        out_dry = StringIO()
        call_command(
            "fix_duplicate_invoice_payments",
            "--schema", self.tenant.schema_name,
            "--deduplicate-references",
            stdout=out_dry,
        )
        inv_a.refresh_from_db()
        inv_b.refresh_from_db()
        self.assertEqual(inv_a.paid_amount, Decimal("150000.00"))
        self.assertEqual(inv_b.paid_amount, Decimal("150000.00"))

        # Apply repairs both invoices
        out_apply = StringIO()
        call_command(
            "fix_duplicate_invoice_payments",
            "--schema", self.tenant.schema_name,
            "--deduplicate-references",
            "--apply",
            stdout=out_apply,
        )
        inv_a.refresh_from_db()
        inv_b.refresh_from_db()
        self.assertEqual(inv_a.amount_received, Decimal("0.00"))
        self.assertEqual(inv_a.paid_amount, Decimal("75000.00"))
        self.assertEqual(inv_b.payments.count(), 1)
        self.assertEqual(inv_b.paid_amount, Decimal("75000.00"))
