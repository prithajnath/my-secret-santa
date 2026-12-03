"""unique wishlist edit token, for private edit links

Revision ID: b7d2e5a91c04
Revises: 9c4e1f2a7b3d
Create Date: 2026-12-02 18:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = 'b7d2e5a91c04'
down_revision = '9c4e1f2a7b3d'
branch_labels = None
depends_on = None


def upgrade():
    op.create_unique_constraint(
        'wishlists_edit_token_hash_key', 'wishlists', ['edit_token_hash']
    )


def downgrade():
    op.drop_constraint('wishlists_edit_token_hash_key', 'wishlists', type_='unique')
