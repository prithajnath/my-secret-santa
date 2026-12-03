from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from flask_jwt_extended import create_access_token

from api import wishlists as wl
from lib import ratelimit, safe_http, unfurl
from models import (
    Group,
    GroupsAndUsersAssociation,
    Pair,
    User,
    Wishlist,
    WishlistItem,
    WishlistReport,
    all_latest_pairs_view,
)

PREVIEW = {
    "title": "Cozy Socks",
    "image_url": "https://shop.example/socks.jpg",
    "price_cents": 1999,
    "currency": "USD",
    "site_name": "Shop",
    "favicon_url": "https://shop.example/favicon.ico",
    "description": "Warm",
    "final_url": "https://shop.example/socks",
    "unfurl_status": "ok",
}


@pytest.fixture
def client(database, monkeypatch):
    from app import app

    app.config["SECRET_KEY"] = app.config.get("SECRET_KEY") or "test-secret"
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    monkeypatch.delenv("ENV", raising=False)
    # No network and no Redis in tests: canned previews, in-memory counters and cache
    fetched = []

    def fake_unfurl(url):
        if "169.254" in url:
            raise safe_http.BlockedAddress("That address isn't allowed")
        fetched.append(url)
        return {**PREVIEW, "final_url": url}

    monkeypatch.setattr(unfurl, "unfurl", fake_unfurl)
    counters, cache = {}, {}

    def fake_hit(bucket, key, limit, window):
        counters[(bucket, key)] = counters.get((bucket, key), 0) + 1
        return window if counters[(bucket, key)] > limit else None

    monkeypatch.setattr(ratelimit, "hit", fake_hit)
    monkeypatch.setattr(ratelimit, "cache_get", lambda key: cache.get(key))
    monkeypatch.setattr(ratelimit, "cache_set", lambda key, value, ttl: cache.__setitem__(key, value))
    test_client = app.test_client()
    test_client.fetched = fetched
    return test_client


def make_user(database, username):
    user = User(username=username, email=f"{username}@santa.io", password="password123")
    database.session.add(user)
    database.session.commit()
    return user


def bearer(user):
    return {"Authorization": f"Bearer {create_access_token(identity=str(user.id))}"}


def token_header(token):
    return {"X-Wishlist-Token": token}


@pytest.fixture
def alice(database):
    return make_user(database, "alice")


@pytest.fixture
def bob(database):
    return make_user(database, "bob")


def create_anon(client, title="Birthday"):
    response = client.post("/api/wishlists", json={"title": title, "turnstile_token": "x"})
    assert response.status_code == 201, response.get_json()
    data = response.get_json()["data"]
    return data["slug"], data["edit_token"]


def add_item(client, slug, headers, **body):
    return client.post(
        f"/api/wishlists/{slug}/items",
        json={"url": "https://shop.example/socks", **body},
        headers=headers,
    )


# --- Creating and viewing -------------------------------------------------------------


def test_anonymous_create_returns_token_and_stores_only_its_hash(client):
    slug, token = create_anon(client)

    wishlist = Wishlist.query.filter_by(slug=slug).one()
    assert len(slug) == 12 and slug.isalnum()
    assert token and wishlist.edit_token_hash == wl.hash_token(token)
    assert token not in (wishlist.edit_token_hash, wishlist.created_ip_hash)
    assert wishlist.owner_user_id is None
    assert wishlist.expires_at is not None


def test_signed_in_create_has_no_token_or_expiry(client, alice):
    response = client.post("/api/wishlists", json={"title": "Mine"}, headers=bearer(alice))

    data = response.get_json()["data"]
    assert response.status_code == 201
    assert data["edit_token"] is None
    assert data["wishlist"]["expires_at"] is None
    assert data["wishlist"]["owner"]["username"] == "alice"


def test_turnstile_required_in_production(client, monkeypatch):
    monkeypatch.setenv("ENV", "production")

    response = client.post("/api/wishlists", json={"title": "x"})

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "captcha_failed"


def test_create_rate_limit(client):
    for _ in range(5):
        create_anon(client)
    response = client.post("/api/wishlists", json={"turnstile_token": "x"})

    assert response.status_code == 429
    assert response.get_json()["error"]["code"] == "rate_limited"
    assert response.headers["Retry-After"]


