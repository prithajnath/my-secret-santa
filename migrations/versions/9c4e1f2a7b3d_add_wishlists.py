"""add wishlists

Revision ID: 9c4e1f2a7b3d
Revises: 84b3f5735737
Create Date: 2026-12-02 16:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = '9c4e1f2a7b3d'
down_revision = '84b3f5735737'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wishlists',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('slug', sa.String(length=16), nullable=False),
        sa.Column('owner_user_id', sa.Integer(), nullable=True),
        sa.Column('edit_token_hash', sa.String(length=64), nullable=True),
        sa.Column('title', sa.String(length=80), nullable=False),
        sa.Column('visibility', sa.String(length=10), server_default='link', nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=True),
        sa.Column('deleted_at', sa.DateTime(), nullable=True),
        sa.Column('created_ip_hash', sa.String(length=64), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "visibility IN ('private', 'link', 'profile')", name='ck_wishlists_visibility'
        ),
        sa.CheckConstraint(
            'owner_user_id IS NOT NULL OR edit_token_hash IS NOT NULL',
            name='ck_wishlists_has_owner',
        ),
        sa.ForeignKeyConstraint(['owner_user_id'], ['users.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('slug'),
    )
    op.create_index('ix_wishlists_owner_user_id', 'wishlists', ['owner_user_id'])
    op.create_index('ix_wishlists_expires_at', 'wishlists', ['expires_at'])

    op.create_table(
        'wishlist_items',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('wishlist_id', sa.Integer(), nullable=False),
        sa.Column('url', sa.Text(), nullable=False),
        sa.Column('normalized_url', sa.Text(), nullable=False),
        sa.Column('title', sa.String(length=120), nullable=False),
        sa.Column('note', sa.String(length=500), nullable=True),
        sa.Column('image_url', sa.Text(), nullable=True),
        sa.Column('price_cents', sa.Integer(), nullable=True),
        sa.Column('currency', sa.String(length=3), nullable=True),
        sa.Column('site_name', sa.String(length=80), nullable=True),
        sa.Column('favicon_url', sa.Text(), nullable=True),
        sa.Column('position', sa.Integer(), nullable=False),
        sa.Column('unfurl_status', sa.String(length=10), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['wishlist_id'], ['wishlists.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_wishlist_items_wishlist_id', 'wishlist_items', ['wishlist_id'])

    op.create_table(
        'wishlist_reports',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('wishlist_id', sa.Integer(), nullable=False),
        sa.Column('reason', sa.String(length=20), nullable=False),
        sa.Column('details', sa.String(length=1000), nullable=True),
        sa.Column('reporter_user_id', sa.Integer(), nullable=True),
        sa.Column('reporter_ip_hash', sa.String(length=64), nullable=True),
        sa.Column('resolved', sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['wishlist_id'], ['wishlists.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['reporter_user_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_wishlist_reports_wishlist_id', 'wishlist_reports', ['wishlist_id'])


def downgrade():
    op.drop_index('ix_wishlist_reports_wishlist_id', table_name='wishlist_reports')
    op.drop_table('wishlist_reports')
    op.drop_index('ix_wishlist_items_wishlist_id', table_name='wishlist_items')
    op.drop_table('wishlist_items')
    op.drop_index('ix_wishlists_expires_at', table_name='wishlists')
    op.drop_index('ix_wishlists_owner_user_id', table_name='wishlists')
    op.drop_table('wishlists')
