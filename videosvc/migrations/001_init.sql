CREATE TABLE scans (
    id         BIGSERIAL PRIMARY KEY,
    root_id    TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'queued',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE batches (
    id         BIGSERIAL PRIMARY KEY,
    scan_id    BIGINT REFERENCES scans(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE jobs (
    id          BIGSERIAL PRIMARY KEY,
    batch_id    BIGINT REFERENCES batches(id),
    root_id     TEXT NOT NULL,
    rel_path    TEXT NOT NULL,
    operation   TEXT NOT NULL CHECK (operation IN ('upscale', 'restore', 'both')),
    status      TEXT NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'interrupted')),
    stage       TEXT,
    error       TEXT,
    output_path TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX jobs_queued_idx ON jobs (id) WHERE status = 'queued';

-- Phase 1 only uses `jobs`; scans/items/batches are placeholders for phase 3.
CREATE TABLE scan_items (
    id       BIGSERIAL PRIMARY KEY,
    scan_id  BIGINT NOT NULL REFERENCES scans(id),
    rel_path TEXT NOT NULL,
    finding  TEXT
);
