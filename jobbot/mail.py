from collections import Counter
from datetime import timedelta
from email.message import EmailMessage
from email.utils import format_datetime
from html import escape
import json
import smtplib
import ssl
import uuid

from .http import RequestError
from .models import MATCHES, instant, stamp, web_url
from .store import dumps

UNKNOWN = "Not specified."


def source_label(name):
    if name.startswith("rss:startup-jobs-"):
        return "Startup Jobs"
    if name.startswith("jobicy:"):
        return "Jobicy"
    if name.startswith("hackernews:"):
        return "YC startups via Hacker News"
    if name.startswith("newgradgithub:"):
        return "grind.fyi Canada new-grad list"
    if name.startswith("openjobsdata:"):
        return "Open Jobs Data employer feed"
    if name.startswith("jobbank:"):
        return "Job Bank Canada"
    if name.startswith("jobspy:"):
        return name.split(":", 1)[1].replace("-", " ").title() + " live search"
    if name.startswith("linkedin:"):
        return "LinkedIn live search"
    if name.startswith("wellfound:"):
        return "Wellfound"
    if name.startswith("ycfull:"):
        return "YC Work at a Startup"
    if name.startswith("emailalerts:"):
        return "First-party job alert email"
    return name


def show_time(value, zone):
    if not value:
        return UNKNOWN
    if len(value) == 10:
        return f"{value} (date only)"
    return instant(value).astimezone(zone).strftime("%Y-%m-%d %H:%M %Z")


