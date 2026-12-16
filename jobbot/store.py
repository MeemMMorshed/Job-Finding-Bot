from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from datetime import timedelta
import fcntl
import json
from pathlib import Path
import re
import sqlite3

from .classify import classify
from .models import normalized, observation_time, stamp, url_key


def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def company_key(name):
    return re.sub(r"\s+(?:incorporated|inc|corp|corporation|ltd|limited|llc)$", "", normalized(name))


def title_key(title):
    title = normalized(title)
    for pattern, replacement in (
        (r"\b(?:software development engineer|sde)\b", "software engineer"),
        (r"\bsoftware developer\b", "software engineer"),
        (r"\b(back|front|full) (end|stack)\b", r"\1\2"),
    ):
        title = re.sub(pattern, replacement, title)
    return title


def location_key(location):
    stripped = re.sub(r"\b(?:ontario|on|canada|hybrid|remote|onsite|on site)\b", " ", normalized(location))
    return " ".join(dict.fromkeys(stripped.split()))


def similarity(a, b):
    def trigrams(text):
        words = normalized(text).split()
        if len(words) < 25:
            return set()
        return set(zip(words, words[1:], words[2:]))

    first, second = trigrams(a), trigrams(b)
    return len(first & second) / len(first | second) if first and second else 0


def job_is_canadian_remote(location, workplace):
    return workplace == "Remote" and any(
        normalized(segment) in {"canada", "remote canada", "canada remote"}
        for segment in re.split(r"[;,/|]", location)
    )


