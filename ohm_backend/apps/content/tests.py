from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.models import User

from .models import Contact, FAQItem, FAQTopic, Video


class ContentTests(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Content Provider"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.topic = FAQTopic.objects.create(topic="General")
        self.item = FAQItem.objects.create(
            topic=self.topic,
            question="What is OHM?",
            answer="OHM is an operating system.",
        )
        self.contact = Contact.objects.create(
            display_name="Support",
            email="support@example.com",
            platform=Contact.Platform.WEBSITE,
        )
        self.video = Video.objects.create(
            video_name="Intro Video",
            video_url="https://example.com/intro.mp4",
        )

        self.customer_group, _ = Group.objects.get_or_create(name="Customer")
        self.customer = User.objects.create_user(
            email="content-customer@example.com",
            password="Password123!",
        )
        self.customer.groups.add(self.customer_group)

        self.editor_group, _ = Group.objects.get_or_create(name="Content Editor")
        for model_cls in (Contact, FAQTopic, Video):
            ct = ContentType.objects.get_for_model(model_cls)
            perms = Permission.objects.filter(content_type=ct)
            self.editor_group.permissions.add(*perms)
        self.editor = User.objects.create_user(
            email="content-editor@example.com",
            password="Password123!",
        )
        self.editor.groups.add(self.editor_group)

    def test_faq_and_contact_models(self):
        self.assertEqual(self.topic.qanda.count(), 1)
        self.assertEqual(str(self.item), "What is OHM?")
        self.assertEqual(str(self.contact), "Support")

    def test_public_get_endpoints_accessible_without_authentication(self):
        for url in (
            "/api/content/faq/",
            f"/api/content/faq/{self.topic.pk}/",
            "/api/content/video/",
            f"/api/content/video/{self.video.pk}/",
            "/api/content/contacts/",
            f"/api/content/contacts/{self.contact.pk}/",
        ):
            res = self.client.get(url, **self.headers)
            self.assertEqual(res.status_code, 200, {"url": url, "status": res.status_code, "data": getattr(res, "data", None)})

    def test_public_get_requires_tenant_schema(self):
        try:
            for url in (
                "/api/content/faq/",
                "/api/content/video/",
                "/api/content/contacts/",
            ):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 401, {"url": url, "status": res.status_code})

            self.client.force_authenticate(user=self.customer)
            for url in (
                "/api/content/faq/",
                "/api/content/video/",
                "/api/content/contacts/",
            ):
                res = self.client.get(url)
                self.assertEqual(res.status_code, 403, {"url": url, "status": res.status_code})
        finally:
            connection.set_tenant(self.tenant)

    def test_write_endpoints_require_authentication_and_model_permissions(self):
        # Unauthenticated writes are rejected
        self.assertEqual(
            self.client.post("/api/content/faq/", {"topic": "Billing", "qanda": []}, format="json", **self.headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/content/contacts/", {"display_name": "Sales", "email": "sales@example.com"}, format="json", **self.headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.post("/api/content/video/", {"video_name": "New", "video_url": "https://example.com/v.mp4"}, **self.headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.patch(f"/api/content/faq/{self.topic.pk}/", {"topic": "Updated"}, format="json", **self.headers).status_code,
            401,
        )
        self.assertEqual(
            self.client.delete(f"/api/content/contacts/{self.contact.pk}/", **self.headers).status_code,
            401,
        )

        # Authenticated user without content permissions is denied writes (but can still GET)
        self.client.force_authenticate(user=self.customer)
        self.assertEqual(self.client.get("/api/content/faq/", **self.headers).status_code, 200)
        self.assertEqual(
            self.client.post("/api/content/faq/", {"topic": "Billing", "qanda": []}, format="json", **self.headers).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(f"/api/content/video/{self.video.pk}/", **self.headers).status_code,
            403,
        )

        # Authenticated user with content model permissions can create, update, and delete
        self.client.force_authenticate(user=self.editor)
        res_faq = self.client.post(
            "/api/content/faq/",
            {"topic": "Onboarding", "qanda": [{"question": "How?", "answer": "Sign up."}]},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_faq.status_code, 201, res_faq.data)

        res_contact = self.client.post(
            "/api/content/contacts/",
            {"display_name": "Helpdesk", "email": "help@example.com", "platform": Contact.Platform.WEBSITE},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_contact.status_code, 201, res_contact.data)

        res_video = self.client.post(
            "/api/content/video/",
            {"video_name": "Walkthrough", "video_url": "https://example.com/walkthrough.mp4"},
            **self.headers,
        )
        self.assertEqual(res_video.status_code, 201, res_video.data)

        self.assertEqual(
            self.client.patch(
                f"/api/content/faq/{res_faq.data['id']}/",
                {"topic": "Onboarding Updated"},
                format="json",
                **self.headers,
            ).status_code,
            200,
        )
        self.assertEqual(
            self.client.delete(f"/api/content/contacts/{res_contact.data['id']}/", **self.headers).status_code,
            204,
        )
