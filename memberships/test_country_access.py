"""Plan country rules: Regular sees its own country; Gold adds the destination country."""
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from memberships.access import allowed_countries, can_access_country
from memberships.models import UserMembership
from services.models import Property, ServiceProviderProfile, ServiceRequest
from shops.models import Shop, ShopListing

User = get_user_model()


def make_user(username, current="NG", destination="AU", gold=False, gold_expired=False):
    user = User.objects.create_user(
        username=username, email=f"{username}@example.test", password="pass",
        current_country=current, destination_country=destination,
    )
    if gold or gold_expired:
        ends = timezone.now() + (timedelta(days=-1) if gold_expired else timedelta(days=20))
        UserMembership.objects.create(
            user=user, plan="gold", country_code=current, expires_at=ends,
            payment_reference=f"ref-{username}", amount_paid=Decimal("25.00"),
        )
    return user


class AllowedCountriesTest(TestCase):
    def test_regular_user_gets_only_current_country(self):
        self.assertEqual(allowed_countries(make_user("reg")), {"NG"})

    def test_gold_user_gets_current_and_destination(self):
        self.assertEqual(allowed_countries(make_user("gold", gold=True)), {"NG", "AU"})

    def test_expired_gold_counts_as_regular(self):
        self.assertEqual(allowed_countries(make_user("old", gold_expired=True)), {"NG"})

    def test_gold_without_destination_gets_current_only(self):
        self.assertEqual(allowed_countries(make_user("nodest", destination="", gold=True)), {"NG"})

    def test_gold_never_gets_a_third_country(self):
        self.assertFalse(can_access_country(make_user("gold3", gold=True), "GB"))

    def test_lowercase_codes_match(self):
        self.assertTrue(can_access_country(make_user("lower", current="ng"), "Ng"))

    def test_no_current_country_is_not_restricted(self):
        self.assertIsNone(allowed_countries(make_user("nowhere", current="")))


class CountryAccessApiTest(TestCase):
    """Browsing and booking across shops and services follow the same rule."""

    @classmethod
    def setUpTestData(cls):
        cls.regular = make_user("regular")
        cls.gold = make_user("goldie", gold=True)
        seller_ng = make_user("seller_ng", destination="")
        seller_au = make_user("seller_au", current="AU", destination="")
        seller_gb = make_user("seller_gb", current="GB", destination="")
        cls.listing = {}
        for code, owner in (("NG", seller_ng), ("AU", seller_au), ("GB", seller_gb)):
            shop = Shop.objects.create(owner=owner, name=f"{code} shop", country_code=code,
                                       currency="USD", is_active=True)
            cls.listing[code] = ShopListing.objects.create(
                shop=shop, title=f"{code} item", description="x", price=Decimal("10.00"))
            Property.objects.create(
                owner=owner, property_title=f"{code} flat", property_type="apartment",
                rental_type="short_term", description="x", address="1 Road", city="City",
                state="State", price_amount=Decimal("100.00"), country=code,
                is_published=True, status="published",
            )
            ServiceProviderProfile.objects.create(
                user=owner, service_type="chaperone", country_code=code, city="City",
                is_active=True, approval_status="approved", is_immigration_officer=True,
            )

    def client_for(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def countries_in(self, rows, key):
        return {row[key] for row in rows}

    def results(self, response):
        data = response.json()
        return data["results"] if isinstance(data, dict) and "results" in data else data

    # ── Shops and listings ──────────────────────────────────────────────────
    def test_listings_follow_plan(self):
        for user, expected in ((self.regular, {"NG item"}), (self.gold, {"NG item", "AU item"})):
            rows = self.results(self.client_for(user).get("/api/shops/listings/"))
            self.assertEqual({r["title"] for r in rows}, expected, user.username)

    def test_country_param_cannot_reach_other_countries(self):
        rows = self.results(self.client_for(self.regular).get("/api/shops/listings/?country=AU"))
        self.assertEqual(rows, [])
        rows = self.results(self.client_for(self.gold).get("/api/shops/listings/?country=GB"))
        self.assertEqual(rows, [])
        rows = self.results(self.client_for(self.gold).get("/api/shops/listings/?country=AU"))
        self.assertEqual({r["title"] for r in rows}, {"AU item"})

    def test_listing_detail_in_destination_needs_gold(self):
        url = f"/api/shops/listings/{self.listing['AU'].pk}/"
        response = self.client_for(self.regular).get(url)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "gold_required")
        self.assertEqual(self.client_for(self.gold).get(url).status_code, 200)

    def test_listing_in_unrelated_country_is_never_available(self):
        response = self.client_for(self.gold).get(f"/api/shops/listings/{self.listing['GB'].pk}/")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "country_not_available")

    def test_ordering_from_destination_needs_gold(self):
        body = {"listing_id": self.listing["AU"].pk, "payment_type": "full"}
        response = self.client_for(self.regular).post("/api/shops/orders/", body, format="json")
        self.assertEqual(response.status_code, 403)
        # Gold passes the country rule (the seller's payout setup is checked next).
        response = self.client_for(self.gold).post("/api/shops/orders/", body, format="json")
        self.assertNotEqual(response.status_code, 403)

    # ── Services ────────────────────────────────────────────────────────────
    def test_property_search_follows_plan(self):
        for user, expected in ((self.regular, {"NG flat"}), (self.gold, {"NG flat", "AU flat"})):
            rows = self.client_for(user).post("/api/services/properties/search/", {}, format="json").json()["results"]
            self.assertEqual({r["property_title"] for r in rows}, expected, user.username)

    def test_chaperones_and_officers_follow_plan(self):
        for path in ("/api/services/chaperones/available/", "/api/services/immigration-officers/"):
            for user, expected in ((self.regular, {"NG"}), (self.gold, {"NG", "AU"})):
                rows = self.results(self.client_for(user).get(path))
                self.assertEqual(self.countries_in(rows, "country_code"), expected, (path, user.username))

    def book(self, user, country):
        return self.client_for(user).post("/api/services/", {
            "service_type": "home_inspection", "description": "Check the flat",
            "country_code": country,
        }, format="json")

    def test_booking_in_destination_needs_gold(self):
        response = self.book(self.regular, "AU")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "gold_required")
        self.assertEqual(ServiceRequest.objects.filter(requester=self.regular).count(), 0)
        self.assertEqual(self.book(self.gold, "AU").status_code, 201)

    def test_booking_at_home_is_always_allowed(self):
        self.assertEqual(self.book(self.regular, "NG").status_code, 201)

    def test_booking_cannot_be_moved_to_another_country(self):
        sr_id = self.book(self.regular, "NG").json()["id"]
        response = self.client_for(self.regular).patch(
            f"/api/services/{sr_id}/", {"country_code": "AU"}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(ServiceRequest.objects.get(pk=sr_id).country_code, "NG")

    def test_paying_after_gold_expires_is_refused(self):
        user = make_user("lapsed", gold=True)
        sr_id = self.book(user, "AU").json()["id"]
        user.memberships.update(expires_at=timezone.now() - timedelta(minutes=1))
        response = self.client_for(user).post(f"/api/services/{sr_id}/authorize-hold/", {}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()["code"], "gold_required")