class Store:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.lock("migrate", blocking=True), self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            files = sorted(Path(__file__).with_name("migrations").glob("*.sql"))
            if version > len(files):
                raise RuntimeError("Database schema is newer than this application")
            for file in files:
                number = int(file.name.split("_", 1)[0])
                if number > version:
                    db.executescript(f"BEGIN IMMEDIATE;\n{file.read_text()}\nPRAGMA user_version={number};\nCOMMIT;")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def transaction(self):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
                db.commit()
            except BaseException:
                db.rollback()
                raise

    @contextmanager
    def lock(self, name, blocking=False):
        with self.path.with_name(f"{self.path.name}.{name}.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
            except BlockingIOError:
                yield False
                return
            try:
                yield True
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def source_states(self, names):
        with self.connect() as db:
            result = {}
            for name in names:
                latest = db.execute("SELECT * FROM source_runs WHERE source=? ORDER BY id DESC LIMIT 1",
                                    (name,)).fetchone()
                success = db.execute(
                    "SELECT completed_at FROM source_runs WHERE source=? AND state='ok' ORDER BY id DESC LIMIT 1",
                    (name,),
                ).fetchone()
                state = dict(latest) if latest else {"source": name, "state": "never_run"}
                if state.get("excluded"):
                    state["excluded"] = json.loads(state["excluded"])
                state["last_success"] = success[0] if success else None
                result[name] = state
            return result

    def record_failure(self, source, now, error, retry_after=0):
        with self.transaction() as db:
            db.execute(
                "INSERT INTO source_runs(source,completed_at,state,error,retry_until) VALUES (?,?,'failed',?,?)",
                (source.name, stamp(now), error, stamp(now + timedelta(seconds=retry_after)) if retry_after else None),
            )

    def _identity(self, db, source, posting, keys, visible, first_seen, prefs):
        for key in keys:
            rows = db.execute("SELECT job_id FROM job_urls WHERE url=? LIMIT 2", (key,)).fetchall()
            if len(rows) == 1:
                return rows[0]["job_id"]
        location = location_key(posting.location)
        candidates = db.execute(
            """SELECT l.* FROM listings l JOIN jobs j ON j.id=l.job_id
               WHERE j.company_key=? AND j.title_key=? ORDER BY l.last_seen DESC""",
            (company_key(posting.company), title_key(posting.title)),
        )
        matches = {}
        sparse = set()
        for row in candidates:
            old = json.loads(row["payload"])
            same_requisition = bool(posting.requisition and row["requisition"] and
                                    normalized(posting.requisition) == normalized(row["requisition"]))
            if same_requisition and (row["source"] == source.name or source.kind == row["source"].split(":")[0]):
                return row["job_id"]
            if row["source"] == source.name and row["external_id"] in visible:
                continue
            if (row["source"] == source.name and not source.complete) or (
                posting.requisition and row["requisition"] and not same_requisition
                and source.kind == row["source"].split(":")[0]
            ):
                continue
            shared_location = location == row["location_key"] or bool(
                location and row["location_key"] and (
                    f" {location} " in f" {row['location_key']} " or f" {row['location_key']} " in f" {location} "
                )
            )
            nationwide_alias = (
                job_is_canadian_remote(posting.location, posting.workplace)
                and job_is_canadian_remote(old["location"], old["workplace"])
            )
            if not (shared_location or nationwide_alias):
                continue
            strength = similarity(posting.description, old["description"])
            if strength >= prefs.duplicate_similarity:
                matches[row["job_id"]] = max(matches.get(row["job_id"], 0), strength)
            elif (not posting.direct and row["direct"] and len(normalized(posting.description).split()) < 15
                  and (location or nationwide_alias)):
                sparse.add(row["job_id"])
        if matches:
            ranked = sorted(matches, key=matches.get, reverse=True)
            if len(ranked) == 1 or matches[ranked[0]] - matches[ranked[1]] >= .03:
                return ranked[0]
        if len(sparse) == 1:
            return next(iter(sparse))
        return db.execute(
            "INSERT INTO jobs(company_key,title_key,first_seen) VALUES (?,?,?)",
            (company_key(posting.company), title_key(posting.title), first_seen),
        ).lastrowid

    def ingest(self, source, postings, prefs, now):
        rows = {}
        for job in postings:
            match, exclusion = classify(job, prefs, now)
            if job.external_id in rows:
                raise ValueError("Duplicate source posting ID within snapshot")
            rows[job.external_id] = job, match, exclusion
        seen = stamp(now)
        exclusions = Counter()
        counts = Counter()
        with self.transaction() as db:
            bootstrap = db.execute("SELECT 1 FROM source_runs WHERE source=? AND state='ok' LIMIT 1",
                                   (source.name,)).fetchone() is None
            # Stage IDs to mark removals only after a complete, validated snapshot.
            db.execute("CREATE TEMP TABLE visible(external_id TEXT PRIMARY KEY)")
            db.executemany("INSERT INTO visible VALUES (?)", ((key,) for key in rows))
            if source.complete:
                db.execute("""INSERT INTO posting_events(source,external_id,job_id,occurred_at,event,fields)
                              SELECT source,external_id,job_id,?,'removed','[]' FROM listings
                              WHERE source=? AND active=1 AND job_id IS NOT NULL
                              AND NOT EXISTS (SELECT 1 FROM visible v WHERE v.external_id=listings.external_id)""",
                           (seen, source.name))
                updated = db.execute("""UPDATE listings SET active=0, changed_at=? WHERE source=? AND active=1
                                        AND NOT EXISTS (SELECT 1 FROM visible v WHERE v.external_id=listings.external_id)""",
                                     (seen, source.name))
                counts["closed"] = updated.rowcount
            existing = {row["external_id"]: row for row in db.execute(
                "SELECT * FROM listings WHERE source=?", (source.name,)
            )}
            for external_id, (job, match, exclusion) in rows.items():
                previous = existing.get(external_id)
                job_id = previous["job_id"] if previous else None
                payload = dumps(job.data())
                keys = {url_key(url) for url in (job.posting_url, job.apply_url)} - {""}
                first_seen = previous["first_seen"] if previous else seen
                active = int(not job.closed)
                stored_match = dumps(asdict(match)) if match else None
                disqualified_by_employer = job.direct and exclusion in {
                    "mandatory_experience_exceeds_threshold", "fixed_start_before_graduation",
                }
                if (match or disqualified_by_employer) and job_id is None:
                    job_id = self._identity(db, source, job, keys, rows, first_seen, prefs)
                if match:
                    trusted_date = ""
                    if not job.direct and not job.original_at:
                        original = db.execute(
                            """SELECT json_extract(payload,'$.original_at') FROM listings
                               WHERE job_id=? AND direct=1 AND active=1
                               AND json_extract(payload,'$.original_at') <> ''
                               ORDER BY last_seen DESC LIMIT 1""", (job_id,)
                        ).fetchone()
                        trusted_date = original[0] if original else ""
                    eligibility = self._fresh(job, previous, bootstrap, prefs, now, trusted_date)
                    eligible = db.execute("SELECT eligible_at FROM jobs WHERE id=?", (job_id,)).fetchone()[0]
                    if eligible:
                        if not previous or previous["job_id"] is None:
                            counts["duplicates"] += 1
                    elif eligibility:
                        db.execute("UPDATE jobs SET eligible_at=? WHERE id=?", (seen, job_id))
                        counts["new"] += 1
                    else:
                        exclusions["outside_freshness_window"] += 1
                else:
                    exclusions[exclusion] += 1
                if job_id is not None:
                    db.executemany("INSERT OR IGNORE INTO job_urls VALUES (?,?)", ((key, job_id) for key in keys))
                changed = not previous or (payload if job_id is not None else None) != previous["payload"] or (
                    active != previous["active"]
                )
                if changed and previous and job_id is not None:
                    counts["updated"] += 1
                    prior_data = json.loads(previous["payload"] or "{}")
                    fields = [key for key, value in job.data().items() if prior_data.get(key) != value]
                    event = "reopened" if not previous["active"] and active else "updated"
                    db.execute("""INSERT INTO posting_events(source,external_id,job_id,occurred_at,event,fields)
                                  VALUES (?,?,?,?,?,?)""",
                               (source.name, external_id, job_id, seen, event, dumps(fields)))
                db.execute(
                    """INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source,external_id) DO UPDATE SET job_id=excluded.job_id,last_seen=excluded.last_seen,
                       changed_at=excluded.changed_at,active=excluded.active,direct=excluded.direct,
                       location_key=excluded.location_key,requisition=excluded.requisition,
                       payload=excluded.payload,match=excluded.match""",
                    (source.name, external_id, job_id, first_seen, seen,
                     seen if changed else previous["changed_at"], active, int(job.direct), location_key(job.location),
                     job.requisition, payload if job_id is not None else None, stored_match),
                )
            stats = {"retrieved": len(postings), "new": counts["new"], "duplicates": counts["duplicates"],
                     "updated": counts["updated"], "closed": counts["closed"], "excluded": dict(exclusions)}
            db.execute(
                """INSERT INTO source_runs(source,completed_at,state,retrieved,new,duplicates,updated,excluded)
                   VALUES (?,?,'ok',?,?,?,?,?)""",
                (source.name, seen, len(postings), counts["new"], counts["duplicates"], counts["updated"],
                 dumps(exclusions)),
            )
        return stats

    @staticmethod
    def _fresh(job, previous, bootstrap, prefs, now, trusted_date):
        published = job.original_at or trusted_date or job.activity_at
        if not published:
            if bootstrap:
                return prefs.include_unknown_dates_on_first_scan
            return previous is None
        earliest = now - (timedelta(hours=prefs.startup_lookback_hours) if bootstrap
                          else timedelta(days=prefs.lookback_days))
        low = observation_time(published)
        high = observation_time(published, end_of_day=True)
        if previous and previous["match"]:
            prior = json.loads(previous["payload"] or "{}")
            if prior.get("original_at") == job.original_at:
                prior_date = prior.get("original_at") or prior.get("activity_at")
                if not prior_date or observation_time(prior_date, end_of_day=True) <= observation_time(
                    previous["first_seen"]
                ):
                    # A source bumping a date does not make a previously baselined posting new.
                    return False
        return low <= now and high >= earliest

    def digest_candidates(self, db, prefs, now):
        cutoff = stamp(now - timedelta(hours=prefs.availability_hours))
        names = {source.name for source in prefs.sources}
        rows = db.execute(
            """SELECT j.id,j.first_seen AS discovered_at,l.* FROM jobs j JOIN listings l ON l.job_id=j.id
               LEFT JOIN digest_jobs sent ON sent.job_id=j.id
               WHERE j.eligible_at IS NOT NULL AND sent.job_id IS NULL
               ORDER BY j.id,l.direct DESC,l.last_seen DESC"""
        )
        available = {}
        had_direct = set()
        for row in rows:
            if row["source"] not in names:
                continue
            if row["direct"]:
                had_direct.add(row["id"])
            if not row["active"] or row["last_seen"] < cutoff or not row["match"]:
                continue
            posting = json.loads(row["payload"])
            if posting["closes_at"] and observation_time(posting["closes_at"], end_of_day=True) < now:
                continue
            variants = available.setdefault(row["id"], [])
            variants.append((row, posting, json.loads(row["match"])))
        results = []
        for job_id, variants in available.items():
            row, primary, match = variants[0]
            if job_id in had_direct and not row["direct"]:
                continue
            sources = list(dict.fromkeys(variant["source"] for variant, _, _ in variants))
            for _, secondary, details in variants[1:]:
                for key in ("salary", "employment", "workplace", "apply_url"):
                    if not primary[key]:
                        primary[key] = secondary[key]
                if not primary["original_at"] and secondary["original_at"]:
                    primary["original_at"] = secondary["original_at"]
                    primary["original_precision"] = secondary["original_precision"]
                for key in ("experience", "graduation", "start", "skills"):
                    if not match[key]:
                        match[key] = details[key]
            results.append((job_id, primary, match, row["discovered_at"], sources))
        return results

    def status(self):
        with self.connect() as db:
            rows = db.execute(
                """SELECT id,slot,scheduled_at,state,attempts,provider_id,sent_at,next_attempt,error
                   FROM digests ORDER BY scheduled_at DESC LIMIT 20"""
            ).fetchall()
            pending = db.execute(
                """SELECT COUNT(*) FROM jobs j WHERE eligible_at IS NOT NULL
                   AND NOT EXISTS (SELECT 1 FROM digest_jobs dj WHERE dj.job_id=j.id)"""
            ).fetchone()[0]
            unresolved = db.execute("SELECT COUNT(*) FROM digests WHERE state='uncertain'").fetchone()[0]
        return {"digests": [dict(row) for row in rows], "unreserved_jobs": pending, "uncertain_digests": unresolved}
