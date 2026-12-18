from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, time, timedelta
import email as email_parser
from html import escape
from html.parser import HTMLParser
import importlib.util
import json
import os
from pathlib import Path
import smtplib
import tempfile
import time as clock_time
import types
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from jobbot.classify import classify, experience_from
from jobbot.alert_mail import job_link, parse_alert
from jobbot.config import ConfigError, EmailConfig, Source, load_email, load_preferences
from jobbot.http import Http, RequestError
from jobbot.mail import coverage_notes, format_digest, queue_digest, resolve, send_due, smtp_send
from jobbot.models import Posting, stamp, url_key, utcnow
from jobbot.service import discovery, next_slot, schedule, slots_between
from jobbot.sources import fetch, wellfound_recent, yc_page
from jobbot.store import Store

NOW = datetime(2026, 12, 16, 17, tzinfo=UTC)
GH = Source("greenhouse", "acme", "Acme")
LEVER = Source("lever", "acme", "Acme")
RSS = Source("rss", "startup", url="https://startup.example/feed.xml", complete=False)
MAIL = EmailConfig("resend", "jobs@example.com", "student@example.com", resend_key="test")
DETAILED = (
    "Join our team and design software services that help customers. You'll maintain distributed systems "
    "and design REST API endpoints. Build modern backend services using Python, SQL, Docker and Git. "
    "The role works in cross-functional teams to test integrations and deliver improvements to our systems."
)


def job(identifier="311", **kwargs):
    defaults = dict(
        external_id=identifier, title="Software Engineer", company="Acme", location="Toronto, ON",
        description=DETAILED, posting_url=f"https://example.com/jobs/{identifier}",
        original_at=stamp(NOW - timedelta(hours=2)), original_precision="timestamp",
    )
    return Posting(**(defaults | kwargs))


