"""
Wishlist API endpoints.

Wishlists work without an account. Creating one anonymously returns an edit token
(sent back as the X-Wishlist-Token header); only its SHA-256 is stored. A signed-in
user owns lists through their account instead, and can claim an anonymous list by
presenting both. Anyone with the slug can view a list unless it's private.
"""

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import string
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import quote

import requests
from flasgger import swag_from
from flask import Response, current_app, request
from flask_jwt_extended import get_jwt_identity, jwt_required, verify_jwt_in_request
from sqlalchemy import and_, delete, distinct, func, or_, select

from api import api_bp
from api.utils import api_error, api_response, serialize_budget
from lib import ratelimit, safe_http, unfurl
from models import (
    GroupsAndUsersAssociation,
    Pair,
    User,
    Wishlist,
    WishlistGroupShare,
    WishlistItem,
    WishlistReport,
    db,
)

logger = logging.getLogger(__name__)

# Core tables, for queries that only need ids, counts or a slug
wishlists_table = Wishlist.__table__
items_table = WishlistItem.__table__
pairs_table = Pair.__table__
memberships_table = GroupsAndUsersAssociation.__table__
users_table = User.__table__

ANON_MAX_ITEMS = 10
USER_MAX_ITEMS = 50
USER_MAX_LISTS = 20
ANON_TTL = timedelta(days=30)
# Expired anonymous lists, and deleted lists, are kept this long before being purged;
# expired ones can still be claimed until then
GRACE_PERIOD = timedelta(days=7)

TITLE_MAX = 80
ITEM_TITLE_MAX = 120
NOTE_MAX = 500
REPORT_DETAILS_MAX = 1000
DEFAULT_TITLE = "My wishlist"
SLUG_LENGTH = 12
SLUG_ALPHABET = string.ascii_letters + string.digits
SLUG_RE = re.compile(r"^[A-Za-z0-9]{10,16}$")
TOKEN_HEADER = "X-Wishlist-Token"

# (limit, window in seconds), per client IP
CREATE_LIMIT = (5, 3600)
UNFURL_LIMIT = (30, 3600)
ITEM_WRITE_LIMIT = (120, 3600)
REPORT_LIMIT = (10, 3600)
TOKEN_LOOKUP_LIMIT = (60, 3600)
IMAGE_LIMIT = (2000, 3600)

UNFURL_CACHE_TTL = 6 * 3600
UNFURL_BLOCKED_CACHE_TTL = 3600
MAX_IMAGE_BYTES = 5 * 1024 * 1024
TURNSTILE_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


def doc(summary, description=None):
    spec = {"tags": ["Wishlists"], "summary": summary, "responses": {"200": {"description": "OK"}}}
    if description:
        spec["description"] = description
    return swag_from(spec)


# --- Helpers --------------------------------------------------------------------------


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def iso(value):
    return f"{value.isoformat()}Z" if value else None


def _secret():
    key = current_app.config.get("SECRET_KEY")
    if not key:
        raise RuntimeError("SECRET_KEY must be set")
    return key.encode() if isinstance(key, str) else key


def hash_token(token):
    return hashlib.sha256(token.encode()).hexdigest()


def hash_ip(ip):
    # Keyed, so the hash can't be reversed by hashing all 2^32 IPv4 addresses
    return hmac.new(_secret(), f"ip:{ip}".encode(), hashlib.sha256).hexdigest()


def new_slug():
    return "".join(secrets.choice(SLUG_ALPHABET) for _ in range(SLUG_LENGTH))


def image_signature(url):
    digest = hmac.new(_secret(), f"img:{url}".encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest[:16]).decode().rstrip("=")


def proxied(url):
    """Our signed /api/img URL for a remote image, so pages never hotlink shops."""
    if not url:
        return None
    base = (os.getenv("API_PUBLIC_URL") or request.host_url).rstrip("/")
    return f"{base}/api/img?u={quote(url, safe='')}&s={image_signature(url)}"


def current_user_id():
    """The signed-in user's id if a Bearer token was sent, else None."""
    verify_jwt_in_request(optional=True)
    identity = get_jwt_identity()
    return int(identity) if identity is not None else None


def presented_token_matches(wishlist):
    token = request.headers.get(TOKEN_HEADER, "")
    if not token or not wishlist.edit_token_hash:
        return False
    return hmac.compare_digest(hash_token(token), wishlist.edit_token_hash)


def is_owner(wishlist, user_id):
    if user_id is not None and wishlist.owner_user_id == user_id:
        return True
    return presented_token_matches(wishlist)


def is_expired(wishlist, now=None):
    return wishlist.expires_at is not None and wishlist.expires_at <= (now or utcnow())


def claimable_until(wishlist):
    return wishlist.expires_at + GRACE_PERIOD if wishlist.expires_at else None


