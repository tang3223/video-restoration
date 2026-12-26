-- Phase 2: web-conversion operation and its classification outcome (skip / remux / audio_aac / failure reason).
ALTER TABLE jobs DROP CONSTRAINT jobs_operation_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_operation_check
    CHECK (operation IN ('upscale', 'restore', 'both', 'web'));
ALTER TABLE jobs ADD COLUMN outcome TEXT;
