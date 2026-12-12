from rest_framework import filters, viewsets
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import SAFE_METHODS, AllowAny

from apps.accounts.permissions import IsTenantSchema

from .models import Contact, FAQTopic, Video
from .serializers import ContactSerializer, FAQTopicSerializer, VideoSerializer


class PublicReadModelViewSet(viewsets.ModelViewSet):
    """Allow unauthenticated safe reads in a tenant; enforce model permissions on writes."""

    def get_permissions(self):
        request = getattr(self, "request", None)
        if self.action in ("list", "retrieve") or (
            request is not None and request.method in SAFE_METHODS
        ):
            return [AllowAny(), IsTenantSchema()]
        return [*super().get_permissions(), IsTenantSchema()]


class ContactViewSet(PublicReadModelViewSet):
    queryset = Contact.objects.all().order_by("-created_at")
    serializer_class = ContactSerializer

    filterset_fields = ["platform"]
    search_fields = ["display_name", "=email", "=mobile_number"]
    ordering_fields = ["created_at", "display_name"]


class FAQViewSet(PublicReadModelViewSet):
    queryset = FAQTopic.objects.prefetch_related("qanda").all()
    serializer_class = FAQTopicSerializer
    search_fields = ["topic", "qanda__question", "qanda__answer"]
    ordering_fields = ["created_at", "updated_at", "topic"]
    ordering = ["-created_at"]


class VideoViewSet(PublicReadModelViewSet):
    queryset = Video.objects.all()
    serializer_class = VideoSerializer
    parser_classes = [MultiPartParser, FormParser]

    filter_backends = [filters.SearchFilter, filters.OrderingFilter]
    search_fields = ["video_name"]
    ordering_fields = ["created_at", "updated_at", "video_name"]
    ordering = ["-created_at"]
