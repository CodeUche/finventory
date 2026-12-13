"""
The public shop under the restricted database role.

Production's API connects as ``audity_app`` (not a superuser, no BYPASSRLS, owns
no tables), so every tenant table filters rows by ``app.current_org_id``. A public
shop request carries no tenant, so the slug has to pick one. These tests run the
public endpoints as that restricted role, with NO tenant set, which is the real
production state at the moment the request arrives.

PostgreSQL only: SQLite has no row-level security, so there is nothing to prove.

    DB_HOST=localhost DB_PORT=5549 pytest -c pytest_postgres.ini apps/storefront/test_public_under_rls.py
"""

import unittest
import uuid
from decimal import Decimal

from django.db import connection
from django.test import TestCase, tag
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.authentication.models import User
from apps.core.middleware import SENTINEL, _set_org
from apps.core.rls_testing import as_app_role, assert_rls_is_really_on, rls_available
from apps.inventory.models import Product, Warehouse
from apps.inventory.services import InventoryService
from apps.storefront.models import Storefront, StorefrontOrder, StorefrontOrderItem
from apps.subscriptions.models import Plan
from apps.subscriptions.services import SubscriptionService
from apps.tenancy.services import OrganisationService

GENERIC_404 = {"error": "This shop is not available."}


def _shop(tag_, slug, price, published=True):
    """One synthetic merchant: org, owner, warehouse, a stocked product, a shop."""
    user = User.objects.create_user(
        email=f"{tag_}_{uuid.uuid4().hex[:6]}@example.com", password="TestPass123!",
        first_name="Shop", last_name=tag_, is_verified=True,
    )
    org = OrganisationService.create_organisation(
        name=f"Shop {tag_}", owner=user, extra={"currency": "NGN", "country": "NG"},
    )
    SubscriptionService.upgrade_plan(org, Plan.objects.get(slug="business"))
    org.refresh_from_db()
    wh = Warehouse.objects.create(organisation=org, name="Main", is_default=True)
    product = Product.objects.create(
        organisation=org, sku=f"SKU-{tag_}", name=f"{tag_} item",
        cost_price=Decimal("100"), selling_price=Decimal(price), is_published=True, is_taxable=False,
    )
    InventoryService.record_movement(
        organisation=org, product=product, warehouse=wh, quantity=Decimal("50"),
        movement_type="opening", unit_cost=Decimal("100"), reference="seed", created_by=user,
    )
    shop = Storefront.objects.create(
        organisation=org, slug=slug, is_published=published, headline=f"{tag_} headline",
    )
    return org, product, shop


