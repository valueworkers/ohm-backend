from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django_tenants.test.cases import TenantTestCase
from django_tenants.utils import get_public_schema_name, schema_context
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from apps.accounts.models import User
from apps.accounts.permissions import (
    DynamicModelPermissions,
    IsPublicSchema,
    IsTenantSchema,
)
from apps.accounts.serializers import (
    GroupSerializer,
    PermissionSerializer,
    UserSerializer,
)
from apps.accounts.tenant_views import GroupViewSet, PermissionViewSet
from apps.platform.models import PlatformAdmin


class DummyView:
    def __init__(self, model):
        self.queryset = model.objects.all()

    def get_queryset(self):
        return self.queryset


class DjangoGroupsAndPermissionsTest(TestCase):
    def setUp(self):
        self.factory = APIRequestFactory()
        self.public_schema = get_public_schema_name()

        # Seed essential groups
        self.super_group, _ = Group.objects.get_or_create(name="Super Admin")
        self.tenant_admin_group, _ = Group.objects.get_or_create(name="Tenant Admin")
        self.customer_group, _ = Group.objects.get_or_create(name="Customer")

        # Users
        self.superuser = User.objects.create(
            email="superadmin@example.com",
            is_superuser=True,
            is_staff=True,
            is_active=True,
        )
        self.superuser.groups.add(self.super_group)

        self.root_staff = User.objects.create(
            email="rootstaff@example.com",
            is_superuser=False,
            is_staff=True,
            is_active=True,
        )
        self.platform_admin_user = User.objects.create(
            email="platformadmin@example.com",
            is_superuser=False,
            is_staff=False,
            is_active=True,
        )
        PlatformAdmin.objects.create(user=self.platform_admin_user, title="Ops Admin")

        self.tenant_admin_user = User.objects.create(
            email="tenantadmin@example.com",
            is_superuser=False,
            is_staff=False,
            is_active=True,
        )
        self.tenant_admin_user.groups.add(self.tenant_admin_group)

        self.regular_user = User.objects.create(
            email="customer@example.com",
            is_superuser=False,
            is_staff=False,
            is_active=True,
        )
        self.regular_user.groups.add(self.customer_group)

        # Django Permissions
        self.user_ct = ContentType.objects.get_for_model(User)
        self.view_user_perm = Permission.objects.get(content_type=self.user_ct, codename="view_user")
        self.add_user_perm = Permission.objects.get(content_type=self.user_ct, codename="add_user")
        self.change_user_perm = Permission.objects.get(content_type=self.user_ct, codename="change_user")
        self.delete_user_perm = Permission.objects.get(content_type=self.user_ct, codename="delete_user")

    def test_dynamic_model_permissions_require_django_group_permissions_without_role_bypass(self):
        self.tenant_admin_group.permissions.clear()
        perm_checker = DynamicModelPermissions()
        view = DummyView(User)

        # Even membership in a named admin group does not bypass Django permissions
        req_tenant_admin = self.factory.get("/api/users/")
        req_tenant_admin.user = User.objects.get(pk=self.tenant_admin_user.pk)
        self.assertFalse(perm_checker.has_permission(req_tenant_admin, view))

        # Granting view_user to the group enables GET only
        self.tenant_admin_group.permissions.add(self.view_user_perm)
        tenant_admin = User.objects.get(pk=self.tenant_admin_user.pk)
        req_tenant_admin.user = tenant_admin
        self.assertTrue(perm_checker.has_permission(req_tenant_admin, view))

        req_tenant_admin_post = self.factory.post("/api/users/")
        req_tenant_admin_post.user = tenant_admin
        self.assertFalse(perm_checker.has_permission(req_tenant_admin_post, view))

    def test_group_viewset_uses_django_group_permissions(self):
        group_ct = ContentType.objects.get_for_model(Group)
        view_group_perm = Permission.objects.get(content_type=group_ct, codename="view_group")
        add_group_perm = Permission.objects.get(content_type=group_ct, codename="add_group")

        custom_group = Group.objects.create(name="Role Viewers")
        custom_group.permissions.add(view_group_perm)
        self.regular_user.groups.add(custom_group)
        viewer = User.objects.get(pk=self.regular_user.pk)

        list_view = GroupViewSet.as_view({"get": "list", "post": "create"})
        req_get = self.factory.get("/api/groups/")
        force_authenticate(req_get, user=viewer)
        self.assertEqual(list_view(req_get).status_code, 200)

        req_post = self.factory.post("/api/groups/", {"name": "Blocked", "permissions": []}, format="json")
        force_authenticate(req_post, user=viewer)
        self.assertEqual(list_view(req_post).status_code, 403)

        custom_group.permissions.add(add_group_perm)
        viewer = User.objects.get(pk=self.regular_user.pk)
        req_post = self.factory.post("/api/groups/", {"name": "Allowed Group", "permissions": []}, format="json")
        force_authenticate(req_post, user=viewer)
        self.assertEqual(list_view(req_post).status_code, 201)

    def test_create_and_manage_django_group(self):
        # Create group with permissions
        group_data = {
            "name": "User Managers",
            "permissions": [self.view_user_perm.id, self.change_user_perm.id],
        }
        serializer = GroupSerializer(data=group_data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        group = serializer.save()

        self.assertEqual(group.name, "User Managers")
        self.assertEqual(group.permissions.count(), 2)
        self.assertIn(self.view_user_perm, group.permissions.all())
        self.assertIn(self.change_user_perm, group.permissions.all())

        # Check serialized output has permission_details
        out = GroupSerializer(group).data
        details = out["permission_details"]
        codenames = [d["codename"] for d in details]
        self.assertIn("view_user", codenames)
        self.assertIn("change_user", codenames)

        # Update group permissions
        update_serializer = GroupSerializer(
            instance=group,
            data={"name": "User Viewers", "permissions": [self.view_user_perm.id]},
        )
        self.assertTrue(update_serializer.is_valid(), update_serializer.errors)
        updated_group = update_serializer.save()
        self.assertEqual(updated_group.name, "User Viewers")
        self.assertEqual(updated_group.permissions.count(), 1)
        self.assertEqual(list(updated_group.permissions.all()), [self.view_user_perm])

    def test_user_group_assignment_and_permissions(self):
        group = Group.objects.create(name="Staff Viewer")
        group.permissions.add(self.view_user_perm)

        # Initially regular_user cannot view user
        self.assertFalse(self.regular_user.has_perm("accounts.view_user"))

        # Assign group to user
        self.regular_user.groups.add(group)

        # Refetch from DB to clear cached permissions
        user = User.objects.get(pk=self.regular_user.pk)
        self.assertTrue(user.has_perm("accounts.view_user"))
        self.assertFalse(user.has_perm("accounts.change_user"))

    def test_dynamic_model_permissions_with_django_groups(self):
        group = Group.objects.create(name="Account Viewers")
        group.permissions.add(self.view_user_perm)

        perm_checker = DynamicModelPermissions()
        view = DummyView(User)

        # GET request without group permission -> denied
        req_get = self.factory.get("/api/users/")
        req_get.user = self.regular_user
        self.assertFalse(perm_checker.has_permission(req_get, view))

        # Assign group
        self.regular_user.groups.add(group)
        user = User.objects.get(pk=self.regular_user.pk)
        req_get.user = user

        # Now GET request -> allowed via Django permission group!
        self.assertTrue(perm_checker.has_permission(req_get, view))

        # POST request (requires add_user) -> still denied
        req_post = self.factory.post("/api/users/")
        req_post.user = user
        self.assertFalse(perm_checker.has_permission(req_post, view))

        # Django superuser is always allowed by Django's built-in backend
        req_post.user = self.superuser
        self.assertTrue(perm_checker.has_permission(req_post, view))

        # PUT/PATCH/DELETE map to change_user and delete_user
        req_patch = self.factory.patch("/api/users/1/")
        req_patch.user = user
        self.assertFalse(perm_checker.has_permission(req_patch, view))

        group.permissions.add(self.change_user_perm, self.delete_user_perm)
        user = User.objects.get(pk=self.regular_user.pk)
        req_patch.user = user
        self.assertTrue(perm_checker.has_permission(req_patch, view))

        req_delete = self.factory.delete("/api/users/1/")
        req_delete.user = user
        self.assertTrue(perm_checker.has_permission(req_delete, view))

    def test_permission_serializer(self):
        serializer = PermissionSerializer(self.view_user_perm)
        data = serializer.data
        self.assertEqual(data["codename"], "view_user")
        self.assertEqual(data["app_label"], "accounts")
        self.assertEqual(data["model"], "user")

    def test_group_viewset_crud(self):
        # 1. Create group via ViewSet
        create_view = GroupViewSet.as_view({"post": "create"})
        req_post = self.factory.post("/api/groups/", {
            "name": "Clinical Pharmacists",
            "permissions": [self.view_user_perm.id, self.add_user_perm.id],
        }, format="json")
        force_authenticate(req_post, user=self.superuser)
        create_resp = create_view(req_post)
        self.assertEqual(create_resp.status_code, 201)
        group_id = create_resp.data["id"]
        self.assertEqual(create_resp.data["name"], "Clinical Pharmacists")
        self.assertEqual(set(create_resp.data["permissions"]), {self.view_user_perm.id, self.add_user_perm.id})
        self.assertEqual(len(create_resp.data["permission_details"]), 2)
        self.assertEqual(create_resp.data["user_count"], 0)

        # 2. Retrieve group
        retrieve_view = GroupViewSet.as_view({"get": "retrieve"})
        req_get = self.factory.get(f"/api/groups/{group_id}/")
        force_authenticate(req_get, user=self.superuser)
        retrieve_resp = retrieve_view(req_get, pk=group_id)
        self.assertEqual(retrieve_resp.status_code, 200)
        self.assertEqual(retrieve_resp.data["name"], "Clinical Pharmacists")

        # 3. Update group
        update_view = GroupViewSet.as_view({"patch": "partial_update"})
        req_patch = self.factory.patch(f"/api/groups/{group_id}/", {
            "name": "Senior Pharmacists",
            "permissions": [self.view_user_perm.id],
        }, format="json")
        force_authenticate(req_patch, user=self.superuser)
        patch_resp = update_view(req_patch, pk=group_id)
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.data["name"], "Senior Pharmacists")
        self.assertEqual(patch_resp.data["permissions"], [self.view_user_perm.id])

        # 4. Delete group
        destroy_view = GroupViewSet.as_view({"delete": "destroy"})
        req_del = self.factory.delete(f"/api/groups/{group_id}/")
        force_authenticate(req_del, user=self.superuser)
        del_resp = destroy_view(req_del, pk=group_id)
        self.assertEqual(del_resp.status_code, 204)
        self.assertFalse(Group.objects.filter(pk=group_id).exists())

    def test_builtin_groups_cannot_be_deleted(self):
        super_group, _ = Group.objects.get_or_create(name="Super Admin")

        destroy_view = GroupViewSet.as_view({"delete": "destroy"})
        req_del = self.factory.delete(f"/api/groups/{super_group.id}/")
        force_authenticate(req_del, user=self.superuser)

        resp = destroy_view(req_del, pk=super_group.id)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Built-in permission groups cannot be deleted.", str(resp.data))

    def test_group_users_action(self):
        group = Group.objects.create(name="Head Nurses")
        users_view = GroupViewSet.as_view({
            "get": "users",
            "post": "users",
            "delete": "users",
        })

        # 1. Add user to group via POST /api/groups/{id}/users/
        req_add = self.factory.post(f"/api/groups/{group.id}/users/", {
            "user_ids": [self.regular_user.id],
        }, format="json")
        force_authenticate(req_add, user=self.superuser)
        add_resp = users_view(req_add, pk=group.id)
        self.assertEqual(add_resp.status_code, 200)
        self.assertTrue(self.regular_user.groups.filter(id=group.id).exists())

        # 2. List users in group via GET /api/groups/{id}/users/
        req_list = self.factory.get(f"/api/groups/{group.id}/users/")
        force_authenticate(req_list, user=self.superuser)
        list_resp = users_view(req_list, pk=group.id)
        self.assertEqual(list_resp.status_code, 200)
        self.assertEqual(len(list_resp.data), 1)
        self.assertEqual(list_resp.data[0]["email"], self.regular_user.email)

        # 3. Remove user from group via DELETE /api/groups/{id}/users/
        req_rem = self.factory.delete(f"/api/groups/{group.id}/users/", {
            "user_id": self.regular_user.id,
        }, format="json")
        force_authenticate(req_rem, user=self.superuser)
        rem_resp = users_view(req_rem, pk=group.id)
        self.assertEqual(rem_resp.status_code, 204)
        self.assertFalse(self.regular_user.groups.filter(id=group.id).exists())

    def test_permission_viewset_grouped(self):
        grouped_view = PermissionViewSet.as_view({"get": "grouped"})
        req = self.factory.get("/api/permissions/grouped/")
        force_authenticate(req, user=self.superuser)
        resp = grouped_view(req)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("accounts", resp.data)
        self.assertIn("user", resp.data["accounts"])
        codenames = [p["codename"] for p in resp.data["accounts"]["user"]]
        self.assertIn("view_user", codenames)
        self.assertIn("add_user", codenames)

    def test_user_serializer_mirroring_django_admin(self):
        group = Group.objects.create(name="Triage Team")
        group.permissions.add(self.view_user_perm)

        # Create user with groups and direct user_permissions
        user_data = {
            "email": "triage_nurse@example.com",
            "password": "SecurePassword123!",
            "first_name": "Triage",
            "last_name": "Nurse",
            "groups": [group.id],
            "user_permissions": [self.change_user_perm.id],
        }
        req = self.factory.post("/api/users/")
        req.user = self.superuser

        serializer = UserSerializer(data=user_data, context={"request": req})
        self.assertTrue(serializer.is_valid(), serializer.errors)
        created_user = serializer.save()

        self.assertEqual(list(created_user.groups.all()), [group])
        self.assertEqual(list(created_user.user_permissions.all()), [self.change_user_perm])

        # Verify permissions: view_user from group, change_user from user_permissions
        self.assertTrue(created_user.has_perm("accounts.view_user"))
        self.assertTrue(created_user.has_perm("accounts.change_user"))
        self.assertFalse(created_user.has_perm("accounts.delete_user"))

        # Verify serialized output
        out = UserSerializer(created_user).data
        self.assertEqual(out["groups"], [group.id])
        self.assertEqual(out["group_details"][0]["name"], "Triage Team")
        self.assertEqual(out["user_permissions"], [self.change_user_perm.id])
        self.assertEqual(out["user_permission_details"][0]["codename"], "change_user")

        # Update user permissions and groups
        update_data = {
            "groups": [],
            "user_permissions": [self.delete_user_perm.id],
        }
        update_serializer = UserSerializer(
            instance=created_user,
            data=update_data,
            partial=True,
            context={"request": req},
        )
        self.assertTrue(update_serializer.is_valid(), update_serializer.errors)
        update_serializer.save()

        # Re-fetch from DB to get fresh permissions
        updated_user = User.objects.get(pk=created_user.pk)
        self.assertEqual(updated_user.groups.count(), 0)
        self.assertEqual(list(updated_user.user_permissions.all()), [self.delete_user_perm])
        self.assertTrue(updated_user.has_perm("accounts.delete_user"))
        self.assertFalse(updated_user.has_perm("accounts.view_user"))

    def test_guard_last_tenant_admin_with_groups(self):
        admin_group, _ = Group.objects.get_or_create(name="Tenant Admin")
        self.tenant_admin_user.groups.add(admin_group)

        req = self.factory.patch("/api/users/")
        req.user = self.superuser

        # Attempt to remove Tenant Admin from the only active tenant admin
        update_data = {"groups": []}
        serializer = UserSerializer(
            instance=self.tenant_admin_user,
            data=update_data,
            partial=True,
            context={"request": req},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        with self.assertRaises(ValidationError) as ctx:
            serializer.save()
        self.assertIn("A workspace must keep at least one active Tenant Admin.", str(ctx.exception))


class SuperUserTenantAccessTestCase(TenantTestCase):
    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Health Provider"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        from django.core.cache import cache
        cache.clear()
        self.client = APIClient()
        self.public_schema = get_public_schema_name()

        # Tenant-local account used to exercise Ops Admin CRUD endpoints.
        self.ops_group, _ = Group.objects.get_or_create(name="Ops Admin")
        self.tenant_admin_group, _ = Group.objects.get_or_create(name="Tenant Admin")
        self.tenant_admin = User.objects.create_user(
            email="tenant-admin@example.com", password="TenantPassword123!",
        )
        self.tenant_admin.groups.add(self.tenant_admin_group)

        # Create superuser and regular user in public schema
        with schema_context(self.public_schema):
            self.superuser = User.objects.create_user(
                email="superadmin@example.com",
                password="SuperSecretPassword123!",
                first_name="Super",
                last_name="Admin",
                is_superuser=True,
                is_staff=True,
                is_active=True,
            )
            super_group, _ = Group.objects.get_or_create(name="Super Admin")
            self.superuser.groups.add(super_group)

            self.root_staff = User.objects.create_user(
                email="rootstaff@example.com",
                password="StaffPassword123!",
                first_name="Root",
                last_name="Staff",
                is_superuser=False,
                is_staff=True,
                is_active=True,
            )

            self.regular_public_user = User.objects.create_user(
                email="publicguy@example.com",
                password="Password123!",
                first_name="Public",
                last_name="Guy",
                is_superuser=False,
                is_staff=False,
                is_active=True,
            )

    def test_ops_manager_crud_api(self):
        self.client.force_authenticate(user=self.tenant_admin)
        create = self.client.post(
            "/api/auth/ops-admins/",
            {
                "email": "ops-manager@example.com",
                "password": "ManagerPassword123!",
                "first_name": "Ops",
                "last_name": "Admin",
                "role": "Ops Admin",
                "employee_profile": {
                    "employee_id": "OPS-1001",
                    "designation": "Operations Manager",
                    "department": "Operations",
                },
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(create.status_code, 201, create.data)
        manager_id = create.data["id"]
        manager = User.objects.get(pk=manager_id)
        self.assertTrue(manager.groups.filter(name="Ops Admin").exists())
        self.assertEqual(manager.employee_profile.employee_id, "OPS-1001")

        listing = self.client.get(
            "/api/auth/ops-admins/", HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual([item["id"] for item in listing.data], [manager_id])

        retrieve = self.client.get(
            f"/api/auth/ops-admins/{manager_id}/", HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(retrieve.status_code, 200, retrieve.data)

        update = self.client.patch(
            f"/api/auth/ops-admins/{manager_id}/",
            {
                "first_name": "Updated",
                "employee_profile": {"designation": "Senior Operations Manager"},
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(update.status_code, 200, update.data)
        manager.refresh_from_db()
        self.assertEqual(manager.first_name, "Updated")
        self.assertEqual(manager.employee_profile.designation, "Senior Operations Manager")
        self.assertTrue(manager.groups.filter(name="Ops Admin").exists())

        delete = self.client.delete(
            f"/api/auth/ops-admins/{manager_id}/", HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(delete.status_code, 204, getattr(delete, "data", None))
        manager.refresh_from_db()
        self.assertTrue(manager.is_deleted)
        self.assertFalse(manager.is_active)

    def test_ops_manager_api_rejects_non_manager_role(self):
        self.client.force_authenticate(user=self.tenant_admin)
        response = self.client.post(
            "/api/auth/ops-admins/",
            {
                "email": "not-manager@example.com",
                "password": "ManagerPassword123!",
                "role": "Staff",
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(response.status_code, 400, response.data)

    def test_superuser_can_login_to_tenant_schema_with_creds(self):
        # Superuser logs in targeting the tenant workspace using their credentials
        res = self.client.post(
            "/api/auth/login/",
            {
                "username": "superadmin@example.com",
                "password": "SuperSecretPassword123!",
                "method": "password",
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["current_schema"], self.tenant.schema_name)
        self.assertIn("tokens", res.data)
        access_token = res.data["tokens"]["access"]
        self.assertTrue(bool(access_token))

        # Verify superuser was mirrored into tenant schema with full superuser privileges
        tenant_user = User.objects.get(email="superadmin@example.com")
        self.assertTrue(tenant_user.is_superuser)
        self.assertTrue(tenant_user.is_staff)
        self.assertTrue(tenant_user.is_active)

        # Verify tenant-issued access token can access tenant-scoped resources
        group_res = self.client.get(
            "/api/groups/",
            HTTP_X_TENANT=self.tenant.schema_name,
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )
        self.assertEqual(group_res.status_code, 200, group_res.data)

        # Superuser can create groups in tenant schema
        create_res = self.client.post(
            "/api/groups/",
            {"name": "Emergency Doctors", "permissions": []},
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )
        self.assertEqual(create_res.status_code, 201, create_res.data)

    def test_superuser_public_token_can_access_tenant_apis(self):
        # Superuser logs into public schema (no X-Tenant header)
        login_res = self.client.post(
            "/api/auth/login/",
            {
                "username": "superadmin@example.com",
                "password": "SuperSecretPassword123!",
                "method": "password",
            },
            format="json",
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.data["current_schema"], self.public_schema)
        public_token = login_res.data["tokens"]["access"]

        # Superuser accesses tenant workspace API with their public token and X-Tenant header
        tenant_api_res = self.client.get(
            "/api/groups/",
            HTTP_X_TENANT=self.tenant.schema_name,
            HTTP_AUTHORIZATION=f"Bearer {public_token}",
        )
        self.assertEqual(tenant_api_res.status_code, 200, tenant_api_res.data)

    def test_root_staff_public_token_has_unrestricted_payroll_read_access(self):
        """A public root token must work across every tenant payroll screen."""
        login_res = self.client.post(
            "/api/auth/login/",
            {
                "username": "rootstaff@example.com",
                "password": "StaffPassword123!",
                "method": "password",
            },
            format="json",
        )
        self.assertEqual(login_res.status_code, 200, login_res.data)
        public_token = login_res.data["tokens"]["access"]

        for url in (
            "/api/payroll/employee-payroll/",
            "/api/payroll/salary-structures/",
            "/api/payroll/reports/",
            "/api/payroll/salary-transactions/",
        ):
            response = self.client.get(
                url,
                HTTP_X_TENANT=self.tenant.schema_name,
                HTTP_AUTHORIZATION=f"Bearer {public_token}",
            )
            self.assertEqual(response.status_code, 200, {"url": url, "data": response.data})

    def test_superuser_wrong_password_rejected_on_tenant(self):
        res = self.client.post(
            "/api/auth/login/",
            {
                "username": "superadmin@example.com",
                "password": "WrongPassword!",
                "method": "password",
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res.status_code, 401)

    def test_non_superuser_public_user_cannot_login_to_tenant(self):
        res = self.client.post(
            "/api/auth/login/",
            {
                "username": "publicguy@example.com",
                "password": "Password123!",
                "method": "password",
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res.status_code, 401)

    def test_root_staff_can_login_to_tenant_schema_with_creds(self):
        res = self.client.post(
            "/api/auth/login/",
            {
                "username": "rootstaff@example.com",
                "password": "StaffPassword123!",
                "method": "password",
            },
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["current_schema"], self.tenant.schema_name)
        self.assertIn("tokens", res.data)
        access_token = res.data["tokens"]["access"]

        tenant_user = User.objects.get(email="rootstaff@example.com")
        self.assertTrue(tenant_user.is_superuser)
        self.assertTrue(tenant_user.is_staff)

        group_res = self.client.get(
            "/api/groups/",
            HTTP_X_TENANT=self.tenant.schema_name,
            HTTP_AUTHORIZATION=f"Bearer {access_token}",
        )
        self.assertEqual(group_res.status_code, 200, group_res.data)

    def test_root_staff_public_token_can_access_tenant_apis(self):
        login_res = self.client.post(
            "/api/auth/login/",
            {
                "username": "rootstaff@example.com",
                "password": "StaffPassword123!",
                "method": "password",
            },
            format="json",
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertEqual(login_res.data["current_schema"], self.public_schema)
        public_token = login_res.data["tokens"]["access"]

        tenant_api_res = self.client.get(
            "/api/groups/",
            HTTP_X_TENANT=self.tenant.schema_name,
            HTTP_AUTHORIZATION=f"Bearer {public_token}",
        )
        self.assertEqual(tenant_api_res.status_code, 200, tenant_api_res.data)


class RoleStandardizationAndConsolidationTests(TestCase):
    def test_no_duplicate_or_case_insensitive_duplicate_role_collections(self):
        from apps.accounts.constants import (
            ADMIN_OR_MANAGER_ROLE_NAMES,
            BUILTIN_PROTECTED_GROUPS,
            EMPLOYEE_ROLE_NAMES,
            MANAGED_ROLES,
            MANAGER_ROLE_NAMES,
            ROLE_GROUP_NAMES,
            STANDARD_ROLE_NAMES,
        )
        from apps.accounts.serializers import EMPLOYEE_ROLE_CHOICES
        from apps.platform.management.commands.bootstrap_platform import ROLE_SPECS

        collections = {
            "STANDARD_ROLE_NAMES": STANDARD_ROLE_NAMES,
            "MANAGED_ROLES": MANAGED_ROLES,
            "BUILTIN_PROTECTED_GROUPS": list(BUILTIN_PROTECTED_GROUPS),
            "EMPLOYEE_ROLE_NAMES": EMPLOYEE_ROLE_NAMES,
            "MANAGER_ROLE_NAMES": MANAGER_ROLE_NAMES,
            "ADMIN_OR_MANAGER_ROLE_NAMES": ADMIN_OR_MANAGER_ROLE_NAMES,
            "EMPLOYEE_ROLE_CHOICES": [code for code, _ in EMPLOYEE_ROLE_CHOICES],
            "ROLE_SPECS": [spec["name"] for spec in ROLE_SPECS],
            "ROLE_GROUP_NAMES_keys": list(ROLE_GROUP_NAMES.keys()),
        }
        for label, values in collections.items():
            lowered = [v.lower() for v in values]
            self.assertEqual(
                len(lowered),
                len(set(lowered)),
                f"Duplicate or case-insensitive duplicate found in {label}: {values}",
            )

        self.assertEqual(
            STANDARD_ROLE_NAMES,
            (
                "Tenant Admin",
                "Super Admin",
                "Ops Admin",
                "Venue Admin",
                "Service Admin",
                "Resource Admin",
                "Staff",
                "Customer",
            ),
        )
        self.assertEqual(set(ROLE_GROUP_NAMES.values()), set(STANDARD_ROLE_NAMES))
        self.assertEqual(
            {spec["name"] for spec in ROLE_SPECS},
            set(STANDARD_ROLE_NAMES),
        )

    def test_get_or_create_group_ci_reuses_existing_case_insensitive_group(self):
        from apps.accounts.constants import get_or_create_group_ci

        existing = Group.objects.create(name="custom triage")
        reused, created = get_or_create_group_ci("Custom Triage")
        self.assertFalse(created)
        self.assertEqual(reused.pk, existing.pk)
        self.assertEqual(Group.objects.filter(name__iexact="custom triage").count(), 1)

        # Standard role with lowercase DB row is reused and standardized to Title Case
        lower_cust = Group.objects.create(name="customer")
        std_cust, created_cust = get_or_create_group_ci("CUSTOMER")
        self.assertFalse(created_cust)
        self.assertEqual(std_cust.pk, lower_cust.pk)
        self.assertEqual(std_cust.name, "Customer")

    def test_consolidate_duplicate_groups_preserves_users_and_permissions(self):
        from apps.accounts.constants import consolidate_duplicate_groups_in_schema

        user_ct = ContentType.objects.get_for_model(User)
        perm_view = Permission.objects.get(content_type=user_ct, codename="view_user")
        perm_add = Permission.objects.get(content_type=user_ct, codename="add_user")

        g1 = Group.objects.create(name="ops admin")
        g1.permissions.add(perm_view)
        g2 = Group.objects.create(name="OPS ADMIN")
        g2.permissions.add(perm_add)

        u1 = User.objects.create(email="op1@example.com")
        u2 = User.objects.create(email="op2@example.com")
        u1.groups.add(g1)
        u2.groups.add(g2)

        report = consolidate_duplicate_groups_in_schema()
        self.assertEqual(len(report["merged"]), 1)
        self.assertEqual(Group.objects.filter(name__iexact="Ops Admin").count(), 1)
        consolidated = Group.objects.get(name="Ops Admin")
        self.assertEqual(set(consolidated.permissions.values_list("pk", flat=True)), {perm_view.pk, perm_add.pk})
        self.assertEqual(set(consolidated.user_set.values_list("pk", flat=True)), {u1.pk, u2.pk})

        # Second run is a no-op
        second_report = consolidate_duplicate_groups_in_schema()
        self.assertEqual(second_report["merged"], [])
        self.assertEqual(second_report["renamed"], [])

    def test_seed_roles_is_idempotent_across_repeated_runs(self):
        from apps.platform.management.commands.bootstrap_platform import Command

        cmd = Command()
        cmd.seed_roles("public")
        first_names = list(Group.objects.order_by("name").values_list("name", flat=True))
        cmd.seed_roles("public")
        second_names = list(Group.objects.order_by("name").values_list("name", flat=True))
        self.assertEqual(first_names, second_names)
        for expected in ("Ops Admin", "Super Admin", "Tenant Admin"):
            self.assertEqual(Group.objects.filter(name__iexact=expected).count(), 1)

    def test_group_serializer_rejects_case_insensitive_duplicate(self):
        Group.objects.get_or_create(name="Super Admin")
        ser = GroupSerializer(data={"name": "super admin", "permissions": []})
        self.assertFalse(ser.is_valid())
        self.assertIn("name", ser.errors)


class DjangoGroupOnlyModelPermissionsTests(TenantTestCase):
    """Verify model access relies exclusively on Django Group permissions with no hardcoded checks."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Group Perms Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.public_schema = get_public_schema_name()
        self.custom_group = Group.objects.create(name="Custom Operator")
        self.operator = User.objects.create_user(
            email="operator@example.com",
            password="Password123!",
            is_superuser=False,
            is_staff=False,
            is_active=True,
        )
        self.operator.groups.add(self.custom_group)

    def _grant(self, *perm_strings):
        for perm_str in perm_strings:
            app_label, codename = perm_str.split(".", 1)
            perm = Permission.objects.get(
                content_type__app_label=app_label,
                codename=codename,
            )
            self.custom_group.permissions.add(perm)

    def _refresh_operator(self):
        return User.objects.get(pk=self.operator.pk)

    def test_stripped_admin_group_and_is_staff_have_no_hardcoded_access(self):
        tenant_admin_group = Group.objects.get(name="Tenant Admin")
        tenant_admin_group.permissions.clear()

        stripped_admin = User.objects.create_user(
            email="stripped-admin@example.com",
            password="Password123!",
            is_superuser=False,
            is_staff=True,
            is_active=True,
        )
        stripped_admin.groups.add(tenant_admin_group)
        self.client.force_authenticate(user=stripped_admin)

        for url in (
            "/api/auth/users/",
            "/api/auth/groups/",
            "/api/auth/permissions/",
            "/api/catalog/venues/",
            "/api/billing/patients/",
            "/api/payroll/salary-structures/",
            "/api/payroll/reports/",
            "/api/wallet/",
            "/api/notifications/",
            "/api/analytics/dashboard-kpis/",
        ):
            res = self.client.get(url, HTTP_X_TENANT=self.tenant.schema_name)
            self.assertEqual(res.status_code, 403, {"url": url, "status": res.status_code, "data": getattr(res, "data", None)})

        res_content_post = self.client.post(
            "/api/content/faq/",
            {},
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res_content_post.status_code, 403)

    def test_custom_group_permissions_control_access_across_apps(self):
        user = self._refresh_operator()
        self.client.force_authenticate(user=user)

        # Without permissions, every protected model endpoint denies access
        for method, url in (
            ("get", "/api/auth/users/"),
            ("get", "/api/auth/groups/"),
            ("post", "/api/auth/employees-bulk-upload/"),
            ("get", "/api/catalog/venues/"),
            ("post", "/api/catalog/assign-users/venue/"),
            ("post", "/api/content/faq/"),
            ("get", "/api/billing/patients/"),
            ("get", "/api/billing/invoices/"),
            ("get", "/api/billing/payments/"),
            ("get", "/api/billing/bookings/"),
            ("get", "/api/billing/secondary-bookings/"),
            ("get", "/api/billing/availability/"),
            ("get", "/api/payroll/employee-payroll/"),
            ("get", "/api/payroll/salary-structures/"),
            ("get", "/api/payroll/attendance/"),
            ("post", "/api/payroll/attendance/"),
            ("get", "/api/payroll/reports/"),
            ("get", "/api/payroll/salary-transactions/"),
            ("get", "/api/wallet/"),
            ("get", "/api/notifications/"),
            ("get", "/api/notifications/templates/"),
            ("post", "/api/notifications/subscriber-notifications/"),
            ("get", "/api/analytics/dashboard-kpis/"),
            ("get", "/api/analytics/salary/"),
            ("get", "/api/analytics/attendance/"),
            ("get", "/api/analytics/payment-master/month-wise-performance/"),
            ("get", "/api/analytics/invoices/"),
        ):
            res = getattr(self.client, method)(url, HTTP_X_TENANT=self.tenant.schema_name)
            self.assertEqual(res.status_code, 403, {"method": method, "url": url, "status": res.status_code})

        # Grant targeted model permissions to the custom group
        self._grant(
            "accounts.view_user",
            "auth.view_group",
            "catalog.view_venue",
            "catalog.add_venue",
            "content.add_faqtopic",
            "billing.view_patient",
            "billing.view_primaryorder",
            "billing.view_payment",
            "billing.view_invoice",
            "payroll.view_salaryreport",
            "payroll.view_attendance",
            "wallet.view_wallet",
            "notifications.view_notification",
        )
        user = self._refresh_operator()
        self.client.force_authenticate(user=user)

        for url in (
            "/api/auth/users/",
            "/api/auth/groups/",
            "/api/catalog/venues/",
            "/api/content/faq/",
            "/api/billing/patients/",
            "/api/billing/invoices/",
            "/api/billing/payments/",
            "/api/billing/bookings/",
            "/api/payroll/employee-payroll/",
            "/api/payroll/reports/",
            "/api/payroll/attendance/",
            "/api/wallet/",
            "/api/notifications/",
            "/api/analytics/dashboard-kpis/",
            "/api/analytics/salary/",
            "/api/analytics/attendance/",
            "/api/analytics/payment-master/month-wise-performance/",
            "/api/analytics/invoices/",
        ):
            res = self.client.get(url, HTTP_X_TENANT=self.tenant.schema_name)
            self.assertEqual(res.status_code, 200, {"url": url, "status": res.status_code, "data": getattr(res, "data", None)})

        # Granted catalog.add_venue allows POST on /api/catalog/venues/ and /api/catalog/assign-users/venue/
        # (passes permission check, hits serializer validation 400 instead of 403)
        res_assign = self.client.post(
            "/api/catalog/assign-users/venue/",
            {},
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res_assign.status_code, 400)

        # Granted content.add_faqtopic allows POST on /api/content/faq/
        res_faq_post = self.client.post(
            "/api/content/faq/",
            {},
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res_faq_post.status_code, 400)

        # Ungranted service permissions still return 403
        res_assign_service = self.client.post(
            "/api/catalog/assign-users/service/",
            {},
            format="json",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res_assign_service.status_code, 403)

        # Ungranted delete_venue returns 403
        res_del_venue = self.client.delete(
            "/api/catalog/venues/1/",
            HTTP_X_TENANT=self.tenant.schema_name,
        )
        self.assertEqual(res_del_venue.status_code, 403)

    def test_public_control_plane_endpoints_use_django_group_permissions_and_schema_boundary(self):
        # Even a tenant superuser cannot access public-only tenant management endpoints from a tenant schema
        tenant_su = User.objects.create_superuser(
            email="tenantsuper@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=tenant_su)
        res_cross = self.client.get("/api/platform/tenants/", HTTP_X_TENANT=self.tenant.schema_name)
        self.assertEqual(res_cross.status_code, 403)

        # In public schema, access is governed by Django Group permissions
        with schema_context(self.public_schema):
            pub_group = Group.objects.create(name="Public Reviewer")
            pub_user = User.objects.create_user(
                email="pubreviewer@example.com",
                password="Password123!",
                is_superuser=False,
                is_staff=True,
                is_active=True,
            )
            pub_user.groups.set([pub_group])
            pub_user = User.objects.get(pk=pub_user.pk)
            self.client.force_authenticate(user=pub_user)

            # Even with is_staff=True, without Django group permissions access is denied
            self.assertEqual(self.client.get("/api/platform/tenants/").status_code, 403)
            self.assertEqual(self.client.get("/api/platform/onboarding/requests/").status_code, 403)
            self.assertEqual(self.client.get("/api/bug-report/modules/").status_code, 403)

            # Grant view_tenant and view_module to the custom group
            for app_label, codename in (("tenants", "view_tenant"), ("bug_report", "view_module")):
                perm = Permission.objects.get(content_type__app_label=app_label, codename=codename)
                pub_group.permissions.add(perm)
            pub_user = User.objects.get(pk=pub_user.pk)
            self.client.force_authenticate(user=pub_user)

            self.assertEqual(self.client.get("/api/platform/tenants/").status_code, 200)
            self.assertEqual(self.client.get("/api/bug-report/modules/").status_code, 200)
            self.assertEqual(self.client.post("/api/bug-report/modules/", {}, format="json").status_code, 403)


class CustomerRoleSpecTests(TestCase):
    """Verify the Customer group's ROLE_SPECS resolve to the exact expected permissions."""

    EXPECTED_TENANT_PERMS = {
        ("accounts", "view_user"),
        ("accounts", "change_user"),
        ("accounts", "view_userdocument"),
        ("accounts", "add_userdocument"),
        ("accounts", "change_userdocument"),
        ("accounts", "delete_userdocument"),
        ("accounts", "view_userdocumentfile"),
        ("accounts", "add_userdocumentfile"),
        ("accounts", "change_userdocumentfile"),
        ("accounts", "delete_userdocumentfile"),
        ("billing", "view_patient"),
        ("billing", "add_patient"),
        ("billing", "change_patient"),
        ("billing", "view_primaryorder"),
        ("billing", "add_primaryorder"),
        ("billing", "change_primaryorder"),
        ("billing", "view_secondaryorder"),
        ("billing", "view_ternaryorder"),
        ("billing", "view_invoice"),
        ("billing", "view_invoiceitem"),
        ("billing", "view_payment"),
        ("billing", "add_payment"),
        ("billing", "view_patientdocument"),
        ("billing", "add_patientdocument"),
        ("billing", "change_patientdocument"),
        ("billing", "delete_patientdocument"),
        ("billing", "view_patientdocumentfile"),
        ("billing", "add_patientdocumentfile"),
        ("billing", "change_patientdocumentfile"),
        ("billing", "delete_patientdocumentfile"),
    }

    def test_customer_role_spec_resolves_only_own_domain_permissions(self):
        from apps.accounts.constants import ROLE_CUSTOMER
        from apps.platform.management.commands.bootstrap_platform import (
            ROLE_SPECS,
            permission_ids,
            unknown_app_labels,
        )

        self.assertEqual(unknown_app_labels(), [])
        customer_spec = next(spec for spec in ROLE_SPECS if spec["name"] == ROLE_CUSTOMER)
        self.assertNotIn("public", customer_spec["permissions"])

        resolved_ids = permission_ids(customer_spec["permissions"]["tenant"])
        resolved_perms = set(
            Permission.objects.filter(pk__in=resolved_ids).values_list(
                "content_type__app_label", "codename"
            )
        )
        self.assertEqual(resolved_perms, self.EXPECTED_TENANT_PERMS)
