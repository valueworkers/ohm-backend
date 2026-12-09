from rest_framework.routers import DefaultRouter

from .views import BugReportViewSet, FeatureViewSet, IntegrationViewSet, ModuleViewSet

router = DefaultRouter()
router.register("modules", ModuleViewSet, basename="bug-report-module")
router.register("features", FeatureViewSet, basename="bug-report-feature")
router.register("integrations", IntegrationViewSet, basename="bug-report-integration")
router.register("bug-reports", BugReportViewSet, basename="bug-report")

urlpatterns = router.urls
