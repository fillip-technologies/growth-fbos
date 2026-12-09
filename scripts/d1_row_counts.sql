-- D1: Read-only row counts before dropping dead/retired tables (Part D, C7, C8, C10/U5).
-- Run this against the shared MySQL server with `--force` if any optional table does not exist yet:
--   mysql --force -u <user> -p -h <host> < scripts/d1_row_counts.sql
-- Do NOT edit or run any DROP statements from this file; report the output back before D2/D3 or C10.

-- Insight (keep GovernancePolicy, PolicyAcknowledgement, ComplianceRequirement, ComplianceEvidence, AlertRule)
SELECT 'fbos_insight' AS db_name, 'dim_date' AS table_name, COUNT(*) AS row_count FROM fbos_insight.dim_date;
SELECT 'fbos_insight' AS db_name, 'dim_org_unit' AS table_name, COUNT(*) AS row_count FROM fbos_insight.dim_org_unit;
SELECT 'fbos_insight' AS db_name, 'fact_tasks' AS table_name, COUNT(*) AS row_count FROM fbos_insight.fact_tasks;
SELECT 'fbos_insight' AS db_name, 'fact_revenue' AS table_name, COUNT(*) AS row_count FROM fbos_insight.fact_revenue;

-- Communication (email/notification plumbing candidates)
SELECT 'fbos_communication' AS db_name, 'notification_templates' AS table_name, COUNT(*) AS row_count FROM fbos_communication.notification_templates;
SELECT 'fbos_communication' AS db_name, 'notification_channels' AS table_name, COUNT(*) AS row_count FROM fbos_communication.notification_channels;
SELECT 'fbos_communication' AS db_name, 'deliveries' AS table_name, COUNT(*) AS row_count FROM fbos_communication.deliveries;
SELECT 'fbos_communication' AS db_name, 'delivery_attempts' AS table_name, COUNT(*) AS row_count FROM fbos_communication.delivery_attempts;
SELECT 'fbos_communication' AS db_name, 'suppressions' AS table_name, COUNT(*) AS row_count FROM fbos_communication.suppressions;

-- Assets (partly unbuilt screens + event plumbing)
SELECT 'fbos_assets' AS db_name, 'license_seats' AS table_name, COUNT(*) AS row_count FROM fbos_assets.license_seats;
SELECT 'fbos_assets' AS db_name, 'credential_grants' AS table_name, COUNT(*) AS row_count FROM fbos_assets.credential_grants;
SELECT 'fbos_assets' AS db_name, 'vendor_contracts' AS table_name, COUNT(*) AS row_count FROM fbos_assets.vendor_contracts;
SELECT 'fbos_assets' AS db_name, 'outbox' AS table_name, COUNT(*) AS row_count FROM fbos_assets.outbox;
SELECT 'fbos_assets' AS db_name, 'idempotency_keys' AS table_name, COUNT(*) AS row_count FROM fbos_assets.idempotency_keys;
SELECT 'fbos_assets' AS db_name, 'processed_events' AS table_name, COUNT(*) AS row_count FROM fbos_assets.processed_events;

-- People (event plumbing)
SELECT 'fbos_people' AS db_name, 'outbox' AS table_name, COUNT(*) AS row_count FROM fbos_people.outbox;
SELECT 'fbos_people' AS db_name, 'idempotency_keys' AS table_name, COUNT(*) AS row_count FROM fbos_people.idempotency_keys;
SELECT 'fbos_people' AS db_name, 'processed_events' AS table_name, COUNT(*) AS row_count FROM fbos_people.processed_events;

-- Delivery: Part D drop candidates + C10/U5/C7 tables
SELECT 'fbos_delivery' AS db_name, 'work_dependencies' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.work_dependencies;
SELECT 'fbos_delivery' AS db_name, 'action_executions' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.action_executions;
SELECT 'fbos_delivery' AS db_name, 'work_unit_services' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.work_unit_services;
SELECT 'fbos_delivery' AS db_name, 'board_columns' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.board_columns;
SELECT 'fbos_delivery' AS db_name, 'work_templates' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.work_templates;
SELECT 'fbos_delivery' AS db_name, 'work_template_versions' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.work_template_versions;
SELECT 'fbos_delivery' AS db_name, 'work_budgets' AS table_name, COUNT(*) AS row_count FROM fbos_delivery.work_budgets;

-- Revenue (keep refunds for M3; count accounting_exports)
SELECT 'fbos_revenue' AS db_name, 'accounting_exports' AS table_name, COUNT(*) AS row_count FROM fbos_revenue.accounting_exports;

-- Documents
SELECT 'fbos_documents' AS db_name, 'document_grants' AS table_name, COUNT(*) AS row_count FROM fbos_documents.document_grants;

-- Control SLA (C8: routes retired now, tables wait for counts before dropping)
SELECT 'fbos_control' AS db_name, 'sla_policies' AS table_name, COUNT(*) AS row_count FROM fbos_control.sla_policies;
SELECT 'fbos_control' AS db_name, 'sla_instances' AS table_name, COUNT(*) AS row_count FROM fbos_control.sla_instances;
SELECT 'fbos_control' AS db_name, 'sla_exceptions' AS table_name, COUNT(*) AS row_count FROM fbos_control.sla_exceptions;
SELECT 'fbos_control' AS db_name, 'sla_escalations' AS table_name, COUNT(*) AS row_count FROM fbos_control.sla_escalations;
