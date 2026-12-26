-- Phase 3: folder scans, persisted inventory/findings, confirmed batches with source identity.
-- scans.rel_path is the scanned directory relative to its root ('' = root).
ALTER TABLE scans ADD COLUMN error TEXT, ADD COLUMN counts JSONB,
    ADD COLUMN updated_at TIMESTAMPTZ NOT NULL DEFAULT now();
ALTER TABLE scans ADD CONSTRAINT scans_status_check
    CHECK (status IN ('queued', 'running', 'completed', 'failed', 'interrupted'));

-- scan_items.rel_path is relative to the scan's root (usable directly as a job path).
ALTER TABLE scan_items
    ADD COLUMN status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done')),
    ADD COLUMN identity JSONB,          -- {size, mtime_ns, inode, sample_hash}
    ADD COLUMN duration DOUBLE PRECISION,
    ADD COLUMN meta JSONB,              -- probe summary + web-compat classification
    ADD COLUMN frames_decoded INT,
    ADD COLUMN frames_positive INT,
    ADD COLUMN error TEXT,
    ADD COLUMN prior_positive BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN recommendation TEXT,
    ADD COLUMN reasons JSONB;
ALTER TABLE scan_items ADD CONSTRAINT scan_items_finding_check
    CHECK (finding IN ('detected', 'not_detected', 'inconclusive'));
CREATE UNIQUE INDEX scan_items_scan_path_idx ON scan_items (scan_id, rel_path);
CREATE INDEX scan_items_positive_hash_idx ON scan_items ((identity->>'sample_hash')) WHERE finding = 'detected';

ALTER TABLE batches ADD COLUMN selections JSONB;   -- every confirmed selection, including skips
ALTER TABLE jobs ADD COLUMN source_identity JSONB; -- set for batch jobs; rechecked before execution
