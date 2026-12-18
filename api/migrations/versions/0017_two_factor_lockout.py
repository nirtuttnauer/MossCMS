"""Count wrong second-step codes per account and lock the account's code step after too many."""

from alembic import op
import sqlalchemy as sa

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("mfa_failures", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("users", sa.Column("mfa_locked_until", sa.DateTime(), nullable=True))


def downgrade():
    for name in ("mfa_locked_until", "mfa_failures"):
        op.drop_column("users", name)
