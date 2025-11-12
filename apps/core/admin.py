# ==========================================================
# File: apps/core/admin.py
# ==========================================================
from django.contrib import admin
from django.utils.html import format_html
from .models import Job


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    """Admin configuration for Job queue management."""

    list_display = [
        'id', 'user', 'job_type', 'status', 'progress_bar',
        'priority', 'queued_at', 'started_at', 'completed_at'
    ]
    list_filter = ['job_type', 'status', 'queued_at']
    search_fields = ['id', 'user__email', 'knowledge_source__title', 'error_message']
    readonly_fields = [
        'id', 'queued_at', 'started_at', 'completed_at',
        'duration', 'queue_position'
    ]
    ordering = ['-queued_at']
    raw_id_fields = ['user', 'knowledge_source']
    list_per_page = 50

    fieldsets = (
        ('Job Information', {
            'fields': ('id', 'user', 'job_type', 'status', 'knowledge_source')
        }),
        ('Progress', {
            'fields': ('progress_current', 'progress_total', 'progress_percentage', 'progress_message')
        }),
        ('Execution', {
            'fields': ('priority', 'worker_id', 'celery_task_id', 'queue_position')
        }),
        ('Error Handling', {
            'fields': ('error_message', 'retry_count', 'max_retries')
        }),
        ('Timestamps', {
            'fields': ('queued_at', 'started_at', 'completed_at', 'duration')
        }),
    )

    def progress_bar(self, obj):
        """Render a visual progress bar."""
        color = (
            "#28a745" if obj.status == obj.STATUS_COMPLETED else
            "#ffc107" if obj.status == obj.STATUS_PROCESSING else
            "#dc3545" if obj.status == obj.STATUS_FAILED else "#007bff"
        )
        return format_html(
            '<div style="width: 100px; background: #eee; border-radius: 5px;">'
            '<div style="width: {}%; background: {}; color: white; text-align: center; border-radius: 5px;">{}%</div>'
            '</div>',
            obj.progress_percentage, color, obj.progress_percentage
        )
    progress_bar.short_description = "Progress"
