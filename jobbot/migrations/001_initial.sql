CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    company_key TEXT NOT NULL,
    title_key TEXT NOT NULL,
    first_seen TEXT NOT NULL,
    eligible_at TEXT
);
CREATE INDEX jobs_identity ON jobs(company_key, title_key);
CREATE TABLE listings (
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    job_id INTEGER REFERENCES jobs(id),
    first_seen TEXT NOT NULL,
    last_seen TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    active INTEGER NOT NULL,
    direct INTEGER NOT NULL,
    location_key TEXT NOT NULL,
    requisition TEXT NOT NULL,
    payload TEXT,
    match TEXT,
    PRIMARY KEY(source, external_id)
);
CREATE INDEX listings_job ON listings(job_id);
CREATE TABLE job_urls (
    url TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    PRIMARY KEY(url, job_id)
);
CREATE TABLE source_runs (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    state TEXT NOT NULL,
    retrieved INTEGER,
    new INTEGER,
    duplicates INTEGER,
    updated INTEGER,
    excluded TEXT,
    error TEXT,
    retry_until TEXT
);
CREATE INDEX source_runs_latest ON source_runs(source, id DESC);
CREATE TABLE digests (
    id TEXT PRIMARY KEY,
    slot TEXT UNIQUE NOT NULL,
    scheduled_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    provider TEXT NOT NULL,
    state TEXT NOT NULL,
    payload TEXT NOT NULL,
    next_attempt TEXT NOT NULL,
    first_attempt TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    provider_id TEXT,
    sent_at TEXT,
    error TEXT
);
CREATE INDEX digests_due ON digests(state, next_attempt);
CREATE TABLE digest_jobs (
    digest_id TEXT NOT NULL REFERENCES digests(id),
    job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
    PRIMARY KEY(digest_id, job_id)
);
CREATE TABLE settings (name TEXT PRIMARY KEY, value TEXT NOT NULL);