def test_user_list_limit(client, alice, monkeypatch):
    monkeypatch.setattr(ratelimit, "hit", lambda *args: None)
    for i in range(wl.USER_MAX_LISTS):
        client.post("/api/wishlists", json={"title": f"L{i}"}, headers=bearer(alice))

    response = client.post("/api/wishlists", json={"title": "one more"}, headers=bearer(alice))

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "list_limit"


def test_public_view_and_private(client, alice):
    slug, token = create_anon(client)
    add_item(client, slug, token_header(token))

    public = client.get(f"/api/wishlists/{slug}").get_json()["data"]
    assert public["title"] == "Birthday"
    assert public["items"][0]["title"] == "Cozy Socks"
    assert "source_image_url" not in public["items"][0]
    assert public["items"][0]["image_url"].split("?")[0].endswith("/api/img")

    client.patch(f"/api/wishlists/{slug}", json={"visibility": "private"}, headers=token_header(token))
    assert client.get(f"/api/wishlists/{slug}").status_code == 404
    assert client.get(f"/api/wishlists/{slug}", headers=token_header(token)).status_code == 200


def test_manage_needs_the_token(client):
    slug, token = create_anon(client)

    assert client.get(f"/api/wishlists/{slug}/manage").status_code == 404
    assert client.get(f"/api/wishlists/{slug}/manage", headers=token_header("wrong")).status_code == 404
    data = client.get(f"/api/wishlists/{slug}/manage", headers=token_header(token)).get_json()["data"]
    assert data["is_anonymous"] and data["status"] == "active" and data["max_items"] == 10


def test_other_user_cannot_manage(client, alice, bob):
    slug = client.post("/api/wishlists", json={}, headers=bearer(alice)).get_json()["data"]["slug"]

    assert client.get(f"/api/wishlists/{slug}/manage", headers=bearer(bob)).status_code == 404
    assert client.delete(f"/api/wishlists/{slug}", headers=bearer(bob)).status_code == 404
    assert client.get(f"/api/wishlists/{slug}/manage", headers=bearer(alice)).status_code == 200


@pytest.mark.parametrize("body", [{}, {"title": ""}, {"title": "x" * 81}, {"visibility": "public"}, {"visibility": "profile"}])
def test_update_rejects_bad_body(client, body):
    slug, token = create_anon(client)

    assert client.patch(f"/api/wishlists/{slug}", json=body, headers=token_header(token)).status_code == 400


def test_delete_hides_list(client):
    slug, token = create_anon(client)

    assert client.delete(f"/api/wishlists/{slug}", headers=token_header(token)).status_code == 200
    assert client.get(f"/api/wishlists/{slug}").status_code == 404
    assert client.get(f"/api/wishlists/{slug}/manage", headers=token_header(token)).status_code == 404


# --- Expiry ---------------------------------------------------------------------------


def expire(database, slug, ago):
    wishlist = Wishlist.query.filter_by(slug=slug).one()
    wishlist.expires_at = wl.utcnow() - ago
    database.session.commit()


def test_edit_restarts_the_clock(database, client):
    slug, token = create_anon(client)
    wishlist = Wishlist.query.filter_by(slug=slug).one()
    wishlist.expires_at = wl.utcnow() + timedelta(days=1)
    database.session.commit()

    add_item(client, slug, token_header(token))

    database.session.refresh(wishlist)
    assert wishlist.expires_at > wl.utcnow() + timedelta(days=29)


def test_expired_list_is_hidden_but_manageable_and_claimable(database, client, alice):
    slug, token = create_anon(client)
    expire(database, slug, timedelta(days=1))

    assert client.get(f"/api/wishlists/{slug}").status_code == 404
    manage = client.get(f"/api/wishlists/{slug}/manage", headers=token_header(token)).get_json()["data"]
    assert manage["status"] == "expired" and manage["claimable_until"]
    response = add_item(client, slug, token_header(token))
    assert response.status_code == 410
    assert response.get_json()["error"]["code"] == "list_expired"

    claimed = client.post(
        f"/api/wishlists/{slug}/claim", headers={**bearer(alice), **token_header(token)}
    )
    assert claimed.status_code == 200
    assert client.get(f"/api/wishlists/{slug}").status_code == 200


