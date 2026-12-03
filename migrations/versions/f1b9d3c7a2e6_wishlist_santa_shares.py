"""share wishlists with your secret santa per group; drop 'profile' visibility

Revision ID: f1b9d3c7a2e6
Revises: e3a8c6d2f915
Create Date: 2026-12-02 20:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'f1b9d3c7a2e6'
down_revision = 'e3a8c6d2f915'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'wishlist_group_shares',
        sa.Column('wishlist_id', sa.Integer(), nullable=False),
        sa.Column('group_id', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['wishlist_id'], ['wishlists.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['group_id'], ['groups.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('wishlist_id', 'group_id'),
    )
    op.create_index(
        'ix_wishlist_group_shares_group_id', 'wishlist_group_shares', ['group_id']
    )
    # 'profile' lists were visible to group mates; the closest remaining setting is 'link'
    op.execute("UPDATE wishlists SET visibility = 'link' WHERE visibility = 'profile'")
    op.drop_constraint('ck_wishlists_visibility', 'wishlists', type_='check')
    op.create_check_constraint(
        'ck_wishlists_visibility', 'wishlists', "visibility IN ('private', 'link')"
    )


def downgrade():
    op.drop_constraint('ck_wishlists_visibility', 'wishlists', type_='check')
    op.create_check_constraint(
        'ck_wishlists_visibility', 'wishlists', "visibility IN ('private', 'link', 'profile')"
    )
    op.drop_index('ix_wishlist_group_shares_group_id', table_name='wishlist_group_shares')
    op.drop_table('wishlist_group_shares')
