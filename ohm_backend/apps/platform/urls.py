from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    PlanViewSet,
    SlugAvailabilityView,
    SubscriptionViewSet,
    MyTenantView,
    MyTenantStatusView,
    TenantProvisioningViewSet,
    TenantViewSet,
    QuoteStatsView, QuoteViewSet,
    QuoteTaxSettingsView,
    PublicQuoteResponseView,
    InvoiceViewSet,
    BookingViewSet,
    PaymentViewSet,
    HomeDashboardAPIView,
    PlatformAnalyticsAPIView,
    PlatformTenantAnalyticsDetailAPIView,
)

router = DefaultRouter()
router.register("onboarding/requests", TenantProvisioningViewSet, basename="onboarding-request")
router.register("tenants", TenantViewSet, basename="tenant")
router.register("subscriptions", SubscriptionViewSet, basename="subscription")
router.register("plans", PlanViewSet, basename="plan")
router.register("quotes", QuoteViewSet, basename="quote")
router.register("bookings", BookingViewSet, basename="booking")
router.register("invoices", InvoiceViewSet, basename="invoice")
router.register("payments", PaymentViewSet, basename="payment")

 
urlpatterns = [
    path("my/tenants/", MyTenantView.as_view(), name="my-tenant"),
    path("my/tenants/<str:action>/", MyTenantStatusView.as_view(), name="my-tenant-status"),
    path("quotes/stats/", QuoteStatsView.as_view(), name="quote-stats"),
    path("quotes/tax-settings/", QuoteTaxSettingsView.as_view(), name="quote-tax-settings"),
    path("public/quotes/<str:token>/respond/", PublicQuoteResponseView.as_view(), name="public-quote-response"),
    path("onboarding/check-slug/", SlugAvailabilityView.as_view(), name="check-slug"),
    path("home-dashboard/", HomeDashboardAPIView.as_view(), name="home-dashboard"),
    path("analytics/", PlatformAnalyticsAPIView.as_view(), name="platform-analytics"),
    path("analytics/<int:tenant_id>/", PlatformTenantAnalyticsDetailAPIView.as_view(), name="platform-tenant-analytics"),
    path("", include(router.urls)),
]
