CREATE TABLE posting_events (
    id INTEGER PRIMARY KEY,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    occurred_at TEXT NOT NULL,
    event TEXT NOT NULL,
    fields TEXT NOT NULL
);
CREATE INDEX posting_events_job ON posting_events(job_id, occurred_at);