def format_digest(jobs, slot, prefs, coverage, sender, recipient):
    jobs = sorted(jobs, key=lambda item: (MATCHES.index(item[2]["category"]), -item[2]["score"],
                                         item[1]["title"].casefold(), item[0]))
    counts = Counter(match["category"] for _, _, match, _, _ in jobs)
    limit = len(jobs) if prefs.digest_featured_limit is None else prefs.digest_featured_limit
    featured, remaining = jobs[:limit], jobs[limit:]
    local = slot.astimezone(prefs.timezone)
    hour = (local.strftime("%I").lstrip("0") or "12") + (local.strftime(":%M") if local.minute else "")
    label = f"{local:%B} {local.day}, {hour} {local:%p}"
    noun = "Opportunity" if len(jobs) == 1 else "Opportunities"
    subject = f"Ontario Tech Jobs | {len(jobs)} New {noun} | {label}"
    overview = f"{len(jobs)} new · " + " · ".join(f"{counts[group]} {group.lower()}" for group in MATCHES)
    plain = ["Ontario Tech Jobs", label, overview]
    html = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1"></head>'
        '<body style="margin:0;background:#f2f5f8;color:#15283b;font:16px/1.5 Arial,sans-serif">'
        '<main style="max-width:680px;margin:0 auto;padding:24px 14px">'
        '<header style="padding:22px;background:#143952;color:#fff;border-radius:12px">'
        '<h1 style="margin:0;font-size:25px">Ontario Tech Jobs</h1>',
        f'<p style="margin:5px 0 0">{escape(label)} · {escape(overview)}</p></header>',
    ]
    if not jobs:
        message = (
            "Search coverage was unavailable or stale. No new opportunities could be confirmed."
            if len(coverage) == len(prefs.sources)
            else "No new opportunities were found in the completed searches."
        )
        plain.append(message)
        html.append(f"<p>{message}</p>")
    if coverage:
        plain.extend(["", "Source coverage"] + [f"- {line}" for line in coverage])
        html.append("<h2 style=\"font-size:18px\">Source coverage</h2><ul>" +
                    "".join(f"<li>{escape(line)}</li>" for line in coverage) + "</ul>")
    if featured and remaining:
        plain.extend(["", f"Top {len(featured)} matches"])
        html.append(f'<h2 style="font-size:21px;margin:24px 0 8px">Top {len(featured)} matches</h2>')
    for group in MATCHES:
        group_jobs = [item for item in featured if item[2]["category"] == group]
        if not group_jobs:
            continue
        plain.extend(["", f"{group} ({len(group_jobs)})"])
        html.append(f'<h2 style="font-size:20px;margin:24px 0 8px">{group} ({len(group_jobs)})</h2>')
        for _, job, match, first_seen, sources in group_jobs:
            title = job["title"]
            original = show_time(job["original_at"], prefs.timezone)
            if job["original_precision"] == "timestamp":
                original += " (source-reported original)"
            snippet = " ".join(job["description"].split())
            if len(snippet) > 350:
                snippet = snippet[:346].rsplit(" ", 1)[0] + "…"
            values = [
                ("Location", job["location"]),
                ("Work arrangement", job["workplace"]),
                ("Employment", job["employment"]),
                ("Salary", job["salary"]),
                ("Experience", match["experience"]),
                ("Posted", original),
                ("Discovered", show_time(first_seen, prefs.timezone)),
                ("Graduation eligibility", match["graduation"]),
                ("Expected start", match["start"]),
                ("Technologies", ", ".join(match["skills"])),
                ("Source", ", ".join(
                    f"{job.get('alert_provider')} job alert" if s.startswith("emailalerts:") and
                    job.get("alert_provider") else source_label(s) for s in sources
                )),
            ]
            if job["activity_at"]:
                values.insert(6, (job["activity_label"], show_time(job["activity_at"], prefs.timezone)
                                  + " (original posting date unverified)" if not job["original_at"]
                                  else show_time(job["activity_at"], prefs.timezone)))
            url = web_url(job["apply_url"]) or web_url(job["posting_url"])
            original_url = web_url(job["posting_url"])
            action = "Apply on employer site" if job["apply_url"] else "Open employer posting" if job["direct"] else "View job listing"
            plain.extend(["", f'{title} · {job["company"]}'] +
                         [f"{key}: {value or UNKNOWN}" for key, value in values] +
                         [f"Why it matches: {match['explanation']}", f"Description: {snippet or UNKNOWN}",
                          f"{action}: {url}", f"Original listing: {original_url}"])
            html.extend([
                '<article style="background:#fff;padding:16px;margin:0 0 12px;border:1px solid #d9e1e8;'
                'border-radius:8px;overflow-wrap:anywhere">',
                f'<h3 style="margin:0;font-size:18px">{escape(title)}</h3>',
                f'<p style="margin:3px 0 10px;font-weight:bold">{escape(job["company"])}</p>',
                '<p style="margin:0 0 10px;font-size:14px">' +
                "<br>".join(f"<b>{escape(key)}</b> {escape(value or UNKNOWN)}" for key, value in values) + "</p>",
                f'<p style="margin:0 0 8px"><b>Why it matches</b> {escape(match["explanation"])}</p>',
                f"<p>{escape(snippet or UNKNOWN)}</p>",
                f'<a href="{escape(url, quote=True)}" style="display:inline-block;background:#14577b;color:#fff;'
                f'text-decoration:none;padding:9px 12px;border-radius:5px">{action}</a>',
            ])
            if original_url and original_url != url:
                html.append(f' <a href="{escape(original_url, quote=True)}" style="color:#14577b">Original listing</a>')
            html.append("</article>")
    if remaining:
        plain.extend(["", f"More matches ({len(remaining)})"])
        html.append(f'<h2 style="font-size:20px;margin:24px 0 8px">More matches ({len(remaining)})</h2><ul>')
        for _, job, match, _, _ in remaining:
            url = web_url(job["apply_url"]) or web_url(job["posting_url"])
            context = f'{job["company"]} · {job["location"] or UNKNOWN} · {match["category"]}'
            plain.append(f'- {job["title"]} · {context} · {url}')
            html.append(f'<li style="margin-bottom:9px;overflow-wrap:anywhere"><a href="{escape(url, quote=True)}" '
                        f'style="color:#14577b">{escape(job["title"])}</a> · {escape(context)}</li>')
        html.append("</ul>")
    html.append("</main></body></html>")
    return {"from": sender, "to": [recipient], "subject": subject, "text": "\n".join(plain), "html": "".join(html)}