def test_list_past_grace_period_is_gone(database, client, alice):
    slug, token = create_anon(client)
    expire(database, slug, wl.GRACE_PERIOD + timedelta(minutes=1))

    assert client.get(f"/api/wishlists/{slug}/manage", headers=token_header(token)).status_code == 404
    assert (
        client.post(f"/api/wishlists/{slug}/claim", headers={**bearer(alice), **token_header(token)}).status_code
        == 404
    )


def test_purge(database, client, alice):
    keep, _ = create_anon(client, "keep")
    in_grace, _ = create_anon(client, "grace")
    gone, _ = create_anon(client, "gone")
    deleted, token = create_anon(client, "deleted")
    expire(database, in_grace, timedelta(days=3))
    expire(database, gone, timedelta(days=8))
    client.delete(f"/api/wishlists/{deleted}", headers=token_header(token))
    Wishlist.query.filter_by(slug=deleted).one().deleted_at = wl.utcnow() - timedelta(days=8)
    database.session.commit()

    assert wl.purge_stale_wishlists() == 2
    assert {w.slug for w in Wishlist.query.all()} == {keep, in_grace}


# --- Claiming -------------------------------------------------------------------------


def test_claim_keeps_slug_and_lifts_limits(client, alice):
    slug, token = create_anon(client)
    add_item(client, slug, token_header(token))

    response = client.post(f"/api/wishlists/{slug}/claim", headers={**bearer(alice), **token_header(token)})

    data = response.get_json()["data"]
    assert response.status_code == 200
    assert data["slug"] == slug and data["owner"]["username"] == "alice"
    assert data["expires_at"] is None and data["max_items"] == 50 and not data["is_anonymous"]
    assert len(data["items"]) == 1
    wishlist = Wishlist.query.filter_by(slug=slug).one()
    assert wishlist.edit_token_hash is None
    # The old token no longer works
    assert client.get(f"/api/wishlists/{slug}/manage", headers=token_header(token)).status_code == 404


def test_claim_needs_both_credentials(client, alice, bob):
    slug, token = create_anon(client)

    assert client.post(f"/api/wishlists/{slug}/claim", headers=token_header(token)).status_code == 401
    response = client.post(f"/api/wishlists/{slug}/claim", headers={**bearer(alice), **token_header("nope")})
    assert response.status_code == 403
    client.post(f"/api/wishlists/{slug}/claim", headers={**bearer(alice), **token_header(token)})
    response = client.post(f"/api/wishlists/{slug}/claim", headers={**bearer(bob), **token_header(token)})
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "already_claimed"


# --- Items ----------------------------------------------------------------------------


def test_add_item_uses_preview_and_overrides(client):
    slug, token = create_anon(client)

    response = add_item(
        client,
        slug,
        token_header(token),
        url="https://shop.example/socks?utm_source=ig&size=m#top",
        note="  size M\nplease ",
        price_cents=2500,
    )

    item = response.get_json()["data"]
    assert response.status_code == 201
    assert item["url"] == "https://shop.example/socks?size=m"
    assert item["title"] == "Cozy Socks"
    assert item["note"] == "size M\nplease"
    assert (item["price_cents"], item["currency"]) == (2500, "USD")
    assert item["source_image_url"] == "https://shop.example/socks.jpg"
    assert item["unfurl_status"] == "ok"


def test_add_item_with_price_cleared(client):
    slug, token = create_anon(client)

    item = add_item(client, slug, token_header(token), price_cents=None).get_json()["data"]

    assert item["price_cents"] is None and item["currency"] is None


def test_add_item_rejects_private_address(client):
    slug, token = create_anon(client)

    response = add_item(client, slug, token_header(token), url="http://169.254.169.254/latest")

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "url_not_allowed"


@pytest.mark.parametrize(
    "body",
    [
        {"url": None},
        {"url": "ftp://x.example/a"},
        {"title": "x" * 121},
        {"note": "x" * 501},
        {"price_cents": -1},
        {"price_cents": "10"},
        {"currency": "dollars"},
    ],
)
def test_add_item_validation(client, body):
    slug, token = create_anon(client)

    assert add_item(client, slug, token_header(token), **body).status_code == 400


