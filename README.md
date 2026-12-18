# Ontario Tech Jobs

A single-user service that finds open software engineering, AI, ML, data, cloud, DevOps, platform, and related roles across Ontario. It polls public feeds every 30 minutes by default and sends HTML and plain-text digests at 8 AM, noon, 6 PM, and 9 PM Toronto time, seven days a week. The default profile uses June 1, 2027 as the earliest available start. Set your actual availability in [preferences.json](preferences.json).

## Free cloud hosting

Run the bot on an **Oracle Cloud Always Free VM** and use **personal Gmail SMTP** for delivery. This setup needs no paid hosting, purchased domain, or subscription. Oracle requires a payment card for identity verification and may place a temporary authorization hold. Stay on the free account and choose resources labelled **Always Free Eligible** to stay within the permanent free allowance. Free VM capacity varies by region, and Oracle can reclaim idle instances. Keep a copy of the SQLite backup outside the VM. [Oracle Free Tier FAQ](https://www.oracle.com/cloud/free/faq/) · [Always Free resource limits](https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm)

1. In your OCI home region, create one Always Free Ubuntu 24.04 instance with the default boot drive. Choose `VM.Standard.A1.Flex` with 1 OCPU and 2 GB RAM or, if available, `VM.Standard.E2.1.Micro`. Use its public IP for SSH and outbound network access. The bot needs no public HTTP port. [Oracle instance setup](https://docs.oracle.com/en-us/iaas/Content/Compute/tutorials/first-linux-instance/overview.htm)
2. Install Docker Engine and the Docker Compose plugin on the VM, then copy this repository to it. Follow [Docker setup](#docker-setup) to start the bot. [Docker’s Ubuntu installation guide](https://docs.docker.com/engine/install/ubuntu/)
3. Enable two-step verification on your personal Gmail account and create an app password. Set `JOBBOT_EMAIL_FROM` and `SMTP_USER` to your Gmail address, `JOBBOT_EMAIL_TO` to the desired inbox, and `SMTP_PASSWORD` to the app password without spaces. Use Gmail’s TLS submission port 465 from the example. [Google app password setup](https://support.google.com/accounts/answer/185833) · [Gmail SMTP configuration](https://developers.google.com/workspace/gmail/imap/imap-smtp)
4. Confirm that discovery completes with `docker compose exec jobbot python -m jobbot status`. To verify real delivery immediately, run `docker compose exec jobbot python -m jobbot send-now`. It sends to the configured address and reserves the jobs it includes. Otherwise, the scheduled digest runs automatically.

The bot scans broadly in the background. The email counts only eligible, previously unsent jobs. By default it gives the **top five matches** full details and lists the remaining roles as compact application links. Set `digest_featured_limit` in [preferences.json](preferences.json) to adjust the amount of detail.

## Run locally

Use Python 3.11 or later on macOS or Linux. Install the free marketplace client and HTML parser from `requirements.txt`. For an initial source check and a preview, run these commands from the repository root.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
python3 -m jobbot discover
python3 -m jobbot preview /tmp/ontario-jobs
python3 -m jobbot status
```

The preview writes `/tmp/ontario-jobs.html` and `/tmp/ontario-jobs.txt`. Discovery and preview do not require email credentials or send mail. The first pass over each feed establishes its baseline and may take several minutes. If a macOS Python installation lacks its own CA bundle, set `SSL_CERT_FILE=/etc/ssl/cert.pem` for local runs; the Docker image installs CA certificates.

Set up a delivery provider before running the scheduler.

```sh
cp .env.example .env
chmod 600 .env
# Edit .env with your sender, recipient, provider and credentials.
python3 -m jobbot serve
```

| Provider | Required settings |
| --- | --- |
| Resend HTTPS | `JOBBOT_EMAIL_PROVIDER=resend`, `JOBBOT_EMAIL_TO`, `JOBBOT_EMAIL_FROM`, and `RESEND_API_KEY`. Use a sender on a domain verified with Resend for regular delivery. |
| Gmail or another TLS SMTP host | `JOBBOT_EMAIL_PROVIDER=smtp`, `JOBBOT_EMAIL_TO`, `JOBBOT_EMAIL_FROM`, `SMTP_USER`, and `SMTP_PASSWORD`. Defaults use `smtp.gmail.com` with implicit TLS on port 465. Set `SMTP_SECURITY=starttls` and `SMTP_PORT=587` for a STARTTLS provider. For Gmail use an app password if available for your account. |

Environment variables already exported in the process take precedence over the local `.env`. Store secrets in your hosting provider’s secret facility or in a readable-only-to-you `.env` on the server. The example file contains no credentials. [Resend domain setup](https://resend.com/docs/dashboard/domains/introduction) · [Google app passwords](https://support.google.com/accounts/answer/185833)

`python3 -m jobbot send-now` sends a real digest and reserves the included jobs through the normal outbox. Use it after reviewing a preview if you want an immediate delivery check. `status` shows acceptance and the provider ID. For Resend, `python3 -m jobbot receipt <provider-id>` checks the provider’s latest delivery event.

## Docker setup

Run these commands on the Always Free VM or a Linux host you already have.

```sh
cp .env.example .env
chmod 600 .env
# Add the Gmail address, app password and recipient in .env.
docker compose config --quiet
docker compose up -d --build
docker compose ps
docker compose logs --tail 100 jobbot
docker compose exec jobbot python -m jobbot status
```

The named `jobs` volume preserves SQLite state. Use one container replica. Run `docker compose restart jobbot` after editing preferences. Recreate the container with `docker compose up -d --force-recreate` after changing environment variables.

### Operations and backups

- Structured JSON logs record feed results, exclusions, duplicates, updates, retry timing, and acceptance. `status` includes the latest state and last successful execution per source, recent digest states, unresolved deliveries, and the next scheduled slot. The Docker health check checks scheduler progress. Review stale or failing sources in `status`; the digest also includes that coverage information.
- To export a consistent online database backup, run `docker compose exec jobbot python -m jobbot backup /tmp/jobbot-backup.sqlite3`, then `docker compose cp jobbot:/tmp/jobbot-backup.sqlite3 ./jobbot-backup.sqlite3`. Remove the temporary container file after copying and store the backup outside the VM. Repeat with a fresh path for each backup. Protect backups because the outbox stores recipient addresses and message contents.
- For recovery, stop the service and restore the backup to `jobs.sqlite3` on a fresh volume or move the current database and both WAL sidecar files aside before restoring. Ensure the restored database is owned by UID/GID 10001. Start the service and check `status`. Verify any deliveries after the backup’s timestamp against the mail provider before resuming, since those reservations may be missing from the restored database.
- For an `uncertain` digest, use your provider logs or mailbox to establish the outcome. Record it with `python -m jobbot resolve <digest-id> accepted` or `python -m jobbot resolve <digest-id> not-accepted`. A confirmed unaccepted digest releases its jobs for a future slot. An accepted digest keeps its job reservations.
- To upgrade, back up the database, update the repository and run `docker compose up -d --build`. Numbered SQL migrations apply automatically. Do not delete the volume during upgrades.

## Search configuration

[preferences.json](preferences.json) contains the defaults. You can point `JOBBOT_CONFIG` to a separate JSON file and supply only the keys you want to override. A supplied `sources` array replaces the default list. The Compose file mounts the repository’s `preferences.json` into the container. `JOBBOT_DB` overrides the local database path.

| Setting | Effect |
| --- | --- |
| `email_times`, `timezone` | Wall-clock delivery times and IANA timezone. The default is `America/Toronto`. A custom time in the spring-forward gap is skipped. A repeated fall-back time runs once. |
| `digest_featured_limit` | Full-detail cards per digest. Defaults to five. Use `0` for an entirely compact digest or `null` to expand every match. Each digest still lists all eligible jobs and links. |
| `discovery_minutes`, `retry_discovery_minutes`, `workers` | Normal and failed-source poll intervals and the worker pool size. Upstream cooldowns take precedence. |
| `startup_lookback_hours`, `lookback_days` | Freshness windows. The first successful scan per source uses 24 hours by default. After that each source can surface previously unseen postings up to seven days old, which covers delayed indexing. |
| `include_unknown_dates_on_first_scan` | Defaults to false so undated backlog does not flood the first email. A new source ID with no date can qualify on later scans. |
| `availability_hours`, `catchup_hours` | How long a listing can go unconfirmed before it is omitted and how far back the scheduler can catch up after downtime. The scheduler sends the most recent missed slot in that window and includes eligible jobs still waiting. |
| `graduation_date`, `entry_years`, `stretch_years` | Availability and experience thresholds. Defaults allow 0–2 years and classify approximately three years as stretch. Level II roles can qualify and generally rank below equivalent junior roles. |
| `role_categories`, `search_keywords`, `description_threshold` | Technical role phrases and description signals. The score orders matches within each category. It does not serve as an additional exclusion threshold. |
| `locations` | City names and regions. Keep `Ontario` to enable province-wide coverage and Canada-wide remote eligibility. Your configured city aliases supplement the Ontario municipality dataset. Remote roles need a suitable workplace location or an eligibility statement. |
| `include_contracts`, `duplicate_similarity`, `ranking_weights` | Include potentially full-time contracts, adjust description similarity, and change the weights for role, experience, graduate fit, start date, location, recency, and employer posting evidence. |

For an employer feed, add an object with `kind`, `board`, and `company`. Use the employer’s actual public board identifier. For an authorized RSS or Atom source, provide `kind: "rss"`, a unique `board` name, and an HTTPS `url`. RSS entries should identify the employer and location. You can supply `company` for a single-employer feed, `feeds_direct_links` for a feed that links to employer postings, and `feed_dates_are_original` only when the publisher documents that meaning. Use `minimum_poll_minutes` to lengthen one source's polling interval. Add `"enabled": false` to disable an entry. Source IDs and their configuration should stay stable across deployments.

## Source coverage and limitations

The [requested-source checklist](SOURCE_COVERAGE.md) shows the live route and remaining gap for every website category in the original request.

The default list covers 51 employer boards, eight live Job Bank search feeds, four syndicated RSS feeds, the Jobicy Canada remote API, YC startup ads published to Hacker News, a Canadian new-grad list, a daily ATS dataset, Indeed, Glassdoor, LinkedIn, Wellfound, the full public YC hiring-company directory, and a Google Jobs attempt. The marketplace adapters use public pages without login or CAPTCHA bypass. The RSS and Job Bank adapters check robots.txt. Large marketplaces can rate limit or block access; these are recorded as source failures. Feed availability and employer ATS migrations can change without notice.

| Source | Access and limitations |
| --- | --- |
| Greenhouse | Public employer Job Board API. Uses first-published date when supplied and keeps update timestamps separate. Employer-specific custom fields and compensation vary. [Documentation](https://docs.greenhouse.io/job-board.html) |
| Lever | Public employer Postings API for the US data region. Includes hosted job and application URLs. Record creation, when present, provides a separately labelled freshness signal. [Documentation](https://github.com/lever/postings-api) |
| Ashby | Public listed postings with optional compensation. Ashby exposes last publication, which can reflect republication and is shown separately from the original date. [Documentation](https://developers.ashbyhq.com/docs/public-job-posting-api) |
| BambooHR | Checks Solace’s public applicant-facing careers data with robots.txt enforcement. The posting record supplies the employer's date and active status where available. Polls hourly by default. [Solace careers board](https://solace.bamboohr.com/careers) |
| SmartRecruiters | Public active postings and details, using the Canadian location filter. It can omit remotely eligible roles whose primary country is set elsewhere. [Documentation](https://developers.smartrecruiters.com/reference/v1listpostings) |
| Startup Jobs | Two keyless public RSS feeds cover engineering and remote roles, with publisher attribution and links back to Startup Jobs. Each feed exposes only its 50 newest global listings, so busy periods can push Ontario roles out before the next poll. Feed publication dates are labelled separately from employer posting dates. [Publisher and feed rules](https://startup.jobs/api/) |
| Jobicy | Its keyless public API supplies recent Canada-eligible remote roles with full descriptions and job board links. The seven-day feed is checked every 90 minutes and treated as partial, because leaving the feed does not prove a vacancy closed. Public access does not include direct employer application URLs; those require paid commercial access, which this app does not use. [Publisher API and fair-use rules](https://github.com/Jobicy/remote-jobs-api) |
| YC startup ads via Hacker News | The official public Hacker News API exposes job ads submitted by YC founders. The adapter uses only ads from the previous 14 days and requires explicit Ontario or Canada location evidence. These ads are a small subset of YC's Work at a Startup catalogue. [Official API](https://github.com/HackerNews/API) |
| Canadian new grads | A daily public GitHub list of Canadian software new-grad roles. The list has 100 recent entries and includes dates when its publisher extracted them. It is a supplemental source, so a listing is not treated as closed merely because it leaves the list. Links lead through the publisher's job page. [Source list](https://github.com/grind-fyi/Software-NewGrad-Canada) |
| Open Jobs Data | A public daily new-jobs feed extends employer coverage across Greenhouse, Lever, Ashby, SmartRecruiters, Workable, Recruitee, Personio, BambooHR, and Workday boards. It supplies employer application links but no full descriptions. The publisher's first-seen timestamp is tracked separately from an employer-reported posting date; a malformed upstream row is logged and skipped. This is a partial daily feed, so absence does not prove closure. [Dataset and schema](https://github.com/ConorsCode/open-jobs-data) |
| StartupsNorth | Public Canadian startup RSS. Its dates refer to feed entries and often have day precision. Descriptions are short and the link points to the startup board. [Publisher](https://startupsnorth.ca/about) · [Usage terms](https://startupsnorth.ca/terms) |
| New Grad Jobs | Public new-grad RSS with international coverage, including Canadian entries. Parsed locations are screened for Ontario eligibility and the source’s classification does not establish employer eligibility. The global feed is capped by its publisher. [Canadian listings](https://jobs.riteshrana.engineer/jobs/in/canada/) · [RSS publisher](https://github.com/ambicuity/New-Grad-Jobs) |
| LinkedIn | Public search cards are paginated for configured Ontario and Canada-remote role queries. A live page returned cards but later searches returned HTTP 429/303. Cards have listing dates, not original employer dates; descriptions and direct apply links are usually absent. Failed searches are recorded, not treated as zero matches. The optional IMAP alert importer remains available. [LinkedIn search](https://www.linkedin.com/jobs/search/) |
| Indeed and Glassdoor | The free [JobSpy](https://github.com/speedyapply/JobSpy) client searches each configured term as a separate tracked source. Small live checks returned five jobs per board. Direct employer links are used where supplied. Results can be capped, incomplete, or blocked; failures remain visible without discarding other terms' results. The optional IMAP alert importer remains available. |
| Google Jobs | The enabled JobSpy adapter attempts Ontario queries, but a live check returned `no job data returned`. A direct browser check encountered a CAPTCHA. There is no verified reliable free live route, and the source reports failure until one works. The optional first-party alert importer remains available. [Google job search](https://support.google.com/websearch/answer/7498276) |
| Wellfound | The adapter scans the complete public Ontario search pagination and reads recent listings' JobPosting structured data. A live scan returned 91 listings with descriptions and listing dates. Access and page structure can change. [Ontario listings](https://wellfound.com/location/ontario) |
| Work at a Startup | The adapter reads the public YC hiring-company directory and each listed company's public job page. A full scan is slower than other sources and runs daily by default. Most job records omit original dates, so the first scan establishes a baseline; later newly seen openings can be sent. The Hacker News adapter remains supplemental. [YC company directory](https://www.ycombinator.com/companies) |
| Job Bank Canada | Its public Atom search feed is polled directly for eight technical search terms, with five-second per-host spacing from robots.txt. It includes some syndicated partner listings and supplies title, employer, location, salary and a feed update date, but generally no description or original employer posting date. All eight searches completed a live discovery run on December 17, 2026. [Live feed](https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed?searchstring=software&locationstring=&page=1) |
| Ontario Public Service | Separate job alerts are available, but this source is not directly polled. [Ontario Public Service alerts](https://www.gojobs.gov.on.ca/jobsalert.aspx?Language=English) |
| Workday and other career sites | Workday documents tenant recruiting integrations. This service does not call undocumented career-site endpoints. Workday postings from participating employers arrive through Open Jobs Data, subject to its daily coverage and missing descriptions. Some may also appear through other feeds; an authorized employer RSS/Atom feed can be configured. [Workday recruiting API](https://developer.workday.com/rest-api-explorer/docs/recruiting/v4) |

### First-party job alert inbox

The `emailalerts:job-alerts` source is **disabled by default**. To use it, create free Ontario or Canada-remote job alerts on LinkedIn, Indeed, Glassdoor, Wellfound, and Job Bank, all delivered to one inbox that supports IMAP. Google Search also describes an option to [sign up for job alerts](https://support.google.com/websearch/answer/7498276), but the availability and email link format need to be checked in your account. Set `ALERT_IMAP_ENABLED=true` in `.env`. If delivery already uses Gmail SMTP and the alerts reach that same Gmail inbox, the bot reuses `SMTP_USER` and `SMTP_PASSWORD`. For another inbox, set `ALERT_IMAP_HOST`, `ALERT_IMAP_USER`, and `ALERT_IMAP_PASSWORD` separately. A Gmail app password can be used with `imap.gmail.com`; keep it only in `.env` on the deployment VM. The bot reads the inbox without deleting or marking mail as read. [LinkedIn job-alert setup](https://www.linkedin.com/help/linkedin/answer/a511279/job-alerts-on-linkedin)

For a real example email exported as `.eml`, run `python -m jobbot parse-alert path/to/alert.eml` before enabling the source. It prints the links and fields that would be ingested. The parser recognizes job links from the six sites above and YC Work at a Startup; other links are ignored. It uses the email's Date header as a separately labelled freshness signal and never treats it as the employer posting date. A role whose job location is absent can enter as a Potential Match only if the alert subject identifies an Ontario target. It is shown with an explicit location warning. Email formats and tracking links vary, so live examples are needed to verify each provider. The importer itself does not request job pages.

Ontario municipality names are derived from the Government of Ontario’s May 2026 municipalities dataset under the Open Government Licence – Ontario. The names are supplemented by configurable aliases and explicit province and remote eligibility signals. [Ontario municipalities dataset](https://open.canada.ca/data/en/dataset/62e83cbc-0731-4d66-abdc-2f2b31bcd76c) · [Licence](https://www.ontario.ca/page/open-government-licence-ontario)

## Architecture and trade-offs

1. **Discover and normalize.** Workers fetch independent public job snapshots concurrently. Requests use timeouts, per-host pacing, and bounded retries. A failed or malformed response cannot mark the source’s records closed or reset the last success. A successful empty snapshot is recorded as a success.
2. **Classify and identify.** Deterministic rules use titles, responsibilities, technologies, location, hard experience requirements, and explicit start-date evidence. Match explanations reflect those signals. Source IDs, cleaned URLs, requisition IDs, and description similarity link duplicate records. Shared titles alone are insufficient to merge employer postings. Sparse syndicated listings can match one unambiguous employer record. Ambiguous cases can remain separate. SQLite stores source records, canonical jobs, changes and removals, source executions, and digest reservations.
3. **Schedule and deliver.** SQLite transactions reserve each job in one digest, and process locks prevent overlapping discovery and delivery on the same volume. The scheduler runs alongside discovery. It features the top ranked jobs and includes additional eligible jobs as compact links. Resend retries the identical message with the same idempotency key within a conservative 23-hour window. SMTP retries explicit temporary rejections, while an ambiguous disconnect after DATA requires reconciliation. Acceptance and inbox delivery are separate states. [Resend idempotency](https://resend.com/docs/dashboard/emails/idempotency-keys)
4. **Operate and verify.** Docker packages the service for a single persistent VM. On-disk state, structured logs, preview, backups, status, and delivery reconciliation are available through the CLI. The standard library and single-node design keep cost and maintenance low. The trade-off is that a VM or attached disk failure pauses service until recovery.

Availability comes from the latest employer snapshot, feed freshness, and any published closing date. A rolling RSS feed cannot reliably report a closed listing when an item drops off its page. Timestamp precision varies by source. The digest labels original publication, other source dates, and discovery separately. Missing fields are displayed as “Not specified.” A ranking label is an estimate based on public data, especially when the employer omits a start date or minimum requirements. Employer title, description and link accuracy remain upstream dependencies. No paid LLM is used.

The first successful source scan uses a recent original date when available. Otherwise a source-provided release, creation, or feed date is used and labelled. A day-only source date qualifies if the coarse date interval overlaps the freshness window. Source failures preserve previous observations, which age out of candidate selection according to `availability_hours`. The outbox preserves the original email on retry so provider deduplication works correctly.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

The suite exercises source formats, Job Bank Atom parsing and robots pacing, technical and geographic matching, strict and flexible starts, initial and delayed discovery, publication versus update dates, duplicate identity and reopened listings, local scheduling around DST, source failure isolation, email rendering, SMTP protocol behavior with a test transport, and Resend retry/restart recovery. The public adapters can also be exercised with the `discover` and `preview` commands. The account-specific delivery check requires provider credentials and a real recipient.

Remaining coverage depends on feed access and the employer list in `preferences.json`. To add a new adapter, register its kind in [config.py](jobbot/config.py) and add a fetcher in [sources.py](jobbot/sources.py). A complete adapter must return the full available result set or raise an error before the database can apply any removal.
