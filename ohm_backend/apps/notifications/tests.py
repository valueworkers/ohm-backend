from datetime import date

from django.contrib.auth import get_user_model
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from .models import Notification, NotificationTemplate
from .services import create_missed_attendance_notification

User = get_user_model()


class NotificationTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Notification Provider"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(email="notif-admin@test.com", password="pwd")
        self.user = User.objects.create_user(email="u1@test.com", password="pwd")
        self.client.force_authenticate(user=self.admin)

    def test_notification_creation_and_mark_read(self):
        notif = Notification.objects.create(
            recipient=self.user,
            channel=Notification.Channel.IN_APP,
            category=Notification.Category.SYSTEM,
            title="Welcome",
            message="Welcome to OHM!",
        )
        self.assertFalse(notif.is_read)
        notif.mark_read()
        self.assertTrue(notif.is_read)

    def test_notification_and_template_apis_omit_owner(self):
        tpl_res = self.client.post(
            "/api/notifications/templates/",
            {
                "name": "missed_attendance",
                "channel": NotificationTemplate.Channel.ALERT,
                "category": NotificationTemplate.Category.ALERT,
                "body": "Missed attendance on {{ date }}",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(tpl_res.status_code, 201, tpl_res.data)
        self.assertNotIn("owner", tpl_res.data)

        notif_res = self.client.post(
            "/api/notifications/",
            {
                "recipient": self.user.pk,
                "channel": Notification.Channel.IN_APP,
                "category": Notification.Category.SYSTEM,
                "title": "Hello",
                "message": "Body",
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(notif_res.status_code, 201, notif_res.data)
        self.assertNotIn("owner", notif_res.data)

        list_res = self.client.get("/api/notifications/", **self.headers)
        self.assertEqual(list_res.status_code, 200, list_res.data)
        rows = list_res.data["results"] if isinstance(list_res.data, dict) and "results" in list_res.data else list_res.data
        self.assertTrue(rows)
        for row in rows:
            self.assertNotIn("owner", row)

        create_missed_attendance_notification(self.user, date(2026, 12, 24))
        self.assertTrue(
            Notification.objects.filter(recipient=self.user, title="Attendance Missed").exists()
        )