def test_duplicate_item(client):
    slug, token = create_anon(client)
    add_item(client, slug, token_header(token))

    response = add_item(client, slug, token_header(token), url="http://www.shop.example/socks/?utm_medium=x")

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "duplicate_item"


def test_anonymous_item_limit_then_claim_lifts_it(client, alice, monkeypatch):
    monkeypatch.setattr(ratelimit, "hit", lambda *args: None)
    slug, token = create_anon(client)
    for i in range(wl.ANON_MAX_ITEMS):
        assert add_item(client, slug, token_header(token), url=f"https://shop.example/{i}").status_code == 201

    response = add_item(client, slug, token_header(token), url="https://shop.example/extra")
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "anon_item_limit"

    headers = {**bearer(alice), **token_header(token)}
    client.post(f"/api/wishlists/{slug}/claim", headers=headers)
    assert add_item(client, slug, bearer(alice), url="https://shop.example/extra").status_code == 201


def test_user_item_limit(database, client, alice, monkeypatch):
    monkeypatch.setattr(ratelimit, "hit", lambda *args: None)
    slug = client.post("/api/wishlists", json={}, headers=bearer(alice)).get_json()["data"]["slug"]
    wishlist = Wishlist.query.filter_by(slug=slug).one()
    for i in range(wl.USER_MAX_ITEMS):
        database.session.add(
            WishlistItem(wishlist_id=wishlist.id, url=f"https://x/{i}", normalized_url=f"https://x/{i}", title="t", position=i)
        )
    database.session.commit()

    response = add_item(client, slug, bearer(alice))

    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "item_limit"


def test_unfurl_failure_never_blocks_adding(client, monkeypatch):
    monkeypatch.setattr(
        unfurl, "unfurl", lambda url: unfurl.empty_preview(url, unfurl.UNFURL_BLOCKED)
    )
    slug, token = create_anon(client)

    response = add_item(client, slug, token_header(token), url="https://www.amazon.com/Sony-WH-1000XM5-Headphones/dp/B09XS7JWHH")

    item = response.get_json()["data"]
    assert response.status_code == 201
    assert item["unfurl_status"] == "blocked"
    assert item["title"] == "Sony WH 1000XM5 Headphones"


def test_edit_and_delete_item(client):
    slug, token = create_anon(client)
    item_id = add_item(client, slug, token_header(token)).get_json()["data"]["id"]

    response = client.patch(
        f"/api/wishlists/{slug}/items/{item_id}",
        json={"title": "Wool socks", "note": None, "image_url": None, "price_cents": 1000, "currency": "EUR"},
        headers=token_header(token),
    )
    item = response.get_json()["data"]
    assert response.status_code == 200
    assert (item["title"], item["image_url"], item["price_cents"], item["currency"]) == ("Wool socks", None, 1000, "EUR")

    cleared = client.patch(
        f"/api/wishlists/{slug}/items/{item_id}", json={"price_cents": None}, headers=token_header(token)
    ).get_json()["data"]
    assert cleared["price_cents"] is None and cleared["currency"] is None

    assert client.delete(f"/api/wishlists/{slug}/items/{item_id}", headers=token_header(token)).status_code == 200
    assert WishlistItem.query.count() == 0


def test_item_of_another_list_is_not_found(client):
    slug_a, token_a = create_anon(client)
    slug_b, token_b = create_anon(client)
    item_id = add_item(client, slug_a, token_header(token_a)).get_json()["data"]["id"]

    response = client.delete(f"/api/wishlists/{slug_b}/items/{item_id}", headers=token_header(token_b))

    assert response.status_code == 404
    assert WishlistItem.query.count() == 1


def test_reorder(client):
    slug, token = create_anon(client)
    ids = [
        add_item(client, slug, token_header(token), url=f"https://shop.example/{i}").get_json()["data"]["id"]
        for i in range(3)
    ]

    response = client.put(
        f"/api/wishlists/{slug}/items/order", json={"ids": ids[::-1]}, headers=token_header(token)
    )

    assert [i["id"] for i in response.get_json()["data"]["items"]] == ids[::-1]
    for bad in (ids[:2], ids + ids[:1], [*ids[:2], 999], "nope"):
        assert (
            client.put(f"/api/wishlists/{slug}/items/order", json={"ids": bad}, headers=token_header(token)).status_code
            == 400
        )


