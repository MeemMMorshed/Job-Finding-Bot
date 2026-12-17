import argparse
from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import signal
import sqlite3
import threading

from .config import ConfigError, load_email, load_env, load_preferences
from .alert_mail import parse_alert
from .http import Http, RequestError
from .mail import check_resend, coverage_notes, format_digest, queue_digest, resolve, send_due
from .models import instant, stamp, utcnow
from .service import discovery, log, next_slot, run
from .store import Store


def main():
    parser = argparse.ArgumentParser(prog="python -m jobbot")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("serve", "Run the scheduler and discovery worker"),
        ("discover", "Fetch enabled sources now without sending email"),
        ("status", "Show source coverage, delivery state and the next digest"),
        ("migrate", "Apply database migrations"),
        ("send-now", "Queue and send one digest for the current local minute"),
    ):
        commands.add_parser(name, help=help_text)
    commands.add_parser("health", help="Check the scheduler heartbeat")
    preview = commands.add_parser("preview", help="Render a digest to files without reserving or sending jobs")
    preview.add_argument("output", type=Path, help="Output filename stem")
    reconcile = commands.add_parser("resolve", help="Reconcile a digest after verifying the provider outcome")
    reconcile.add_argument("digest_id")
    reconcile.add_argument("result", choices=("accepted", "not-accepted"))
    receipt = commands.add_parser("receipt", help="Look up the last event for a Resend email ID")
    receipt.add_argument("provider_id")
    backup = commands.add_parser("backup", help="Write a consistent SQLite backup")
    backup.add_argument("destination", type=Path)
    alert_preview = commands.add_parser("parse-alert", help="Preview job links from an exported .eml alert")
    alert_preview.add_argument("message", type=Path)
    args = parser.parse_args()
    logging.basicConfig(format="%(message)s", level=logging.INFO)
    try:
        load_env()
        prefs = load_preferences()
        if args.command == "parse-alert":
            raw = args.message.read_bytes()
            if len(raw) > 2 * 1024 * 1024:
                raise ConfigError("Alert message exceeds the 2 MB parsing limit")
            print(json.dumps([job.data() for job in parse_alert(raw)], indent=2))
            return 0
        email = load_email() if args.command in {"serve", "send-now", "receipt"} else None
        store = Store(os.environ.get("JOBBOT_DB") or "data/jobs.sqlite3")
        now = utcnow()
        if args.command == "serve":
            stopped = threading.Event()
            for sig in (signal.SIGINT, signal.SIGTERM):
                signal.signal(sig, lambda *_: stopped.set())
            run(store, prefs, email, stopped)
        elif args.command == "discover":
            if not discovery(store, prefs, Http(), force=True):
                log("discovery_skipped", reason="busy or in upstream cooldown")
            states = store.source_states(source.name for source in prefs.sources)
            if not any(state["state"] == "ok" for state in states.values()):
                return 1
        elif args.command == "status":
            summary = store.status()
            summary["sources"] = store.source_states(source.name for source in prefs.sources)
            summary["next_digest"] = next_slot(prefs, now).astimezone(prefs.timezone).isoformat()
            print(json.dumps(summary, indent=2))
        elif args.command == "health":
            with store.connect() as db:
                heartbeat = db.execute("SELECT value FROM settings WHERE name='schedule_checkpoint'").fetchone()
            return 0 if heartbeat and now - instant(heartbeat[0]) < timedelta(minutes=5) else 1
        elif args.command == "preview":
            with store.connect() as db:
                jobs = store.digest_candidates(db, prefs, now)
            payload = format_digest(jobs, now, prefs, coverage_notes(store, prefs, now), "", "")
            for kind in ("html", "text"):
                path = args.output.with_suffix(".html" if kind == "html" else ".txt")
                path.write_text(payload[kind], encoding="utf-8")
        elif args.command == "send-now":
            with store.lock("scheduler", blocking=True):
                local = now.astimezone(prefs.timezone)
                if local.time().replace(second=0, microsecond=0) in prefs.email_times:
                    slot = f"{prefs.timezone.key}/{local.date().isoformat()}/{local:%H:%M}"
                else:
                    slot = f"manual/{local:%Y-%m-%d/%H:%M%z}"
                digest_id = queue_digest(store, prefs, email, now, slot, now, coverage_notes(store, prefs, now))
            send_due(store, email, Http(), now, log)
            if digest_id:
                with store.connect() as db:
                    state = db.execute("SELECT state FROM digests WHERE id=?", (digest_id,)).fetchone()[0]
                log("manual_digest_state", digest=digest_id, state=state)
                return 0 if state == "sent" else 1
        elif args.command == "resolve":
            resolve(store, args.digest_id, args.result == "accepted", now)
        elif args.command == "receipt":
            if email.provider != "resend":
                raise ConfigError("receipt requires the Resend provider")
            print(json.dumps(check_resend(email, args.provider_id, Http()), indent=2))
        elif args.command == "backup":
            fd = os.open(args.destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            os.close(fd)
            try:
                with store.connect() as db:
                    destination = sqlite3.connect(args.destination)
                    try:
                        db.backup(destination)
                    finally:
                        destination.close()
            except BaseException:
                args.destination.unlink()
                raise
        elif args.command == "migrate":
            log("database_ready", schema_at=stamp(now))
        return 0
    except (ValueError, RequestError, RuntimeError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"jobbot: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
