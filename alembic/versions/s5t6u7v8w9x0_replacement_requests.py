"""Add replacement_requests, and who asked for a download through the JSON API

Revision ID: s5t6u7v8w9x0
Revises: r4s5t6u7v8w9
Create Date: 2026-12-24
"""
from alembic import op
import sqlalchemy as sa

revision = 's5t6u7v8w9x0'
down_revision = 'r4s5t6u7v8w9'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'replacement_requests',
        sa.Column('id', sa.String(), nullable=False),
        sa.Column('song_id', sa.String(), nullable=False),
        sa.Column('title', sa.String(), nullable=False),
        sa.Column('artist', sa.String(), nullable=False),
        sa.Column('album', sa.String(), nullable=True),
        sa.Column('duration_seconds', sa.Integer(), nullable=True),
        sa.Column('track_id', sa.String(), nullable=True),
        sa.Column('reason', sa.String(), nullable=False),
        sa.Column('note', sa.Text(), nullable=True),
        sa.Column('requested_by', sa.String(), nullable=False),
        sa.Column('job_id', sa.String(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'ix_replacement_requests_song_id', 'replacement_requests', ['song_id'], unique=True
    )
    op.create_index('ix_replacement_requests_track_id', 'replacement_requests', ['track_id'])
    op.create_index('ix_replacement_requests_job_id', 'replacement_requests', ['job_id'])
    op.add_column('acquisition_jobs', sa.Column('requested_by', sa.String(), nullable=True))
    op.add_column('album_acquisition_jobs', sa.Column('requested_by', sa.String(), nullable=True))


def downgrade() -> None:
    op.drop_column('album_acquisition_jobs', 'requested_by')
    op.drop_column('acquisition_jobs', 'requested_by')
    op.drop_table('replacement_requests')