def coverage_notes(store, prefs, now):
    notes = []
    states = store.source_states(source.name for source in prefs.sources)
    for source in prefs.sources:
        name, state = source.name, states[source.name]
        last_success = state["last_success"]
        interval = max(prefs.discovery_minutes, source.minimum_poll_minutes)
        if state["state"] == "never_run":
            notes.append(f"{name} has yet to complete a search.")
        elif state["state"] == "failed":
            suffix = f" Last success {show_time(last_success, prefs.timezone)}." if last_success else ""
            notes.append(f"{name} failed ({state['error']}).{suffix}")
        elif instant(last_success) < now - timedelta(minutes=2 * interval):
            notes.append(f"{name} coverage may be stale. Last success {show_time(last_success, prefs.timezone)}.")
    return notes


def queue_digest(store, prefs, email, slot, slot_key, now, notes):
    with store.transaction() as db:
        if db.execute("SELECT 1 FROM digests WHERE slot=?", (slot_key,)).fetchone():
            return None
        jobs = store.digest_candidates(db, prefs, now)
        payload = format_digest(jobs, slot, prefs, notes, email.sender, email.recipient)
        digest_id = uuid.uuid4().hex
        db.execute(
            """INSERT INTO digests(id,slot,scheduled_at,created_at,provider,state,payload,next_attempt)
               VALUES (?,?,?,?,?,'queued',?,?)""",
            (digest_id, slot_key, stamp(slot), stamp(now), email.provider, dumps(payload), stamp(now)),
        )
        db.executemany("INSERT INTO digest_jobs VALUES (?,?)", ((digest_id, job_id) for job_id, *_ in jobs))
    return digest_id


def smtp_send(email, row, payload):
    message = EmailMessage()
    message["From"] = payload["from"]
    message["To"] = payload["to"][0]
    message["Subject"] = payload["subject"]
    message["Date"] = format_datetime(instant(row["created_at"]))
    message["Message-ID"] = f'<{row["id"]}@{payload["from"].rsplit("@", 1)[1]}>'
    message.set_content(payload["text"])
    message.add_alternative(payload["html"], subtype="html")
    client = None
    sending_data = False
    try:
        kwargs = {"timeout": 20}
        if email.smtp_security == "ssl":
            client = smtplib.SMTP_SSL(email.smtp_host, email.smtp_port, context=ssl.create_default_context(), **kwargs)
        else:
            client = smtplib.SMTP(email.smtp_host, email.smtp_port, **kwargs)
            client.ehlo()
            client.starttls(context=ssl.create_default_context())
        client.ehlo()
        client.login(email.smtp_user, email.smtp_password)
        code, reply = client.mail(payload["from"])
        if code != 250:
            raise smtplib.SMTPResponseException(code, reply)
        code, reply = client.rcpt(payload["to"][0])
        if code not in {250, 251}:
            raise smtplib.SMTPResponseException(code, reply)
        sending_data = True
        code, reply = client.data(message.as_bytes(policy=message.policy.clone(linesep="\r\n", cte_type="7bit")))
        if code != 250:
            raise smtplib.SMTPResponseException(code, reply)
        return str(message["Message-ID"])
    except smtplib.SMTPResponseException as exc:
        raise RequestError(f"SMTP status {exc.smtp_code}", status=exc.smtp_code,
                           ambiguous=sending_data and not 400 <= exc.smtp_code < 600) from exc
    except (smtplib.SMTPException, OSError) as exc:
        raise RequestError(f"SMTP connection error ({type(exc).__name__})", ambiguous=sending_data) from exc
    finally:
        if client:
            try:
                client.close()
            except OSError:
                pass


def resend_send(email, row, http):
    result = http.json(
        "https://api.resend.com/emails", method="POST", body=row["payload"].encode("utf-8"),
        headers={"Authorization": f"Bearer {email.resend_key}", "Content-Type": "application/json",
                 "Idempotency-Key": f"ontario-tech-jobs/{row['id']}"}, attempts=1,
    )
    if not isinstance(result, dict) or not isinstance(result.get("id"), str) or not result["id"]:
        raise RequestError("Email provider returned an unrecognized acceptance response", ambiguous=True)
    return result["id"]


