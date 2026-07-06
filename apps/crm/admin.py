# apps/crm/admin.py

from django.contrib import admin

from .models import CrmConnection, LeadSyncRecord


@admin.register(CrmConnection)
class CrmConnectionAdmin(admin.ModelAdmin):
    list_display = ("user", "provider", "region_host", "is_active", "last_push_at")
    # Never expose decrypted credentials in the admin.
    exclude = ("access_key", "secret_key")


@admin.register(LeadSyncRecord)
class LeadSyncRecordAdmin(admin.ModelAdmin):
    list_display = ("lead", "connection", "status", "attempts", "updated_at")
    list_filter = ("status",)
