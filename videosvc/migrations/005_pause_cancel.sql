-- Pause/resume and cancel: two new job states. jobs_status_check is the name PostgreSQL gave the inline CHECK in 001_init.sql.
ALTER TABLE jobs DROP CONSTRAINT jobs_status_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_status_check
    CHECK (status IN ('queued','running','paused','succeeded','failed','cancelled','interrupted'));
