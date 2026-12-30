"""
apps/catalog/admin.py
─────────────────────
Django admin registrations for catalog models (Venues, Services, Resources, Photos).
"""

from django.contrib import admin, messages
from django.contrib.contenttypes.admin import GenericTabularInline
from django.db import connection
from django_tenants.utils import get_public_schema_name

from .models import Photos, Resource, ResourceVariant, Service, Venue, VenueStock


class TenantModelAdmin(admin.ModelAdmin):
    """Base ModelAdmin for tenant-scoped models to prevent errors in public schema."""

    def has_module_permission(self, request):
        if connection.schema_name == get_public_schema_name():
            return False
        return super().has_module_permission(request)

    def has_view_permission(self, request, obj=None):
        if connection.schema_name == get_public_schema_name():
            return False
        return super().has_view_permission(request, obj)


# ---------------------------------------------------------------------------
# Inlines
# ---------------------------------------------------------------------------

class PhotosInline(GenericTabularInline):
    model = Photos
    extra = 1
    fields = ("image", "is_primary", "uploaded_at")
    readonly_fields = ("uploaded_at",)


class ResourceVenueInline(admin.TabularInline):
    readonly_fields = ("total_quantity", "available_quantity")
    model = Resource
    fk_name = "venue"
    extra = 0
    fields = ("name", "brand", "category", "total_quantity", "available_quantity", "rent_price_per_unit_per_day", "is_active")
    show_change_link = True


class ResourceServiceInline(admin.TabularInline):
    readonly_fields = ("total_quantity", "available_quantity")
    model = Resource
    fk_name = "service"
    extra = 0
    fields = ("name", "brand", "category", "total_quantity", "available_quantity", "rent_price_per_unit_per_day", "is_active")
    show_change_link = True


class ResourceVariantInline(admin.TabularInline):
    readonly_fields = ("total_quantity", "available_quantity")
    model = ResourceVariant
    extra = 0
    fields = ("option_values", "price", "compare_at_price", "total_quantity", "available_quantity", "is_active")


class ServiceVenueInline(admin.TabularInline):
    model = Service.venue.through
    extra = 0
    verbose_name = "Associated Service"
    verbose_name_plural = "Associated Services"


# ---------------------------------------------------------------------------
# ModelAdmins
# ---------------------------------------------------------------------------

@admin.register(Photos)
class PhotosAdmin(TenantModelAdmin):
    list_display = ("id", "content_type", "object_id", "content_object", "is_primary", "uploaded_at")
    list_filter = ("content_type", "is_primary", "uploaded_at")
    ordering = ("-uploaded_at",)
    readonly_fields = ("uploaded_at",)


@admin.register(Venue)
class VenueAdmin(TenantModelAdmin):
    list_display = (
        "id", "name", "capacity", "rooms", "floors", "is_active", "is_deleted", "created_at",
    )
    list_filter = (
        "is_active", "is_deleted",
        "created_at",
    )
    search_fields = (
        "name", "description", "contact",
        "location__city", "location__building_name",
    )
    raw_id_fields = ("location",)
    filter_horizontal = ("manager", "staff")
    readonly_fields = ("created_at", "updated_at")
    inlines = [PhotosInline, ServiceVenueInline, ResourceVenueInline]
    ordering = ("-created_at",)
    actions = ("activate_selected", "deactivate_selected", "soft_delete_selected", "restore_selected")

    @admin.action(description="Activate selected venues")
    def activate_selected(self, request, queryset):
        count = queryset.update(is_active=True)
        self.message_user(request, f"{count} venue(s) successfully activated.", messages.SUCCESS)

    @admin.action(description="Deactivate selected venues")
    def deactivate_selected(self, request, queryset):
        count = queryset.update(is_active=False)
        self.message_user(request, f"{count} venue(s) successfully deactivated.", messages.SUCCESS)

    @admin.action(description="Soft delete selected venues")
    def soft_delete_selected(self, request, queryset):
        count = 0
        for venue in queryset:
            venue.soft_delete()
            count += 1
        self.message_user(request, f"{count} venue(s) soft deleted.", messages.SUCCESS)

    @admin.action(description="Restore soft-deleted venues")
    def restore_selected(self, request, queryset):
        count = queryset.update(is_deleted=False, is_active=True)
        self.message_user(request, f"{count} venue(s) restored.", messages.SUCCESS)


