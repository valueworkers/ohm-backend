from decimal import Decimal
import json
from django.contrib import admin
from django.db import ProgrammingError, connection
from django.test import RequestFactory, TestCase
from unittest.mock import patch
from django.utils import timezone
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.platform.middleware import TenantHeaderMiddleware

from apps.platform.models import Tenant, Booking, Quote, Invoice, Payment, Plan

User = get_user_model()


class PlatformTenantEntitiesTest(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(
            email="superadmin@ohm.com", password="password123"
        )
        self.tenant = Tenant.objects.create(
            name="Sunrise Healthcare",
            schema_name="sunrise",
            contact_emails={"primary": "sunrise@example.com"},
            contact_phones={"primary": "9876543210"},
        )
        self.plan = Plan.objects.create(
            name="Professional",
            code="pro",
            amount=Decimal("5000.00"),
            billing_period="monthly",
        )
        self.client = APIClient()
        self.client.force_authenticate(user=self.user)

    def test_booking_crud_and_convert_to_invoice(self):
        now = timezone.now()
        data = {
            "tenant": self.tenant.id,
            "title": "Onboarding & System Setup",
            "booking_type": "onboarding",
            "status": "confirmed",
            "start_datetime": now.isoformat(),
            "end_datetime": (now + timezone.timedelta(hours=2)).isoformat(),
            "total_amount": "2500.00",
            "notes": "Kickoff with IT team",
        }
        res = self.client.post("/api/platform/bookings/", data, format="json")
        self.assertEqual(res.status_code, 201)
        booking_id = res.data["id"]
        self.assertEqual(res.data["tenant_name"], "Sunrise Healthcare")
        self.assertEqual(res.data["contact_name"], "Sunrise Healthcare")

        # List with filter
        list_res = self.client.get(f"/api/platform/bookings/?tenant={self.tenant.id}")
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(len(list_res.data["results"]), 1)

        # Convert to invoice
        conv_res = self.client.post(f"/api/platform/bookings/{booking_id}/convert-to-invoice/")
        self.assertEqual(conv_res.status_code, 201)
        self.assertEqual(conv_res.data["tenant"], self.tenant.id)
        self.assertEqual(conv_res.data["booking"], booking_id)

    def test_quote_with_tenant(self):
        data = {
            "tenant": self.tenant.id,
            "state": "Karnataka",
            "valid_days": 30,
            "lines": [
                {
                    "item": "Enterprise Setup",
                    "kind": "custom",
                    "qty": "1.00",
                    "uom": "PCS",
                    "unit_price": "10000.00",
                    "gst_rate": "18.00",
                }
            ],
        }
        res = self.client.post("/api/platform/quotes/", data, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["tenant"], self.tenant.id)
        self.assertEqual(res.data["tenant_name"], "Sunrise Healthcare")

        # List with tenant filter
        list_res = self.client.get(f"/api/platform/quotes/?tenant={self.tenant.id}")
        self.assertEqual(list_res.status_code, 200)
        self.assertGreaterEqual(len(list_res.data["results"]), 1)

    def test_payment_crud_with_tenant(self):
        # Create payment directly for tenant
        data = {
            "tenant": self.tenant.id,
            "amount": "5000.00",
            "currency": "INR",
            "method": "bank_transfer",
            "status": "succeeded",
            "reference": "UTR123456789",
        }
        res = self.client.post("/api/platform/payments/", data, format="json")
        self.assertEqual(res.status_code, 201)
        self.assertEqual(res.data["tenant"], self.tenant.id)
        self.assertEqual(res.data["tenant_name"], "Sunrise Healthcare")

        # List payments filtered by tenant
        list_res = self.client.get(f"/api/platform/payments/?tenant={self.tenant.id}")
        self.assertEqual(list_res.status_code, 200)
        self.assertEqual(len(list_res.data["results"]), 1)


class MultiTenantAdminTests(TestCase):
    def setUp(self):
        self.rf = RequestFactory()
        self.middleware = TenantHeaderMiddleware(lambda req: None)
        self.public_tenant, _ = Tenant.objects.get_or_create(
            schema_name="public",
            defaults={"name": "Public", "status": "active"}
        )
        self.active_tenant, _ = Tenant.objects.get_or_create(
            schema_name="apollo_clinic",
            defaults={"name": "Apollo Clinic", "status": "active"}
        )

    def tearDown(self):
        connection.set_schema_to_public()

    def test_admin_login_get_defaults_to_public(self):
        req = self.rf.get("/admin/login/")
        self.middleware.process_request(req)
        self.assertEqual(connection.schema_name, "public")
        self.assertIsNone(getattr(req, "_admin_tenant_error", None))

    def test_missing_public_tenant_table_returns_service_unavailable(self):
        missing_relation = Exception("undefined table")
        missing_relation.sqlstate = "42P01"
        db_error = ProgrammingError("relation \"platform_tenant\" does not exist")
        db_error.__cause__ = missing_relation

        req = self.rf.get("/api/platform/tenants/")
        with patch.object(Tenant.objects, "get", side_effect=db_error):
            response = self.middleware.process_request(req)

        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)["code"], "public_schema_unavailable")

    def test_admin_login_post_invalid_slug_sets_error_without_400_json(self):
        req = self.rf.post("/admin/login/", {"x_tenant": "invalid!slug"})
        resp = self.middleware.process_request(req)
        # Should not return a raw 400 JsonResponse for admin
        self.assertIsNone(resp)
        self.assertIn("Invalid workspace slug", getattr(req, "_admin_tenant_error", ""))
        self.assertEqual(connection.schema_name, "public")

    def test_admin_login_post_nonexistent_tenant_sets_error_without_404_json(self):
        req = self.rf.post("/admin/login/", {"x_tenant": "nonexistent-clinic"})
        resp = self.middleware.process_request(req)
        self.assertIsNone(resp)
        self.assertIn("Workspace 'nonexistent-clinic' not found", getattr(req, "_admin_tenant_error", ""))
        self.assertEqual(connection.schema_name, "public")

    def test_admin_login_post_valid_tenant_switches_schema(self):
        req = self.rf.post("/admin/login/", {"x_tenant": "apollo-clinic"})
        resp = self.middleware.process_request(req)
        self.assertIsNone(resp)
        self.assertIsNone(getattr(req, "_admin_tenant_error", None))
        self.assertEqual(connection.schema_name, "apollo_clinic")
        self.assertEqual(req.tenant.pk, self.active_tenant.pk)

    def test_admin_get_with_cookie_switches_schema(self):
        req = self.rf.get("/admin/billing/invoice/")
        req.COOKIES["x_tenant"] = "apollo-clinic"
        self.middleware.process_request(req)
        self.assertEqual(connection.schema_name, "apollo_clinic")

    def test_admin_process_response_sets_cookie_for_authenticated_tenant_user(self):
        from django.http import HttpResponse
        req = self.rf.get("/admin/")
        req.user = User(email="staff@apollo.com", is_active=True, is_staff=True)
        req.tenant = self.active_tenant
        response = HttpResponse()
        self.middleware.process_response(req, response)
        self.assertIn("x_tenant", response.cookies)
        self.assertEqual(response.cookies["x_tenant"].value, "apollo_clinic")

    def test_admin_process_response_deletes_cookie_on_logout(self):
        from django.http import HttpResponse
        req = self.rf.post("/admin/logout/")
        response = HttpResponse()
        self.middleware.process_response(req, response)
        self.assertIn("x_tenant", response.cookies)
        self.assertEqual(response.cookies["x_tenant"].value, "")

    def test_tenant_admin_form_prepopulates_from_cookie(self):
        from apps.platform.forms import TenantAdminAuthenticationForm
        req = self.rf.get("/admin/login/")
        req.COOKIES["x_tenant"] = "apollo-clinic"
        form = TenantAdminAuthenticationForm(request=req)
        self.assertEqual(form.fields["x_tenant"].initial, "apollo-clinic")

    def test_tenant_admin_form_rejects_non_staff_user(self):
        from apps.platform.forms import TenantAdminAuthenticationForm
        from django.core.exceptions import ValidationError
        form = TenantAdminAuthenticationForm()
        non_staff = User(email="patient@example.com", is_active=True, is_staff=False)
        with self.assertRaises(ValidationError) as ctx:
            form.confirm_login_allowed(non_staff)
        self.assertIn("does not have staff permissions", str(ctx.exception))

    def test_schema_isolation_permissions(self):
        from apps.platform.admin_base import PlatformModelAdmin, TenantModelAdmin
        class DummyRequest:
            user = User(is_superuser=True, is_active=True)

        req = DummyRequest()
        platform_admin = PlatformModelAdmin(Tenant, admin.site)
        tenant_admin = TenantModelAdmin(Tenant, admin.site)

        # Public schema
        connection.set_schema_to_public()
        self.assertTrue(platform_admin.has_module_permission(req))
        self.assertFalse(tenant_admin.has_module_permission(req))

        # Tenant schema
        connection.set_tenant(self.active_tenant)
        self.assertFalse(platform_admin.has_module_permission(req))
        self.assertTrue(tenant_admin.has_module_permission(req))


class PlatformDashboardAndAnalyticsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from datetime import date, timedelta
        from django.contrib.auth.models import Group, Permission
        from django_tenants.utils import schema_context
        from apps.accounts.models import EmployeeProfile, StaffForHire
        from apps.billing.constants import BookingEntity, BookingStatus, BookingType, PeriodChoices
        from apps.billing.models import (
            Invoice as TenantInvoice,
            Package,
            Patient,
            Payment as TenantPayment,
            PrimaryOrder,
            SecondaryOrder,
        )
        from apps.catalog.models import Resource, Service, Venue
        from apps.platform.analytics import get_platform_snapshot
        from apps.platform.models import Domain, PlatformAdmin, Subscription, TenantProvisioning

        connection.set_schema_to_public()
        cls.public_tenant, _ = Tenant.objects.get_or_create(
            schema_name="public",
            defaults={"name": "Public", "status": Tenant.Status.ACTIVE},
        )
        cls.baseline = get_platform_snapshot()
        cls.baseline_active_tenants = cls.baseline["control_plane"]["tenants_by_status"].get(
            Tenant.Status.ACTIVE, 0
        )
        cls.baseline_rejected_lobby = cls.baseline["control_plane"]["lobby_by_status"].get(
            TenantProvisioning.Status.REJECTED, 0
        )
        cls.super_admin = User.objects.create_superuser(
            email="platform-super@ohm.com",
            password="Password123!",
        )
        cls.plan = Plan.objects.create(
            name="Enterprise",
            code="enterprise-analytics",
            amount=Decimal("10000.00"),
            billing_period="monthly",
        )
        cls.tenant = Tenant.objects.create(
            name="Vaishnavi Medicare",
            schema_name="vaishnavi_test",
            status=Tenant.Status.ACTIVE,
            contact_emails={"primary": "vaishnavi@example.com"},
            contact_phones={"primary": "9876543210"},
        )
        Domain.objects.create(
            domain="vaishnavi-test.o-hm.com",
            tenant=cls.tenant,
            is_primary=True,
            verified=True,
        )
        Subscription.objects.create(
            tenant=cls.tenant,
            plan=cls.plan,
            status=Subscription.Status.ACTIVE,
            starts_at=timezone.now() - timedelta(days=5),
        )
        with patch.object(Tenant, "auto_create_schema", False):
            cls.pending_tenant = Tenant.objects.create(
                name="Pending Clinic",
                schema_name="pending_clinic_test",
                status=Tenant.Status.PROVISIONING,
            )

        applicant = User.objects.create_user(
            email="applicant@pendingclinic.com",
            password="Password123!",
        )
        cls.lobby_req = TenantProvisioning.objects.create(
            applicant=applicant,
            organization_name="Apollo Senior Care",
            slug="apollo-senior",
            contact_emails={"primary": "applicant@pendingclinic.com"},
            contact_phones={"primary": "9988776655"},
            requested_plan=cls.plan,
            status=TenantProvisioning.Status.SUBMITTED,
        )
        TenantProvisioning.objects.create(
            applicant=applicant,
            organization_name="Old Rejected Org",
            slug="old-rejected",
            contact_emails={"primary": "applicant@pendingclinic.com"},
            contact_phones={"primary": "9988776655"},
            requested_plan=cls.plan,
            status=TenantProvisioning.Status.REJECTED,
        )

        # Platform reviewer with view_tenant + is_staff=True
        view_tenant_perm = Permission.objects.get(
            content_type__app_label="tenants", codename="view_tenant"
        )
        reviewer_group = Group.objects.create(name="Platform Analyst")
        reviewer_group.permissions.add(view_tenant_perm)
        cls.staff_analyst = User.objects.create_user(
            email="analyst@ohm.com",
            password="Password123!",
            is_staff=True,
            is_active=True,
        )
        cls.staff_analyst.groups.add(reviewer_group)

        # Staff user WITHOUT view_tenant permission (clear auto-assigned Ops Admin group)
        cls.staff_no_perm = User.objects.create_user(
            email="noperm@ohm.com",
            password="Password123!",
            is_staff=True,
            is_active=True,
        )
        cls.staff_no_perm.groups.clear()

        # Non-staff public user (even with view_tenant) without Tenant Admin role or owned tenants
        cls.public_non_admin = User.objects.create_user(
            email="nonadmin@ohm.com",
            password="Password123!",
            is_staff=False,
            is_active=True,
        )
        cls.public_non_admin.groups.add(reviewer_group)

        # Public Tenant Admin / owner of cls.tenant (is_staff=False)
        cls.tenant_owner = User.objects.create_user(
            email="owner@vaishnavi.com",
            password="Password123!",
            is_staff=False,
            is_active=True,
        )
        cls.tenant.owners.add(cls.tenant_owner)

        # PlatformAdmin profile user (even if is_staff=False) with view_tenant
        cls.platform_admin_profile_user = User.objects.create_user(
            email="pa-profile@ohm.com",
            password="Password123!",
            is_staff=False,
            is_active=True,
        )
        cls.platform_admin_profile_user.groups.add(reviewer_group)
        PlatformAdmin.objects.create(user=cls.platform_admin_profile_user, title="Ops Lead")

        with schema_context(cls.tenant.schema_name):
            from apps.accounts.constants import ROLE_CUSTOMER, ROLE_STAFF, ROLE_TENANT_ADMIN, find_group_ci

            t_admin = User.objects.create_superuser(
                email="admin@vaishnavi.com",
                password="Password123!",
            )
            cls.tenant_admin = t_admin

            # Non-superuser Tenant Admin inside tenant schema (uses Tenant Admin group perms)
            cls.tenant_group_admin = User.objects.create_user(
                email="groupadmin@vaishnavi.com",
                password="Password123!",
                is_active=True,
            )
            cls.tenant_group_admin.groups.add(find_group_ci(ROLE_TENANT_ADMIN))

            # Customer user inside tenant schema (must be denied)
            cls.tenant_customer = User.objects.create_user(
                email="cust@vaishnavi.com",
                password="Password123!",
                is_active=True,
            )
            cls.tenant_customer.groups.add(find_group_ci(ROLE_CUSTOMER))

            # Staff user inside tenant schema (must be denied without billing.view_primaryorder)
            cls.tenant_staff = User.objects.create_user(
                email="staff@vaishnavi.com",
                password="Password123!",
                is_active=True,
            )
            cls.tenant_staff.groups.add(find_group_ci(ROLE_STAFF))

            # 3 active employees (one with VENDOR category) + 1 soft-deleted employee
            emp1 = User.objects.create_user(email="emp1@vaishnavi.com", password="Password123!")
            emp2 = User.objects.create_user(email="emp2@vaishnavi.com", password="Password123!")
            emp3 = User.objects.create_user(email="emp3@vaishnavi.com", password="Password123!")
            emp_del = User.objects.create_user(
                email="empdel@vaishnavi.com", password="Password123!", is_deleted=True, is_active=False
            )
            EmployeeProfile.objects.create(user=emp1, category=EmployeeProfile.EmployeeCategory.FULLTIME)
            EmployeeProfile.objects.create(user=emp2, category=EmployeeProfile.EmployeeCategory.PARTTIME)
            EmployeeProfile.objects.create(
                user=emp3,
                category=EmployeeProfile.EmployeeCategory.VENDOR,
                vendor_name="CareVendors",
                vendor_phone="9000000010",
            )
            EmployeeProfile.objects.create(user=emp_del, category=EmployeeProfile.EmployeeCategory.REGULAR)

            # StaffForHire: 2 listings, one overlapping vendor name (case-insensitive) + one new vendor
            StaffForHire.objects.create(
                staff_name="Nurse A",
                email="nursea@vendor.com",
                mobile_number="9111111111",
                vendor_name="carevendors",
                available_from=date.today(),
                price=Decimal("1500.00"),
                is_active=True,
            )
            StaffForHire.objects.create(
                staff_name="Nurse B",
                email="nurseb@vendor.com",
                mobile_number="9222222222",
                vendor_name="HealthBridge",
                available_from=date.today(),
                price=Decimal("1800.00"),
                is_active=True,
            )
            StaffForHire.objects.create(
                staff_name="Inactive Nurse",
                email="inactive@vendor.com",
                mobile_number="9333333333",
                vendor_name="InactiveVendor",
                available_from=date.today(),
                price=Decimal("1200.00"),
                is_active=False,
            )

            # 2 active services + 1 deleted, 1 venue, 1 resource
            svc1 = Service.objects.create(name="Nursing Care", service_type=BookingType.IN_HOUSE)
            Service.objects.create(name="Physiotherapy", service_type=BookingType.OPD)
            svc_del = Service.objects.create(name="Old Service", service_type=BookingType.OPD)
            svc_del.soft_delete()

            venue = Venue.objects.create(name="Main Center")
            resource = Resource.objects.create(name="Oxygen Concentrator")
            from apps.catalog.models import VenueStock
            VenueStock.objects.create(resource=resource, venue=venue)

            pkg = Package.objects.create(
                name="Monthly Nursing",
                price=Decimal("30000.00"),
                package_type=BookingType.IN_HOUSE,
                period=PeriodChoices.MONTHLY,
            )

            # 2 active patients + 1 soft-deleted patient
            p1 = Patient.objects.create(
                registered_by=t_admin, first_name="Rama", last_name="Rao",
                phone="9000000001", address="Bangalore",
                emergency_contact="Sita", emergency_phone="9000000002", gender="female",
            )
            p2 = Patient.objects.create(
                registered_by=t_admin, first_name="Mohan", last_name="Das",
                phone="9000000003", address="Bangalore",
                emergency_contact="Radha", emergency_phone="9000000004", gender="male",
            )
            p_del = Patient.objects.create(
                registered_by=t_admin, first_name="Del", last_name="Pat",
                phone="9000000005", address="Bangalore",
                emergency_contact="X", emergency_phone="9000000006", gender="male",
            )
            p_del.soft_delete()

            now = timezone.now()
            po1 = PrimaryOrder.objects.create(
                user=t_admin, patient=p1, booking_entity=BookingEntity.VENUE,
                booking_type=BookingType.IN_HOUSE, start_datetime=now,
                end_datetime=now + timedelta(days=10), status=BookingStatus.IN_PROGRESS,
            )
            so1 = SecondaryOrder.objects.create(
                primary_order=po1, package=pkg, venue=venue, service=svc1,
                booking_entity=BookingEntity.VENUE, booking_type=BookingType.IN_HOUSE,
                start_datetime=now, end_datetime=now + timedelta(days=10),
                subtotal=Decimal("50000.00"), status=BookingStatus.IN_PROGRESS,
            )
            po1.refresh_from_db()

            po2 = PrimaryOrder.objects.create(
                user=t_admin, patient=p2, booking_entity=BookingEntity.SERVICE,
                booking_type=BookingType.OPD, start_datetime=now - timedelta(days=40),
                end_datetime=now - timedelta(days=35), status=BookingStatus.FULFILLED,
            )
            so2 = SecondaryOrder.objects.create(
                primary_order=po2, package=pkg, service=svc1,
                booking_entity=BookingEntity.SERVICE, booking_type=BookingType.OPD,
                start_datetime=now - timedelta(days=40), end_datetime=now - timedelta(days=35),
                subtotal=Decimal("36200.00"), status=BookingStatus.FULFILLED,
            )
            PrimaryOrder.objects.filter(pk=po2.pk).update(created_at=now - timedelta(days=40))

            # Cancelled order should be counted in total_bookings but excluded from booking_value
            po3 = PrimaryOrder.objects.create(
                user=t_admin, patient=p2, booking_entity=BookingEntity.SERVICE,
                booking_type=BookingType.OPD, start_datetime=now,
                end_datetime=now + timedelta(days=2), status=BookingStatus.CANCELLED,
            )
            SecondaryOrder.objects.create(
                primary_order=po3, package=pkg, service=svc1,
                booking_entity=BookingEntity.SERVICE, booking_type=BookingType.OPD,
                start_datetime=now, end_datetime=now + timedelta(days=2),
                subtotal=Decimal("9999.00"), status=BookingStatus.CANCELLED,
            )

            inv1 = TenantInvoice.objects.create(
                user=t_admin, patient=p1, secondary_order=so1,
                period_start=so1.start_datetime, period_end=so1.end_datetime,
                subtotal=Decimal("50000.00"), total_amount=Decimal("50000.00"),
                remaining_amount=Decimal("0.00"),
            )
            inv2 = TenantInvoice.objects.create(
                user=t_admin, patient=p2, secondary_order=so2,
                period_start=so2.start_datetime, period_end=so2.end_datetime,
                subtotal=Decimal("36200.00"), total_amount=Decimal("36200.00"),
                remaining_amount=Decimal("0.00"),
            )
            TenantPayment.objects.create(
                invoice=inv1, patient=p1, amount=Decimal("50000.00"),
                method="UPI", is_verified=True, paid_date=now, recorded_by=t_admin,
            )
            TenantPayment.objects.create(
                invoice=inv2, patient=p2, amount=Decimal("36200.00"),
                method="CASH", is_verified=True, paid_date=now - timedelta(days=40), recorded_by=t_admin,
            )
            # Unverified payment must not count toward amount_collected
            TenantPayment.objects.create(
                invoice=inv1, patient=p1, amount=Decimal("5000.00"),
                method="CASH", is_verified=False, paid_date=now, recorded_by=t_admin,
            )

        connection.set_schema_to_public()

    def setUp(self):
        connection.set_schema_to_public()
        self.client = APIClient()

    def tearDown(self):
        connection.set_schema_to_public()

    def test_home_dashboard_returns_cross_tenant_summary(self):
        self.client.force_authenticate(user=self.super_admin)
        res = self.client.get("/api/platform/home-dashboard/")
        self.assertEqual(res.status_code, 200, res.data)

        self.assertEqual(res.data["scope"], "platform")
        self.assertIsNone(res.data["tenant"])
        base_cp = self.baseline["control_plane"]
        base_totals = self.baseline["totals"]
        self.assertEqual(res.data["no_of_tenants"], base_cp["total_tenants"] + 2)
        self.assertEqual(res.data["no_of_vendors"], base_totals["vendors"] + 2)
        self.assertEqual(res.data["no_of_employees"], base_totals["employees"] + 3)
        self.assertEqual(res.data["no_of_bookings"], base_totals["total_bookings"] + 3)
        self.assertEqual(
            Decimal(str(res.data["amount_collected"])),
            base_totals["amount_collected"] + Decimal("86200.00"),
        )
        self.assertEqual(res.data["lobby_pending"], base_cp["lobby_pending"] + 1)
        self.assertEqual(
            res.data["tenants_by_status"]["active"], self.baseline_active_tenants + 1
        )
        self.assertGreaterEqual(res.data["tenants_by_status"]["provisioning"], 1)
        recent_orgs = [r["organization_name"] for r in res.data["recent_onboarding_requests"]]
        self.assertIn("Apollo Senior Care", recent_orgs)

    def test_platform_analytics_returns_snapshot_and_tenant_breakdown(self):
        self.client.force_authenticate(user=self.super_admin)
        res = self.client.get("/api/platform/analytics/")
        self.assertEqual(res.status_code, 200, res.data)

        base_cp = self.baseline["control_plane"]
        base_totals = self.baseline["totals"]
        summary = res.data["summary"]
        self.assertEqual(summary["tenants"], base_cp["total_tenants"] + 2)
        self.assertEqual(summary["lobby_pending"], base_cp["lobby_pending"] + 1)
        self.assertEqual(
            Decimal(str(summary["booking_value"])),
            base_totals["booking_value"] + Decimal("86200.00"),
        )
        self.assertEqual(summary["total_bookings"], base_totals["total_bookings"] + 3)
        self.assertEqual(summary["patients"], base_totals["patients"] + 2)
        self.assertEqual(summary["employees"], base_totals["employees"] + 3)
        self.assertEqual(summary["services"], base_totals["services"] + 2)
        self.assertEqual(summary["vendors"], base_totals["vendors"] + 2)
        self.assertEqual(
            Decimal(str(summary["amount_collected"])),
            base_totals["amount_collected"] + Decimal("86200.00"),
        )
        self.assertEqual(summary["venues"], base_totals["venues"] + 1)
        self.assertEqual(summary["resources"], base_totals["resources"] + 1)
        self.assertEqual(summary["active_tenants"], self.baseline_active_tenants + 1)
        self.assertGreaterEqual(summary["provisioning_tenants"], 1)

        self.assertEqual(res.data["lobby"]["submitted"], base_cp["lobby_pending"] + 1)
        self.assertEqual(res.data["lobby"]["rejected"], self.baseline_rejected_lobby + 1)
        self.assertGreaterEqual(res.data["platform_billing"]["active_subscriptions"], 1)

        tenants_by_schema = {row["schema_name"]: row for row in res.data["tenants"]}
        self.assertTrue(tenants_by_schema["vaishnavi_test"]["schema_ready"])
        self.assertFalse(tenants_by_schema["pending_clinic_test"]["schema_ready"])
        self.assertEqual(tenants_by_schema["vaishnavi_test"]["patients"], 2)
        self.assertEqual(tenants_by_schema["vaishnavi_test"]["vendors"], 2)
        self.assertEqual(tenants_by_schema["vaishnavi_test"]["employees"], 3)
        self.assertEqual(tenants_by_schema["vaishnavi_test"]["total_bookings"], 3)

    def test_platform_analytics_filters_and_validation(self):
        self.client.force_authenticate(user=self.super_admin)

        res_daily = self.client.get(
            f"/api/platform/analytics/?period=daily&tenant={self.tenant.pk}"
        )
        self.assertEqual(res_daily.status_code, 200, res_daily.data)
        self.assertEqual(res_daily.data["summary"]["total_bookings"], 2)
        self.assertEqual(
            Decimal(str(res_daily.data["summary"]["booking_value"])),
            Decimal("50000.00"),
        )
        self.assertEqual(
            Decimal(str(res_daily.data["summary"]["amount_collected"])),
            Decimal("50000.00"),
        )

        res_status = self.client.get("/api/platform/analytics/?status=active")
        self.assertEqual(res_status.status_code, 200, res_status.data)
        self.assertEqual(len(res_status.data["tenants"]), self.baseline_active_tenants + 1)
        self.assertIn(
            "vaishnavi_test",
            [t["schema_name"] for t in res_status.data["tenants"]],
        )

        res_tenant = self.client.get("/api/platform/analytics/?tenant=vaishnavi_test")
        self.assertEqual(res_tenant.status_code, 200, res_tenant.data)
        self.assertEqual(len(res_tenant.data["tenants"]), 1)
        self.assertEqual(res_tenant.data["summary"]["tenants"], 1)
        self.assertEqual(res_tenant.data["summary"]["services"], 2)

        self.assertEqual(
            self.client.get("/api/platform/analytics/?period=invalid").status_code,
            400,
        )
        self.assertEqual(
            self.client.get("/api/platform/analytics/?status=unknown").status_code,
            400,
        )
        self.assertEqual(
            self.client.get(
                "/api/platform/analytics/?start_date=2026-12-10&end_date=2026-12-01"
            ).status_code,
            400,
        )

    def test_platform_tenant_analytics_detail_endpoint(self):
        from apps.billing.constants import BookingStatus

        self.client.force_authenticate(user=self.super_admin)
        res = self.client.get(f"/api/platform/analytics/{self.tenant.pk}/")
        self.assertEqual(res.status_code, 200, res.data)

        tenant_data = res.data["tenant"]
        self.assertEqual(tenant_data["name"], "Vaishnavi Medicare")
        self.assertEqual(tenant_data["total_bookings"], 3)
        self.assertEqual(Decimal(str(tenant_data["booking_value"])), Decimal("86200.00"))
        self.assertIn(BookingStatus.IN_PROGRESS, tenant_data["bookings_by_status"])
        self.assertEqual(tenant_data["active_subscription"]["plan"], "Enterprise")
        self.assertEqual(tenant_data["domains"][0]["domain"], "vaishnavi-test.o-hm.com")
        self.assertTrue(len(tenant_data["recent_bookings"]) >= 1)

        self.assertEqual(self.client.get("/api/platform/analytics/999999/").status_code, 404)
        self.assertEqual(
            self.client.get(f"/api/platform/analytics/{self.public_tenant.pk}/").status_code,
            404,
        )

    def test_permissions_and_schema_isolation(self):
        all_endpoints = (
            "/api/platform/home-dashboard/",
            "/api/platform/analytics/",
            f"/api/platform/analytics/{self.tenant.pk}/",
        )
        analytics_only_endpoints = (
            "/api/platform/analytics/",
            f"/api/platform/analytics/{self.tenant.pk}/",
        )

        # Unauthenticated
        for url in all_endpoints:
            self.assertIn(self.client.get(url).status_code, (401, 403))

        # Staff without view_tenant permission
        self.client.force_authenticate(user=self.staff_no_perm)
        for url in all_endpoints:
            self.assertEqual(self.client.get(url).status_code, 403)

        # Non-staff public user without Tenant Admin role or owned tenants
        self.client.force_authenticate(user=self.public_non_admin)
        for url in all_endpoints:
            self.assertEqual(self.client.get(url).status_code, 403)

        # Staff analyst with view_tenant permission
        self.client.force_authenticate(user=self.staff_analyst)
        for url in all_endpoints:
            self.assertEqual(self.client.get(url).status_code, 200)

        # PlatformAdmin profile user with view_tenant permission
        self.client.force_authenticate(user=self.platform_admin_profile_user)
        for url in all_endpoints:
            self.assertEqual(self.client.get(url).status_code, 200)

        # Public Tenant Admin / owner: allowed on home-dashboard (scoped strictly to own tenant),
        # denied on platform analytics endpoints.
        self.client.force_authenticate(user=self.tenant_owner)
        for url in analytics_only_endpoints:
            self.assertEqual(self.client.get(url).status_code, 403)
        owner_home = self.client.get("/api/platform/home-dashboard/")
        self.assertEqual(owner_home.status_code, 200, owner_home.data)
        self.assertEqual(owner_home.data["scope"], "tenant")
        self.assertEqual(owner_home.data["tenant"]["schema_name"], "vaishnavi_test")
        self.assertEqual(owner_home.data["no_of_tenants"], 1)
        self.assertEqual(owner_home.data["no_of_vendors"], 2)
        self.assertEqual(owner_home.data["no_of_employees"], 3)
        self.assertEqual(owner_home.data["no_of_bookings"], 3)
        self.assertEqual(Decimal(str(owner_home.data["amount_collected"])), Decimal("86200.00"))
        self.assertEqual(owner_home.data["lobby_pending"], 0)
        self.assertEqual(owner_home.data["recent_onboarding_requests"], [])

        # Tenant schema request: platform analytics are blocked by IsPublicSchema,
        # while home-dashboard is allowed for tenant admins and strictly scoped to X-Tenant.
        for user in (self.tenant_admin, self.tenant_group_admin):
            self.client.force_authenticate(user=user)
            for url in analytics_only_endpoints:
                self.assertEqual(
                    self.client.get(url, HTTP_X_TENANT=self.tenant.schema_name).status_code,
                    403,
                )
            tenant_home = self.client.get(
                "/api/platform/home-dashboard/",
                HTTP_X_TENANT=self.tenant.schema_name,
            )
            self.assertEqual(tenant_home.status_code, 200, tenant_home.data)
            self.assertEqual(tenant_home.data["scope"], "tenant")
            self.assertEqual(tenant_home.data["tenant"]["schema_name"], "vaishnavi_test")
            self.assertEqual(tenant_home.data["no_of_tenants"], 1)
            self.assertEqual(tenant_home.data["no_of_vendors"], 2)
            self.assertEqual(tenant_home.data["no_of_employees"], 3)
            self.assertEqual(tenant_home.data["no_of_bookings"], 3)
            self.assertEqual(Decimal(str(tenant_home.data["amount_collected"])), Decimal("86200.00"))
            self.assertEqual(tenant_home.data["lobby_pending"], 0)
            self.assertEqual(tenant_home.data["recent_onboarding_requests"], [])

        # Customer and non-admin Staff inside tenant schema are denied on home-dashboard
        for denied_user in (self.tenant_customer, self.tenant_staff):
            self.client.force_authenticate(user=denied_user)
            self.assertEqual(
                self.client.get(
                    "/api/platform/home-dashboard/",
                    HTTP_X_TENANT=self.tenant.schema_name,
                ).status_code,
                403,
            )