def test_item_write_rate_limit(client):
    slug, token = create_anon(client)
    item_id = add_item(client, slug, token_header(token)).get_json()["data"]["id"]
    limit, _ = wl.ITEM_WRITE_LIMIT
    for _ in range(limit - 1):
        client.patch(f"/api/wishlists/{slug}/items/{item_id}", json={"title": "t"}, headers=token_header(token))

    response = client.patch(f"/api/wishlists/{slug}/items/{item_id}", json={"title": "t"}, headers=token_header(token))

    assert response.status_code == 429


# --- Unfurl and image proxy -----------------------------------------------------------


def test_unfurl_endpoint_caches(client):
    first = client.post("/api/unfurl", json={"url": "https://shop.example/socks?utm_source=x"})
    second = client.post("/api/unfurl", json={"url": "https://www.shop.example/socks/"})

    assert first.status_code == second.status_code == 200
    data = first.get_json()["data"]
    assert data["title"] == "Cozy Socks"
    assert data["source_image_url"] == "https://shop.example/socks.jpg"
    assert "/api/img?u=" in data["image_url"]
    assert len(client.fetched) == 1


def test_unfurl_endpoint_rejects(client):
    assert client.post("/api/unfurl", json={"url": "file:///etc/passwd"}).status_code == 400
    response = client.post("/api/unfurl", json={"url": "http://169.254.169.254/"})
    assert response.get_json()["error"]["code"] == "url_not_allowed"


def test_unfurl_rate_limit_counts_only_fetches(client):
    limit, _ = wl.UNFURL_LIMIT
    for i in range(limit):
        assert client.post("/api/unfurl", json={"url": f"https://shop.example/{i}"}).status_code == 200
    assert client.post("/api/unfurl", json={"url": "https://shop.example/0"}).status_code == 200

    assert client.post("/api/unfurl", json={"url": "https://shop.example/new"}).status_code == 429


def test_image_proxy_needs_valid_signature(client, monkeypatch):
    from app import app

    url = "https://shop.example/socks.jpg"
    with app.test_request_context():
        signature = wl.image_signature(url)
    monkeypatch.setattr(
        safe_http,
        "fetch",
        lambda *a, **k: safe_http.FetchResult(url, 200, "image/jpeg", None, b"\xff\xd8jpeg", False),
    )

    assert client.get("/api/img", query_string={"u": url, "s": "forged"}).status_code == 404
    response = client.get("/api/img", query_string={"u": url, "s": signature})
    assert response.status_code == 200
    assert response.data == b"\xff\xd8jpeg"
    assert response.headers["Content-Type"] == "image/jpeg"
    assert "public" in response.headers["Cache-Control"]
    assert response.headers["X-Content-Type-Options"] == "nosniff"


def test_image_proxy_refuses_svg(client, monkeypatch):
    from app import app

    url = "https://shop.example/x.svg"
    with app.test_request_context():
        signature = wl.image_signature(url)
    monkeypatch.setattr(
        safe_http,
        "fetch",
        lambda *a, **k: safe_http.FetchResult(url, 200, "image/svg+xml", None, b"<svg/>", False),
    )

    assert client.get("/api/img", query_string={"u": url, "s": signature}).status_code == 404


# --- Per-user listings and reports ----------------------------------------------------


def test_my_wishlists(client, alice):
    slug = client.post("/api/wishlists", json={"title": "Mine"}, headers=bearer(alice)).get_json()["data"]["slug"]
    add_item(client, slug, bearer(alice))
    create_anon(client)

    data = client.get("/api/users/me/wishlists", headers=bearer(alice)).get_json()["data"]

    assert [(w["slug"], w["item_count"]) for w in data] == [(slug, 1)]
    assert "items" not in data[0]


# --- Artwork --------------------------------------------------------------------------