@admin.register(Service)
class ServiceAdmin(TenantModelAdmin):
    list_display = (
        "id", "name", "service_type", "city",
        "contact", "is_active", "is_deleted", "created_at",
    )
    list_filter = ("service_type", "is_active", "is_deleted", "city", "created_at")
    search_fields = ("name", "description", "city", "contact", "address")
    filter_horizontal = ("manager", "staff", "venue")
    readonly_fields = ("created_at", "updated_at")
    inlines = [PhotosInline, ResourceServiceInline]
    ordering = ("-created_at",)
    actions = ("activate_selected", "deactivate_selected", "soft_delete_selected", "restore_selected")

    @admin.action(description="Activate selected services")
    def activate_selected(self, request, queryset):
        count = queryset.update(is_active=True)
        self.message_user(request, f"{count} service(s) successfully activated.", messages.SUCCESS)

    @admin.action(description="Deactivate selected services")
    def deactivate_selected(self, request, queryset):
        count = queryset.update(is_active=False)
        self.message_user(request, f"{count} service(s) successfully deactivated.", messages.SUCCESS)

    @admin.action(description="Soft delete selected services")
    def soft_delete_selected(self, request, queryset):
        count = 0
        for service in queryset:
            service.soft_delete()
            count += 1
        self.message_user(request, f"{count} service(s) soft deleted.", messages.SUCCESS)

    @admin.action(description="Restore soft-deleted services")
    def restore_selected(self, request, queryset):
        count = queryset.update(is_deleted=False, is_active=True)
        self.message_user(request, f"{count} service(s) restored.", messages.SUCCESS)


@admin.register(Resource)
class ResourceAdmin(TenantModelAdmin):
    list_display = (
        "id", "name", "brand", "category", "venue", "service",
        "total_quantity", "available_quantity",
        "rent_price_per_unit_per_day",
        "is_active", "is_deleted",
    )
    list_filter = ("category", "brand", "is_active", "is_deleted", "created_at")
    search_fields = ("name", "brand", "category", "description", "address")
    raw_id_fields = ("venue", "service")
    readonly_fields = ("created_at", "updated_at", "total_quantity", "available_quantity")
    inlines = [ResourceVariantInline, PhotosInline]
    ordering = ("-created_at",)
    actions = ("activate_selected", "deactivate_selected", "soft_delete_selected", "restore_selected")

    @admin.action(description="Activate selected resources")
    def activate_selected(self, request, queryset):
        count = queryset.update(is_active=True)
        self.message_user(request, f"{count} resource(s) successfully activated.", messages.SUCCESS)

    @admin.action(description="Deactivate selected resources")
    def deactivate_selected(self, request, queryset):
        count = queryset.update(is_active=False)
        self.message_user(request, f"{count} resource(s) successfully deactivated.", messages.SUCCESS)

    @admin.action(description="Soft delete selected resources")
    def soft_delete_selected(self, request, queryset):
        count = 0
        for resource in queryset:
            resource.soft_delete()
            count += 1
        self.message_user(request, f"{count} resource(s) soft deleted.", messages.SUCCESS)

    @admin.action(description="Restore soft-deleted resources")
    def restore_selected(self, request, queryset):
        count = queryset.update(is_deleted=False, is_active=True)
        self.message_user(request, f"{count} resource(s) restored.", messages.SUCCESS)


@admin.register(ResourceVariant)
class ResourceVariantAdmin(TenantModelAdmin):
    readonly_fields = ("total_quantity", "available_quantity")
    list_display = (
        "id", "resource", "option_values",
        "price", "compare_at_price",
        "total_quantity", "available_quantity", "is_active",
    )
    list_filter = ("is_active", "resource__category", "resource__brand")
    search_fields = ("resource__name", "resource__brand", "resource__category")
    raw_id_fields = ("resource",)


@admin.register(VenueStock)
class VenueStockAdmin(TenantModelAdmin):
    list_display = (
        "resource", "venue", "variant", "storage_location",
        "physical_quantity", "allocated_quantity", "available_quantity", "status",
    )
    list_filter = ("venue",)
    search_fields = ("resource__name", "venue__name", "storage_location")
    raw_id_fields = ("resource", "venue", "variant")


from .models import ResourceCategory, Vendor, StockReceipt

admin.site.register(ResourceCategory, TenantModelAdmin)
admin.site.register(Vendor, TenantModelAdmin)
admin.site.register(StockReceipt, TenantModelAdmin)
