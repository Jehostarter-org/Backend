from django.contrib import admin

from .models import KycDocument, KycEvent


@admin.register(KycDocument)
class KycDocumentAdmin(admin.ModelAdmin):
    list_display = ('kind', 'subject', 'user', 'uploaded_at')
    list_filter = ('subject', 'kind')
    search_fields = ('user__email',)
    raw_id_fields = ('user', 'provider_profile', 'shop')


@admin.register(KycEvent)
class KycEventAdmin(admin.ModelAdmin):
    list_display = ('action', 'subject', 'actor', 'created_at')
    list_filter = ('subject', 'action')
    raw_id_fields = ('actor', 'provider_profile', 'shop')
