"""Include the latest CDC year-end cumulative counts in published curves."""
import uuid

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0036_official_annual_cases"
down_revision = "0035_realtime_monitor_state"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("public_disease_series", sa.Column("official_annual_cases", JSONB()))
    op.get_bind().execute(sa.text("""
        INSERT INTO publish_dirty (line, scope_key, source_task_uuid, marked_at)
        SELECT 'surveillance', 'US', :task, CURRENT_TIMESTAMP
        WHERE EXISTS (SELECT 1 FROM public_disease_series WHERE country_code = 'US')
    """), {"task": str(uuid.uuid4())})


def downgrade():
    op.drop_column("public_disease_series", "official_annual_cases")
