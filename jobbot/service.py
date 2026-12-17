from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
import logging
import threading

from .http import Http, RequestError
from .mail import coverage_notes, queue_digest, send_due
from .models import instant, stamp, utcnow
from .sources import fetch
from .store import dumps

LOGGER = logging.getLogger("jobbot")


def log(event, **fields):
    LOGGER.info(dumps({"ts": stamp(utcnow()), "event": event, **fields}))


def discovery(store, prefs, http, *, force=False, now=None):
    now = now or utcnow()
    with store.lock("discovery") as locked:
        if not locked:
            return False
        states = store.source_states(source.name for source in prefs.sources)
        due = []
        for source in prefs.sources:
            state = states[source.name]
            completed = instant(state.get("completed_at"))
            cooldown = instant(state.get("retry_until"))
            interval = prefs.retry_discovery_minutes if state["state"] == "failed" else prefs.discovery_minutes
            interval = max(interval, source.minimum_poll_minutes)
            if (not cooldown or now >= cooldown) and (force or not completed or now >= completed + timedelta(minutes=interval)):
                due.append(source)
        if not due:
            return False
        log("discovery_started", sources=len(due))
        def record(source, task):
            checked = utcnow()
            try:
                jobs = task.result()
                stats = store.ingest(source, jobs, prefs, checked)
            except Exception as exc:
                message = str(exc) if isinstance(exc, RequestError) else f"Processing error ({type(exc).__name__})"
                store.record_failure(source, checked, message, getattr(exc, "retry_after", 0))
                log("source_failed", source=source.name, error=message)
            else:
                log("source_completed", source=source.name, **stats)

        with ThreadPoolExecutor(max_workers=prefs.workers, thread_name_prefix="source") as pool:
            tasks = {pool.submit(fetch, source, http): source for source in due}
            feeds = []
            for task in as_completed(tasks):
                source = tasks[task]
                if source.kind == "rss":
                    feeds.append((source, task))
                else:
                    record(source, task)
            # Process syndication aliases after employer snapshots so detail and IDs take precedence.
            for source, task in feeds:
                record(source, task)
        return True


def slots_between(prefs, start, end):
    day = start.astimezone(prefs.timezone).date()
    last = end.astimezone(prefs.timezone).date()
    while day <= last:
        for at in prefs.email_times:
            local = datetime.combine(day, at, prefs.timezone)
            utc = local.astimezone(UTC)
            if utc.astimezone(prefs.timezone).replace(tzinfo=None) != local.replace(tzinfo=None):
                continue
            if start < utc <= end:
                key = f"{prefs.timezone.key}/{day.isoformat()}/{at:%H:%M}"
                yield utc, key
        day += timedelta(days=1)


def next_slot(prefs, now):
    return next(slots_between(prefs, now, now + timedelta(days=3)))[0]


def schedule(store, prefs, email, now):
    with store.lock("scheduler") as locked:
        if not locked:
            return
        with store.transaction() as db:
            saved = db.execute("SELECT value FROM settings WHERE name='schedule_checkpoint'").fetchone()
            previous = instant(saved[0]) if saved else now - timedelta(seconds=10)
        if previous > now:
            return
        # Resume the latest relevant missed slot after downtime. Intermediate missed slots
        # have no distinct observations to send and would generate redundant catch-up mail.
        window = max(previous, now - timedelta(hours=prefs.catchup_hours) - timedelta(seconds=10))
        due = list(slots_between(prefs, window, now))
        if due:
            slot, key = due[-1]
            notes = coverage_notes(store, prefs, now)
            digest = queue_digest(store, prefs, email, slot, key, now, notes)
            if digest:
                log("digest_queued", digest=digest, slot=key)
        with store.transaction() as db:
            db.execute("""INSERT INTO settings(name,value) VALUES ('schedule_checkpoint',?)
                          ON CONFLICT(name) DO UPDATE SET value=excluded.value""", (stamp(now),))


def run(store, prefs, email, stopped):
    source_http = Http()
    email_http = Http()

    def worker():
        while not stopped.is_set():
            try:
                discovery(store, prefs, source_http)
            except Exception as exc:
                log("discovery_cycle_failed", error=type(exc).__name__)
            stopped.wait(10)

    background = threading.Thread(target=worker, name="discovery", daemon=True)
    background.start()
    log("service_started", next_digest=stamp(next_slot(prefs, utcnow())), sources=len(prefs.sources))
    while not stopped.is_set():
        try:
            now = utcnow()
            schedule(store, prefs, email, now)
            send_due(store, email, email_http, now, log)
        except Exception as exc:
            log("scheduler_error", error=type(exc).__name__)
        stopped.wait(5)
    background.join(timeout=20)