def send_due(store, email, http, now, log, clock=None):
    from .models import utcnow

    clock = clock or utcnow
    with store.lock("delivery") as locked:
        if not locked:
            return
        with store.transaction() as db:
            # A process death after claiming an SMTP job cannot prove whether DATA was accepted.
            db.execute("""UPDATE digests SET state='uncertain',ambiguous=1,error='Interrupted SMTP attempt'
                          WHERE state='sending' AND provider='smtp'""")
            db.execute("""UPDATE digests SET state='retry',ambiguous=1,error='Interrupted Resend attempt'
                          WHERE state='sending' AND provider='resend'""")
            due = db.execute(
                """SELECT * FROM digests WHERE state IN ('queued','retry') AND next_attempt <= ?
                   ORDER BY scheduled_at""", (stamp(now),)
            ).fetchall()
        for row in due:
            at = clock()
            deadline = instant(row["first_attempt"])
            retry_window_closed = deadline and at >= deadline + timedelta(hours=23)
            if row["provider"] != email.provider or (row["provider"] == "resend" and retry_window_closed):
                if row["provider"] != email.provider:
                    reason = "Restore the original provider to resume this digest"
                    log("digest_provider_unavailable", digest=row["id"])
                    with store.transaction() as db:
                        db.execute("UPDATE digests SET error=?,next_attempt=? WHERE id=?",
                                   (reason, stamp(at + timedelta(minutes=15)), row["id"]))
                else:
                    finish(store, row["id"], "uncertain" if row["ambiguous"] else "failed",
                           "Safe Resend retry window expired", at)
                continue
            with store.transaction() as db:
                db.execute(
                    """UPDATE digests SET state='sending', attempts=attempts+1,
                       first_attempt=COALESCE(first_attempt,?) WHERE id=?""", (stamp(at), row["id"])
                )
            try:
                provider_id = resend_send(email, row, http) if email.provider == "resend" else smtp_send(
                    email, row, json.loads(row["payload"])
                )
            except RequestError as exc:
                failed_at = clock()
                may_have_sent = bool(row["ambiguous"]) or exc.ambiguous
                is_transient = (exc.status is None or 400 <= exc.status < 500) if email.provider == "smtp" else (
                    exc.status in {None, 408, 409, 425, 429} or (exc.status is not None and exc.status >= 500)
                )
                retry = is_transient and not (email.provider == "smtp" and may_have_sent) and row["attempts"] < 12
                if retry:
                    delay = max(exc.retry_after, min(60 * (2 ** row["attempts"]), 4 * 3600))
                    with store.transaction() as db:
                        db.execute("UPDATE digests SET state='retry',ambiguous=?,error=?,next_attempt=? WHERE id=?",
                                   (int(may_have_sent), str(exc), stamp(failed_at + timedelta(seconds=delay)), row["id"]))
                    log("digest_retry", digest=row["id"], error=str(exc), retry_seconds=delay)
                else:
                    state = "uncertain" if may_have_sent else "failed"
                    finish(store, row["id"], state, str(exc), failed_at)
                    log("digest_" + state, digest=row["id"], error=str(exc))
            else:
                finish(store, row["id"], "sent", None, clock(), provider_id)
                log("digest_accepted", digest=row["id"], provider=email.provider, provider_id=provider_id)


def finish(store, digest_id, state, error, now, provider_id=None):
    with store.transaction() as db:
        db.execute("UPDATE digests SET state=?,error=?,provider_id=?,sent_at=? WHERE id=?",
                   (state, error, provider_id, stamp(now) if state == "sent" else None, digest_id))
        if state == "failed":
            db.execute("DELETE FROM digest_jobs WHERE digest_id=?", (digest_id,))


def resolve(store, digest_id, accepted, now):
    with store.lock("delivery") as locked:
        if not locked:
            raise ValueError("Email delivery is in progress")
        with store.connect() as db:
            row = db.execute("SELECT state FROM digests WHERE id=?", (digest_id,)).fetchone()
        if not row or row["state"] != "uncertain":
            raise ValueError("The digest must be in uncertain state")
        finish(store, digest_id, "sent" if accepted else "failed",
               "Manually reconciled by operator", now)


def check_resend(email, provider_id, http):
    if not provider_id or not all(c.isascii() and (c.isalnum() or c == "-") for c in provider_id):
        raise ValueError("Invalid Resend email ID")
    data = http.json("https://api.resend.com/emails/" + provider_id,
                     headers={"Authorization": f"Bearer {email.resend_key}"})
    return {"provider_id": provider_id, "last_event": data.get("last_event", "unknown")}
