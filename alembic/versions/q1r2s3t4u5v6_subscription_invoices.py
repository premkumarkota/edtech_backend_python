"""student_subscriptions invoice columns + invoice number sequence

Revision ID: q1r2s3t4u5v6
Revises: p0q1r2s3t4u5
Create Date: 2026-11-28
"""
from alembic import op


revision = "q1r2s3t4u5v6"
down_revision = "p0q1r2s3t4u5"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("invoice_number", "VARCHAR(40)"),
    ("invoice_issued_at", "TIMESTAMPTZ"),
    ("invoice_email_status", "VARCHAR(20)"),
    ("invoice_email_error", "TEXT"),
    ("invoice_emailed_to", "VARCHAR(255)"),
    ("invoice_emailed_at", "TIMESTAMPTZ"),
)


def upgrade():
    for col, typ in _COLUMNS:
        op.execute(f"ALTER TABLE student_subscriptions ADD COLUMN IF NOT EXISTS {col} {typ}")
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS uq_student_subscriptions_invoice_number "
        "ON student_subscriptions (invoice_number)"
    )
    op.execute("CREATE SEQUENCE IF NOT EXISTS subscription_invoice_seq START 1")


def downgrade():
    op.execute("DROP SEQUENCE IF EXISTS subscription_invoice_seq")
    op.execute("DROP INDEX IF EXISTS uq_student_subscriptions_invoice_number")
    for col, _ in _COLUMNS:
        op.drop_column("student_subscriptions", col)