def find_list(slug):
    """A list that hasn't been deleted or purged, including expired ones in their grace period."""
    if not SLUG_RE.match(slug or ""):
        return None
    wishlist = db.session.scalars(
        select(Wishlist).where(Wishlist.slug == slug, Wishlist.deleted_at.is_(None))
    ).first()
    if wishlist and wishlist.expires_at and wishlist.expires_at + GRACE_PERIOD <= utcnow():
        return None
    return wishlist


def lock(wishlist):
    """Lock the list's row until commit so concurrent writes can't overshoot a limit."""
    return db.session.scalars(
        select(Wishlist)
        .where(Wishlist.id == wishlist.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one()


def lock_user_and_count_lists(user_id):
    """
    Lock the user's row until commit, so two concurrent creates or claims can't both
    pass the list cap, and return how many live lists they own. None if no such user.
    """
    locked = db.session.execute(
        select(users_table.c.id).where(users_table.c.id == user_id).with_for_update()
    ).scalar()
    if locked is None:
        return None
    return db.session.execute(
        select(func.count())
        .select_from(wishlists_table)
        .where(
            wishlists_table.c.owner_user_id == user_id,
            wishlists_table.c.deleted_at.is_(None),
        )
    ).scalar_one()


def touch(wishlist):
    now = utcnow()
    wishlist.updated_at = now
    if wishlist.owner_user_id is None:
        wishlist.expires_at = now + ANON_TTL


def max_items(wishlist):
    return USER_MAX_ITEMS if wishlist.owner_user_id else ANON_MAX_ITEMS


def owned_list(slug, write=False):
    """
    (wishlist, None) if the caller may manage the list, else (None, error response).
    Writes to an expired list are refused with 410 so the client can offer to claim it.
    """
    wishlist = find_list(slug)
    if wishlist is None or not is_owner(wishlist, current_user_id()):
        return None, api_error("Wishlist not found", 404, code="not_found")
    if write and is_expired(wishlist):
        return None, api_error(
            "This wishlist has expired. Sign in to claim it and keep it.",
            410,
            code="list_expired",
            errors={"claimable_until": iso(claimable_until(wishlist))},
        )
    return wishlist, None


def rate_limited(bucket, limit_window):
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            retry_after = ratelimit.hit(bucket, ratelimit.client_ip(), *limit_window)
            if retry_after is not None:
                response, status = api_error(
                    "Too many requests, please try again later", 429, code="rate_limited"
                )
                response.headers["Retry-After"] = str(retry_after)
                return response, status
            return view(*args, **kwargs)

        return wrapper

    return decorator


def verify_turnstile(token):
    secret = os.getenv("TURNSTILE_SECRET_KEY")
    if not secret:
        if os.getenv("ENV") == "production":
            logger.error("TURNSTILE_SECRET_KEY is not set; refusing anonymous wishlists")
            return False
        return True  # local development
    if not token or not isinstance(token, str):
        return False
    try:
        result = requests.post(
            TURNSTILE_VERIFY_URL,
            data={"secret": secret, "response": token, "remoteip": ratelimit.client_ip()},
            timeout=5,
        ).json()
    except (requests.RequestException, ValueError):
        logger.warning("Turnstile verification failed to complete")
        return False
    return bool(result.get("success"))


# --- Validation -----------------------------------------------------------------------

_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def clean_text(value, field, max_length, *, required=False, multiline=False):
    """Plain text: control characters removed, trimmed. Raises ValueError for clients."""
    if value is None:
        if required:
            raise ValueError(f"'{field}' is required")
        return None
    if not isinstance(value, str):
        raise ValueError(f"'{field}' must be a string")
    value = _CONTROL_RE.sub("", value).replace("\r\n", "\n")
    value = value.strip() if multiline else re.sub(r"\s+", " ", value).strip()
    if not value:
        if required:
            raise ValueError(f"'{field}' can't be empty")
        return None
    if len(value) > max_length:
        raise ValueError(f"'{field}' must be at most {max_length} characters")
    return value


def clean_link(value, field):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError(f"'{field}' must be a link")
    try:
        return unfurl.clean_url(value)
    except safe_http.FetchError as error:
        raise ValueError(f"'{field}': {error}") from error


ARTWORK_RE = re.compile(r"^[a-z0-9-]{1,32}$")


def clean_artwork(value):
    if value is None:
        return None
    if not isinstance(value, str) or not ARTWORK_RE.match(value):
        raise ValueError("'artwork' must be up to 32 lowercase letters, digits or dashes")
    return value


def clean_price(data):
    """(price_cents, currency) from a request body that has either key."""
    price = data.get("price_cents")
    currency = data.get("currency")
    if price is not None:
        if not isinstance(price, int) or isinstance(price, bool):
            raise ValueError("'price_cents' must be a whole number")
        if not 0 <= price <= unfurl.MAX_PRICE_MINOR:
            raise ValueError(f"'price_cents' must be between 0 and {unfurl.MAX_PRICE_MINOR}")
    if currency is not None:
        if not isinstance(currency, str) or not unfurl.CURRENCY_RE.match(currency):
            raise ValueError("'currency' must be a 3-letter ISO code like USD")
    return price, currency


def json_body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else None


# --- Serializers ----------------------------------------------------------------------


def serialize_item(item, manage=False):
    data = {
        "id": item.id,
        "url": item.url,
        "title": item.title,
        "note": item.note,
        "image_url": proxied(item.image_url),
        "price_cents": item.price_cents,
        "currency": item.currency,
        "site_name": item.site_name,
        "favicon_url": proxied(item.favicon_url),
        "artwork": item.artwork,
        "position": item.position,
        "unfurl_status": item.unfurl_status,
        "created_at": iso(item.created_at),
        "updated_at": iso(item.updated_at),
    }
    if manage:
        data["source_image_url"] = item.image_url
    return data


def serialize_owner(user):
    if user is None:
        return None
    return {
        "username": user.username,
        "first_name": user.first_name,
        "avatar_url": user.avatar_url,
    }


def serialize_list(wishlist, manage=False, include_items=True, item_count=None):
    data = {
        "slug": wishlist.slug,
        "title": wishlist.title,
        "visibility": wishlist.visibility,
        "owner": serialize_owner(wishlist.owner),
        "item_count": len(wishlist.items) if item_count is None else item_count,
        "expires_at": iso(wishlist.expires_at),
        "created_at": iso(wishlist.created_at),
        "updated_at": iso(wishlist.updated_at),
    }
    if include_items:
        data["items"] = [serialize_item(item, manage) for item in wishlist.items]
    if manage:
        data["is_anonymous"] = wishlist.owner_user_id is None
        data["status"] = "expired" if is_expired(wishlist) else "active"
        data["claimable_until"] = iso(claimable_until(wishlist))
        data["max_items"] = max_items(wishlist)
        data["santa_groups"] = serialize_santa_groups(wishlist)
    return data


def serialize_santa_groups(wishlist):
    """
    For the owner: the groups whose Secret Santa can see this list, and whether that
    group has drawn yet. Never says who the santa is.
    """
    shares = member_shares(wishlist)
    drawn = drawn_group_ids([share.group_id for share in shares])
    return [
        {"group_id": share.group_id, "group_name": share.group.name, "drawn": share.group_id in drawn}
        for share in shares
    ]


# --- Unfurling ------------------------------------------------------------------------


def _cache_key(normalized):
    return f"unfurl:v1:{hashlib.sha256(normalized.encode()).hexdigest()}"


def cached_preview(cleaned):
    return ratelimit.cache_get(_cache_key(unfurl.normalize_url(cleaned)))


def fetch_preview(cleaned):
    """Unfurl and cache. Raises safe_http.BlockedAddress for URLs we must not fetch."""
    preview = unfurl.unfurl(cleaned)
    ttl = UNFURL_CACHE_TTL if preview["unfurl_status"] != unfurl.UNFURL_BLOCKED else UNFURL_BLOCKED_CACHE_TTL
    ratelimit.cache_set(_cache_key(unfurl.normalize_url(cleaned)), preview, ttl)
    return preview


def serialize_preview(preview):
    return {
        **preview,
        "image_url": proxied(preview.get("image_url")),
        "favicon_url": proxied(preview.get("favicon_url")),
        "source_image_url": preview.get("image_url"),
    }


@api_bp.route("/unfurl", methods=["POST"])
@doc(
    "Preview a product link",
    "Body {url}. Returns title, image_url (proxied), source_image_url, price_cents, currency, "
    "site_name, favicon_url, description, final_url, unfurl_status. Only fetches that miss "
    "the cache count against the 30/hour limit.",
)
def api_unfurl():
    data = json_body() or {}
    try:
        cleaned = clean_link(data.get("url"), "url")
    except ValueError as error:
        return api_error(str(error), 400, code="invalid_url")
    if cleaned is None:
        return api_error("'url' is required", 400, code="invalid_url")

    preview = cached_preview(cleaned)
    if preview is None:
        retry_after = ratelimit.hit("unfurl", ratelimit.client_ip(), *UNFURL_LIMIT)
        if retry_after is not None:
            response, status = api_error(
                "Too many link previews, please try again later", 429, code="rate_limited"
            )
            response.headers["Retry-After"] = str(retry_after)
            return response, status
        try:
            preview = fetch_preview(cleaned)
        except safe_http.BlockedAddress as error:
            return api_error(str(error), 400, code="url_not_allowed")
    return api_response(serialize_preview(preview))


# --- Lists ----------------------------------------------------------------------------


@api_bp.route("/wishlists", methods=["POST"])
@doc(
    "Create a wishlist",
    "Body {title?, turnstile_token}. Anonymous: returns {slug, edit_token}; keep the token, "
    "it is shown only once. With a Bearer token the list belongs to the user, no edit token "
    "is issued and no Turnstile token is needed.",
)
@rate_limited("wishlist_create", CREATE_LIMIT)
def api_create_wishlist():
    data = json_body() or {}
    user_id = current_user_id()
    try:
        title = clean_text(data.get("title"), "title", TITLE_MAX) or DEFAULT_TITLE
    except ValueError as error:
        return api_error(str(error), 400, code="invalid")

    wishlist = Wishlist(
        slug=new_slug(),
        title=title,
        visibility="link",
        created_ip_hash=hash_ip(ratelimit.client_ip()),
    )
    edit_token = None
    if user_id is not None:
        count = lock_user_and_count_lists(user_id)
        if count is None:
            return api_error("User not found", 404)
        if count >= USER_MAX_LISTS:
            db.session.rollback()
            return api_error(
                f"You can have at most {USER_MAX_LISTS} wishlists", 409, code="list_limit"
            )
        wishlist.owner_user_id = user_id
    else:
        if not verify_turnstile(data.get("turnstile_token")):
            return api_error("Please complete the captcha", 400, code="captcha_failed")
        edit_token = secrets.token_urlsafe(32)
        wishlist.edit_token_hash = hash_token(edit_token)
        wishlist.expires_at = utcnow() + ANON_TTL

    db.session.add(wishlist)
    db.session.commit()
    return api_response(
        {"slug": wishlist.slug, "edit_token": edit_token, "wishlist": serialize_list(wishlist, manage=True)},
        201,
    )


@api_bp.route("/wishlists/<slug>", methods=["GET"])
@doc(
    "View a wishlist",
    "Public, no auth needed. 404 if expired or deleted, or if it's private and the caller "
    "is neither the owner nor the owner's Secret Santa in a group it's shared with.",
)
def api_get_wishlist(slug):
    wishlist = find_list(slug)
    if wishlist is None or is_expired(wishlist):
        return api_error("Wishlist not found", 404, code="not_found")
    if wishlist.visibility == "private":
        user_id = current_user_id()
        if not is_owner(wishlist, user_id) and not is_santa_viewer(wishlist, user_id):
            return api_error("Wishlist not found", 404, code="not_found")
    return api_response(serialize_list(wishlist))


@api_bp.route("/wishlists/<slug>/manage", methods=["GET"])
@doc(
    "Owner view of a wishlist",
    "Needs the X-Wishlist-Token header or the owner's Bearer token. Expired anonymous lists "
    "are still returned (status 'expired') until claimable_until.",
)
def api_manage_wishlist(slug):
    wishlist, error = owned_list(slug)
    if error:
        return error
    return api_response(serialize_list(wishlist, manage=True))


@api_bp.route("/wishlists/<slug>", methods=["PATCH"])
@doc("Update a wishlist", "Body {title?, visibility? ('private' or 'link')}.")
def api_update_wishlist(slug):
    wishlist, error = owned_list(slug, write=True)
    if error:
        return error
    data = json_body()
    if not data or not ({"title", "visibility"} & data.keys()):
        return api_error("Nothing to update; send 'title' or 'visibility'", 400, code="invalid")

    try:
        if "title" in data:
            wishlist.title = clean_text(data["title"], "title", TITLE_MAX, required=True)
        if "visibility" in data:
            visibility = data["visibility"]
            if visibility not in Wishlist.VISIBILITIES:
                raise ValueError(f"'visibility' must be one of {', '.join(Wishlist.VISIBILITIES)}")
            wishlist.visibility = visibility
    except ValueError as error:
        db.session.rollback()
        return api_error(str(error), 400, code="invalid")

    touch(wishlist)
    db.session.commit()
    return api_response(serialize_list(wishlist, manage=True))


@api_bp.route("/wishlists/<slug>", methods=["DELETE"])
@doc("Delete a wishlist", "Removed immediately from view; purged for good after 7 days.")
def api_delete_wishlist(slug):
    wishlist, error = owned_list(slug)
    if error:
        return error
    wishlist.deleted_at = utcnow()
    db.session.commit()
    return api_response({"deleted": True})


@api_bp.route("/wishlists/by-edit-token", methods=["GET"])
@doc(
    "Open a wishlist from its private edit link",
    "Send the secret from the edit link as the X-Wishlist-Token header (never in the URL "
    "query, so it stays out of logs). Returns the owner view, including the slug. Works on "
    "any device. 404 if the token is unknown, was rotated, or the list was claimed.",
)
@rate_limited("wishlist_token_lookup", TOKEN_LOOKUP_LIMIT)
def api_wishlist_by_edit_token():
    token = request.headers.get(TOKEN_HEADER, "")
    wishlist = None
    if token:
        slug = db.session.execute(
            select(wishlists_table.c.slug).where(
                wishlists_table.c.edit_token_hash == hash_token(token),
                wishlists_table.c.deleted_at.is_(None),
            )
        ).scalar()
        wishlist = slug and find_list(slug)
    if wishlist is None:
        return api_error("Wishlist not found", 404, code="not_found")
    return api_response(serialize_list(wishlist, manage=True))


@api_bp.route("/wishlists/<slug>/edit-token", methods=["POST"])
@doc(
    "Replace the private edit link",
    "Anonymous lists only. Needs the current X-Wishlist-Token. Returns {edit_token}; the "
    "old token and every edit link built from it stop working at once. The public link "
    "doesn't change.",
)
def api_rotate_edit_token(slug):
    wishlist, error = owned_list(slug, write=True)
    if error:
        return error
    if wishlist.owner_user_id is not None:
        return api_error(
            "This wishlist belongs to an account and has no edit link", 400, code="not_anonymous"
        )
    wishlist = lock(wishlist)
    edit_token = secrets.token_urlsafe(32)
    wishlist.edit_token_hash = hash_token(edit_token)
    touch(wishlist)
    db.session.commit()
    return api_response({"edit_token": edit_token})


@api_bp.route("/wishlists/<slug>/claim", methods=["POST"])
@jwt_required()
@doc(
    "Claim an anonymous wishlist",
    "Needs both a Bearer token and the X-Wishlist-Token header. Moves the list to the user, "
    "keeps the slug, and removes the edit token and expiry. Works on expired lists until "
    "claimable_until.",
)
def api_claim_wishlist(slug):
    user_id = int(get_jwt_identity())
    wishlist = find_list(slug)
    if wishlist is None:
        return api_error("Wishlist not found", 404, code="not_found")
    if wishlist.owner_user_id == user_id:
        return api_response(serialize_list(wishlist, manage=True))  # retried claim
    if wishlist.owner_user_id is not None:
        return api_error(
            "This wishlist already belongs to an account", 409, code="already_claimed"
        )
    if not presented_token_matches(wishlist):
        return api_error("The edit token doesn't match", 403, code="invalid_edit_token")

    count = lock_user_and_count_lists(user_id)
    if count is None:
        return api_error("User not found", 404)
    wishlist = lock(wishlist)
    if count >= USER_MAX_LISTS:
        db.session.rollback()
        return api_error(
            f"You can have at most {USER_MAX_LISTS} wishlists", 409, code="list_limit"
        )

    wishlist.owner_user_id = user_id
    wishlist.edit_token_hash = None
    wishlist.expires_at = None
    wishlist.updated_at = utcnow()
    db.session.commit()
    return api_response(serialize_list(wishlist, manage=True))


@api_bp.route("/wishlists/<slug>/report", methods=["POST"])
@doc(
    "Report a wishlist",
    f"Body {{reason: one of {', '.join(WishlistReport.REASONS)}, details?}}. No auth needed.",
)
@rate_limited("wishlist_report", REPORT_LIMIT)
def api_report_wishlist(slug):
    wishlist = find_list(slug)
    if wishlist is None or is_expired(wishlist):
        return api_error("Wishlist not found", 404, code="not_found")
    data = json_body() or {}
    if data.get("reason") not in WishlistReport.REASONS:
        return api_error(
            f"'reason' must be one of {', '.join(WishlistReport.REASONS)}", 400, code="invalid"
        )
    try:
        details = clean_text(data.get("details"), "details", REPORT_DETAILS_MAX, multiline=True)
    except ValueError as error:
        return api_error(str(error), 400, code="invalid")

    db.session.add(
        WishlistReport(
            wishlist_id=wishlist.id,
            reason=data["reason"],
            details=details,
            reporter_user_id=current_user_id(),
            reporter_ip_hash=hash_ip(ratelimit.client_ip()),
        )
    )
    db.session.commit()
    return api_response({"reported": True}, 201)


# --- Items ----------------------------------------------------------------------------


@api_bp.route("/wishlists/<slug>/items", methods=["POST"])
@doc(
    "Add an item",
    "Body {url, title?, note?, image_url?, price_cents?, currency?, artwork?}. The link is unfurled "
    "server-side (cached, so calling /unfurl first makes this instant); fields you send "
    "override what the page says. A page that can't be read never stops the item being "
    "added. 409 with code anon_item_limit / item_limit when the list is full, "
    "duplicate_item if the link is already on the list.",
)
@rate_limited("wishlist_item_write", ITEM_WRITE_LIMIT)
def api_add_item(slug):
    wishlist, error = owned_list(slug, write=True)
    if error:
        return error
    data = json_body() or {}
    try:
        cleaned = clean_link(data.get("url"), "url")
        if cleaned is None:
            raise ValueError("'url' is required")
        title = clean_text(data.get("title"), "title", ITEM_TITLE_MAX)
        note = clean_text(data.get("note"), "note", NOTE_MAX, multiline=True)
        image_url = clean_link(data.get("image_url"), "image_url")
        price, currency = clean_price(data)
        artwork = clean_artwork(data.get("artwork"))
    except ValueError as error:
        return api_error(str(error), 400, code="invalid")
    # 'price_cents' in the body (even null) means the user decided; otherwise use the page's
    price_given = "price_cents" in data

    normalized = unfurl.normalize_url(cleaned)

    # Fetch before taking the row lock; a slow shop mustn't hold it
    preview = cached_preview(cleaned)
    if preview is None:
        try:
            preview = fetch_preview(cleaned)
        except safe_http.BlockedAddress as error:
            return api_error(str(error), 400, code="url_not_allowed")

    if not price_given:
        price = preview.get("price_cents")
    currency = currency or preview.get("currency") if price is not None else None
    if price is not None and currency is None:
        return api_error("'currency' is required with a price", 400, code="invalid")

    wishlist = lock(wishlist)
    limit = max_items(wishlist)
    if len(wishlist.items) >= limit:
        db.session.rollback()
        anonymous = wishlist.owner_user_id is None
        return api_error(
            f"A wishlist can hold at most {limit} items"
            + (". Sign in to add up to %d." % USER_MAX_ITEMS if anonymous else ""),
            409,
            code="anon_item_limit" if anonymous else "item_limit",
            errors={"max_items": limit},
        )
    if any(item.normalized_url == normalized for item in wishlist.items):
        db.session.rollback()
        return api_error("That link is already on this wishlist", 409, code="duplicate_item")


    item = WishlistItem(
        wishlist_id=wishlist.id,
        url=cleaned,
        normalized_url=normalized,
        title=title or (preview.get("title") or unfurl.domain_of(cleaned))[:ITEM_TITLE_MAX],
        note=note,
        image_url=image_url if "image_url" in data else preview.get("image_url"),
        artwork=artwork,
        price_cents=price,
        currency=currency,
        site_name=(preview.get("site_name") or unfurl.domain_of(cleaned))[:80],
        favicon_url=preview.get("favicon_url"),
        position=max((i.position for i in wishlist.items), default=-1) + 1,
        unfurl_status=preview.get("unfurl_status", unfurl.UNFURL_BLOCKED),
    )
    db.session.add(item)
    touch(wishlist)
    db.session.commit()
    return api_response(serialize_item(item, manage=True), 201)


def _owned_item(slug, item_id):
    wishlist, error = owned_list(slug, write=True)
    if error:
        return None, None, error
    item = db.session.scalars(
        select(WishlistItem).where(
            WishlistItem.id == item_id, WishlistItem.wishlist_id == wishlist.id
        )
    ).first()
    if item is None:
        return None, None, api_error("Item not found", 404, code="not_found")
    return wishlist, item, None


@api_bp.route("/wishlists/<slug>/items/<int:item_id>", methods=["PATCH"])
@doc(
    "Edit an item",
    "Body with any of {title, note, image_url, artwork, price_cents, currency}; null clears "
    "note, image_url, artwork and price. The link itself can't be changed; delete and re-add instead.",
)
@rate_limited("wishlist_item_write", ITEM_WRITE_LIMIT)
def api_update_item(slug, item_id):
    wishlist, item, error = _owned_item(slug, item_id)
    if error:
        return error
    data = json_body()
    editable = {"title", "note", "image_url", "artwork", "price_cents", "currency"}
    if not data or not (editable & data.keys()):
        return api_error(f"Send at least one of {', '.join(sorted(editable))}", 400, code="invalid")

    try:
        if "title" in data:
            item.title = clean_text(data["title"], "title", ITEM_TITLE_MAX, required=True)
        if "note" in data:
            item.note = clean_text(data["note"], "note", NOTE_MAX, multiline=True)
        if "image_url" in data:
            item.image_url = clean_link(data["image_url"], "image_url")
        if "artwork" in data:
            item.artwork = clean_artwork(data["artwork"])
        if "price_cents" in data or "currency" in data:
            price, currency = clean_price(data)
            if "price_cents" in data:
                item.price_cents = price
            if "currency" in data:
                item.currency = currency
            if item.price_cents is None:
                item.currency = None
            elif item.currency is None:
                raise ValueError("'currency' is required with a price")
    except ValueError as error:
        db.session.rollback()
        return api_error(str(error), 400, code="invalid")

    touch(wishlist)
    db.session.commit()
    return api_response(serialize_item(item, manage=True))


@api_bp.route("/wishlists/<slug>/items/<int:item_id>", methods=["DELETE"])
@doc("Remove an item")
@rate_limited("wishlist_item_write", ITEM_WRITE_LIMIT)
def api_delete_item(slug, item_id):
    wishlist, item, error = _owned_item(slug, item_id)
    if error:
        return error
    db.session.delete(item)
    touch(wishlist)
    db.session.commit()
    return api_response({"deleted": True})


@api_bp.route("/wishlists/<slug>/items/order", methods=["PUT"])
@doc("Reorder items", "Body {ids: [...]}: every item id on the list, exactly once, in the new order.")
@rate_limited("wishlist_item_write", ITEM_WRITE_LIMIT)
def api_reorder_items(slug):
    wishlist, error = owned_list(slug, write=True)
    if error:
        return error
    data = json_body() or {}
    ids = data.get("ids")
    wishlist = lock(wishlist)
    items = {item.id: item for item in wishlist.items}
    if (
        not isinstance(ids, list)
        or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids)
        or len(ids) != len(items)
        or set(ids) != set(items)
    ):
        db.session.rollback()
        return api_error("'ids' must list every item on the wishlist exactly once", 400, code="invalid")

    for position, item_id in enumerate(ids):
        items[item_id].position = position
    touch(wishlist)
    db.session.commit()
    db.session.refresh(wishlist)
    return api_response(serialize_list(wishlist, manage=True))


# --- Per-user listings ----------------------------------------------------------------


# --- Showing lists to your Secret Santa -----------------------------------------------


def santa_group_ids(santa_id, owner_id):
    """
    Groups where `santa_id` has `owner_id` as their santee in the group's latest draw,
    and both are still members.
    """
    pairs = pairs_table
    latest = (
        select(pairs.c.group_id, func.max(pairs.c.timestamp).label("drawn_at"))
        .group_by(pairs.c.group_id)
        .subquery()
    )
    santa_member = memberships_table.alias("santa_member")
    owner_member = memberships_table.alias("owner_member")
    query = (
        select(pairs.c.group_id)
        .join(
            latest,
            and_(latest.c.group_id == pairs.c.group_id, latest.c.drawn_at == pairs.c.timestamp),
        )
        .join(
            santa_member,
            and_(santa_member.c.group_id == pairs.c.group_id, santa_member.c.user_id == santa_id),
        )
        .join(
            owner_member,
            and_(owner_member.c.group_id == pairs.c.group_id, owner_member.c.user_id == owner_id),
        )
        .where(pairs.c.giver_id == santa_id, pairs.c.receiver_id == owner_id)
    )
    return set(db.session.execute(query).scalars())


def drawn_group_ids(group_ids):
    if not group_ids:
        return set()
    query = select(distinct(pairs_table.c.group_id)).where(
        pairs_table.c.group_id.in_(group_ids)
    )
    return set(db.session.execute(query).scalars())


def member_group_ids(user_id, among=None):
    """Groups the user belongs to, optionally only those in `among`."""
    query = select(memberships_table.c.group_id).where(memberships_table.c.user_id == user_id)
    if among is not None:
        if not among:
            return set()
        query = query.where(memberships_table.c.group_id.in_(among))
    return set(db.session.execute(query).scalars())


def member_shares(wishlist):
    """The list's santa shares in groups its owner still belongs to."""
    if wishlist.owner_user_id is None or not wishlist.santa_shares:
        return []
    member_of = member_group_ids(wishlist.owner_user_id)
    return [share for share in wishlist.santa_shares if share.group_id in member_of]


def is_santa_viewer(wishlist, user_id):
    if user_id is None or wishlist.owner_user_id is None or not wishlist.santa_shares:
        return False
    shared = {share.group_id for share in wishlist.santa_shares}
    return bool(shared & santa_group_ids(user_id, wishlist.owner_user_id))


def owner_lists(owner_id):
    """The owner's live lists, newest edit first."""
    return db.session.scalars(
        select(Wishlist)
        .where(Wishlist.owner_user_id == owner_id, Wishlist.deleted_at.is_(None))
        .order_by(Wishlist.updated_at.desc())
    ).all()


def _share_group(group):
    return {"group_id": group.id, "group_name": group.name, "budget": serialize_budget(group)}


def lists_for_santa(owner_id, santa_groups):
    """
    The owner's lists shown to their santa in any of `santa_groups`, serialized for the
    santa, each with the groups it's shared through.
    """
    result = []
    for wishlist in owner_lists(owner_id):
        groups = [s.group for s in wishlist.santa_shares if s.group_id in santa_groups]
        if groups:
            result.append({**serialize_list(wishlist), "groups": [_share_group(g) for g in groups]})
    return result


@api_bp.route("/wishlists/<slug>/santa-groups", methods=["PUT"])
@jwt_required()
@doc(
    "Choose which groups' Secret Santa can see this list",
    "Body {group_ids: [...]}, replacing the current choice ([] stops sharing). The owner's "
    "santa in each group (latest draw) can then see the list, even if it's private. Lists "
    "on an account only; the owner must be in every group.",
)
def api_set_santa_groups(slug):
    user_id = int(get_jwt_identity())
    wishlist = find_list(slug)
    if wishlist is None or wishlist.owner_user_id != user_id:
        if wishlist is not None and wishlist.owner_user_id is None and presented_token_matches(wishlist):
            return api_error(
                "Sign in and keep this list to share it with your Secret Santa",
                400,
                code="requires_account",
            )
        return api_error("Wishlist not found", 404, code="not_found")

    data = json_body() or {}
    group_ids = data.get("group_ids")
    if not isinstance(group_ids, list) or not all(
        isinstance(g, int) and not isinstance(g, bool) for g in group_ids
    ):
        return api_error("'group_ids' must be a list of group ids", 400, code="invalid")
    wanted = set(group_ids)
    member_of = member_group_ids(user_id, among=wanted)
    if wanted - member_of:
        return api_error(
            "You can only share with groups you're in",
            400,
            code="not_a_member",
            errors={"group_ids": sorted(wanted - member_of)},
        )

    wishlist = lock(wishlist)
    current = {share.group_id: share for share in wishlist.santa_shares}
    for group_id in current.keys() - wanted:
        wishlist.santa_shares.remove(current[group_id])
    for group_id in wanted - current.keys():
        wishlist.santa_shares.append(WishlistGroupShare(group_id=group_id))
    wishlist.updated_at = utcnow()
    db.session.commit()
    return api_response(serialize_list(wishlist, manage=True))


def _item_counts(wishlist_ids):
    if not wishlist_ids:
        return {}
    query = (
        select(items_table.c.wishlist_id, func.count(items_table.c.id))
        .where(items_table.c.wishlist_id.in_(wishlist_ids))
        .group_by(items_table.c.wishlist_id)
    )
    return dict(db.session.execute(query).all())


@api_bp.route("/users/me/wishlists", methods=["GET"])
@jwt_required()
@doc(
    "My wishlists",
    "Every list I own, newest edit first, with item counts and santa_groups but not items.",
)
def api_my_wishlists():
    user_id = int(get_jwt_identity())
    lists = owner_lists(user_id)
    counts = _item_counts([w.id for w in lists])
    return api_response(
        [
            {
                **serialize_list(w, include_items=False, item_count=counts.get(w.id, 0)),
                "santa_groups": serialize_santa_groups(w),
            }
            for w in lists
        ]
    )


@api_bp.route("/users/<username>/wishlists", methods=["GET"])
@jwt_required()
@doc(
    "A user's wishlists that were shown to me as their Secret Santa",
    "Lists the user shared with their santa in a group where I'm their santa in the latest "
    "draw, with items and the groups it's shared through (each with its budget). For "
    "yourself: every list you've shared with any group. 404 for anyone else.",
)
def api_user_wishlists(username):
    user_id = int(get_jwt_identity())
    target_id = db.session.execute(
        select(users_table.c.id).where(users_table.c.username == username)
    ).scalar()
    if target_id is None:
        return api_error("User not found", 404, code="not_found")
    if target_id == user_id:
        lists = [w for w in owner_lists(user_id) if member_shares(w)]
        return api_response(
            [{**serialize_list(w), "groups": [_share_group(s.group) for s in member_shares(w)]} for w in lists]
        )

    groups = santa_group_ids(user_id, target_id)
    if not groups:
        return api_error("User not found", 404, code="not_found")
    return api_response(lists_for_santa(target_id, groups))


# --- Image proxy ----------------------------------------------------------------------


def _is_raster_image(content_type):
    # SVG can carry scripts, and we'd be serving it from our own domain
    return content_type.startswith("image/") and "svg" not in content_type


@api_bp.route("/img", methods=["GET"])
@rate_limited("image_proxy", IMAGE_LIMIT)
def api_image_proxy():
    """Serve a remote item image from our domain. Only URLs we signed are fetched."""
    url = request.args.get("u", "")
    signature = request.args.get("s", "")
    if not url or not hmac.compare_digest(signature.encode(), image_signature(url).encode()):
        return api_error("Not found", 404)
    try:
        result = safe_http.fetch(
            url,
            accept="image/avif,image/webp,image/png,image/jpeg,image/gif,image/*;q=0.8",
            allowed_types=_is_raster_image,
            max_bytes=MAX_IMAGE_BYTES,
        )
    except safe_http.FetchError:
        return api_error("Not found", 404)
    if not 200 <= result.status < 300 or not _is_raster_image(result.content_type):
        return api_error("Not found", 404)

    return Response(
        result.body,
        mimetype=result.content_type,
        headers={
            "Cache-Control": "public, max-age=86400, stale-while-revalidate=604800",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cross-Origin-Resource-Policy": "cross-origin",
        },
    )


# --- Cleanup --------------------------------------------------------------------------


def purge_stale_wishlists(now=None):
    """
    Delete for good: lists deleted more than GRACE_PERIOD ago, and anonymous lists whose
    claim window (expiry + GRACE_PERIOD) has passed. Returns how many were removed.
    """
    cutoff = (now or utcnow()) - GRACE_PERIOD
    w = wishlists_table
    # Items, shares and reports go with them (ON DELETE CASCADE)
    result = db.session.execute(
        delete(w).where(
            or_(
                w.c.deleted_at <= cutoff,
                and_(w.c.owner_user_id.is_(None), w.c.expires_at <= cutoff),
            )
        )
    )
    db.session.commit()
    return result.rowcount
