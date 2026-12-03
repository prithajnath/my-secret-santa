import secrets
from enum import Enum
from uuid import uuid4

from flask_login import UserMixin
from geoalchemy2 import Geography
from flask_sqlalchemy import SQLAlchemy
from passlib.hash import pbkdf2_sha256
from sqlalchemy import (
    TEXT,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.sql import func

from mixins import dbMixin
from sql.materialized_views import AllLatestPairsView

db = SQLAlchemy()


all_latest_pairs_view = AllLatestPairsView(db)


class OAuthProviderEnum(Enum):
    GOOGLE = 0
    GITHUB = 1
    GITLAB = 2


class GroupsAndUsersAssociation(dbMixin, db.Model):
    __tablename__ = "groups_and_users"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"), primary_key=True)
    group_admin = db.Column(db.Boolean, default=False)
    participating = db.Column(db.Boolean, default=True)
    # Opt-in: show this member's approximate location on the group map
    show_on_map = db.Column(
        db.Boolean, nullable=False, default=False, server_default=db.false()
    )
    group = db.relationship("Group", backref="_users")
    user = db.relationship("User", backref="_groups")

    def __str__(self):
        return f"{self.group} >--< #{self.user}"

    __repr__ = __str__


class User(dbMixin, UserMixin, db.Model):
    __tablename__ = "users"
    __table_args__ = (
        db.Index("idx_users_location", "location", postgresql_using="gist"),
    )
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(20), unique=True, nullable=False)
    first_name = db.Column(db.String(20), unique=False, nullable=True)
    last_name = db.Column(db.String(20), unique=False, nullable=True)
    hint = db.Column(TEXT, unique=False, nullable=True)
    address = db.Column(db.String(200), unique=False, nullable=True)
    # Structured US address; `address` above stays the display string
    address_line1 = db.Column(db.String(200), nullable=True)
    address_line2 = db.Column(db.String(200), nullable=True)
    city = db.Column(db.String(100), nullable=True)
    state = db.Column(db.String(2), nullable=True)
    zip = db.Column(db.String(10), nullable=True)
    # Home location. Only used server-side for distance queries, never returned by the API
    location = db.Column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False),
        nullable=True,
    )
    # How `location` was obtained: autocomplete, census, geoapify; or unmatched, non_us
    # (address outside the US, no location kept) or pending
    geocode_status = db.Column(db.String(20), nullable=True)
    geocoded_at = db.Column(db.DateTime, nullable=True)
    password = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(120), unique=True, nullable=False)
    admin = db.Column(db.Boolean, unique=False, default=False)
    groups = db.relationship("GroupsAndUsersAssociation", backref="_user")
    last_logged_in = db.Column(db.DateTime, nullable=True)
    last_logged_out = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=func.current_timestamp())
    updated_at = db.Column(
        db.DateTime, default=func.current_timestamp(), onupdate=func.current_timestamp()
    )

    def __init__(
        self,
        username="test",
        first_name="first_name",
        last_name="last_name",
        email="test@test.io",
        password=None,
        hint="somehint",
        address="whereilive",
        admin=False,
    ):
        self.username = username
        self.first_name = first_name
        self.last_name = last_name
        self.email = email
        self.admin = admin
        self.address = address
        self.hint = hint
        # No password given (e.g. a Google sign-up): store one nobody knows, so the
        # account can't be logged into with a password until it's reset
        self.password = pbkdf2_sha256.hash(
            password if password else secrets.token_urlsafe(32)
        )

    def verify_hash(self, password, hash):
        return pbkdf2_sha256.verify(password, hash)

    def set_password(self, password):
        self.password = pbkdf2_sha256.hash(password)

    @property
    def avatar_url(self):
        return f"https://api.dicebear.com/7.x/adventurer/svg?seed={self.username}"

    def __str__(self):
        return self.email

    __repr__ = __str__