class MatchingTests(unittest.TestCase):
    prefs = load_preferences()

    def check(self, expected, **fields):
        match, reason = classify(job(**fields), self.prefs, NOW)
        self.assertEqual(expected, match.category if match else reason)
        return match

    def test_role_levels_and_description(self):
        self.check("Strong Match", title="Junior Software Engineer")
        self.check("Strong Match", title="Software Engineer I")
        self.check("Potential Match", title="Software Engineer II")
        self.check("Potential Match", title="Implementation Specialist", description=DETAILED)
        self.check("Stretch Match", title="Software Engineer II", description="3+ years of software experience.")
        self.check("senior_or_non_full_time", title="Senior Software Engineer")
        self.check("senior_or_non_full_time", title="Software Engineer III")
        self.check("nontechnical_or_insufficient_technical_evidence", title="Account Executive")
        self.check("non_full_time_employment", employment="Intern")
        self.check("mandatory_experience_exceeds_threshold", description="4+ years of software development experience.")

    def test_year_ranges_and_preferences(self):
        match = self.check("Strong Match", description="0–2 years of experience with Python. 5 years of experience is preferred.")
        self.assertIn("(preferred)", match.experience)
        match = self.check("Strong Match", description="Qualifications\n2+ years of relevant experience\n"
                           "Nice to have\n6 years of cloud experience")
        self.assertIn("6 years of cloud experience (preferred)", match.experience)
        self.assertEqual(experience_from("5 years of experience with a bachelor's degree or 2 years of experience with a master's degree.")[0], 2)
        self.check("Strong Match", description="Three years of experience is an asset. Two years of experience required.")
        self.check("mandatory_experience_exceeds_threshold",
                   description="Required qualifications\nFive years of industry experience.")

    def test_geography(self):
        for place in ("Kingston", "Moosonee, ON", "Mississauga (ON)", "Waterloo", "Sudbury, Ontario", "Toronto / Montréal",
                      "Remote, Canada", "Remote - Ontario, Canada", "North Bay"):
            with self.subTest(place=place):
                self.check("Potential Match", location=place)
        self.check("Potential Match", location="Canada", workplace="Remote")
        self.check("Potential Match", location="Remote", description=DETAILED + " Work remotely from Ontario.")
        for place in ("Gatineau, QC", "London, UK", "Burlington, MA", "Ontario, CA", "Canada", "Remote", "Remote, BC"):
            with self.subTest(place=place):
                self.check("outside_ontario_or_remote_eligibility_unknown", location=place)
        self.check("outside_ontario_or_remote_eligibility_unknown", location="Remote, Canada",
                   description=DETAILED + " Remote employees must be based in British Columbia.")

    def test_dates_and_start(self):
        self.check("Strong Match", title="Software Engineer – New Grad (2027 Start)",
                   description="Open to Class of 2027.")
        self.check("Potential Match", description="Expected to start in April 2027, with flexible start dates.")
        self.check("fixed_start_before_graduation", description="Candidates must start on May 15, 2027.")
        self.check("Strong Match", title="New Grad Software Engineer", description="Start date: July 2027.")
        self.check("closed_or_expired", closes_at=stamp(NOW - timedelta(hours=1)))
        self.check("closed_or_expired", closed=True)

    def test_employer_evidence_and_graduate_title_improve_ranking(self):
        profile = dict(title="Junior Software Developer", location="Ottawa, Ontario")
        direct, _ = classify(job(**profile), self.prefs, NOW)
        mirror, _ = classify(job(**profile, direct=False, original_at="", description=""), self.prefs, NOW)
        self.assertEqual((direct.category, mirror.category), ("Strong Match", "Strong Match"))
        self.assertGreater(direct.score, mirror.score)
        self.check("Strong Match", title="Software Engineer - Cloud - Graduate Level")
        self.check("Potential Match", title="Software Engineer (New Grad 2026)")
        self.check("Potential Match", title="Software Engineer",
                   location="Ottawa Office", workplace="Hybrid")

    def test_urls(self):
        self.assertEqual(url_key("http://www.jobs.lever.co/acme/abc/apply?utm_medium=email"),
                         url_key("https://jobs.lever.co/acme/abc#heading"))
        self.assertNotEqual(url_key("https://example.com/role?id=a"), url_key("https://example.com/role?id=b"))
        self.assertEqual(url_key("https://solace.bamboohr.com/careers/841?source=indeed&src=indeed&postedDate=2026-12-16"),
                         url_key("https://solace.bamboohr.com/careers/841"))
        self.assertEqual(url_key("https://example.com/careers"), "")
        self.assertEqual(url_key("javascript:alert(1)"), "")


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "db.sqlite3"
        self.store = Store(self.path)
        self.prefs = replace(load_preferences(), sources=(GH, LEVER, RSS))

    def candidates(self, instant=NOW):
        with self.store.connect() as db:
            return self.store.digest_candidates(db, self.prefs, instant)

    def queue(self, instant=NOW, key="slot", email=MAIL):
        return queue_digest(self.store, self.prefs, email, instant, key, instant, [])

    def test_initial_window_delayed_discovery_and_baseline(self):
        baseline = job("old", original_at=stamp(NOW - timedelta(days=2)))
        undated = job("undated", original_at="", original_precision="")
        self.store.ingest(GH, [baseline, undated, job("new")], self.prefs, NOW)
        self.assertEqual([row[1]["external_id"] for row in self.candidates()], ["new"])
        later = NOW + timedelta(minutes=31)
        delayed = job("delayed", original_at=stamp(NOW - timedelta(days=2)))
        result = self.store.ingest(GH, [baseline, undated, job("new"), delayed], self.prefs, later)
        self.assertEqual(result["new"], 1)
        self.assertEqual({row[1]["external_id"] for row in self.candidates(later)}, {"new", "delayed"})
        reopened = Store(self.path)
        self.assertEqual(reopened.source_states([GH.name])[GH.name]["last_success"], stamp(later))

    def test_dedup_distinct_openings_reposts_and_closure(self):
        first = job(requisition="RQ1")
        distinct = job("312", requisition="RQ2")
        self.store.ingest(GH, [first, distinct], self.prefs, NOW)
        mirror = job("mirror", posting_url=first.posting_url + "?utm_source=feed")
        result = self.store.ingest(LEVER, [mirror], self.prefs, NOW)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(len(self.candidates()), 2)
        self.assertIsNotNone(self.queue())
        self.assertEqual(self.candidates(), [])
        repost = job("repost", requisition="RQ1")
        self.store.ingest(GH, [repost, distinct], self.prefs, NOW + timedelta(minutes=30))
        self.assertEqual(self.candidates(), [])
        with self.store.connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], 2)
        fresh = job("313", title="Platform Engineer")
        self.store.ingest(GH, [fresh], self.prefs, NOW + timedelta(minutes=31))
        self.assertEqual(len(self.candidates(NOW + timedelta(minutes=32))), 1)
        self.store.ingest(GH, [], self.prefs, NOW + timedelta(minutes=33))
        self.assertEqual(self.candidates(NOW + timedelta(minutes=34)), [])

    def test_similarity_merges_across_sources_but_not_two_openings_in_one_board(self):
        first = job("one")
        self.store.ingest(GH, [first, job("another", description="Build Java applications and automated tests.")],
                          self.prefs, NOW)
        result = self.store.ingest(LEVER, [job("different-url")], self.prefs, NOW)
        self.assertEqual(result["duplicates"], 1)
        self.assertEqual(len(self.candidates()), 2)

    def test_sparse_startup_mirror_uses_unique_employer_record(self):
        primary = job("primary", location="Canada; Toronto; Toronto, Ontario, Canada", workplace="Remote")
        self.store.ingest(GH, [primary], self.prefs, NOW)
        mirror = job("startup", location="Canada", workplace="Remote", direct=False,
                     original_at="", activity_at=stamp(NOW), description="Canada, remote")
        result = self.store.ingest(RSS, [mirror], self.prefs, NOW)
        self.assertEqual(result["duplicates"], 1)
        candidates = self.candidates()
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0][4], [GH.name, RSS.name])

    def test_sparse_feed_does_not_override_explicit_employer_experience(self):
        primary = job("primary", location="Canada; Toronto", workplace="Remote",
                      description="Minimum 5+ years of professional software experience.")
        self.store.ingest(GH, [primary], self.prefs, NOW)
        mirror = job("startup", location="Canada", workplace="Remote", direct=False,
                     original_at="", activity_at=stamp(NOW), description="Canada, remote")
        self.store.ingest(RSS, [mirror], self.prefs, NOW)
        self.assertEqual(self.candidates(), [])

    def test_ambiguous_similarity_preserves_distinct_records(self):
        self.store.ingest(GH, [job("one"), job("two")], self.prefs, NOW)
        self.store.ingest(LEVER, [job("three")], self.prefs, NOW)
        self.assertEqual(len(self.candidates()), 3)

    def test_reopening_records_history_and_preserves_delivery_identity(self):
        self.store.ingest(GH, [job()], self.prefs, NOW)
        self.queue()
        self.store.ingest(GH, [], self.prefs, NOW + timedelta(minutes=30))
        self.store.ingest(GH, [job()], self.prefs, NOW + timedelta(minutes=60))
        with self.store.connect() as db:
            events = [row["event"] for row in db.execute("SELECT event FROM posting_events ORDER BY id")]
        self.assertEqual(events, ["removed", "reopened"])
        self.assertEqual(self.candidates(NOW + timedelta(minutes=60)), [])

    def test_outbox_resend_recovers_after_timeout_and_restart(self):
        self.store.ingest(GH, [job()], self.prefs, NOW)
        digest = self.queue()
        self.assertIsNone(self.queue())
        transport = Mock()
        transport.json.side_effect = [RequestError("timeout", ambiguous=True), {"id": "accepted-1"}]
        send_due(self.store, MAIL, transport, NOW, Mock(), clock=lambda: NOW)
        self.assertEqual(self.store.status()["digests"][0]["state"], "retry")
        later = NOW + timedelta(minutes=1)
        restarted = Store(self.path)
        send_due(restarted, MAIL, transport, later, Mock(), clock=lambda: later)
        self.assertEqual(restarted.status()["digests"][0]["state"], "sent")
        requests = transport.json.call_args_list
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(requests[0].kwargs["headers"]["Idempotency-Key"], "ontario-tech-jobs/" + digest)
        self.assertEqual(self.candidates(later), [])

    def test_resend_does_not_retry_after_idempotency_window(self):
        self.store.ingest(GH, [job()], self.prefs, NOW)
        self.queue()
        transport = Mock()
        transport.json.side_effect = RequestError("timeout", ambiguous=True)
        send_due(self.store, MAIL, transport, NOW, Mock(), clock=lambda: NOW)
        late = NOW + timedelta(hours=24)
        send_due(self.store, MAIL, transport, late, Mock(), clock=lambda: late)
        self.assertEqual(transport.json.call_count, 1)
        self.assertEqual(self.store.status()["digests"][0]["state"], "uncertain")

    def test_smtp_disconnection_requires_reconciliation(self):
        self.store.ingest(GH, [job()], self.prefs, NOW)
        smtp = replace(MAIL, provider="smtp", smtp_host="smtp.example.com", smtp_port=465, smtp_security="ssl")
        digest = self.queue(email=smtp)
        with patch("jobbot.mail.smtp_send", side_effect=RequestError("Lost after DATA", ambiguous=True)) as sender:
            send_due(self.store, smtp, Mock(), NOW, Mock(), clock=lambda: NOW)
            send_due(self.store, smtp, Mock(), NOW, Mock(), clock=lambda: NOW)
            sender.assert_called_once()
        self.assertEqual(self.store.status()["digests"][0]["state"], "uncertain")
        self.assertEqual(self.candidates(), [])
        resolve(self.store, digest, False, NOW)
        self.assertEqual(len(self.candidates()), 1)

    def test_smtp_wire_message_and_positive_receipt(self):
        smtp = replace(MAIL, provider="smtp", smtp_host="smtp.example.com", smtp_port=465, smtp_security="ssl")
        self.queue(email=smtp)
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM digests").fetchone()
        payload = json.loads(row["payload"])
        with patch("jobbot.mail.smtplib.SMTP_SSL") as connector:
            client = connector.return_value
            for phase in (client.mail, client.rcpt, client.data):
                phase.return_value = (250, b"accepted")
            receipt = smtp_send(smtp, row, payload)
            message = email_parser.message_from_bytes(client.data.call_args.args[0])
            self.assertEqual(message["Message-ID"], receipt)
            self.assertEqual(message["To"], MAIL.recipient)
            self.assertEqual([part.get_content_type() for part in message.get_payload()], ["text/plain", "text/html"])
            client.data.side_effect = smtplib.SMTPDataError(451, b"temporarily rejected")
            with self.assertRaises(RequestError) as failure:
                smtp_send(smtp, row, payload)
            self.assertFalse(failure.exception.ambiguous)

    def test_source_failure_isolated_from_successful_empty(self):
        now = NOW
        self.prefs = replace(self.prefs, sources=(GH, LEVER))
        with patch("jobbot.service.utcnow", return_value=now), patch("jobbot.service.fetch") as fetcher:
            fetcher.side_effect = lambda source, _: [] if source == LEVER else (_ for _ in ()).throw(
                RequestError("HTTP 503 from upstream", status=503)
            )
            discovery(self.store, self.prefs, Mock(), force=True, now=now)
        state = self.store.source_states([GH.name, LEVER.name])
        self.assertEqual(state[GH.name]["state"], "failed")
        self.assertIsNone(state[GH.name]["last_success"])
        self.assertEqual(state[LEVER.name]["retrieved"], 0)
        self.assertEqual(len(coverage_notes(self.store, self.prefs, now)), 1)

    def test_slower_source_is_not_polled_on_the_normal_interval(self):
        slow = replace(GH, minimum_poll_minutes=60)
        prefs = replace(self.prefs, sources=(slow,))
        self.store.ingest(slow, [], prefs, NOW)
        with patch("jobbot.service.fetch", return_value=[]) as fetcher:
            self.assertFalse(discovery(self.store, prefs, Mock(), now=NOW + timedelta(minutes=30)))
            fetcher.assert_not_called()
            self.assertTrue(discovery(self.store, prefs, Mock(), now=NOW + timedelta(minutes=61)))
            fetcher.assert_called_once()

    def test_digest_handles_all_jobs_and_escapes_feed_content(self):
        self.store.ingest(GH, [job(str(i), company=f"Co {i}", title="Software Engineer")
                               for i in range(125)], self.prefs, NOW)
        jobs = self.candidates()
        self.assertEqual(len(jobs), 125)
        jobs[0][1]["title"] = '<img src="bad">'
        prefs = replace(self.prefs, digest_featured_limit=None)
        payload = format_digest(jobs, NOW, prefs, ["Source failed"], MAIL.sender, MAIL.recipient)
        self.assertIn("125 New Opportunities", payload["subject"])
        self.assertEqual(payload["html"].count("<article"), 125)
        self.assertIn("&lt;img", payload["html"])
        self.assertNotIn('<img src="bad">', payload["html"])
        self.assertIn("Source failed", payload["text"])
        self.assertIn("Not specified.", payload["text"])
        HTMLParser().feed(payload["html"])

    def test_digest_features_five_and_links_every_other_match(self):
        postings = [job(str(i), company=f"Company {i}") for i in range(9)]
        postings[-1].title = "Junior Software Engineer"
        self.store.ingest(GH, postings, self.prefs, NOW)
        digest_id = self.queue()
        with self.store.connect() as db:
            payload = json.loads(db.execute("SELECT payload FROM digests WHERE id=?", (digest_id,)).fetchone()[0])
            count = db.execute("SELECT COUNT(*) FROM digest_jobs WHERE digest_id=?", (digest_id,)).fetchone()[0]
        self.assertEqual(count, 9)
        self.assertEqual(payload["html"].count("<article"), 5)
        self.assertIn("Top 5 matches", payload["text"])
        self.assertIn("More matches (4)", payload["text"])
        self.assertLess(payload["text"].index("Junior Software Engineer"), payload["text"].index("Potential Match"))
        for posting in postings:
            self.assertIn(posting.posting_url, payload["text"])

    def test_zero_results_and_unavailable_coverage_are_distinct(self):
        empty = format_digest([], NOW, self.prefs, [], MAIL.sender, MAIL.recipient)
        self.assertIn("No new opportunities were found in the completed searches.", empty["text"])
        notes = coverage_notes(self.store, self.prefs, NOW)
        unavailable = format_digest([], NOW, self.prefs, notes, MAIL.sender, MAIL.recipient)
        self.assertIn("No new opportunities could be confirmed.", unavailable["text"])
        self.assertNotIn("completed searches", unavailable["text"])

    def test_custom_schedule_handles_nonexistent_and_repeated_hours(self):
        prefs = replace(self.prefs, email_times=(time(1, 30), time(2, 30)))
        spring = list(slots_between(prefs, datetime(2027, 3, 14, 0, tzinfo=UTC),
                                    datetime(2027, 3, 15, 0, tzinfo=UTC)))
        fall = list(slots_between(prefs, datetime(2027, 11, 7, 0, tzinfo=UTC),
                                  datetime(2027, 11, 8, 0, tzinfo=UTC)))
        self.assertEqual([key.rsplit("/", 1)[-1] for _, key in spring], ["01:30"])
        self.assertEqual([key.rsplit("/", 1)[-1] for _, key in fall], ["01:30", "02:30"])

    def test_durable_schedule_and_weekend_dst(self):
        span = list(slots_between(self.prefs, datetime(2027, 3, 13, tzinfo=UTC),
                                  datetime(2027, 3, 16, tzinfo=UTC)))
        eight = {instant.astimezone(self.prefs.timezone).date(): instant.hour
                 for instant, key in span if key.endswith("08:00")}
        self.assertEqual(eight[date(2027, 3, 13)], 13)
        self.assertEqual(eight[date(2027, 3, 14)], 12)
        start = NOW - timedelta(minutes=1)
        schedule(self.store, self.prefs, MAIL, start)
        schedule(self.store, self.prefs, MAIL, NOW)
        schedule(Store(self.path), self.prefs, MAIL, NOW + timedelta(seconds=8))
        self.assertEqual(len(self.store.status()["digests"]), 1)
        self.assertEqual(next_slot(self.prefs, NOW).hour, 23)
        notes = coverage_notes(self.store, self.prefs, NOW)
        self.assertEqual(len(notes), 3)


