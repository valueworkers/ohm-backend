from datetime import timedelta
from decimal import Decimal

from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.constants import ROLE_CUSTOMER
from apps.accounts.models import User, UserDocument
from apps.billing.constants import BookingEntity, BookingStatus, BookingType, InvoiceStatus, PaymentMethod, PeriodChoices
from apps.billing.models import (
    Invoice,
    Package,
    Patient,
    PatientDocument,
    Payment,
    PrimaryOrder,
    SecondaryOrder,
)
from apps.catalog.models import Venue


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

        self.venue = Venue.objects.create(owner=self.admin, name="Care Home A")
        self.package = Package.objects.create(
            owner=self.admin,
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
