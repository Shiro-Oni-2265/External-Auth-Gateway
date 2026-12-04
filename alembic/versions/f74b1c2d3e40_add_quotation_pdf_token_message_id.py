"""Ensure quotation_pdf_tokens has the message_id column on existing databases."""

from alembic import op
import sqlalchemy as sa

revision = "f74b1c2d3e40"
down_revision = "e63a9b4c2d10"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "quotation_pdf_tokens" not in set(inspector.get_table_names()):
        return
    cols = {col["name"] for col in inspector.get_columns("quotation_pdf_tokens")}
    if "message_id" not in cols:
        op.add_column(
            "quotation_pdf_tokens",
            sa.Column("message_id", sa.Integer(), nullable=True),
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "quotation_pdf_tokens" not in set(inspector.get_table_names()):
        return
    cols = {col["name"] for col in inspector.get_columns("quotation_pdf_tokens")}
    if "message_id" in cols:
        with op.batch_alter_table("quotation_pdf_tokens") as batch_op:
            batch_op.drop_column("message_id")
