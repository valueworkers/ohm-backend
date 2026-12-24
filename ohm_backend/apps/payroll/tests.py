from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIRequestFactory, force_authenticate

from .models import Attendance, AttendanceStatus, SalaryReport, SalaryStructure, SalaryTransaction
from .tasks import queue_salary_report_refresh, refresh_salary_reports_task
from .views import AttendanceView, SalaryStructureViewSet
from .utils import PayrollCalculator

User = get_user_model()


class PayrollTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Payroll Provider"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user(email="emp1@test.com", password="pwd")
        self.status_p = AttendanceStatus.objects.create(code="PRESENT", label="Present")
        self.status_a = AttendanceStatus.objects.create(code="ABSENT", label="Absent")
        self.factory = APIRequestFactory()

    def test_payroll_calculator(self):
        SalaryStructure.objects.create(
            user=self.user,
            salary_type="MONTHLY",
            change_type="BASE_SALARY",
            amount=Decimal("30000.00"),
            effective_from=date(2026, 1, 1),
        )

        Attendance.objects.create(
            user=self.user,
            date=date(2026, 1, 2),
            status=self.status_p,
        )

        calc = PayrollCalculator(self.user)
        reports = calc.reports(start_date=date(2026, 1, 1), end_date=date(2026, 1, 31))
        self.assertTrue(len(reports) >= 1)
        first = reports[0]
        self.assertEqual(first["attendance"]["present_days"], 1)
        self.assertEqual(first["salary"]["daily_rate"], Decimal("1000.00"))

    def test_non_admin_cannot_modify_payroll_records(self):
        structure = SalaryStructure.objects.create(
            user=self.user,
            salary_type="MONTHLY",
            change_type="BASE_SALARY",
            amount=Decimal("30000.00"),
            effective_from=date(2026, 1, 1),
        )

        attendance_request = self.factory.post(
            "/api/payroll/attendance/",
            {"user": self.user.id, "date": "2026-01-02", "status": self.status_p.id},
            format="json",
        )
        force_authenticate(attendance_request, user=self.user)
        self.assertEqual(AttendanceView.as_view()(attendance_request).status_code, 403)

        structure_request = self.factory.delete(f"/api/payroll/salary-structures/{structure.id}/")
        force_authenticate(structure_request, user=self.user)
        response = SalaryStructureViewSet.as_view({"delete": "destroy"})(
            structure_request, pk=structure.id
        )
        self.assertEqual(response.status_code, 403)

    def test_employee_payroll_serializer_uses_mobile_number(self):
        """The dashboard's legacy phone_number key must serialize correctly."""
        from .serializers import EmployeePayrollListSerializer

        self.user.mobile_number = "9876543210"
        self.user.save(update_fields=["mobile_number"])
        self.assertEqual(EmployeePayrollListSerializer(self.user).data["phone_number"], "9876543210")

    def test_queue_salary_report_refresh_passes_schema_name_to_apply_async(self):
        """TenantTask.apply_async must accept schema_name without raising TypeError."""
        from django.db import connection

        schema = connection.schema_name
        with patch("apps.payroll.tasks.cache.add", return_value=True) as mock_add, patch.object(
            refresh_salary_reports_task.app, "send_task", return_value="queued"
        ) as mock_send:
            queue_salary_report_refresh(self.user.id, countdown=5)

        mock_add.assert_called_once_with(
            f"payroll:refresh-scheduled:{schema}:{self.user.id}",
            "1",
            timeout=6,
        )
        mock_send.assert_called_once()
        send_args, _ = mock_send.call_args
        self.assertEqual(send_args[0], refresh_salary_reports_task.name)
        self.assertEqual(send_args[1], [self.user.id])
        self.assertEqual(send_args[2], {"schema_name": schema})

    def test_queue_salary_report_refresh_releases_lock_if_enqueue_fails(self):
        from django.db import connection

        schema = connection.schema_name
        lock_key = f"payroll:refresh-scheduled:{schema}:{self.user.id}"
        with patch("apps.payroll.tasks.cache.add", return_value=True), patch(
            "apps.payroll.tasks.cache.delete"
        ) as mock_delete, patch.object(
            refresh_salary_reports_task, "apply_async", side_effect=RuntimeError("broker down")
        ):
            with self.assertRaises(RuntimeError):
                queue_salary_report_refresh(self.user.id, countdown=5)

        mock_delete.assert_called_once_with(lock_key)

    def test_attendance_status_crud_omits_owner(self):
        from .views import AttendanceStatusViewSet

        admin = User.objects.create_superuser(email="pay-admin@test.com", password="pwd")
        req = self.factory.post(
            "/api/payroll/attendance-status/",
            {"code": "HALF_DAY", "label": "Half Day"},
            format="json",
        )
        force_authenticate(req, user=admin)
        res = AttendanceStatusViewSet.as_view({"post": "create"})(req)
        self.assertEqual(res.status_code, 201, res.data)
        self.assertNotIn("owner", res.data)

        list_req = self.factory.get("/api/payroll/attendance-status/")
        force_authenticate(list_req, user=admin)
        list_res = AttendanceStatusViewSet.as_view({"get": "list"})(list_req)
        self.assertEqual(list_res.status_code, 200, list_res.data)
        rows = list_res.data["results"] if isinstance(list_res.data, dict) and "results" in list_res.data else list_res.data
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("owner", row)
