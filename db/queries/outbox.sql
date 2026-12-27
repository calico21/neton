-- Transactional Outbox Queue Queries (FOR UPDATE SKIP LOCKED)
-- Claim batch atomically across concurrent workers without duplicate delivery.

-- name: claim_outbox_jobs
WITH next_jobs AS (
    SELECT id
    FROM outbox_jobs
    WHERE status = 'pending'
      AND available_at <= clock_timestamp()
    ORDER BY priority ASC, available_at ASC, id ASC
    LIMIT %(batch_size)s
    FOR UPDATE SKIP LOCKED
)
UPDATE outbox_jobs AS o
SET
    status = 'processing',
    attempts = o.attempts + 1,
    locked_by = %(worker_id)s,
    locked_at = clock_timestamp(),
    updated_at = clock_timestamp()
FROM next_jobs
WHERE o.id = next_jobs.id
RETURNING o.id, o.job_type, o.idempotency_key, o.payload, o.attempts, o.max_attempts;

-- name: complete_outbox_job
UPDATE outbox_jobs
SET
    status = 'succeeded',
    completed_at = clock_timestamp(),
    updated_at = clock_timestamp()
WHERE id = %(job_id)s
  AND locked_by = %(worker_id)s;

-- name: fail_outbox_job
UPDATE outbox_jobs
SET
    status = CASE WHEN attempts >= max_attempts THEN 'dead' ELSE 'pending' END,
    available_at = CASE
        WHEN attempts >= max_attempts THEN available_at
        ELSE clock_timestamp() + make_interval(secs => %(backoff_seconds)s)
    END,
    locked_by = NULL,
    locked_at = NULL,
    last_error = %(error_message)s,
    updated_at = clock_timestamp()
WHERE id = %(job_id)s
  AND locked_by = %(worker_id)s;
