"""wishlist item artwork (built-in illustration name)

Revision ID: e3a8c6d2f915
Revises: b7d2e5a91c04
Create Date: 2026-12-02 19:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'e3a8c6d2f915'
down_revision = 'b7d2e5a91c04'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('wishlist_items', sa.Column('artwork', sa.String(length=32), nullable=True))


def downgrade():
    op.drop_column('wishlist_items', 'artwork')