@unittest.skipUnless(rls_available(), "PostgreSQL required: SQLite has no row-level security")
@tag("rls")
class PublicShopUnderRestrictedRole(TestCase):
    def setUp(self):
        self.org_a, self.prod_a, self.shop_a = _shop("alpha", "alpha-shop", "1000")
        self.org_b, self.prod_b, self.shop_b = _shop("bravo", "bravo-shop", "2000")
        self.draft_org, _, self.draft = _shop("draft", "draft-shop", "300", published=False)
        # A pre-existing order for each, so tracking has something to find.
        self.order_a = self._order(self.org_a, self.shop_a, self.prod_a, "AAAAAAAA")
        self.order_b = self._order(self.org_b, self.shop_b, self.prod_b, "BBBBBBBB")
        _set_org(SENTINEL)
        self.public = APIClient()

    def tearDown(self):
        _set_org(SENTINEL)

    @staticmethod
    def _order(org, shop, product, ref):
        order = StorefrontOrder.objects.create(
            organisation=org, storefront=shop, reference=ref,
            customer_name="Seed Buyer", customer_phone="08030000000",
            subtotal=Decimal("1000"), total=Decimal("1000"),
        )
        StorefrontOrderItem.objects.create(
            organisation=org, order=order, product=product, product_name=product.name,
            quantity=Decimal("1"), unit_price=Decimal("1000"), line_total=Decimal("1000"),
        )
        return order

    def _payload(self, product, **extra):
        body = {
            "customer_name": "Ada Buyer", "customer_phone": "08031112222",
            "fulfilment": "pickup", "items": [{"product": str(product.id), "quantity": "2"}],
        }
        body.update(extra)
        return body

    def test_the_restricted_role_really_is_restricted(self):
        """Guards against passing vacuously (owner / superuser sees every row)."""
        with as_app_role():
            assert_rls_is_really_on(self, "storefront_storefront")
            _set_org(SENTINEL)
            self.assertEqual(Storefront.objects.count(), 0)

    # ── the public endpoints, no tenant set ─────────────────────────────────
    def test_shop_page(self):
        with as_app_role():
            res = self.public.get("/api/v1/shop/alpha-shop/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["headline"], "alpha headline")

    def test_products_are_only_this_shops(self):
        with as_app_role():
            res = self.public.get("/api/v1/shop/alpha-shop/products/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual([p["name"] for p in res.data["results"]], ["alpha item"])

    def test_quote(self):
        with as_app_role():
            res = self.public.post("/api/v1/shop/alpha-shop/quote/", self._payload(self.prod_a), format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(Decimal(res.data["subtotal"]), Decimal("2000.00"))

    def test_place_order_is_saved_for_the_right_tenant(self):
        with as_app_role():
            res = self.public.post("/api/v1/shop/alpha-shop/orders/", self._payload(self.prod_a), format="json")
        self.assertEqual(res.status_code, 201, res.data)
        _set_org(SENTINEL)
        order = StorefrontOrder.objects.get(reference=res.data["reference"])  # owner connection
        self.assertEqual(order.organisation_id, self.org_a.id)
        self.assertEqual(order.storefront_id, self.shop_a.id)
        self.assertEqual(order.total, Decimal("2000.00"))
        self.assertEqual(order.items.count(), 1)

    def test_order_tracking(self):
        with as_app_role():
            res = self.public.get("/api/v1/shop/alpha-shop/orders/AAAAAAAA/")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["reference"], "AAAAAAAA")

    # ── isolation ───────────────────────────────────────────────────────────
    def test_a_slug_never_reaches_another_tenants_order(self):
        with as_app_role():
            res = self.public.get("/api/v1/shop/alpha-shop/orders/BBBBBBBB/")
        self.assertEqual(res.status_code, 404)

    def test_a_slug_never_buys_another_tenants_product(self):
        with as_app_role():
            res = self.public.post("/api/v1/shop/alpha-shop/orders/", self._payload(self.prod_b), format="json")
        self.assertEqual(res.status_code, 422, res.data)
        _set_org(SENTINEL)
        self.assertFalse(StorefrontOrder.objects.filter(customer_phone="08031112222").exists())

    def test_a_tenant_header_cannot_redirect_a_public_request(self):
        """A caller naming org B in the header still only gets the shop the slug names."""
        with as_app_role():
            res = self.public.get("/api/v1/shop/alpha-shop/products/", HTTP_X_ORGANISATION_ID=str(self.org_b.id))
            res_b = self.public.get(f"/api/v1/shop/alpha-shop/?org={self.org_b.id}")
        self.assertEqual([p["name"] for p in res.data["results"]], ["alpha item"])
        self.assertEqual(res_b.data["headline"], "alpha headline")

    def test_each_request_starts_untenanted_again(self):
        with as_app_role():
            self.public.get("/api/v1/shop/alpha-shop/")
            with connection.cursor() as cur:
                cur.execute("SELECT current_setting('app.current_org_id', TRUE)")
                self.assertEqual(cur.fetchone()[0], SENTINEL)

    def test_unpublished_and_unknown_slugs_look_identical(self):
        with as_app_role():
            hidden = self.public.get("/api/v1/shop/draft-shop/")
            missing = self.public.get("/api/v1/shop/no-such-shop/")
            hidden_p = self.public.get("/api/v1/shop/draft-shop/products/")
            missing_p = self.public.get("/api/v1/shop/no-such-shop/products/")
            hidden_o = self.public.post("/api/v1/shop/draft-shop/orders/", self._payload(self.prod_a), format="json")
            missing_o = self.public.post("/api/v1/shop/no-such-shop/orders/", self._payload(self.prod_a), format="json")
        for a, b in ((hidden, missing), (hidden_p, missing_p), (hidden_o, missing_o)):
            self.assertEqual(a.status_code, 404)
            self.assertEqual(b.status_code, 404)
            self.assertEqual(a.data, GENERIC_404)
            self.assertEqual(a.content, b.content)

    def test_slug_is_case_insensitive_like_before(self):
        with as_app_role():
            res = self.public.get("/api/v1/shop/ALPHA-Shop/")
        self.assertEqual(res.status_code, 200)

    def test_the_lookup_function_reveals_only_a_published_orgs_id(self):
        """The one door the app role has through the policy: slug in, org id out, nothing else."""
        with as_app_role(), connection.cursor() as cur:
            _set_org(SENTINEL)
            cur.execute("SELECT public.storefront_published_org_id(%s)", ["alpha-shop"])
            self.assertEqual(str(cur.fetchone()[0]), str(self.org_a.id))
            for slug in ("draft-shop", "no-such-shop", "", None):
                cur.execute("SELECT public.storefront_published_org_id(%s)", [slug])
                self.assertIsNone(cur.fetchone()[0], slug)
            # and it still does not open the table itself
            cur.execute("SELECT count(*) FROM storefront_storefront")
            self.assertEqual(cur.fetchone()[0], 0)


@unittest.skipUnless(rls_available(), "PostgreSQL required: SQLite has no row-level security")
@tag("rls")
class MerchantSlugClashUnderRestrictedRole(TestCase):
    """Shop addresses are unique across ALL merchants, but a merchant's connection can only see
    its own rows, so a "is this slug free?" query always said yes and the save then crashed."""

    def setUp(self):
        self.org_a, _, self.shop_a = _shop("alpha", "shop-bravo", "1000")  # holds B's natural slug
        self.org_b, _, self.shop_b = _shop("bravo", "bravo-own", "2000")
        _set_org(SENTINEL)

    def tearDown(self):
        _set_org(SENTINEL)

    def _client(self, org):
        client = APIClient()
        client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {RefreshToken.for_user(org.owner).access_token}",
            HTTP_X_ORGANISATION_ID=str(org.id),
        )
        return client

    def test_first_visit_picks_a_free_address_when_another_merchant_has_the_obvious_one(self):
        self.shop_b.delete()
        client = self._client(self.org_b)
        with as_app_role():
            res = client.get("/api/v1/storefront/settings/mine/")
        self.assertEqual(res.status_code, 200, getattr(res, "data", None))
        self.assertNotEqual(res.data["slug"], "shop-bravo")
        self.assertTrue(res.data["slug"].startswith("shop-bravo-"), res.data["slug"])

    def test_renaming_to_another_merchants_address_is_a_clear_400(self):
        client = self._client(self.org_b)
        with as_app_role():
            res = client.patch(
                f"/api/v1/storefront/settings/{self.shop_b.id}/", {"slug": "shop-bravo"}, format="json",
            )
        self.assertEqual(res.status_code, 400, getattr(res, "data", None))
        self.assertIn("slug", str(res.data))
        _set_org(SENTINEL)
        self.shop_b.refresh_from_db()
        self.assertEqual(self.shop_b.slug, "bravo-own")

    def test_creating_with_another_merchants_address_is_a_clear_400(self):
        self.shop_b.delete()
        client = self._client(self.org_b)
        with as_app_role():
            res = client.post("/api/v1/storefront/settings/", {"slug": "shop-bravo"}, format="json")
        self.assertEqual(res.status_code, 400, getattr(res, "data", None))
        self.assertIn("slug", str(res.data))
