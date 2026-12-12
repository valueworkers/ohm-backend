from django_tenants.test.cases import TenantTestCase
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.billing.constants import BookingType
from apps.billing.models import Location
from apps.catalog.models import Service, Venue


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
