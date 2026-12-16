from decimal import Decimal
import json

from django.contrib.auth.models import Group, Permission
from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.constants import BookingType
from apps.billing.models import Location
from apps.catalog.models import Resource, ResourceVariant, Service, Venue


class CatalogLocationTests(TenantTestCase):
    """Verify location_type, locality, and location across venues and services."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Catalog Location Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="cat-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

        self.loc1 = Location.objects.create(
            user=self.admin,
            location_type=BookingType.IN_HOUSE,
            building_name="Lotus Villa",
            address_line1="12th Main",
            locality="Indiranagar",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560038",
        )
        self.loc2 = Location.objects.create(
            user=self.admin,
            location_type=BookingType.OPD,
            building_name="Maple Clinic",
            address_line1="4th Block",
            locality="Jayanagar",
            city="Bengaluru",
            state="Karnataka",
            postal_code="560011",
        )
        self.venue1 = Venue.objects.create(owner=self.admin, name="Lotus Home", location=self.loc1)
        self.venue2 = Venue.objects.create(owner=self.admin, name="Maple OPD", location=self.loc2)

        self.service1 = Service.objects.create(
            owner=self.admin,
            name="Nursing Care",
            service_type=BookingType.IN_HOUSE,
            city="Bengaluru",
        )
        self.service1.venue.add(self.venue1)

        self.service2 = Service.objects.create(
            owner=self.admin,
            name="Speech Therapy",
            service_type=BookingType.OPD,
            city="Bengaluru",
        )
        self.service2.venue.add(self.venue2)

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_venue_location_fields_and_filters(self):
        res = self.client.get("/api/catalog/venues/?booking_type=IN_HOUSE&locality=Indira", **self.headers)
        self.assertEqual(res.status_code, 200, res.data)
        rows = self._results(res)
        self.assertEqual([r["id"] for r in rows], [self.venue1.pk])
        self.assertEqual(rows[0]["location"]["locality"], "Indiranagar")
        self.assertEqual(rows[0]["location"]["location_type"], BookingType.IN_HOUSE)

        dd = self.client.get("/api/catalog/venues/dropdown/?booking_type=OPD", **self.headers)
        self.assertEqual(dd.status_code, 200, dd.data)
        self.assertEqual(len(dd.data), 1)
        self.assertEqual(dd.data[0]["locality"], "Jayanagar")
        self.assertEqual(dd.data[0]["booking_type"], BookingType.OPD)

    def test_service_location_fields_and_filters(self):
        res = self.client.get("/api/catalog/services/?booking_type=OPD&locality=Jaya", **self.headers)
        self.assertEqual(res.status_code, 200, res.data)
        rows = self._results(res)
        self.assertEqual([r["id"] for r in rows], [self.service2.pk])
        self.assertEqual(rows[0]["booking_type"], BookingType.OPD)
        self.assertEqual(rows[0]["locality"], "Jayanagar")
        self.assertEqual(rows[0]["location"], self.loc2.full_address())

        dd = self.client.get(f"/api/catalog/services/dropdown/?location={self.loc1.pk}", **self.headers)
        self.assertEqual(dd.status_code, 200, dd.data)
        self.assertEqual(len(dd.data), 1)
        self.assertEqual(dd.data[0]["locality"], "Indiranagar")
        self.assertEqual(dd.data[0]["booking_type"], BookingType.IN_HOUSE)


class ResourceAndVariantCRUDTests(TenantTestCase):
    """Verify Resource and ResourceVariant models, nested/flat CRUD APIs, filters, and permissions."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Catalog Resource Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="res-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)
        self.venue = Venue.objects.create(owner=self.admin, name="Main Store")
        self.service = Service.objects.create(
            owner=self.admin,
            name="Home Care",
            service_type=BookingType.IN_HOUSE,
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_resource_crud_without_and_with_variants(self):
        # Create resource without variants
        res = self.client.post(
            "/api/catalog/resources/",
            {
                "name": "Cotton Roll",
                "brand": "MedSoft",
                "category": "Consumables",
                "total_quantity": 20,
                "available_quantity": 15,
                "rent_price_per_unit_per_day": "0.00",
                "tags": ["consumable"],
                "venue": self.venue.pk,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(res.status_code, 201, res.data)
        cotton_id = res.data["id"]
        self.assertFalse(res.data["has_variants"])
        self.assertEqual(res.data["brand"], "MedSoft")
        self.assertEqual(res.data["category"], "Consumables")
        self.assertEqual(res.data["venue_name"], "Main Store")

        # Create resource with nested variants
        res_v = self.client.post(
            "/api/catalog/resources/",
            {
                "name": "Examination Gloves",
                "brand": "SafeTouch",
                "category": "PPE",
                "total_quantity": 0,
                "available_quantity": 0,
                "service": self.service.pk,
                "variants": [
                    {
                        "option_values": {"Type": "Latex - Blue", "Quantity": "Box of 100s"},
                        "price": "450.00",
                        "compare_at_price": "550.00",
                        "total_quantity": 30,
                        "available_quantity": 25,
                    },
                    {
                        "option_values": {"Type": "Nitrile - Black", "Quantity": "Box of 100s"},
                        "price": "650.00",
                        "total_quantity": 10,
                        "available_quantity": 10,
                    },
                ],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(res_v.status_code, 201, res_v.data)
        gloves_id = res_v.data["id"]
        self.assertTrue(res_v.data["has_variants"])
        self.assertEqual(len(res_v.data["variants"]), 2)
        first_variant_id = res_v.data["variants"][0]["id"]

        # Empty option_values variant does NOT set has_variants=True
        ResourceVariant.objects.create(
            resource_id=cotton_id,
            option_values={},
            price=Decimal("120.00"),
            total_quantity=20,
            available_quantity=15,
        )
        cotton_detail = self.client.get(f"/api/catalog/resources/{cotton_id}/", **self.headers)
        self.assertEqual(cotton_detail.status_code, 200)
        self.assertFalse(cotton_detail.data["has_variants"])

        # Filters: brand, category, has_variants, min_price, max_price
        filtered = self.client.get(
            "/api/catalog/resources/?has_variants=true&category=PPE&min_price=600",
            **self.headers,
        )
        self.assertEqual(filtered.status_code, 200)
        self.assertEqual([r["id"] for r in self._results(filtered)], [gloves_id])

        no_var = self.client.get("/api/catalog/resources/?has_variants=false", **self.headers)
        self.assertEqual([r["id"] for r in self._results(no_var)], [cotton_id])

        # Dropdown includes variants and has_variants
        dd = self.client.get("/api/catalog/resources/dropdown/", **self.headers)
        self.assertEqual(dd.status_code, 200)
        self.assertEqual(len(dd.data), 2)

        # PATCH resource: update existing variant by id and add a new one
        patch_res = self.client.patch(
            f"/api/catalog/resources/{gloves_id}/",
            {
                "brand": "SafeTouch Pro",
                "variants": [
                    {
                        "id": first_variant_id,
                        "option_values": {"Type": "Latex - Blue", "Quantity": "Box of 100s"},
                        "price": "475.00",
                        "total_quantity": 30,
                        "available_quantity": 20,
                    },
                    {
                        "option_values": {"Type": "Vinyl - Clear", "Quantity": "Box of 100s"},
                        "price": "380.00",
                        "total_quantity": 15,
                        "available_quantity": 15,
                    },
                ],
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_res.status_code, 200, patch_res.data)
        self.assertEqual(patch_res.data["brand"], "SafeTouch Pro")
        self.assertEqual(len(patch_res.data["variants"]), 2)
        self.assertEqual(patch_res.data["variants"][0]["id"], first_variant_id)
        self.assertEqual(patch_res.data["variants"][0]["price"], "475.00")

        # Soft delete resource hides it and its variants from APIs
        del_res = self.client.delete(f"/api/catalog/resources/{gloves_id}/", **self.headers)
        self.assertEqual(del_res.status_code, 204)
        gloves_obj = Resource.objects.get(pk=gloves_id)
        self.assertTrue(gloves_obj.is_deleted)
        self.assertFalse(gloves_obj.is_active)

        list_after = self.client.get("/api/catalog/resources/", **self.headers)
        self.assertEqual([r["id"] for r in self._results(list_after)], [cotton_id])

    def test_resource_multipart_variants_and_quantity_validation(self):
        # Multipart payload with JSON-encoded variants
        res = self.client.post(
            "/api/catalog/resources/",
            {
                "name": "Underpad",
                "brand": "CarePlus",
                "variants": json.dumps([
                    {
                        "option_values": {},
                        "price": "299.00",
                        "total_quantity": 5,
                        "available_quantity": 5,
                    }
                ]),
            },
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(len(res.data["variants"]), 1)

        # available_quantity > total_quantity fails
        bad = self.client.post(
            "/api/catalog/resources/",
            {"name": "Bad Qty", "total_quantity": 2, "available_quantity": 5},
            format="json",
            **self.headers,
        )
        self.assertEqual(bad.status_code, 400)
        self.assertIn("available_quantity", bad.data)

    def test_resource_variant_flat_and_nested_crud(self):
        resource = Resource.objects.create(name="Wheelchair", brand="Karma", category="Mobility")

        # Nested create
        create_nested = self.client.post(
            f"/api/catalog/resources/{resource.pk}/variants/",
            {
                "option_values": {"Seat": "18 inch"},
                "price": "12000.00",
                "compare_at_price": "15000.00",
                "total_quantity": 5,
                "available_quantity": 4,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_nested.status_code, 201, create_nested.data)
        v1_id = create_nested.data["id"]
        self.assertEqual(create_nested.data["resource"], resource.pk)

        # Flat create
        create_flat = self.client.post(
            "/api/catalog/resource-variants/",
            {
                "resource": resource.pk,
                "option_values": {"Seat": "20 inch"},
                "price": "13500.00",
                "total_quantity": 3,
                "available_quantity": 0,
                "is_active": False,
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(create_flat.status_code, 201, create_flat.data)
        v2_id = create_flat.data["id"]

        # Nested list & filter
        nested_list = self.client.get(f"/api/catalog/resources/{resource.pk}/variants/", **self.headers)
        self.assertEqual(nested_list.status_code, 200)
        self.assertEqual({r["id"] for r in self._results(nested_list)}, {v1_id, v2_id})

        in_stock = self.client.get("/api/catalog/resource-variants/?in_stock=true", **self.headers)
        self.assertEqual([r["id"] for r in self._results(in_stock)], [v1_id])

        # Nested retrieve & patch
        patch_nested = self.client.patch(
            f"/api/catalog/resources/{resource.pk}/variants/{v2_id}/",
            {"available_quantity": 2, "is_active": True},
            format="json",
            **self.headers,
        )
        self.assertEqual(patch_nested.status_code, 200, patch_nested.data)
        self.assertEqual(patch_nested.data["available_quantity"], 2)
        self.assertTrue(patch_nested.data["is_active"])

        # Quantity validation on PATCH (exceeds existing total_quantity=3)
        bad_patch = self.client.patch(
            f"/api/catalog/resource-variants/{v2_id}/",
            {"available_quantity": 10},
            format="json",
            **self.headers,
        )
        self.assertEqual(bad_patch.status_code, 400)

        # Delete via nested endpoint
        del_v = self.client.delete(
            f"/api/catalog/resources/{resource.pk}/variants/{v1_id}/",
            **self.headers,
        )
        self.assertEqual(del_v.status_code, 204)
        self.assertFalse(ResourceVariant.objects.filter(pk=v1_id).exists())

    def test_resource_variant_permissions(self):
        resource = Resource.objects.create(name="BP Monitor")
        operator = User.objects.create_user(email="op-res@example.com", password="Password123!")
        group = Group.objects.create(name="Custom Resource Viewer")
        operator.groups.add(group)

        self.client.force_authenticate(user=operator)
        res_denied = self.client.get(f"/api/catalog/resources/{resource.pk}/variants/", **self.headers)
        self.assertEqual(res_denied.status_code, 403)

        perm = Permission.objects.get(content_type__app_label="catalog", codename="view_resourcevariant")
        group.permissions.add(perm)
        operator = User.objects.get(pk=operator.pk)
        self.client.force_authenticate(user=operator)

        res_allowed = self.client.get(f"/api/catalog/resources/{resource.pk}/variants/", **self.headers)
        self.assertEqual(res_allowed.status_code, 200)
