"""
The KYC reviewer role.

A reviewer is a staff member in the "KYC reviewer" group. Reviewers can see and
decide provider KYC, seller KYC and buyer checks (eligibility and instalment
orders), and nothing else: they are not given Django staff status, so they have
no access to payments, user accounts, settings or the admin site. Full admins
(is_staff) can do everything a reviewer can.

Add or remove a reviewer with: python manage.py kyc_reviewer add|remove <email>
"""
from rest_framework.permissions import BasePermission

REVIEWER_GROUP = 'KYC reviewer'


def is_kyc_reviewer(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    if user.is_staff or user.is_superuser:
        return True
    return user.groups.filter(name=REVIEWER_GROUP).exists()


class IsKycReviewer(BasePermission):
    message = 'Only identity reviewers can do this.'

    def has_permission(self, request, view):
        return is_kyc_reviewer(request.user)