def test_artwork_on_create_and_in_every_view(client, alice, office):
    slug = client.post("/api/wishlists", json={}, headers=bearer(alice)).get_json()["data"]["slug"]
    share(client, alice, slug, [office.id])

    item = add_item(client, slug, bearer(alice), artwork="headphones").get_json()["data"]

    assert item["artwork"] == "headphones"
    # Independent of the image: the page's image is still kept
    assert item["source_image_url"] == "https://shop.example/socks.jpg"
    public = client.get(f"/api/wishlists/{slug}").get_json()["data"]
    manage = client.get(f"/api/wishlists/{slug}/manage", headers=bearer(alice)).get_json()["data"]
    profile = client.get("/api/users/alice/wishlists", headers=bearer(alice)).get_json()["data"][0]
    assert public["items"][0]["artwork"] == manage["items"][0]["artwork"] == profile["items"][0]["artwork"] == "headphones"


def test_artwork_defaults_to_none(client):
    slug, token = create_anon(client)

    assert add_item(client, slug, token_header(token)).get_json()["data"]["artwork"] is None


def test_patch_only_artwork_and_clear_it(client):
    slug, token = create_anon(client)
    item_id = add_item(client, slug, token_header(token)).get_json()["data"]["id"]
    url = f"/api/wishlists/{slug}/items/{item_id}"

    # Any well-formed name is accepted, not just drawings the backend knows about
    response = client.patch(url, json={"artwork": "brand-new-drawing-2"}, headers=token_header(token))
    assert response.status_code == 200
    assert response.get_json()["data"]["artwork"] == "brand-new-drawing-2"

    cleared = client.patch(url, json={"artwork": None}, headers=token_header(token)).get_json()["data"]
    assert cleared["artwork"] is None


@pytest.mark.parametrize("artwork", ["", "Socks", "socks!", "a b", "x" * 33, 5, True, ["socks"], "<svg>"])
def test_artwork_validation(client, artwork):
    slug, token = create_anon(client)
    item_id = add_item(client, slug, token_header(token)).get_json()["data"]["id"]

    created = add_item(client, slug, token_header(token), url="https://shop.example/other", artwork=artwork)
    patched = client.patch(
        f"/api/wishlists/{slug}/items/{item_id}", json={"artwork": artwork}, headers=token_header(token)
    )

    for response in (created, patched):
        assert response.status_code == 400
        assert response.get_json()["error"]["code"] == "invalid"


# --- Showing lists to your Secret Santa -----------------------------------------------


@pytest.fixture
def carol(database):
    return make_user(database, "carol")


@pytest.fixture
def office(database, alice, bob, carol):
    group = Group(name="Office")
    group.budget_cents = 3000
    database.session.add(group)
    for user in (alice, bob, carol):
        database.session.add(GroupsAndUsersAssociation(user=user, group=group))
    database.session.commit()
    return group


def draw(database, group, pairs, drawn_at=None):
    drawn_at = drawn_at or datetime.now()
    for giver, receiver in pairs:
        database.session.add(
            Pair(channel_id=str(uuid4()), timestamp=drawn_at, group_id=group.id, giver_id=giver.id, receiver_id=receiver.id)
        )
    database.session.commit()
    all_latest_pairs_view.refresh()


def share(client, user, slug, group_ids):
    return client.put(f"/api/wishlists/{slug}/santa-groups", json={"group_ids": group_ids}, headers=bearer(user))


def private_list(client, user, title="Secret ideas"):
    slug = client.post("/api/wishlists", json={"title": title}, headers=bearer(user)).get_json()["data"]["slug"]
    client.patch(f"/api/wishlists/{slug}", json={"visibility": "private"}, headers=bearer(user))
    add_item(client, slug, bearer(user))
    return slug


def can_view(client, user, slug):
    return client.get(f"/api/wishlists/{slug}", headers=bearer(user)).status_code == 200


def test_santa_sees_shared_private_list_after_draw(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)

    response = share(client, alice, slug, [office.id])

    groups = response.get_json()["data"]["santa_groups"]
    assert response.status_code == 200
    assert groups == [{"group_id": office.id, "group_name": "Office", "drawn": False}]
    # Before the draw there's no santa, so nobody but the owner sees it
    assert not can_view(client, bob, slug) and not can_view(client, carol, slug)

    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])

    assert can_view(client, bob, slug)
    assert not can_view(client, carol, slug)
    assert client.get(f"/api/wishlists/{slug}").status_code == 404
    manage = client.get(f"/api/wishlists/{slug}/manage", headers=bearer(alice))
    assert manage.get_json()["data"]["santa_groups"][0]["drawn"] is True


