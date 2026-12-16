"""
apps/billing/urls.py
────────────────────
Router-based URL config for the billing app.
Exposes billing and care resources under the billing app namespace.
"""

from rest_framework.routers import DefaultRouter
from django.urls import path

app_name = "billing"

from .views import (
    ContactBookingViewSet,
    InvoiceViewSet,
    LobbyOrderViewSet,
    LocationViewSet,
    PackageViewSet,
    PatientMonthAvailabilityView,
    PatientDocumentViewSet,
    PatientResourceMappingViewSet,
    PatientViewSet,
    PaymentViewSet,
    PrimaryOrderViewSet,
    QuoteTaxSettingsViewSet,
    QuoteViewSet,
    ResourceInvoiceViewSet,
    SecondaryOrderViewSet,
)

router = DefaultRouter()
router.register(r"quotes", QuoteViewSet, basename="quote")
router.register(r"quote-tax-settings", QuoteTaxSettingsViewSet, basename="quote-tax-settings")
router.register(r"invoices", InvoiceViewSet, basename="invoice")
router.register(r"payments", PaymentViewSet, basename="payment")
router.register(r"locations", LocationViewSet, basename="location")
router.register(r"packages", PackageViewSet, basename="package")
router.register(r"patient-documents", PatientDocumentViewSet, basename="patient-document")
router.register(r"patient-resources", PatientResourceMappingViewSet, basename="patient-resource")
router.register(r"resource-invoices", ResourceInvoiceViewSet, basename="resource-invoice")
router.register(r"patients", PatientViewSet, basename="patient")
router.register(r"contact-bookings", ContactBookingViewSet, basename="contact-booking")
router.register(r"bookings", PrimaryOrderViewSet, basename="booking")
router.register(r"secondary-bookings", SecondaryOrderViewSet, basename="secondary-booking")
router.register(r"lobby", LobbyOrderViewSet, basename="lobby-booking")

urlpatterns = router.urls + [
    path("availability/", PatientMonthAvailabilityView.as_view(), name="patient-month-availability"),
]

