-- W-S3: Read-only counts of tasks by owning unit (`none` vs `department` vs `sub-team`)
-- and `scope_path` backfill readiness.
-- Strictly read-only SELECT statements. Run manually against live/snapshot DB when approved:
--   mysql -u <user> -p -h <host> < scripts/w_task_unit_counts.sql

-- 1. Delivery-only summary (works even if fbos_identity lives on a separate MySQL server):
SELECT
    organization_id,
    CASE WHEN owning_unit_id IS NULL THEN 'no_unit_personal' ELSE 'has_owning_unit' END AS unit_bucket,
    CASE WHEN scope_path IS NULL OR scope_path = '' THEN 'missing_scope_path' ELSE 'has_scope_path' END AS path_bucket,
    COUNT(*) AS total_tasks,
    SUM(CASE WHEN status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END) AS open_tasks
FROM fbos_delivery.tasks
GROUP BY organization_id, unit_bucket, path_bucket
ORDER BY organization_id, unit_bucket, path_bucket;

-- 2. Same-server cross-DB breakdown joining org_units to inspect unit_type (branch / department / team):
SELECT
    t.organization_id,
    COALESCE(u.unit_type, CASE WHEN t.owning_unit_id IS NULL THEN 'no_unit' ELSE 'unknown_unit' END) AS unit_type_bucket,
    SUM(CASE WHEN t.scope_path IS NULL OR t.scope_path = '' THEN 1 ELSE 0 END) AS missing_scope_path,
    COUNT(*) AS total_tasks,
    SUM(CASE WHEN t.status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END) AS open_tasks
FROM fbos_delivery.tasks t
LEFT JOIN fbos_identity.org_units u
    ON u.id = t.owning_unit_id AND u.organization_id = t.organization_id
GROUP BY t.organization_id, unit_type_bucket
ORDER BY t.organization_id, total_tasks DESC;

-- 3. Per-unit task counts (shows whether tasks sit on departments vs sub-teams):
SELECT
    t.organization_id,
    t.owning_unit_id,
    u.code AS unit_code,
    u.name AS unit_name,
    u.unit_type,
    u.path AS unit_path,
    COUNT(*) AS total_tasks,
    SUM(CASE WHEN t.status NOT IN ('done', 'cancelled') THEN 1 ELSE 0 END) AS open_tasks,
    SUM(CASE WHEN t.scope_path IS NULL OR t.scope_path = '' THEN 1 ELSE 0 END) AS missing_scope_path
FROM fbos_delivery.tasks t
LEFT JOIN fbos_identity.org_units u
    ON u.id = t.owning_unit_id AND u.organization_id = t.organization_id
GROUP BY t.organization_id, t.owning_unit_id, u.code, u.name, u.unit_type, u.path
ORDER BY t.organization_id, total_tasks DESC;