def test_owner_is_never_told_who_their_santa_is(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])

    for path in (f"/api/wishlists/{slug}/manage", "/api/users/me/wishlists", "/api/users/alice/wishlists"):
        body = client.get(path, headers=bearer(alice)).get_data(as_text=True)
        assert "bob" not in body, path


def test_santa_finds_lists_on_profile_and_santa_page(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    client.post("/api/wishlists", json={"title": "Not shared"}, headers=bearer(alice))
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])

    profile = client.get("/api/users/alice/wishlists", headers=bearer(bob)).get_json()["data"]
    assert [w["slug"] for w in profile] == [slug]
    assert profile[0]["groups"] == [
        {"group_id": office.id, "group_name": "Office", "budget": {"amount_cents": 3000, "currency": "USD"}}
    ]
    assert profile[0]["items"][0]["title"] == "Cozy Socks"
    assert client.get("/api/users/alice/wishlists", headers=bearer(carol)).status_code == 404

    santees = client.get("/api/santa", headers=bearer(bob)).get_json()["data"]["santees"]
    assert [w["slug"] for w in santees[0]["wishlists"]] == [slug]
    carol_santees = client.get("/api/santa", headers=bearer(carol)).get_json()["data"]["santees"]
    assert carol_santees[0]["wishlists"] == []


def test_redraw_moves_the_list_to_the_new_santa(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)], datetime(2025, 12, 1))

    draw(database, office, [(carol, alice), (alice, bob), (bob, carol)], datetime(2026, 12, 1))

    assert can_view(client, carol, slug)
    assert not can_view(client, bob, slug)


def test_only_shared_groups_count(database, client, alice, bob, carol, office):
    other = Group(name="Family")
    database.session.add(other)
    for user in (alice, bob):
        database.session.add(GroupsAndUsersAssociation(user=user, group=other))
    database.session.commit()
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    # bob is alice's santa in Family, which the list isn't shared with
    draw(database, other, [(bob, alice), (alice, bob)])
    draw(database, office, [(carol, alice), (alice, bob), (bob, carol)])

    assert not can_view(client, bob, slug)
    assert can_view(client, carol, slug)


def test_leaving_the_group_ends_access(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])
    GroupsAndUsersAssociation.query.filter_by(user_id=bob.id, group_id=office.id).delete()
    database.session.commit()

    assert not can_view(client, bob, slug)


def test_owner_leaving_hides_the_share(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])
    GroupsAndUsersAssociation.query.filter_by(user_id=alice.id, group_id=office.id).delete()
    database.session.commit()

    assert not can_view(client, bob, slug)
    manage = client.get(f"/api/wishlists/{slug}/manage", headers=bearer(alice)).get_json()["data"]
    assert manage["santa_groups"] == []


def test_unsharing(database, client, alice, bob, carol, office):
    slug = private_list(client, alice)
    share(client, alice, slug, [office.id])
    draw(database, office, [(bob, alice), (alice, carol), (carol, bob)])

    response = share(client, alice, slug, [])

    assert response.get_json()["data"]["santa_groups"] == []
    assert not can_view(client, bob, slug)


def test_share_validation(database, client, alice, bob, office):
    stranger_group = Group(name="Elsewhere")
    database.session.add(stranger_group)
    database.session.commit()
    slug = private_list(client, alice)

    response = share(client, alice, slug, [office.id, stranger_group.id])
    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "not_a_member"
    assert Wishlist.query.filter_by(slug=slug).one().santa_shares == []

    for bad in ("1", [True], [str(office.id)], None):
        assert share(client, alice, slug, bad).status_code == 400
    # Someone else's list
    assert share(client, bob, slug, [office.id]).status_code == 404


def test_anonymous_list_must_be_claimed_to_share(client, alice, office):
    slug, token = create_anon(client)

    response = client.put(
        f"/api/wishlists/{slug}/santa-groups",
        json={"group_ids": [office.id]},
        headers={**bearer(alice), **token_header(token)},
    )

    assert response.status_code == 400
    assert response.get_json()["error"]["code"] == "requires_account"
