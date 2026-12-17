from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.utils import timezone
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.constants import BookingEntity, BookingStatus, BookingType, InvoiceStatus, PaymentMethod, PeriodChoices
from apps.billing.models import Invoice, Location, Package, Patient, Payment, PrimaryOrder, SecondaryOrder
from apps.catalog.models import Service, Venue


class AnalyticsSmokeTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Analytics Provider"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="analytics-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

        self.loc1 = Location.objects.create(
            user=self.admin,
            location_type=BookingType.IN_HOUSE,
            building_name="Alpha Center",
            address_line1="1st Main",
            locality="Indiranagar",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560038",
        )
        self.loc2 = Location.objects.create(
            user=self.admin,
            location_type=BookingType.OPD,
            building_name="Beta Clinic",
            address_line1="2nd Main",
            locality="Whitefield",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560066",
        )
        self.venue1 = Venue.objects.create(owner=self.admin, name="Alpha Home", location=self.loc1)
        self.venue2 = Venue.objects.create(owner=self.admin, name="Beta Clinic", location=self.loc2)
        self.service = Service.objects.create(owner=self.admin, name="Care", service_type=BookingType.IN_HOUSE)
        self.pkg1 = Package.objects.create(
            name="Monthly Alpha", price=Decimal("5000.00"),
            package_type=BookingType.IN_HOUSE, period=PeriodChoices.MONTHLY,
        )
        self.pkg2 = Package.objects.create(
            name="Daily Beta", price=Decimal("1000.00"),
            package_type=BookingType.OPD, period=PeriodChoices.DAILY,
        )
        self.patient = Patient.objects.create(
            registered_by=self.admin,
            first_name="Asha",
            last_name="Rao",
            phone="9000000001",
            address="Bengaluru",
            emergency_contact="Kiran",
            emergency_phone="9000000002",
            gender="female",
        )
        now = timezone.now()
        self.po1 = PrimaryOrder.objects.create(
            user=self.admin, patient=self.patient, booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.IN_HOUSE, start_datetime=now, end_datetime=now + timedelta(days=5),
        )
        self.so1 = SecondaryOrder.objects.create(
            primary_order=self.po1, package=self.pkg1, venue=self.venue1, service=self.service,
            booking_entity=BookingEntity.VENUE, booking_type=BookingType.IN_HOUSE,
            start_datetime=now, end_datetime=now + timedelta(days=5), status=BookingStatus.BOOKED,
        )
        self.po2 = PrimaryOrder.objects.create(
            user=self.admin, patient=self.patient, booking_entity=BookingEntity.VENUE,
            booking_type=BookingType.OPD, start_datetime=now, end_datetime=now + timedelta(days=2),
        )
        self.so2 = SecondaryOrder.objects.create(
            primary_order=self.po2, package=self.pkg2, venue=self.venue2,
            booking_entity=BookingEntity.VENUE, booking_type=BookingType.OPD,
            start_datetime=now, end_datetime=now + timedelta(days=2), status=BookingStatus.BOOKED,
        )
        self.inv1 = Invoice.objects.create(
            user=self.admin, patient=self.patient, secondary_order=self.so1,
            period_start=self.so1.start_datetime, period_end=self.so1.end_datetime,
            subtotal=Decimal("5000.00"), total_amount=Decimal("5000.00"),
            remaining_amount=Decimal("5000.00"), status=InvoiceStatus.PAID,
        )
        self.inv2 = Invoice.objects.create(
            user=self.admin, patient=self.patient, secondary_order=self.so2,
            period_start=self.so2.start_datetime, period_end=self.so2.end_datetime,
            subtotal=Decimal("1000.00"), total_amount=Decimal("1000.00"),
            remaining_amount=Decimal("1000.00"), status=InvoiceStatus.PAID,
        )
        Payment.objects.create(
            invoice=self.inv1, patient=self.patient, amount=Decimal("5000.00"),
            method=PaymentMethod.UPI, is_verified=True, recorded_by=self.admin,
        )
        Payment.objects.create(
            invoice=self.inv2, patient=self.patient, amount=Decimal("1000.00"),
            method=PaymentMethod.CASH, is_verified=True, recorded_by=self.admin,
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_analytics_import(self):
        from .views import DashboardKPIAPIView, PaymentMasterViewSet
        self.assertIsNotNone(DashboardKPIAPIView)
        self.assertIsNotNone(PaymentMasterViewSet)

    def test_analytics_invoices_and_kpis_location_filtering(self):
        res = self.client.get("/api/analytics/invoices/?locality=Indiranagar&booking_type=IN_HOUSE", **self.headers)
        self.assertEqual(res.status_code, 200, res.data)
        rows = self._results(res)
        self.assertEqual([r["id"] for r in rows], [self.inv1.pk])
        self.assertEqual(rows[0]["booking_type"], BookingType.IN_HOUSE)
        self.assertEqual(rows[0]["locality"], "Indiranagar")
        self.assertEqual(rows[0]["location"], self.loc1.full_address())

        kpi_res = self.client.get("/api/analytics/dashboard-kpis/?period=daily&locality=Whitefield", **self.headers)
        self.assertEqual(kpi_res.status_code, 200, kpi_res.data)
        self.assertEqual(kpi_res.data["bookings_created"], 1)
        self.assertEqual(Decimal(str(kpi_res.data["amount_collected"])), Decimal("1000.00"))

        pm_res = self.client.get(
            f"/api/analytics/payment-master/month-wise-performance/?location={self.loc1.pk}",
            **self.headers,
        )
        self.assertEqual(pm_res.status_code, 200, pm_res.data)
        self.assertEqual(Decimal(str(pm_res.data["summary"]["total_amt_collected"])), Decimal("5000.00"))

    def test_analytics_invoices_unpaid_status_and_issue_date_year_filtering(self):
        inv_issued = Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2026, 12, 10),
            period_end=None,
            subtotal=Decimal("2000.00"),
            total_amount=Decimal("2000.00"),
            remaining_amount=Decimal("2000.00"),
            status=InvoiceStatus.ISSUED,
        )
        inv_overdue = Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2026, 12, 15),
            period_start=datetime(2026, 12, 15, tzinfo=dt_timezone.utc),
            period_end=datetime(2027, 1, 14, tzinfo=dt_timezone.utc),
            subtotal=Decimal("3000.00"),
            total_amount=Decimal("3000.00"),
            remaining_amount=Decimal("3000.00"),
            status=InvoiceStatus.OVERDUE,
        )
        inv_unpaid = Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2026, 5, 1),
            subtotal=Decimal("1500.00"),
            total_amount=Decimal("1500.00"),
            remaining_amount=Decimal("1500.00"),
            status=InvoiceStatus.UNPAID,
        )
        inv_partial = Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2026, 6, 1),
            subtotal=Decimal("2500.00"),
            total_amount=Decimal("2500.00"),
            paid_amount=Decimal("500.00"),
            remaining_amount=Decimal("2000.00"),
            status=InvoiceStatus.PARTIALLY_PAID,
        )
        Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2026, 6, 2),
            subtotal=Decimal("500.00"),
            total_amount=Decimal("500.00"),
            remaining_amount=Decimal("500.00"),
            status=InvoiceStatus.DRAFT,
        )
        Invoice.objects.create(
            user=self.admin,
            patient=self.patient,
            issue_date=date(2025, 12, 20),
            subtotal=Decimal("800.00"),
            total_amount=Decimal("800.00"),
            remaining_amount=Decimal("800.00"),
            status=InvoiceStatus.OVERDUE,
        )

        res = self.client.get(
            "/api/analytics/invoices/?status=UNPAID&page=1&page_size=20&ordering=-issue_date&year=2026&year_type=CY",
            **self.headers,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["count"], 3)
        self.assertEqual(
            [r["id"] for r in self._results(res)],
            [inv_overdue.pk, inv_issued.pk, inv_unpaid.pk],
        )

        # Explicit OVERDUE filter remains narrow
        overdue_res = self.client.get(
            "/api/analytics/invoices/?status=OVERDUE&year=2026&year_type=CY",
            **self.headers,
        )
        self.assertEqual(overdue_res.status_code, 200, overdue_res.data)
        self.assertEqual([r["id"] for r in self._results(overdue_res)], [inv_overdue.pk])

        # Multiple status values combine UNPAID expansion with PARTIALLY_PAID
        multi_res = self.client.get(
            "/api/analytics/invoices/?status=UNPAID&status=PARTIALLY_PAID&ordering=-issue_date&year=2026&year_type=CY",
            **self.headers,
        )
        self.assertEqual(multi_res.status_code, 200, multi_res.data)
        self.assertEqual(
            {r["id"] for r in self._results(multi_res)},
            {inv_overdue.pk, inv_issued.pk, inv_partial.pk, inv_unpaid.pk},
        )

        # Payment master CY and FY unpaid and overdue counts match
        cy_res = self.client.get(
            "/api/analytics/payment-master/month-wise-performance/?year=2026&year_type=CY",
            **self.headers,
        )
        self.assertEqual(cy_res.status_code, 200, cy_res.data)
        self.assertEqual(cy_res.data["summary"]["total_unpaid_invoices"], 3)
        self.assertEqual(cy_res.data["summary"]["total_overdue_invoices"], 1)
        dec_row = next(r for r in cy_res.data["rows"] if r["month"] == "Dec'2026")
        self.assertEqual(dec_row["overdue_invoices"], 1)
        may_row = next(r for r in cy_res.data["rows"] if r["month"] == "May'2026")
        self.assertEqual(may_row["overdue_invoices"], 0)

        fy_res = self.client.get(
            "/api/analytics/payment-master/month-wise-performance/?year=2027&year_type=FY",
            **self.headers,
        )
        self.assertEqual(fy_res.status_code, 200, fy_res.data)
        self.assertEqual(fy_res.data["summary"]["total_unpaid_invoices"], 3)
        self.assertEqual(fy_res.data["summary"]["total_overdue_invoices"], 1)

        empty_res = self.client.get(
            "/api/analytics/payment-master/month-wise-performance/?year=2020&year_type=CY",
            **self.headers,
        )
        self.assertEqual(empty_res.status_code, 200, empty_res.data)
        self.assertEqual(empty_res.data["summary"]["total_overdue_invoices"], 0)