class SourceTests(unittest.TestCase):
    def test_greenhouse_and_ashby_dates(self):
        http = Mock()
        http.json.return_value = {"jobs": [{"id": 9, "title": "Data Engineer",
            "company_name": "Acme", "absolute_url": "https://example.org/jobs/9",
            "location": {"name": "Kingston, Ontario"}, "content": "&lt;p&gt;Python&lt;/p&gt;",
            "first_published": "2026-12-15T22:25:00Z", "updated_at": "2026-12-16T10:00:00Z"}]}
        row = fetch(GH, http)[0]
        self.assertEqual(row.description, "Python")
        self.assertEqual(row.original_precision, "timestamp")
        self.assertNotEqual(row.original_at, row.updated_at)
        http.json.return_value = {"jobs": [{"id": "7", "title": "Data Engineer",
            "jobUrl": "https://jobs.ashbyhq.com/acme/7", "applyUrl": "https://jobs.ashbyhq.com/acme/7/apply",
            "isListed": True, "isRemote": True, "location": "Canada", "employmentType": "FullTime",
            "publishedAt": "2026-12-15T22:25:00Z", "descriptionPlain": "Build Python pipelines."}]}
        row = fetch(Source("ashby", "acme", "Acme"), http)[0]
        self.assertEqual(row.original_at, "")
        self.assertEqual(row.activity_label, "Ashby last published")
        self.assertEqual(row.workplace, "Remote")
        self.assertTrue(row.apply_url.endswith("/apply"))

    def test_solace_bamboohr_opening_reaches_the_digest(self):
        source = Source("bamboohr", "solace", "Solace", minimum_poll_minutes=60)
        http = Mock()
        http.json.side_effect = [
            {"meta": {"totalCount": 1}, "result": [{"id": "841", "jobOpeningName": "Junior Software Developer"}]},
            {"result": {"jobOpening": {
                "jobOpeningName": "Junior Software Developer", "jobOpeningStatus": "Open",
                "description": "<p>Develop Java services and React interfaces for the SaaS platform.</p>"
                               "<p>Expected salary range: $85,000 to $105,000.</p>",
                "location": {"city": "Ottawa", "state": "Ontario", "addressCountry": "Canada"},
                "employmentStatusLabel": "Full-Time", "locationType": "2", "datePosted": "2026-12-16",
            }}},
        ]
        jobs = fetch(source, http)
        http.check_robots.assert_any_call("https://solace.bamboohr.com/careers/list")
        http.check_robots.assert_any_call("https://solace.bamboohr.com/careers/841/detail")
        prefs = replace(load_preferences(), sources=(source,))
        with tempfile.TemporaryDirectory() as temp:
            store = Store(Path(temp) / "jobs.sqlite3")
            stats = store.ingest(source, jobs, prefs, NOW)
            with store.connect() as db:
                candidates = store.digest_candidates(db, prefs, NOW)
            payload = format_digest(candidates, NOW, prefs, [], MAIL.sender, MAIL.recipient)
        self.assertEqual(stats["new"], 1)
        self.assertEqual(candidates[0][2]["category"], "Strong Match")
        self.assertIn("https://solace.bamboohr.com/careers/841", payload["text"])
        self.assertIn("Ottawa, Ontario, Canada", payload["text"])
        self.assertIn("Hybrid", payload["text"])
        self.assertIn("$85,000 to $105,000", payload["text"])

    def test_bamboohr_incomplete_or_robot_denied_snapshot_raises(self):
        source = Source("bamboohr", "solace", "Solace")
        http = Mock()
        http.json.return_value = {"meta": {"totalCount": 3}, "result": []}
        with self.assertRaisesRegex(RequestError, "incomplete"):
            fetch(source, http)
        http.json.reset_mock()
        http.check_robots.side_effect = RequestError("Disallowed by robots.txt")
        with self.assertRaisesRegex(RequestError, "robots"):
            fetch(source, http)
        http.json.assert_not_called()

    def test_lever_pages_and_direct_apply(self):
        http = Mock()
        rows = [{"id": str(i), "text": "AI Engineer", "categories": {"location": "Ontario"},
                 "createdAt": 1797420000000, "hostedUrl": f"https://jobs.lever.co/acme/{i}",
                 "applyUrl": f"https://jobs.lever.co/acme/{i}/apply",
                 "lists": [{"text": "Qualifications", "content": "<li>Python</li>"}]}
                for i in range(101)]
        http.json.side_effect = [rows[:100], rows[100:]]
        result = fetch(LEVER, http)
        self.assertEqual(len(result), 101)
        self.assertIn("Python", result[0].description)
        self.assertIn("skip=100", http.json.call_args.args[0])

    def test_smartrecruiters_uses_only_own_detail_endpoint(self):
        http = Mock()
        http.json.side_effect = [{"totalFound": 1, "content": [{"id": "abc", "ref": "https://example.org/private"}]},
            {"name": "Engineer", "location": {"city": "Toronto", "region": "ON"},
             "postingUrl": "https://jobs.smartrecruiters.com/Acme/abc",
             "applyUrl": "https://jobs.smartrecruiters.com/Acme/abc/apply",
             "releasedDate": "2026-12-15T22:25:00+00:00",
             "typeOfEmployment": {"label": "Full-time"},
             "jobAd": {"sections": {"qualifications": {"title": "Qualifications", "text": "<p>Python</p>"}}}}]
        result = fetch(Source("smartrecruiters", "Acme", "Acme"), http)
        self.assertIn("api.smartrecruiters.com", http.json.call_args.args[0])
        self.assertEqual(result[0].description, "Qualifications\nPython")

    def test_rss_entry_and_untrusted_xml(self):
        http = Mock()
        http.request.return_value = b"""<rss version="2.0"><channel><item>
            <title>Backend Engineer at Acme</title><link>https://startup.example/jobs/24</link>
            <guid>24</guid><category>Toronto (Hybrid)</category><description>Python and SQL</description>
            <pubDate>Wed, 16 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
        result = fetch(RSS, http)
        self.assertEqual(result[0].company, "Acme")
        self.assertEqual(result[0].location, "Toronto (Hybrid)")
        self.assertEqual(result[0].original_at, "")
        self.assertEqual(result[0].activity_label, "RSS publication date")
        http.check_robots.assert_called_once_with(RSS.url)
        http.request.return_value = b'<!DOCTYPE foo [<!ENTITY x "boom">]><rss>&x;</rss>'
        with self.assertRaises(RequestError):
            fetch(RSS, http)

    def test_new_grad_feed_parses_location_from_real_summary_shape(self):
        http = Mock()
        http.request.return_value = b"""<rss version="2.0"><channel><item>
            <title>Software Engineer I at Acme</title><link>https://acme.example/jobs/510</link>
            <guid>510</guid><description>New grad role at Acme in Ottawa, ON. Category: Software Engineering</description>
            <pubDate>Wed, 16 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
        source = replace(RSS, board="new-grad-jobs", feeds_direct_links=True)
        row = fetch(source, http)[0]
        self.assertEqual(row.location, "Ottawa, ON")
        self.assertFalse(row.direct)
        self.assertEqual(row.apply_url, "https://acme.example/jobs/510")
        self.assertEqual(row.original_at, "")

    def test_startup_jobs_feed_uses_description_location_and_keeps_feed_date_distinct(self):
        http = Mock()
        http.request.return_value = b"""<rss version="2.0"><channel><item>
            <title>Junior Software Engineer at Acme</title>
            <link>https://startup.jobs/junior-software-engineer-acme-123?utm_source=rss</link>
            <guid>https://startup.jobs/junior-software-engineer-acme-123</guid>
            <description>Build developer tools with Python.&#10;&#10;Toronto, Canada &#183; $90,000 per year</description>
            <category>Engineering</category>
            <pubDate>Wed, 16 Dec 2026 12:00:00 GMT</pubDate></item></channel></rss>"""
        source = replace(RSS, board="startup-jobs-engineering",
                         url="https://startup.jobs/feeds/jobs?role=engineering")
        row = fetch(source, http)[0]
        self.assertEqual(row.location, "Toronto, Canada")
        self.assertEqual(row.original_at, "")
        self.assertEqual(row.activity_label, "RSS publication date")
        self.assertFalse(row.direct)
        self.assertEqual(row.apply_url, "")

    def test_jobicy_pages_are_remote_and_do_not_claim_original_dates_or_direct_apply(self):
        http = Mock()
        http.json.side_effect = [
            {"success": True, "statusCode": 200, "jobCount": 1, "hasMore": True,
             "nextCursor": "abc", "jobs": [{"id": 123, "jobTitle": "Software Engineer I",
             "companyName": "Acme", "jobGeo": "Canada", "url": "https://jobicy.com/jobs/123",
             "jobDescription": "<p>Build APIs</p>", "jobType": ["Full-Time"],
             "pubDate": "2026-12-16T12:00:00+00:00"}]},
            {"success": True, "statusCode": 200, "jobCount": 0, "hasMore": False,
             "nextCursor": None, "jobs": []},
        ]
        source = Source("jobicy", "canada", complete=False, minimum_poll_minutes=90)
        rows = fetch(source, http)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].location, "Canada")
        self.assertEqual(rows[0].workplace, "Remote")
        self.assertEqual(rows[0].original_at, "")
        self.assertEqual(rows[0].activity_label, "Jobicy publication date")
        self.assertFalse(rows[0].direct)
        self.assertEqual(rows[0].apply_url, "")
        self.assertIn("cursor=abc", http.json.call_args.args[0])

    def test_yc_hacker_news_job_ad_is_partial_and_preserves_submission_date(self):
        http = Mock()
        http.json.side_effect = [[123], {"id": 123, "type": "job", "time": int(utcnow().timestamp()),
            "title": "Acme (YC W26) Is Hiring a Junior Software Engineer in Toronto",
            "url": "https://jobs.ashbyhq.com/acme/123", "text": "<p>Build APIs in Toronto.</p>"}]
        source = Source("hackernews", "yc-jobs", complete=False)
        jobs = fetch(source, http)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location, "Toronto")
        self.assertEqual(jobs[0].activity_label, "Hacker News submission date")
        self.assertEqual(jobs[0].original_at, "")

    def test_canadian_new_grad_list_deduplicates_featured_rows_and_labels_dates(self):
        http = Mock()
        row = ("| ⭐ | Acme | [Junior Software Engineer](https://grind.fyi/j?t=abc) | "
               "Remote, Canada | 2026-12-16 |")
        http.request.return_value = ("## All Postings\n| Company | Role | Location | Extracted |\n"
                                     + row + "\n" + row).encode()
        source = Source("newgradgithub", "canada", complete=False)
        jobs = fetch(source, http)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location, "Remote, Canada")
        self.assertEqual(jobs[0].activity_at, "2026-12-16")
        self.assertEqual(jobs[0].original_at, "")
        http.check_robots.assert_called_once()

    def test_open_jobs_dataset_keeps_workday_first_seen_separate_from_posting_date(self):
        http = Mock()
        http.json.return_value = [
            {"platform": "workday", "company": "Acme", "jobId": "R100", "title": "Junior Developer",
             "locations": ["Toronto, ON"], "isRemote": False, "employmentType": "Full-time",
             "applyUrl": "https://acme.myworkdayjobs.com/jobs/R100",
             "postedAt": None, "firstSeenAt": "2026-12-16T12:00:00Z"},
            {"platform": "workday", "company": "Broken", "jobId": None, "title": None,
             "locations": [], "applyUrl": "https://broken.myworkdayjobs.com/undefined"},
        ]
        source = Source("openjobsdata", "new-jobs", complete=False)
        with self.assertLogs(level="WARNING"):
            jobs = fetch(source, http)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].company, "Acme")
        self.assertEqual(jobs[0].location, "Toronto, ON")
        self.assertEqual(jobs[0].original_at, "")
        self.assertEqual(jobs[0].activity_label, "Syndicated feed first seen")
        self.assertEqual(jobs[0].apply_url, "https://acme.myworkdayjobs.com/jobs/R100")
        self.assertFalse(jobs[0].direct)

    def test_first_party_alert_email_extracts_link_and_keeps_location_unverified(self):
        raw = (b"From: LinkedIn <jobalerts@linkedin.com>\n"
               b"Date: Wed, 16 Dec 2026 12:00:00 +0000\n"
               b"Subject: Software engineer jobs in Ontario\n"
               b"Content-Type: text/html; charset=utf-8\n\n"
               b'<a href="https://www.linkedin.com/jobs/search-results/?currentJobId=4503260914&amp;trackingId=abc">'
               b'Junior Software Developer at Solace</a>')
        rows = parse_alert(raw)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].posting_url, "https://www.linkedin.com/jobs/view/4503260914/")
        self.assertEqual(rows[0].company, "Solace")
        self.assertEqual(rows[0].original_at, "")
        self.assertTrue(rows[0].alert_region)
        match, exclusion = classify(rows[0], load_preferences(), NOW)
        self.assertEqual(exclusion, "")
        self.assertEqual(match.category, "Potential Match")
        self.assertIn("unverified", match.explanation)
        self.assertEqual(job_link("https://ca.indeed.com/rc/clk?jk=abc123&foo=bar"),
                         ("Indeed", "https://ca.indeed.com/viewjob?jk=abc123"))
        self.assertIsNone(job_link("https://www.linkedin.com.evil.example/jobs/view/4503260914"))

    def test_alert_mailbox_fetch_deduplicates_repeated_job_emails(self):
        raw = (b"Date: Wed, 16 Dec 2026 12:00:00 +0000\n"
               b"Subject: Software jobs in Toronto\n"
               b"Content-Type: text/html; charset=utf-8\n\n"
               b'<a href="https://www.linkedin.com/jobs/view/4503260914/">'
               b'Junior Software Developer at Solace</a>')
        client = Mock()
        client.select.return_value = ("OK", [b"1"])
        client.uid.side_effect = [("OK", [b"1 2"]), ("OK", [(b"RFC822", raw)]),
                                  ("OK", [(b"RFC822", raw)])]
        env = {"ALERT_IMAP_HOST": "imap.gmail.com", "ALERT_IMAP_USER": "jobs@example.com",
               "ALERT_IMAP_PASSWORD": "secret"}
        with patch.dict(os.environ, env), patch("jobbot.alert_mail.imaplib.IMAP4_SSL", return_value=client):
            rows = fetch(Source("emailalerts", "job-alerts", complete=False), None)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].alert_provider, "LinkedIn")
        client.select.assert_called_once_with("INBOX", readonly=True)

    def test_enabling_alert_mailbox_requires_credentials_at_startup(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "alerts.json"
            path.write_text(json.dumps({"sources": [{"kind": "emailalerts", "board": "job-alerts"}]}))
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(ConfigError, "Alert inbox needs"):
                    load_preferences(path)
            env = {"ALERT_IMAP_HOST": "imap.gmail.com", "ALERT_IMAP_USER": "jobs@example.com",
                   "ALERT_IMAP_PASSWORD": "secret"}
            with patch.dict(os.environ, env, clear=True):
                prefs = load_preferences(path)
            self.assertEqual(prefs.sources[0].name, "emailalerts:job-alerts")
            self.assertFalse(prefs.sources[0].complete)

    def test_alert_inbox_can_reuse_gmail_sender_credentials_when_opted_in(self):
        env = {"ALERT_IMAP_ENABLED": "true", "SMTP_HOST": "smtp.gmail.com",
               "SMTP_USER": "jobs@example.com", "SMTP_PASSWORD": "secret"}
        with patch.dict(os.environ, env, clear=True):
            prefs = load_preferences()
            self.assertIn("emailalerts:job-alerts", [source.name for source in prefs.sources])
            client = Mock()
            client.select.return_value = ("OK", [b"1"])
            client.uid.return_value = ("OK", [b""])
            with patch("jobbot.alert_mail.imaplib.IMAP4_SSL", return_value=client):
                self.assertEqual(fetch(Source("emailalerts", "job-alerts", complete=False), None), [])
            client.login.assert_called_once_with("jobs@example.com", "secret")

    def test_alert_link_recognizes_requested_job_boards_only(self):
        examples = {
            "https://www.glassdoor.com/job-listing/software-developer-JV_IC2281069_KO0,18.htm": "Glassdoor",
            "https://www.google.com/search?ibp=htl;jobs&htidocid=abc123": "Google Jobs",
            "https://wellfound.com/jobs/123456-software-engineer": "Wellfound",
            "https://www.jobbank.gc.ca/jobsearch/jobposting/12345678": "Job Bank",
            "https://www.workatastartup.com/jobs/130698": "YC Work at a Startup",
        }
        for url, provider in examples.items():
            with self.subTest(provider=provider):
                self.assertEqual(job_link(url)[0], provider)
        self.assertIsNone(job_link("https://example.com/jobs/software-engineer"))
        self.assertIsNone(job_link("https://www.google.com/search?ibp=htl;jobs&q=software+engineer"))

    def test_alert_location_context_does_not_borrow_previous_job(self):
        raw = (b"Date: Wed, 16 Dec 2026 12:00:00 +0000\n"
               b"Subject: Software jobs in Ontario\n"
               b"Content-Type: text/html; charset=utf-8\n\n"
               b'<div><a href="https://www.linkedin.com/jobs/view/111/">'
               b'Software Engineer at First</a> Toronto</div>'
               b'<div><a href="https://www.linkedin.com/jobs/view/222/">'
               b'Software Engineer at Second</a></div>')
        rows = parse_alert(raw)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0].location, "Toronto")
        self.assertEqual(rows[1].location, "")
        self.assertTrue(rows[1].alert_region)

    def test_alert_with_missing_date_does_not_invent_posting_or_email_date(self):
        raw = (b"Subject: Software jobs in Ontario\n"
               b"Content-Type: text/html; charset=utf-8\n\n"
               b'<a href="https://www.linkedin.com/jobs/view/111/">'
               b'Software Engineer at Example</a>')
        row = parse_alert(raw)[0]
        self.assertEqual(row.original_at, "")
        self.assertEqual(row.activity_at, "")

    def test_live_job_bank_atom_feed_extracts_ontario_role(self):
        xml = b'''<?xml version="1.0" encoding="UTF-8"?>
        <feed xmlns="http://www.w3.org/2005/Atom"><entry>
        <title type="html"><![CDATA[software engineer]]></title>
        <link rel="alternate" type="text/html" href="https://www.jobbank.gc.ca/jobsearch/jobposting/50940864"/>
        <id>https://www.jobbank.gc.ca/jobsearch/jobSearchRSSfeed?id=16b5cd6d</id>
        <updated>2026-12-16T19:00:00Z</updated>
        <summary type="html"><![CDATA[<strong>Job number:</strong> 16b5cd6d<br />
        <strong>Location:</strong> Mississauga (ON)<br />
        <strong>Employer:</strong> Fillware Technologies<br />
        <strong>Salary:</strong> $202,216.56 annually]]></summary>
        </entry></feed>'''
        http = Mock()
        http.request.return_value = xml
        rows = fetch(Source("jobbank", "software", complete=False), http)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].company, "Fillware Technologies")
        self.assertEqual(rows[0].location, "Mississauga (ON)")
        self.assertEqual(rows[0].salary, "$202,216.56 annually")
        self.assertEqual(rows[0].original_at, "")
        self.assertEqual(rows[0].activity_label, "Job Bank feed updated")
        self.assertTrue(http.check_robots.called)
        self.assertIn("searchstring=software", http.request.call_args.args[0])

    def test_job_bank_robots_delay_is_retained_for_future_requests(self):
        http = Http()
        with patch.object(http, "request", return_value=b"User-agent: *\nCrawl-delay: 5\n"):
            http.check_robots("https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed")
        self.assertEqual(http.host_spacings["www.jobbank.gc.ca"], 5)

    def test_parallel_job_bank_sources_fetch_robots_once(self):
        http = Http()
        url = "https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed"
        with patch.object(http, "request", return_value=b"User-agent: *\nCrawl-delay: 5\n") as request:
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(http.check_robots, [url] * 4))
        request.assert_called_once_with("https://www.jobbank.gc.ca/robots.txt")

    def test_linkedin_rate_limit_cools_down_host_without_fast_retry(self):
        http = Http()
        url = "https://www.linkedin.com/jobs/search/?keywords=software"
        error = HTTPError(url, 429, "Too many requests", {}, None)
        http.opener.open = Mock(side_effect=error)
        with self.assertRaises(RequestError) as failure:
            http.request(url)
        self.assertEqual(failure.exception.retry_after, 3600)
        self.assertEqual(http.opener.open.call_count, 1)
        self.assertGreater(http.hosts["www.linkedin.com"] - clock_time.monotonic(), 3500)

    def test_marketplace_source_preserves_board_date_and_direct_application(self):
        frame = Mock()
        frame.attrs = {"errors": {}}
        row = Mock()
        row.to_dict.return_value = {
            "id": "in-abc", "title": "Junior Software Engineer", "company": "Example",
            "location": "Waterloo, ON, Canada", "job_url": "https://ca.indeed.com/viewjob?jk=abc",
            "job_url_direct": "https://example.com/apply/abc", "date_posted": date(2026, 12, 16),
            "job_type": "fulltime", "description": "Build software in Python.",
            "min_amount": 100000.0, "max_amount": 120000.0, "currency": "CAD",
            "interval": "yearly", "is_remote": False,
        }
        frame.iterrows.return_value = [(0, row)]
        fake = types.SimpleNamespace(scrape_jobs=Mock(return_value=frame))
        with patch.dict("sys.modules", {"jobspy": fake}):
            jobs = fetch(Source("jobspy", "indeed-software-engineer", complete=False, queries=("software engineer",)), None)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].apply_url, "https://example.com/apply/abc")
        self.assertEqual(jobs[0].original_at, "")
        self.assertEqual(jobs[0].activity_at, "2026-12-16")
        self.assertIn("CAD", jobs[0].salary)

    def test_marketplace_block_is_recorded_as_failure(self):
        frame = Mock()
        frame.attrs = {"errors": {"google": "no job data returned"}}
        fake = types.SimpleNamespace(scrape_jobs=Mock(return_value=frame))
        with patch.dict("sys.modules", {"jobspy": fake}):
            with self.assertRaisesRegex(RequestError, "no job data returned"):
                fetch(Source("jobspy", "google-software-engineer", complete=False, queries=("software engineer",)), None)

    @unittest.skipUnless(importlib.util.find_spec("bs4"), "install requirements.txt")
    def test_linkedin_public_search_cards_keep_listing_date_separate(self):
        html = b'''<div class="base-search-card" data-entity-urn="urn:li:jobPosting:123">
          <h3 class="base-search-card__title">Junior Software Engineer</h3>
          <h4 class="base-search-card__subtitle">Example</h4>
          <span class="job-search-card__location">Toronto, Ontario, Canada</span>
          <time datetime="2026-12-16">1 day ago</time></div>'''
        http = Mock()
        http.request.return_value = html
        jobs = fetch(Source("linkedin", "software-engineer", complete=False), http)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].posting_url, "https://www.linkedin.com/jobs/view/123/")
        self.assertEqual(jobs[0].activity_at, "2026-12-16")
        self.assertEqual(jobs[0].original_at, "")
        self.assertEqual(jobs[0].location, "Toronto, Ontario, Canada")

    @unittest.skipUnless(importlib.util.find_spec("bs4"), "install requirements.txt")
    def test_wellfound_source_uses_structured_location_and_listing_date(self):
        listing = b'<p>Page 1 of 1</p><div><div><a href="/jobs/123-junior-engineer">Junior Engineer</a> today</div></div>'
        data = {"@type": "JobPosting", "title": "Junior Software Engineer",
                "identifier": {"value": "123"}, "hiringOrganization": {"name": "Example"},
                "jobLocation": [{"address": {"addressLocality": "Toronto", "addressRegion": "Ontario",
                                             "addressCountry": "Canada"}}],
                "datePosted": "2026-12-16T12:00:00Z", "description": "Build APIs in Python.",
                "employmentType": "FULL_TIME"}
        detail = ('<script type="application/ld+json">' + json.dumps(data) + '</script>').encode()
        http = Mock()
        http.request.side_effect = lambda url: listing if "/location/" in url else detail
        jobs = fetch(Source("wellfound", "ontario", complete=False), http)
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0].location, "Toronto, Ontario, Canada")
        self.assertEqual(jobs[0].original_at, "")
        self.assertEqual(jobs[0].activity_label, "Wellfound listing date")
        self.assertFalse(wellfound_recent("3 months ago"))

    def test_yc_embedded_company_jobs_parse_without_login(self):
        company = {"props": {"company": {"name": "Example", "jobs": [
            {"id": 123, "title": "Software Engineer", "location": "Remote (CA)"}
        ]}}}
        html = ('<div data-page="' + escape(json.dumps(company), quote=True) + '"></div>').encode()
        self.assertEqual(yc_page(html)["company"]["jobs"][0]["id"], 123)

    def test_configuration_requires_provider_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ConfigError):
                load_email()
        with patch.dict(os.environ, {"JOBBOT_EMAIL_FROM": MAIL.sender, "JOBBOT_EMAIL_TO": MAIL.recipient,
                                    "RESEND_API_KEY": "test"}, clear=True):
            self.assertEqual(load_email(), MAIL)


if __name__ == "__main__":
    unittest.main()
