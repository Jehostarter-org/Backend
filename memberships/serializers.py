from rest_framework import serializers
from .models import MembershipPlan, UserMembership, EligibilityCheck


class MembershipPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model  = MembershipPlan
        fields = '__all__'


class UserMembershipSerializer(serializers.ModelSerializer):
    days_remaining = serializers.SerializerMethodField()
    can_renew      = serializers.SerializerMethodField()

    class Meta:
        model  = UserMembership
        fields = ['id', 'plan', 'country_code', 'started_at', 'expires_at', 'is_active',
                  'days_remaining', 'can_renew']
        read_only_fields = ['id', 'started_at', 'is_active']

    def get_days_remaining(self, obj):
        from .services import days_remaining
        return days_remaining(obj)

    def get_can_renew(self, obj):
        """True in the last days of Gold, when buying again adds to the end of this period."""
        from .services import can_renew, has_arrived
        return obj.plan == 'gold' and can_renew(obj) and not has_arrived(obj.user)


class UpgradeMembershipSerializer(serializers.Serializer):
    plan              = serializers.ChoiceField(choices=['silver', 'gold'])
    payment_reference = serializers.CharField(required=False, allow_blank=True, default='')
    success_url       = serializers.CharField(required=False, allow_blank=True, default='')
    cancel_url        = serializers.CharField(required=False, allow_blank=True, default='')


class EligibilityCheckSerializer(serializers.ModelSerializer):
    documents = serializers.SerializerMethodField()

    class Meta:
        model = EligibilityCheck
        fields = [
            'id', 'pathway', 'status', 'visa_expiry', 'passport_expiry',
            'migration_doc_type', 'phone', 'email', 'destination_country',
            'destination_city', 'metadata', 'created_at', 'updated_at', 'documents',
        ]
        read_only_fields = ['id', 'status', 'created_at', 'updated_at', 'documents']

    def get_documents(self, obj):
        return [
            {'id': doc.id, 'document_type': doc.document_type, 'file': doc.file.url, 'uploaded_at': doc.uploaded_at}
            for doc in obj.documents.all()
        ]


class AdminEligibilityListSerializer(serializers.ModelSerializer):
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    documents_count = serializers.IntegerField(source='documents.count', read_only=True)

    class Meta:
        model = EligibilityCheck
        fields = [
            'id', 'pathway', 'status', 'user_email', 'user_name',
            'phone', 'email', 'destination_country', 'destination_city',
            'documents_count', 'rejection_reason', 'created_at', 'reviewed_at',
        ]

    def get_user_name(self, obj):
        name = (obj.user.get_full_name() or '').strip()
        return name or obj.user.username


class AdminEligibilityDetailSerializer(serializers.ModelSerializer):
    user_email = serializers.CharField(source='user.email', read_only=True)
    user_name = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()

    class Meta:
        model = EligibilityCheck
        fields = [
            'id', 'pathway', 'status', 'user_email', 'user_name',
            'visa_expiry', 'passport_expiry', 'migration_doc_type',
            'phone', 'email', 'destination_country', 'destination_city',
            'metadata', 'rejection_reason', 'created_at', 'updated_at', 'reviewed_at',
            'documents',
        ]

    def get_user_name(self, obj):
        name = (obj.user.get_full_name() or '').strip()
        return name or obj.user.username

    def get_documents(self, obj):
        return [
            {
                'id': doc.id,
                'document_type': doc.document_type,
                'document_type_display': doc.get_document_type_display(),
                'file': doc.file.url,
                'uploaded_at': doc.uploaded_at,
            }
            for doc in obj.documents.all()
        ]  