class Place(db.Model):
    """
    US populated place (GeoNames, see sql/data/README.md). Group maps show members at
    their nearest place instead of their address
    """

    __tablename__ = "places"
    __table_args__ = (
        db.Index("idx_places_location", "location", postgresql_using="gist"),
    )

    # GeoNames geonameid
    id = db.Column(db.Integer, primary_key=True, autoincrement=False)
    name = db.Column(db.String(200), nullable=False)
    state = db.Column(db.String(2), nullable=False)
    population = db.Column(db.Integer, nullable=False)
    location = db.Column(
        Geography(geometry_type="POINT", srid=4326, spatial_index=False),
        nullable=False,
    )

    def __str__(self):
        return f"{self.name}, {self.state}"

    __repr__ = __str__


class UserOAuthProfile(dbMixin, db.Model):
    __tablename__ = "user_oauth_profiles"

    id = db.Column(db.Text, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    vendor = db.Column(db.Enum(OAuthProviderEnum), nullable=False)
    avatar_url = db.Column(db.Text, nullable=False)
    created_at = db.Column(db.DateTime, default=func.current_timestamp())
    last_logged_in = db.Column(
        db.DateTime, default=func.current_timestamp(), onupdate=func.current_timestamp()
    )


class Group(dbMixin, db.Model):
    __tablename__ = "groups"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), unique=True, nullable=False)
    reveal_latest_pairs = db.Column(db.Boolean, default=False)
    # Spending limit per gift, in the currency's minor unit (cents). None means no budget
    budget_cents = db.Column(db.Integer, nullable=True)
    budget_currency = db.Column(
        db.String(3), nullable=False, default="USD", server_default="USD"
    )
    users = db.relationship("GroupsAndUsersAssociation", backref="_group")
    created_at = db.Column(
        db.DateTime, default=func.current_timestamp(), nullable=False
    )
    updated_at = db.Column(
        db.DateTime, default=func.current_timestamp(), onupdate=func.current_timestamp()
    )

    def __init__(self, name):
        self.name = name

    def __str__(self):
        return self.name

    def is_admin(self, user):
        admin_of = GroupsAndUsersAssociation.query.filter_by(
            user_id=user.id, group_id=self.id, group_admin=True
        )
        if admin_of.first():
            return True
        return False

    __repr__ = __str__


class GroupMessage(dbMixin, db.Model):
    __tablename__ = "group_messages"

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))
    group = db.relationship("Group")
    sender_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    sender = db.relationship("User")
    text = db.Column(db.Text, unique=False, nullable=True)
    created_at = db.Column(
        db.DateTime, default=func.current_timestamp()
    )

    def __str__(self):
        return f"{self.group.name} -> {self.created_at}"

    __repr__ = __str__


class GroupPairReveals(dbMixin, db.Model):
    __tablename__ = "group_pair_reveals"

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))
    group = db.relationship("Group")
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    user = db.relationship("User")
    timestamp = db.Column(db.DateTime)

    def __str__(self):
        return f"{self.group.name} -> {self.timestamp}"

    __repr__ = __str__


class Pair(dbMixin, db.Model):
    __tablename__ = "pairs"

    id = db.Column(db.Integer, primary_key=True)
    channel_id = db.Column(UUID(as_uuid=True), default=uuid4, unique=True)
    timestamp = db.Column(db.DateTime)
    emailed = db.Column(db.Boolean, default=False)
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))
    giver_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    receiver_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    group = db.relationship("Group", backref="pairs")
    giver = db.relationship("User", foreign_keys=[giver_id])
    receiver = db.relationship("User", foreign_keys=[receiver_id])


class PairCreationStatus(dbMixin, db.Model):
    __tablename__ = "pair_creation_statuses"

    class Status(Enum):
        creating = 0
        finished = 1

    id = db.Column(db.Integer, primary_key=True)
    group_id = db.Column(db.Integer, db.ForeignKey("groups.id"))
    group = db.relationship("Group")
    initiator_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    initiator = db.relationship("User")
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.Enum(Status))


class Task(dbMixin, db.Model):
    __tablename__ = "tasks"

    class TaskStatus(Enum):
        starting = 0
        processing = 1
        finished = 2

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(200), default="unnamed_task")
    payload = db.Column(db.JSON)
    error = db.Column(db.Text)
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.Enum(TaskStatus))

    def __str__(self):
        return self.name


