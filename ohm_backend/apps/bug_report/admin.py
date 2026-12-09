from django.contrib import admin

from .models import BugReport, Feature, Integration, Module


@admin.register(Module)
class ModuleAdmin(admin.ModelAdmin):
    list_display = ["module_no", "name", "phase", "complexity", "is_new"]
    list_filter = ["phase", "complexity"]
    search_fields = ["name"]


@admin.register(Feature)
class FeatureAdmin(admin.ModelAdmin):
    list_display = ["feature_id", "name", "module", "priority", "complexity", "status"]
    list_filter = ["module", "priority", "status", "complexity"]
    search_fields = ["feature_id", "name", "notes"]


@admin.register(Integration)
class IntegrationAdmin(admin.ModelAdmin):
    list_display = ["name", "integration_type", "used_in", "protocol", "status"]
    list_filter = ["integration_type", "status"]
    search_fields = ["name", "purpose"]


@admin.register(BugReport)
class BugReportAdmin(admin.ModelAdmin):
    list_display = ["id", "title", "severity", "status", "module", "reporter", "assignee", "created_at"]
    list_filter = ["status", "severity", "module"]
    search_fields = ["title", "description"]
    raw_id_fields = ["feature", "reporter", "assignee"]
