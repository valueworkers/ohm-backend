from django.urls import include, path
from rest_framework.routers import DefaultRouter

from .views import (
    EntityAssignUsersAPI,
    PhotoViewSet,
    PublicServiceViewSet,
    PublicVenueViewSet,
    ResourceVariantViewSet,
    ResourceViewSet,
    ServiceViewSet,
    VenueViewSet,
    VenueStockViewSet,
    ResourceCategoryViewSet,
    VendorViewSet,
    StockReceiptViewSet,
)

app_name = "catalog"

router = DefaultRouter()
router.register(r"public-venues", PublicVenueViewSet, basename="public-venue")
router.register(r"public-services", PublicServiceViewSet, basename="public-service")
router.register(r"venues", VenueViewSet, basename="venue")
router.register(r"services", ServiceViewSet, basename="service")
router.register(r"resource-categories", ResourceCategoryViewSet, basename="resource-category")
router.register(r"vendors", VendorViewSet, basename="vendor")
router.register(r"stock-receipts", StockReceiptViewSet, basename="stock-receipt")
router.register(r"venue-stocks", VenueStockViewSet, basename="venue-stock")
router.register(r"resources", ResourceViewSet, basename="resource")
router.register(r"resource-variants", ResourceVariantViewSet, basename="resource-variant")
router.register(r"photos", PhotoViewSet, basename="photo")

resource_variant_list = ResourceVariantViewSet.as_view({
    "get": "list",
    "post": "create",
})
resource_variant_detail = ResourceVariantViewSet.as_view({
    "get": "retrieve",
    "put": "update",
    "patch": "partial_update",
    "delete": "destroy",
})

urlpatterns = [
    path("resources/<int:resource_pk>/variants/", resource_variant_list, name="resource-variant-list-nested"),
    path("resources/<int:resource_pk>/variants/<int:pk>/", resource_variant_detail, name="resource-variant-detail-nested"),
    path("", include(router.urls)),
    path("assign-users/<str:entity_type>/", EntityAssignUsersAPI.as_view(), name="assign-users"),
]
