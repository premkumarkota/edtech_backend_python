"""home tuition leads MVP: leads, lead plans, wallets, purchases, unlocks, city aliases,
teacher location columns, lead invoice sequence

Revision ID: r2s3t4u5v6w7
Revises: q1r2s3t4u5v6
Create Date: 2026-11-30
"""
from alembic import op


revision = "r2s3t4u5v6w7"
down_revision = "q1r2s3t4u5v6"
branch_labels = None
depends_on = None

_TEACHER_COLUMNS = (
    ("latitude", "NUMERIC(9,6)"),
    ("longitude", "NUMERIC(9,6)"),
    ("city", "VARCHAR(100)"),
    ("locality", "VARCHAR(150)"),
    ("pin_code", "VARCHAR(10)"),
)


def upgrade():
    for col, typ in _TEACHER_COLUMNS:
        op.execute(f"ALTER TABLE teacher_profiles ADD COLUMN IF NOT EXISTS {col} {typ}")
    op.execute("CREATE INDEX IF NOT EXISTS ix_teacher_profiles_city ON teacher_profiles (city)")

    op.execute("""
    CREATE TABLE IF NOT EXISTS home_tuition_leads (
        id SERIAL PRIMARY KEY,
        student_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        category_id INTEGER NOT NULL REFERENCES categories(id),
        class_or_course VARCHAR(100) NOT NULL,
        subjects JSONB NOT NULL DEFAULT '[]',
        preferred_times JSONB NOT NULL DEFAULT '[]',
        tutor_gender_pref VARCHAR(10) NOT NULL DEFAULT 'any',
        budget_per_month NUMERIC(10,2),
        note VARCHAR(300),
        latitude NUMERIC(9,6) NOT NULL,
        longitude NUMERIC(9,6) NOT NULL,
        city VARCHAR(100) NOT NULL,
        locality VARCHAR(150),
        pin_code VARCHAR(10),
        status VARCHAR(20) NOT NULL DEFAULT 'open',
        assigned_teacher_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        assigned_at TIMESTAMPTZ,
        release_count INTEGER NOT NULL DEFAULT 0,
        consent_at TIMESTAMPTZ NOT NULL,
        guardian_consent_at TIMESTAMPTZ,
        posted_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        open_until TIMESTAMPTZ NOT NULL,
        closed_at TIMESTAMPTZ,
        close_reason VARCHAR(200),
        closed_by VARCHAR(10),
        found_via_mymentor BOOLEAN,
        updated_at TIMESTAMPTZ DEFAULT now()
    )""")
    for name, cols in (
        ("ix_home_tuition_leads_student_id", "student_id"),
        ("ix_home_tuition_leads_category_id", "category_id"),
        ("ix_home_tuition_leads_city", "city"),
        ("ix_home_tuition_leads_status", "status"),
        ("ix_home_tuition_leads_assigned_teacher_id", "assigned_teacher_id"),
        ("ix_home_tuition_leads_match", "status, category_id, city"),
    ):
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON home_tuition_leads ({cols})")

    op.execute("""
    CREATE TABLE IF NOT EXISTS lead_plans (
        id SERIAL PRIMARY KEY,
        name VARCHAR(100) NOT NULL,
        description TEXT,
        price NUMERIC(10,2) NOT NULL,
        credits INTEGER NOT NULL,
        validity_days INTEGER NOT NULL,
        is_popular BOOLEAN NOT NULL DEFAULT false,
        display_order INTEGER NOT NULL DEFAULT 0,
        is_active BOOLEAN NOT NULL DEFAULT true,
        created_at TIMESTAMPTZ DEFAULT now(),
        updated_at TIMESTAMPTZ DEFAULT now()
    )""")

    op.execute("""
    CREATE TABLE IF NOT EXISTS teacher_lead_wallets (
        id SERIAL PRIMARY KEY,
        teacher_id INTEGER NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
        credits_balance INTEGER NOT NULL DEFAULT 0,
        expires_at TIMESTAMPTZ,
        expiry_reminder_sent_at TIMESTAMPTZ,
        updated_at TIMESTAMPTZ DEFAULT now()
    )""")

    op.execute("""
    CREATE TABLE IF NOT EXISTS teacher_lead_purchases (
        id SERIAL PRIMARY KEY,
        teacher_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        plan_id INTEGER NOT NULL REFERENCES lead_plans(id),
        plan_name VARCHAR(100) NOT NULL,
        credits INTEGER NOT NULL,
        validity_days INTEGER NOT NULL,
        amount NUMERIC(10,2) NOT NULL,
        status VARCHAR(20) NOT NULL DEFAULT 'pending',
        razorpay_order_id VARCHAR(100) NOT NULL UNIQUE,
        razorpay_payment_id VARCHAR(100) UNIQUE,
        paid_at TIMESTAMPTZ,
        wallet_expires_at TIMESTAMPTZ,
        invoice_number VARCHAR(40) UNIQUE,
        invoice_issued_at TIMESTAMPTZ,
        invoice_email_status VARCHAR(20),
        invoice_email_error TEXT,
        invoice_emailed_to VARCHAR(255),
        invoice_emailed_at TIMESTAMPTZ,
        created_at TIMESTAMPTZ DEFAULT now(),
        updated_at TIMESTAMPTZ DEFAULT now()
    )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_teacher_lead_purchases_teacher_id ON teacher_lead_purchases (teacher_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_teacher_lead_purchases_status ON teacher_lead_purchases (status)")

    op.execute("""
    CREATE TABLE IF NOT EXISTS lead_unlocks (
        id SERIAL PRIMARY KEY,
        lead_id INTEGER NOT NULL REFERENCES home_tuition_leads(id) ON DELETE CASCADE,
        teacher_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        unlocked_at TIMESTAMPTZ NOT NULL DEFAULT now(),
        released_at TIMESTAMPTZ,
        refunded_at TIMESTAMPTZ,
        refund_reason VARCHAR(300),
        refunded_by INTEGER REFERENCES users(id),
        CONSTRAINT uq_lead_unlock_lead_teacher UNIQUE (lead_id, teacher_id)
    )""")
    op.execute("CREATE INDEX IF NOT EXISTS ix_lead_unlocks_lead_id ON lead_unlocks (lead_id)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_lead_unlocks_teacher_id ON lead_unlocks (teacher_id)")

    op.execute("""
    CREATE TABLE IF NOT EXISTS city_aliases (
        id SERIAL PRIMARY KEY,
        alias VARCHAR(100) NOT NULL UNIQUE,
        city VARCHAR(100) NOT NULL,
        created_at TIMESTAMPTZ DEFAULT now()
    )""")

    op.execute("CREATE SEQUENCE IF NOT EXISTS lead_invoice_seq START 1")


def downgrade():
    op.execute("DROP SEQUENCE IF EXISTS lead_invoice_seq")
    for t in ("city_aliases", "lead_unlocks", "teacher_lead_purchases",
              "teacher_lead_wallets", "lead_plans", "home_tuition_leads"):
        op.execute(f"DROP TABLE IF EXISTS {t}")
    op.execute("DROP INDEX IF EXISTS ix_teacher_profiles_city")
    for col, _ in _TEACHER_COLUMNS:
        op.drop_column("teacher_profiles", col)
