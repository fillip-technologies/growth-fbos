"""baseline control tables

The tables as they stood before the approval engine (C4.0). Until now they were created by
create_all when the service started; from here on, migrations change them.

Revision ID: f16aec0f306b
Revises: 
Create Date: 2026-12-08 16:03:26.059985+00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import database.types


revision: str = 'f16aec0f306b'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Control's tables were made by create_all at startup until now: create only those missing,
    # so this runs the same on a fresh database and on one that already has them.
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if 'approval_delegations' not in existing:
        op.create_table('approval_delegations',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('from_user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('to_user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('request_types', sa.String(length=255), nullable=False),
        sa.Column('valid_from', sa.DateTime(timezone=True), nullable=False),
        sa.Column('valid_to', sa.DateTime(timezone=True), nullable=False),
        sa.Column('reason', sa.String(length=255), nullable=True),
        sa.Column('created_by', database.types.UUIDType(length=36), nullable=True),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_approval_delegations_from_user_id'), 'approval_delegations', ['from_user_id'], unique=False)
        op.create_index(op.f('ix_approval_delegations_organization_id'), 'approval_delegations', ['organization_id'], unique=False)
        op.create_index(op.f('ix_approval_delegations_to_user_id'), 'approval_delegations', ['to_user_id'], unique=False)
    if 'approval_policies' not in existing:
        op.create_table('approval_policies',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('code', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=False),
        sa.Column('request_type', sa.String(length=100), nullable=False),
        sa.Column('condition', sa.JSON(), nullable=True),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('version_no', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('organization_id', 'code', name='uq_approval_policies_org_code')
        )
        op.create_index(op.f('ix_approval_policies_code'), 'approval_policies', ['code'], unique=False)
        op.create_index(op.f('ix_approval_policies_organization_id'), 'approval_policies', ['organization_id'], unique=False)
        op.create_index(op.f('ix_approval_policies_request_type'), 'approval_policies', ['request_type'], unique=False)
        op.create_index(op.f('ix_approval_policies_status'), 'approval_policies', ['status'], unique=False)
        op.create_index(op.f('ix_approval_policies_subject_type'), 'approval_policies', ['subject_type'], unique=False)
    if 'sla_policies' not in existing:
        op.create_table('sla_policies',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('code', sa.String(length=100), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=False),
        sa.Column('metric', sa.String(length=50), nullable=False),
        sa.Column('condition', sa.JSON(), nullable=False),
        sa.Column('priority', sa.Integer(), nullable=False),
        sa.Column('target_minutes', sa.Integer(), nullable=False),
        sa.Column('calendar_mode', sa.String(length=50), nullable=False),
        sa.Column('start_on', sa.String(length=100), nullable=False),
        sa.Column('stop_on', sa.JSON(), nullable=False),
        sa.Column('pause_on', sa.JSON(), nullable=True),
        sa.Column('thresholds', sa.JSON(), nullable=False),
        sa.Column('escalation_levels', sa.JSON(), nullable=False),
        sa.Column('version_no', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('organization_id', 'code', name='uq_sla_policies_org_code')
        )
        op.create_index(op.f('ix_sla_policies_code'), 'sla_policies', ['code'], unique=False)
        op.create_index(op.f('ix_sla_policies_organization_id'), 'sla_policies', ['organization_id'], unique=False)
        op.create_index(op.f('ix_sla_policies_status'), 'sla_policies', ['status'], unique=False)
        op.create_index(op.f('ix_sla_policies_subject_type'), 'sla_policies', ['subject_type'], unique=False)
    if 'approval_policy_steps' not in existing:
        op.create_table('approval_policy_steps',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('policy_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('mode', sa.String(length=50), nullable=False),
        sa.Column('approver_selector', sa.JSON(), nullable=False),
        sa.Column('quorum', sa.String(length=50), nullable=False),
        sa.Column('min_approvals', sa.Integer(), nullable=False),
        sa.Column('skip_condition', sa.JSON(), nullable=True),
        sa.Column('allow_delegation', sa.Boolean(), nullable=False),
        sa.Column('sla_policy_code', sa.String(length=100), nullable=True),
        sa.ForeignKeyConstraint(['policy_id'], ['approval_policies.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_approval_policy_steps_policy_id'), 'approval_policy_steps', ['policy_id'], unique=False)
    if 'approval_requests' not in existing:
        op.create_table('approval_requests',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('policy_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('previous_request_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=False),
        sa.Column('subject_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('subject_version', sa.String(length=50), nullable=True),
        sa.Column('request_type', sa.String(length=100), nullable=False),
        sa.Column('title', sa.String(length=255), nullable=False),
        sa.Column('context', sa.JSON(), nullable=True),
        sa.Column('requested_by', database.types.UUIDType(length=36), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('priority', sa.String(length=50), nullable=False),
        sa.Column('policy_version', sa.Integer(), nullable=False),
        sa.Column('idempotency_key', sa.String(length=255), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('decided_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('scope_path', sa.String(length=255), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['policy_id'], ['approval_policies.id'], ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['previous_request_id'], ['approval_requests.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('organization_id', 'idempotency_key', name='uq_approval_requests_org_idempotency_key')
        )
        op.create_index(op.f('ix_approval_requests_idempotency_key'), 'approval_requests', ['idempotency_key'], unique=False)
        op.create_index(op.f('ix_approval_requests_organization_id'), 'approval_requests', ['organization_id'], unique=False)
        op.create_index(op.f('ix_approval_requests_policy_id'), 'approval_requests', ['policy_id'], unique=False)
        op.create_index(op.f('ix_approval_requests_previous_request_id'), 'approval_requests', ['previous_request_id'], unique=False)
        op.create_index(op.f('ix_approval_requests_request_type'), 'approval_requests', ['request_type'], unique=False)
        op.create_index(op.f('ix_approval_requests_requested_by'), 'approval_requests', ['requested_by'], unique=False)
        op.create_index(op.f('ix_approval_requests_scope_path'), 'approval_requests', ['scope_path'], unique=False)
        op.create_index(op.f('ix_approval_requests_status'), 'approval_requests', ['status'], unique=False)
        op.create_index(op.f('ix_approval_requests_subject_id'), 'approval_requests', ['subject_id'], unique=False)
        op.create_index(op.f('ix_approval_requests_subject_type'), 'approval_requests', ['subject_type'], unique=False)
    if 'sla_instances' not in existing:
        op.create_table('sla_instances',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('policy_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('organization_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=False),
        sa.Column('subject_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('metric', sa.String(length=50), nullable=False),
        sa.Column('state', sa.String(length=50), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('due_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('target_minutes', sa.Integer(), nullable=False),
        sa.Column('paused_minutes', sa.Integer(), nullable=False),
        sa.Column('consumed_pct', sa.Numeric(precision=6, scale=2), nullable=False),
        sa.Column('elapsed_business_minutes', sa.Integer(), nullable=False),
        sa.Column('current_escalation_level', sa.Integer(), nullable=False),
        sa.Column('breached_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('met_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('pauses', sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(['policy_id'], ['sla_policies.id'], ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_sla_instances_due_at'), 'sla_instances', ['due_at'], unique=False)
        op.create_index(op.f('ix_sla_instances_organization_id'), 'sla_instances', ['organization_id'], unique=False)
        op.create_index(op.f('ix_sla_instances_policy_id'), 'sla_instances', ['policy_id'], unique=False)
        op.create_index(op.f('ix_sla_instances_state'), 'sla_instances', ['state'], unique=False)
        op.create_index(op.f('ix_sla_instances_subject_id'), 'sla_instances', ['subject_id'], unique=False)
        op.create_index(op.f('ix_sla_instances_subject_type'), 'sla_instances', ['subject_type'], unique=False)
    if 'approval_steps' not in existing:
        op.create_table('approval_steps',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('request_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('seq', sa.Integer(), nullable=False),
        sa.Column('name', sa.String(length=255), nullable=False),
        sa.Column('mode', sa.String(length=50), nullable=False),
        sa.Column('quorum', sa.String(length=50), nullable=False),
        sa.Column('min_approvals', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('activated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['request_id'], ['approval_requests.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_approval_steps_request_id'), 'approval_steps', ['request_id'], unique=False)
        op.create_index(op.f('ix_approval_steps_status'), 'approval_steps', ['status'], unique=False)
    if 'sla_escalations' not in existing:
        op.create_table('sla_escalations',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('instance_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('subject_type', sa.String(length=100), nullable=False),
        sa.Column('subject_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('level', sa.Integer(), nullable=False),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('target_user_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('triggered_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('acknowledged_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['instance_id'], ['sla_instances.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_sla_escalations_instance_id'), 'sla_escalations', ['instance_id'], unique=False)
        op.create_index(op.f('ix_sla_escalations_status'), 'sla_escalations', ['status'], unique=False)
        op.create_index(op.f('ix_sla_escalations_subject_id'), 'sla_escalations', ['subject_id'], unique=False)
        op.create_index(op.f('ix_sla_escalations_subject_type'), 'sla_escalations', ['subject_type'], unique=False)
        op.create_index(op.f('ix_sla_escalations_target_user_id'), 'sla_escalations', ['target_user_id'], unique=False)
    if 'sla_exceptions' not in existing:
        op.create_table('sla_exceptions',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('instance_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('reason_code', sa.String(length=50), nullable=False),
        sa.Column('description', sa.Text(), nullable=False),
        sa.Column('effect', sa.String(length=50), nullable=False),
        sa.Column('extend_minutes', sa.Integer(), nullable=True),
        sa.Column('evidence_document_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('approval_request_id', database.types.UUIDType(length=36), nullable=True),
        sa.ForeignKeyConstraint(['instance_id'], ['sla_instances.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_sla_exceptions_approval_request_id'), 'sla_exceptions', ['approval_request_id'], unique=False)
        op.create_index(op.f('ix_sla_exceptions_instance_id'), 'sla_exceptions', ['instance_id'], unique=False)
        op.create_index(op.f('ix_sla_exceptions_status'), 'sla_exceptions', ['status'], unique=False)
    if 'approval_step_assignees' not in existing:
        op.create_table('approval_step_assignees',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('step_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('approver_user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('resolved_from', sa.String(length=50), nullable=False),
        sa.Column('delegated_from_user_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('status', sa.String(length=50), nullable=False),
        sa.Column('acted_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['step_id'], ['approval_steps.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_approval_step_assignees_approver_user_id'), 'approval_step_assignees', ['approver_user_id'], unique=False)
        op.create_index(op.f('ix_approval_step_assignees_status'), 'approval_step_assignees', ['status'], unique=False)
        op.create_index(op.f('ix_approval_step_assignees_step_id'), 'approval_step_assignees', ['step_id'], unique=False)
    if 'approval_decisions' not in existing:
        op.create_table('approval_decisions',
        sa.Column('id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('request_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('step_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('assignee_id', database.types.UUIDType(length=36), nullable=True),
        sa.Column('actor_user_id', database.types.UUIDType(length=36), nullable=False),
        sa.Column('decision', sa.String(length=50), nullable=False),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('ip', sa.String(length=45), nullable=True),
        sa.Column('acted_at', sa.DateTime(timezone=True), server_default=sa.text('(CURRENT_TIMESTAMP)'), nullable=False),
        sa.ForeignKeyConstraint(['assignee_id'], ['approval_step_assignees.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['request_id'], ['approval_requests.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['step_id'], ['approval_steps.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index(op.f('ix_approval_decisions_actor_user_id'), 'approval_decisions', ['actor_user_id'], unique=False)
        op.create_index(op.f('ix_approval_decisions_assignee_id'), 'approval_decisions', ['assignee_id'], unique=False)
        op.create_index(op.f('ix_approval_decisions_request_id'), 'approval_decisions', ['request_id'], unique=False)
        op.create_index(op.f('ix_approval_decisions_step_id'), 'approval_decisions', ['step_id'], unique=False)


def downgrade() -> None:
    # ### commands auto generated by Alembic - please adjust! ###
    op.drop_index(op.f('ix_approval_decisions_step_id'), table_name='approval_decisions')
    op.drop_index(op.f('ix_approval_decisions_request_id'), table_name='approval_decisions')
    op.drop_index(op.f('ix_approval_decisions_assignee_id'), table_name='approval_decisions')
    op.drop_index(op.f('ix_approval_decisions_actor_user_id'), table_name='approval_decisions')
    op.drop_table('approval_decisions')
    op.drop_index(op.f('ix_approval_step_assignees_step_id'), table_name='approval_step_assignees')
    op.drop_index(op.f('ix_approval_step_assignees_status'), table_name='approval_step_assignees')
    op.drop_index(op.f('ix_approval_step_assignees_approver_user_id'), table_name='approval_step_assignees')
    op.drop_table('approval_step_assignees')
    op.drop_index(op.f('ix_sla_exceptions_status'), table_name='sla_exceptions')
    op.drop_index(op.f('ix_sla_exceptions_instance_id'), table_name='sla_exceptions')
    op.drop_index(op.f('ix_sla_exceptions_approval_request_id'), table_name='sla_exceptions')
    op.drop_table('sla_exceptions')
    op.drop_index(op.f('ix_sla_escalations_target_user_id'), table_name='sla_escalations')
    op.drop_index(op.f('ix_sla_escalations_subject_type'), table_name='sla_escalations')
    op.drop_index(op.f('ix_sla_escalations_subject_id'), table_name='sla_escalations')
    op.drop_index(op.f('ix_sla_escalations_status'), table_name='sla_escalations')
    op.drop_index(op.f('ix_sla_escalations_instance_id'), table_name='sla_escalations')
    op.drop_table('sla_escalations')
    op.drop_index(op.f('ix_approval_steps_status'), table_name='approval_steps')
    op.drop_index(op.f('ix_approval_steps_request_id'), table_name='approval_steps')
    op.drop_table('approval_steps')
    op.drop_index(op.f('ix_sla_instances_subject_type'), table_name='sla_instances')
    op.drop_index(op.f('ix_sla_instances_subject_id'), table_name='sla_instances')
    op.drop_index(op.f('ix_sla_instances_state'), table_name='sla_instances')
    op.drop_index(op.f('ix_sla_instances_policy_id'), table_name='sla_instances')
    op.drop_index(op.f('ix_sla_instances_organization_id'), table_name='sla_instances')
    op.drop_index(op.f('ix_sla_instances_due_at'), table_name='sla_instances')
    op.drop_table('sla_instances')
    op.drop_index(op.f('ix_approval_requests_subject_type'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_subject_id'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_status'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_scope_path'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_requested_by'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_request_type'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_previous_request_id'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_policy_id'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_organization_id'), table_name='approval_requests')
    op.drop_index(op.f('ix_approval_requests_idempotency_key'), table_name='approval_requests')
    op.drop_table('approval_requests')
    op.drop_index(op.f('ix_approval_policy_steps_policy_id'), table_name='approval_policy_steps')
    op.drop_table('approval_policy_steps')
    op.drop_index(op.f('ix_sla_policies_subject_type'), table_name='sla_policies')
    op.drop_index(op.f('ix_sla_policies_status'), table_name='sla_policies')
    op.drop_index(op.f('ix_sla_policies_organization_id'), table_name='sla_policies')
    op.drop_index(op.f('ix_sla_policies_code'), table_name='sla_policies')
    op.drop_table('sla_policies')
    op.drop_index(op.f('ix_approval_policies_subject_type'), table_name='approval_policies')
    op.drop_index(op.f('ix_approval_policies_status'), table_name='approval_policies')
    op.drop_index(op.f('ix_approval_policies_request_type'), table_name='approval_policies')
    op.drop_index(op.f('ix_approval_policies_organization_id'), table_name='approval_policies')
    op.drop_index(op.f('ix_approval_policies_code'), table_name='approval_policies')
    op.drop_table('approval_policies')
    op.drop_index(op.f('ix_approval_delegations_to_user_id'), table_name='approval_delegations')
    op.drop_index(op.f('ix_approval_delegations_organization_id'), table_name='approval_delegations')
    op.drop_index(op.f('ix_approval_delegations_from_user_id'), table_name='approval_delegations')
    op.drop_table('approval_delegations')
    # ### end Alembic commands ###
