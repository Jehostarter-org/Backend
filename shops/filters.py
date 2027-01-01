from django.db.models import Case, IntegerField, Value, When
from django.utils import timezone
from rest_framework.filters import OrderingFilter


def boosted_first(queryset, *ordering):
    """Live boosts always come first; the chosen sort (price, date...) applies within each group."""
    rank = Case(
        When(is_boosted=True, boost_expires_at__gt=timezone.now(), then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    )
    return queryset.annotate(_boost_rank=rank).order_by('-_boost_rank', *ordering, '-created_at')


class BoostedFirstOrderingFilter(OrderingFilter):
    """Like OrderingFilter, but a boosted listing stays above unboosted ones in every sort."""

    def filter_queryset(self, request, queryset, view):
        chosen = list(self.get_ordering(request, queryset, view) or [])
        return boosted_first(queryset, *chosen)