class Message(dbMixin, db.Model):
    __tablename__ = "messages"

    id = db.Column(db.Integer, primary_key=True)
    pair_channel_id = db.Column(UUID(as_uuid=True), db.ForeignKey("pairs.channel_id"))
    sender_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    receiver_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    text = db.Column(db.Text, unique=False, nullable=True)
    created_at = db.Column(db.DateTime, default=func.current_timestamp())

    def __str__(self):
        return f"{self.created_at}:{self.sender_id} -> {self.receiver_id}"


class GroupMessageRead(db.Model):
    """Newest group chat message a user has seen, for unread counts"""

    __tablename__ = "group_message_reads"

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    group_id = db.Column(
        db.Integer, db.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True
    )
    last_read_at = db.Column(db.DateTime, nullable=False)


class PairMessageRead(db.Model):
    """Newest santa/santee message a user has seen in a pair channel, for unread counts"""

    __tablename__ = "pair_message_reads"

    user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    channel_id = db.Column(
        UUID(as_uuid=True),
        db.ForeignKey("pairs.channel_id", ondelete="CASCADE"),
        primary_key=True,
    )
    last_read_at = db.Column(db.DateTime, nullable=False)


class EmailInvite(dbMixin, db.Model):
    # This is for email invites to people who haven't already signed up
    # We need to remember what group they were invited to
    # When they do sign up, we need to
    # 1. add them to that group
    # 2. redirect them to the my groups page
    # all from the sign up view, which means we need to check this table in that view
    # and drop the entry for this email after we have created an account for that email

    __tablename__ = "email_invites"

    INVITE_PREFIX = {"admin": "ADMIN", "group": "GROUP"}

    id = db.Column(db.Integer, primary_key=True)
    timestamp = db.Column(db.DateTime)
    code = db.Column(db.String(20), unique=True, nullable=True)
    payload = db.Column(db.JSON)
    invited_email = db.Column(db.String(120), nullable=False)

    def __str__(self):
        return self.invited_email

    @classmethod
    def generate_code(cls, type):
        return f"{EmailInvite.INVITE_PREFIX[type]}-{str(uuid4())[:8].upper()}"

    __repr__ = __str__


class PasswordReset(dbMixin, db.Model):
    __tablename__ = "password_resets"

    class ResetStatus(Enum):
        resetting = 0
        finished = 1

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    user = db.relationship("User")
    started_at = db.Column(db.DateTime)
    finished_at = db.Column(db.DateTime)
    status = db.Column(db.Enum(ResetStatus))


class Issue(dbMixin, db.Model):
    __tablename__ = "issues"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), primary_key=True)
    title = db.Column(db.String(150), unique=False, nullable=False)
    description = db.Column(db.Text(), unique=False, nullable=False)
    created_at = db.Column(db.DateTime, default=func.current_timestamp())
    updated_at = db.Column(
        db.DateTime, default=func.current_timestamp(), onupdate=func.current_timestamp()
    )

    def __str__(self):
        return f"{self.title} >--< #{self.description}"

    __repr__ = __str__


