"""Add binding_id to outbox and move legacy sending rows to delivery_unknown."""

import sqlalchemy as sa
from alembic import op

revision = "e63a9b4c2d10"
down_revision = "d52f7c1a9e30"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "outbox" in tables:
        cols = {c["name"] for c in insp.get_columns("outbox")}
        if "binding_id" not in cols:
            op.add_column("outbox", sa.Column("binding_id", sa.String(128), nullable=True))
        op.execute(sa.text("UPDATE outbox SET status = 'delivery_unknown' WHERE status = 'sending'"))


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    tables = set(insp.get_table_names())
    if "outbox" in tables:
        cols = {c["name"] for c in insp.get_columns("outbox")}
        if "binding_id" in cols:
            with op.batch_alter_table("outbox") as batch_op:
                batch_op.drop_column("binding_id")
