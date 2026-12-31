from datetime import date
from decimal import Decimal
from io import BytesIO
import json

from django.contrib.auth.models import Group, Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django_tenants.test.cases import TenantTestCase
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from apps.accounts.constants import ROLE_CUSTOMER
from apps.accounts.models import User
from apps.billing.constants import BookingType, Uom
from apps.billing.models import Invoice, InvoiceItem, Location, Patient
from apps.catalog.models import Resource, ResourceVariant, Service, StockReceipt, Vendor, Venue, VenueStock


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
        self.venue1 = Venue.objects.create(name="Lotus Home", location=self.loc1)
        self.venue2 = Venue.objects.create(name="Maple OPD", location=self.loc2)

        self.service1 = Service.objects.create(
            name="Nursing Care",
            service_type=BookingType.IN_HOUSE,
            city="Bengaluru",
        )
        self.service1.venue.add(self.venue1)

        self.service2 = Service.objects.create(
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

    def test_venues_services_and_resources_omit_owner(self):
        venue_res = self.client.post(
            "/api/catalog/venues/",
            {"name": "Ownerless Venue"},
            format="json",
            **self.headers,
        )
        self.assertEqual(venue_res.status_code, 201, venue_res.data)
        self.assertNotIn("owner", venue_res.data)

        service_res = self.client.post(
            "/api/catalog/services/",
            {"name": "Ownerless Service", "service_type": BookingType.OPD},
            format="json",
            **self.headers,
        )
        self.assertEqual(service_res.status_code, 201, service_res.data)
        self.assertNotIn("owner", service_res.data)

        resource_res = self.client.post(
            "/api/catalog/resources/",
            {"name": "Ownerless Resource"},
            format="json",
            **self.headers,
        )
        self.assertEqual(resource_res.status_code, 201, resource_res.data)
        self.assertNotIn("owner", resource_res.data)

        for url in [
            "/api/catalog/venues/",
            "/api/catalog/public-venues/",
            "/api/catalog/services/",
            "/api/catalog/public-services/",
            "/api/catalog/resources/",
        ]:
            list_res = self.client.get(url, **self.headers)
            self.assertEqual(list_res.status_code, 200, (url, list_res.data))
            rows = self._results(list_res)
            self.assertTrue(rows, f"Expected rows from {url}")
            for row in rows:
                self.assertNotIn("owner", row)


class VenueOccupancyTypesTests(TenantTestCase):
    """Verify Venue occupancy_types model field, serializer validation, filters, and view actions."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Venue Occupancy Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="occ-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_venue_occupancy_types_crud_and_validation(self):
        # Default is empty list when omitted
        res_default = self.client.post(
            "/api/catalog/venues/",
            {"name": "Default Venue"},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_default.status_code, 201, res_default.data)
        self.assertEqual(res_default.data["occupancy_types"], [])

        # Create with valid occupancy_types and cumulative availability
        res_create = self.client.post(
            "/api/catalog/venues/",
            {"name": "Sharing Care", "occupancy_types": [{"SINGLE": 100}, {"TWIN_SHARING": 50}]},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_create.status_code, 201, res_create.data)
        self.assertEqual(res_create.data["occupancy_types"], [{"SINGLE": 100}, {"TWIN_SHARING": 50}])
        venue_id = res_create.data["id"]

        # Multipart creation with JSON string
        res_mp = self.client.post(
            "/api/catalog/venues/",
            {
                "name": "Multipart Care",
                "occupancy_types": json.dumps([{"DORMITORY": 20}, {"MIXED": 10}]),
            },
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res_mp.status_code, 201, res_mp.data)
        self.assertEqual(res_mp.data["occupancy_types"], [{"DORMITORY": 20}, {"MIXED": 10}])

        # PATCH without occupancy_types preserves existing values
        res_patch_name = self.client.patch(
            f"/api/catalog/venues/{venue_id}/",
            {"name": "Sharing Care Updated"},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_patch_name.status_code, 200, res_patch_name.data)
        self.assertEqual(res_patch_name.data["occupancy_types"], [{"SINGLE": 100}, {"TWIN_SHARING": 50}])

        # PATCH updating occupancy_types
        res_patch_occ = self.client.patch(
            f"/api/catalog/venues/{venue_id}/",
            {"occupancy_types": [{"FAMILY": 50}, {"DOUBLE": 30}]},
            format="json",
            **self.headers,
        )
        self.assertEqual(res_patch_occ.status_code, 200, res_patch_occ.data)
        self.assertEqual(res_patch_occ.data["occupancy_types"], [{"FAMILY": 50}, {"DOUBLE": 30}])

        # Dropdown includes occupancy_types
        dd = self.client.get("/api/catalog/venues/dropdown/", **self.headers)
        self.assertEqual(dd.status_code, 200, dd.data)
        by_id = {row["id"]: row for row in dd.data}
        self.assertEqual(by_id[venue_id]["occupancy_types"], [{"FAMILY": 50}, {"DOUBLE": 30}])

        # Invalid choice, duplicate, non-list, bad dict shape, bad availability, and null rejected
        for bad_payload in [
            {"name": "Bad 1", "occupancy_types": [{"INVALID_TYPE": 10}]},
            {"name": "Bad 2", "occupancy_types": [{"SINGLE": 10}, {"SINGLE": 20}]},
            {"name": "Bad 3", "occupancy_types": "SINGLE"},
            {"name": "Bad 4", "occupancy_types": None},
            {"name": "Bad 5", "occupancy_types": ["SINGLE"]},
            {"name": "Bad 6", "occupancy_types": [{}]},
            {"name": "Bad 7", "occupancy_types": [{"SINGLE": 10, "DOUBLE": 20}]},
            {"name": "Bad 8", "occupancy_types": [{"SINGLE": -1}]},
            {"name": "Bad 9", "occupancy_types": [{"SINGLE": True}]},
            {"name": "Bad 10", "occupancy_types": [{"SINGLE": "100"}]},
        ]:
            bad_res = self.client.post(
                "/api/catalog/venues/",
                bad_payload,
                format="json",
                **self.headers,
            )
            self.assertEqual(bad_res.status_code, 400, (bad_payload, bad_res.data))

    def test_venue_occupancy_types_filtering_and_search(self):
        v1 = Venue.objects.create(
            name="Single Suite",
            occupancy_types=[{"SINGLE": 100}, {"FAMILY": 50}],
        )
        v2 = Venue.objects.create(
            name="Shared Wing",
            occupancy_types=[{"DORMITORY": 20}, {"DOUBLE_SHARING": 40}],
        )

        f1 = self.client.get("/api/catalog/venues/?occupancy_types=SINGLE", **self.headers)
        self.assertEqual(f1.status_code, 200, f1.data)
        self.assertEqual([r["id"] for r in self._results(f1)], [v1.pk])

        f2 = self.client.get("/api/catalog/venues/?occupancy_type=dormitory", **self.headers)
        self.assertEqual(f2.status_code, 200, f2.data)
        self.assertEqual([r["id"] for r in self._results(f2)], [v2.pk])

        f_multi = self.client.get("/api/catalog/venues/?occupancy_types=SINGLE,DORMITORY", **self.headers)
        self.assertEqual(f_multi.status_code, 200, f_multi.data)
        self.assertEqual({r["id"] for r in self._results(f_multi)}, {v1.pk, v2.pk})

        s = self.client.get("/api/catalog/venues/?search=DOUBLE_SHARING", **self.headers)
        self.assertEqual(s.status_code, 200, s.data)
        self.assertEqual([r["id"] for r in self._results(s)], [v2.pk])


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
        self.venue = Venue.objects.create(name="Main Store")
        self.service = Service.objects.create(
            name="Home Care",
            service_type=BookingType.IN_HOUSE,
        )

    def _results(self, response):
        data = response.data
        return data["results"] if isinstance(data, dict) and "results" in data else data

    def test_resource_price_trend(self):
        from datetime import timedelta
        from django.utils import timezone

        today = timezone.localdate()
        previous_date = today.replace(day=1) - timedelta(days=1)
        resource = Resource.objects.create(name="Gloves")
        stock = VenueStock.objects.create(resource=resource, venue=self.venue)
        vendor = Vendor.objects.create(name="Supplier", phone="1234567890")
        for quantity, price, invoice_date in [
            (100, "10.00", previous_date),
            (300, "14.00", previous_date),
            (200, "15.00", today),
            (200, "17.00", today),
        ]:
            StockReceipt.objects.create(
                stock=stock, vendor=vendor, quantity=quantity,
                unit_cost=Decimal(price), invoice_date=invoice_date,
            )
        response = self.client.get(f"/api/catalog/resources/{resource.pk}/", **self.headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["price_trend"], {
            "previous_month_avg": "13.00",
            "current_month_avg": "16.00",
            "percentage_change": "23.08",
            "trend": "increase",
        })

    def test_resource_price_trend_without_receipts(self):
        resource = Resource.objects.create(name="Empty")
        response = self.client.get(f"/api/catalog/resources/{resource.pk}/", **self.headers)
        self.assertEqual(response.data["price_trend"], {
            "previous_month_avg": None,
            "current_month_avg": None,
            "percentage_change": None,
            "trend": "unavailable",
        })

    def test_stock_by_venue(self):
        resource = Resource.objects.create(name="Cotton")
        other_venue = Venue.objects.create(name="Branch Store")
        url = "/api/catalog/venue-stocks/"
        payload = {
            "resource_id": resource.pk,
            "venue_id": self.venue.pk,
            "storage_location": "Room A",
            "physical_quantity": 12,
            "allocated_quantity": 8,
        }
        response = self.client.post(url, payload, format="json", **self.headers)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["available_quantity"], 4)
        self.assertEqual(response.data["status"], "Low stock")
        duplicate = self.client.post(url, payload, format="json", **self.headers)
        self.assertEqual(duplicate.status_code, 400)
        invalid = self.client.post(
            url, {**payload, "venue_id": other_venue.pk, "allocated_quantity": 13},
            format="json", **self.headers,
        )
        self.assertEqual(invalid.status_code, 400)
        VenueStock.objects.create(
            resource=resource, venue=other_venue, physical_quantity=10, allocated_quantity=0,
        )
        venue_response = self.client.get(
            f"/api/catalog/venues/{self.venue.pk}/stock-by-venue/", **self.headers,
        )
        self.assertEqual(venue_response.status_code, 200, venue_response.data)
        self.assertEqual(len(venue_response.data), 1)
        resource_response = self.client.get(
            f"/api/catalog/resources/{resource.pk}/stock-by-venue/", **self.headers,
        )
        self.assertEqual(resource_response.status_code, 200, resource_response.data)
        self.assertEqual(len(resource_response.data), 2)

        # Multiple stock rows at one venue should yield one venue in the resource.
        VenueStock.objects.create(
            resource=resource, venue=self.venue, storage_location="Room B", physical_quantity=1,
        )
        detail = self.client.get(f"/api/catalog/resources/{resource.pk}/", **self.headers)
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertCountEqual(
            [venue["id"] for venue in detail.data["venues"]],
            [self.venue.pk, other_venue.pk],
        )
        filtered = self.client.get("/api/catalog/resources/", {"venue": self.venue.pk}, **self.headers)
        self.assertEqual([item["id"] for item in self._results(filtered)].count(resource.pk), 1)

    def test_venue_stock_variant_must_match_resource(self):
        resource = Resource.objects.create(name="Gloves")
        other = Resource.objects.create(name="Masks")
        variant = ResourceVariant.objects.create(resource=other, option_values={"size": "S"})
        response = self.client.post(
            "/api/catalog/venue-stocks/",
            {"resource_id": resource.pk, "venue_id": self.venue.pk, "variant_id": variant.pk},
            format="json", **self.headers,
        )
        self.assertEqual(response.status_code, 400)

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
            },
            format="json",
            **self.headers,
        )
        self.assertEqual(res.status_code, 201, res.data)
        cotton_id = res.data["id"]
        self.assertFalse(res.data["has_variants"])
        self.assertEqual(res.data["brand"], "MedSoft")
        self.assertEqual(res.data["category"], "Consumables")
        self.assertEqual(res.data["venues"], [])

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


class ResourceBulkImportTests(TenantTestCase):
    """Verify Excel bulk import for catalog resources, inventory, and patient usage."""

    @classmethod
    def setup_tenant(cls, tenant):
        tenant.name = "Bulk Import Clinic"
        tenant.status = "active"

    def setUp(self):
        super().setUp()
        self.client = APIClient()
        self.headers = {"HTTP_X_TENANT": self.tenant.schema_name}
        self.admin = User.objects.create_superuser(
            email="bulk-admin@example.com",
            password="Password123!",
        )
        self.client.force_authenticate(user=self.admin)

        self.venue = Venue.objects.create(name="VMC Main")
        self.p1 = Patient.objects.create(
            patient_id="00855",
            first_name="Ramappa",
            last_name="P",
            phone="9000010001",
            address="Bengaluru",
            emergency_contact="Kin",
            emergency_phone="9000010002",
            gender="male",
        )
        self.p2 = Patient.objects.create(
            patient_id="00879",
            first_name="Eramma",
            last_name="-",
            phone="9000010003",
            address="Bengaluru",
            emergency_contact="Kin",
            emergency_phone="9000010004",
            gender="female",
        )
        self.p3 = Patient.objects.create(
            patient_id="00910",
            first_name="Arvind",
            last_name="Sharma",
            phone="9000010005",
            address="Bengaluru",
            emergency_contact="Kin",
            emergency_phone="9000010006",
            gender="male",
        )

    def _make_workbook_file(self, *, include_usage=True, unknown_patient=False, extra_price="54.76") -> SimpleUploadedFile:
        wb = Workbook()

        # Sheet 1: Invoicable consumable master (leading empty Col A matching template)
        ws_m = wb.active
        ws_m.title = "Invoicable consumable master"
        ws_m.append([
            None, "List of Consumables", "Invoice / Non invoicable", "Quantity", "UOM",
            "Markup", "Invoice base value", "Tax", "Invoice total value", "MRP",
            "Cost of Goods", "Tax Input", "Total cost of goods",
        ])
        ws_m.append([
            None, "Diaper Svaach Basic Sticker XL", "Invoice", 1, "PCS",
            1.28, float(extra_price), 0.05, 57.5, 57.5, 24, 0.05, 25.2,
        ])
        ws_m.append([
            None, "Mask 3 PLY Mask Ear Loops", "Invoice", 1, "PCS",
            0.1, 1.74, 0.05, 1.83, "-", 1.58, 0.05, 1.66,
        ])
        ws_m.append([
            None, "Oxygen Usage", "Invoice", 1, "Hour",
            0.1, 150, 0.05, 157.5, None, None, None, None,
        ])

        # Sheet 2: Inventory (headers on row 2, trailing spaces, negative Net Inventory)
        ws_inv = wb.create_sheet("Inventory")
        ws_inv.append([None, None, None, None, None, None])
        ws_inv.append([
            None, "List of Consumables", "Inventory as of ",
            "Incoming Inventory", "Consumption ", "Net Inventory",
        ])
        ws_inv.append([None, "Diaper Svaach Basic Sticker XL", None, 200, 775, -575])
        ws_inv.append([None, "Mask 3 PLY Mask Ear Loops", None, 300, 13, 287])
        ws_inv.append([None, "Oxygen Usage", None, 10, 2, 8])

        # Sheet 3: Customer Master
        ws_cm = wb.create_sheet("Customer Master")
        ws_cm.append([None, "Patient ID", "Patient Name"])
        ws_cm.append([None, "00855", "Ramappa P"])

        # Sheet 4: Invoice Raw Data
        if include_usage:
            ws_raw = wb.create_sheet("Invoice Raw Data")
            ws_raw.append([
                None, "Date", "Patient ID", "Patient Name", "Consumable",
                "Quantity", "UOM", "MRP", "Base Price", "Tax", "Invoice Value",
            ])
            # Valid row for 00855
            ws_raw.append([
                None, date(2026, 11, 20), "00855", "Ramappa P",
                "Diaper Svaach Basic Sticker XL", 2, "PCS", 57.5, 54.76, 0.05, 57.5,
            ])
            # Second entry same date (e.g. evening shift) for 00855
            ws_raw.append([
                None, date(2026, 11, 20), "00855", "Ramappa P",
                "Diaper Svaach Basic Sticker XL", 3, "PCS", 57.5, 54.76, 0.05, 57.5,
            ])
            # Unpadded numeric Patient ID '879' matches '00879'
            ws_raw.append([
                None, date(2026, 11, 21), "879", "Eramma",
                "Mask 3 PLY Mask Ear Loops", 4, "PCS", "-", 1.74, 0.05, 1.83,
            ])
            # Blank Patient ID resolved cleanly by unambiguous Patient Name
            ws_raw.append([
                None, date(2026, 11, 22), None, "Arvind Sharma",
                "Oxygen Usage", 2, "Hour", None, 150, 0.05, 157.5,
            ])
            # Zero quantity -> skipped cleanly
            ws_raw.append([
                None, date(2026, 11, 24), "00855", "Ramappa P",
                "Mask 3 PLY Mask Ear Loops", 0, "PCS", "-", 1.74, 0.05, 1.83,
            ])
            # Blank template row with #N/A formulas -> ignored cleanly
            ws_raw.append([
                None, date(2026, 11, 25), None, None, None, None,
                "#N/A", "#N/A", "#N/A", "#N/A", 0,
            ])
            if unknown_patient:
                ws_raw.append([
                    None, date(2026, 11, 26), "99999", "Ghost Patient",
                    "Mask 3 PLY Mask Ear Loops", 1, "PCS", "-", 1.74, 0.05, 1.83,
                ])

        buf = BytesIO()
        wb.save(buf)
        wb.close()
        return SimpleUploadedFile(
            "vmc_import.xlsx",
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    def test_full_workbook_import_and_idempotent_reupload(self):
        upload1 = self._make_workbook_file()
        res1 = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": upload1, "venue": self.venue.pk},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res1.status_code, 200, res1.data)
        self.assertEqual(res1.data["summary"]["resources_created"], 3)
        self.assertEqual(res1.data["summary"]["resources_updated"], 0)
        self.assertEqual(res1.data["summary"]["usage_created"], 4)
        self.assertEqual(res1.data["summary"]["usage_skipped"], 1)  # zero qty row
        self.assertEqual(res1.data["summary"]["usage_failed"], 0)
        self.assertEqual(res1.data["summary"]["invoices_affected"], 3)

        # Verify Resource & default ResourceVariant + negative net inventory clamping
        diaper = Resource.objects.get(name="Diaper Svaach Basic Sticker XL")
        self.assertEqual(diaper.total_quantity, 200)
        self.assertEqual(diaper.available_quantity, 0)
        self.assertTrue(diaper.venues.filter(pk=self.venue.pk).exists())
        diaper_v = diaper.variants.get(option_values={})
        self.assertEqual(diaper_v.price, Decimal("54.76"))
        self.assertEqual(diaper_v.compare_at_price, Decimal("57.50"))

        mask = Resource.objects.get(name="Mask 3 PLY Mask Ear Loops")
        mask_v = mask.variants.get(option_values={})
        self.assertIsNone(mask_v.compare_at_price)
        self.assertEqual(mask.available_quantity, 287)

        oxygen_item = InvoiceItem.objects.get(invoice__patient=self.p3)
        self.assertEqual(oxygen_item.uom, Uom.HRS)
        self.assertEqual(oxygen_item.gst_rate, Decimal("5.00"))
        self.assertEqual(oxygen_item.quantity, Decimal("2.00"))
        self.assertEqual(oxygen_item.amount, Decimal("315.00"))

        inv_p1 = Invoice.objects.get(patient=self.p1)
        self.assertEqual(inv_p1.items.count(), 2)

        # Re-upload with updated price: should update resource & skip all 4 existing usage rows
        upload2 = self._make_workbook_file(extra_price="56.00")
        res2 = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": upload2},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(res2.status_code, 200, res2.data)
        self.assertEqual(res2.data["summary"]["resources_created"], 0)
        self.assertEqual(res2.data["summary"]["resources_updated"], 3)
        self.assertEqual(res2.data["summary"]["usage_created"], 0)
        self.assertEqual(res2.data["summary"]["usage_skipped"], 5)  # 4 duplicates + 1 zero qty
        self.assertEqual(inv_p1.items.count(), 2)

        diaper_v.refresh_from_db()
        self.assertEqual(diaper_v.price, Decimal("56.00"))

    def test_partial_failure_unknown_patient_and_dry_run(self):
        # dry_run should not persist anything
        dry_file = self._make_workbook_file(unknown_patient=True)
        dry_res = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": dry_file, "dry_run": "true"},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(dry_res.status_code, 207, dry_res.data)
        self.assertTrue(dry_res.data["dry_run"])
        self.assertEqual(dry_res.data["summary"]["resources_created"], 3)
        self.assertEqual(dry_res.data["summary"]["usage_created"], 4)
        self.assertEqual(dry_res.data["summary"]["usage_failed"], 1)
        self.assertIn("99999", dry_res.data["usage"]["failed"][0]["error"])
        self.assertEqual(Resource.objects.count(), 0)
        self.assertEqual(InvoiceItem.objects.count(), 0)

    def test_permissions_and_template_roundtrip(self):
        # Template download works with explicit xlsx Accept header (as in Postman) and default Accept
        xlsx_mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        tpl_res = self.client.get(
            "/api/catalog/resources/bulk-import-template/",
            HTTP_ACCEPT=xlsx_mime,
            **self.headers,
        )
        self.assertEqual(tpl_res.status_code, 200)
        self.assertEqual(tpl_res["Content-Type"], xlsx_mime)
        wb = load_workbook(BytesIO(tpl_res.content), data_only=True)
        self.assertIn("Invoicable consumable master", wb.sheetnames)
        self.assertIn("Invoice Raw Data", wb.sheetnames)
        wb.close()

        tpl_res_default = self.client.get(
            "/api/catalog/resources/bulk-import-template/",
            **self.headers,
        )
        self.assertEqual(tpl_res_default.status_code, 200)

        # Customer denied
        cust = User.objects.create_user(email="cust-bulk@example.com", password="Password123!")
        cust.groups.add(Group.objects.get(name=ROLE_CUSTOMER))
        self.client.force_authenticate(user=cust)
        cust_res = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": self._make_workbook_file(include_usage=False)},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(cust_res.status_code, 403)

        # User with catalog.add_resource only: catalog-only import succeeds, usage import denied
        res_op = User.objects.create_user(email="res-op@example.com", password="Password123!")
        res_group = Group.objects.create(name="Res Bulk Importer")
        res_group.permissions.add(
            Permission.objects.get(content_type__app_label="catalog", codename="add_resource")
        )
        res_op.groups.add(res_group)
        self.client.force_authenticate(user=res_op)

        denied_usage = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": self._make_workbook_file(include_usage=True)},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(denied_usage.status_code, 403)

        allowed_catalog = self.client.post(
            "/api/catalog/resources/bulk-import/",
            {"file": self._make_workbook_file(include_usage=False)},
            format="multipart",
            **self.headers,
        )
        self.assertEqual(allowed_catalog.status_code, 200, allowed_catalog.data)
        self.assertEqual(allowed_catalog.data["summary"]["resources_created"], 3)