class Wishlist(dbMixin, db.Model):
    """
    A list of gift ideas. Either owned by a user, or anonymous and controlled by whoever
    holds its edit token (only the token's SHA-256 is stored). Anonymous lists expire
    30 days after their last edit and can still be claimed for 7 days after that.
    """

    __tablename__ = "wishlists"

    # Who can open the list by its slug. Separately, an owner can show a list to their
    # Secret Santa in chosen groups (WishlistGroupShare), whatever its visibility
    VISIBILITIES = ("private", "link")

    id = db.Column(db.Integer, primary_key=True)
    slug = db.Column(db.String(16), unique=True, nullable=False)
    owner_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True
    )
    owner = db.relationship("User")
    # Unique so the private edit link (which carries the token) finds exactly one list
    edit_token_hash = db.Column(db.String(64), nullable=True, unique=True)
    title = db.Column(db.String(80), nullable=False)
    visibility = db.Column(
        db.String(10), nullable=False, default="link", server_default="link"
    )
    expires_at = db.Column(db.DateTime, nullable=True, index=True)
    deleted_at = db.Column(db.DateTime, nullable=True)
    created_ip_hash = db.Column(db.String(64), nullable=True)
    created_at = db.Column(db.DateTime, default=func.current_timestamp(), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )
    items = db.relationship(
        "WishlistItem",
        backref="wishlist",
        order_by="WishlistItem.position",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    santa_shares = db.relationship(
        "WishlistGroupShare",
        backref="wishlist",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    __table_args__ = (
        db.CheckConstraint(
            "visibility IN ('private', 'link')", name="ck_wishlists_visibility"
        ),
        db.CheckConstraint(
            "owner_user_id IS NOT NULL OR edit_token_hash IS NOT NULL",
            name="ck_wishlists_has_owner",
        ),
    )

    def __str__(self):
        return f"{self.title} ({self.slug})"

    __repr__ = __str__


class WishlistItem(dbMixin, db.Model):
    __tablename__ = "wishlist_items"

    UNFURL_STATUSES = ("ok", "partial", "blocked")

    id = db.Column(db.Integer, primary_key=True)
    wishlist_id = db.Column(
        db.Integer,
        db.ForeignKey("wishlists.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    url = db.Column(db.Text, nullable=False)
    normalized_url = db.Column(db.Text, nullable=False)
    title = db.Column(db.String(120), nullable=False)
    note = db.Column(db.String(500), nullable=True)
    image_url = db.Column(db.Text, nullable=True)
    # In the currency's minor unit (cents for USD, whole yen for JPY)
    price_cents = db.Column(db.Integer, nullable=True)
    currency = db.Column(db.String(3), nullable=True)
    site_name = db.Column(db.String(80), nullable=True)
    favicon_url = db.Column(db.Text, nullable=True)
    # Name of a built-in illustration drawn by the frontend, e.g. "headphones", shown when
    # there's no image_url. Not checked against a list: unknown names get a default drawing
    artwork = db.Column(db.String(32), nullable=True)
    position = db.Column(db.Integer, nullable=False, default=0)
    unfurl_status = db.Column(db.String(10), nullable=False, default="ok")
    created_at = db.Column(db.DateTime, default=func.current_timestamp(), nullable=False)
    updated_at = db.Column(
        db.DateTime,
        default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        nullable=False,
    )

    def __str__(self):
        return self.title

    __repr__ = __str__


class WishlistGroupShare(db.Model):
    """
    Show this wishlist to the owner's Secret Santa in this group: whoever has the owner
    as their santee in the group's latest draw, while both are still members. Worked out
    on each read, so a redraw hands the list to the new santa automatically.
    """

    __tablename__ = "wishlist_group_shares"

    wishlist_id = db.Column(
        db.Integer, db.ForeignKey("wishlists.id", ondelete="CASCADE"), primary_key=True
    )
    group_id = db.Column(
        db.Integer, db.ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True, index=True
    )
    group = db.relationship("Group")
    created_at = db.Column(db.DateTime, default=func.current_timestamp(), nullable=False)


class WishlistReport(dbMixin, db.Model):
    """Someone flagged a public wishlist (spam, scams, abuse). Reviewed in /admin."""

    __tablename__ = "wishlist_reports"

    REASONS = ("spam", "scam", "offensive", "other")

    id = db.Column(db.Integer, primary_key=True)
    wishlist_id = db.Column(
        db.Integer,
        db.ForeignKey("wishlists.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    wishlist = db.relationship("Wishlist")
    reason = db.Column(db.String(20), nullable=False)
    details = db.Column(db.String(1000), nullable=True)
    reporter_user_id = db.Column(
        db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    reporter_ip_hash = db.Column(db.String(64), nullable=True)
    resolved = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_at = db.Column(db.DateTime, default=func.current_timestamp(), nullable=False)

    def __str__(self):
        return f"{self.reason}: wishlist #{self.wishlist_id}"

    __repr__ = __str__


###########################################################
#              MATERIALIZED VIEWS                         #
###########################################################
