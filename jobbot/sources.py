"""Adapters for public employer APIs and documented RSS/Atom feeds."""

from datetime import UTC, datetime, timedelta
from html import unescape
from email.utils import parsedate_to_datetime
import logging
import re
from urllib.parse import quote, urlencode, urlsplit
from xml.etree import ElementTree as ET

from .http import RequestError
from .alert_mail import emailalerts
from .models import Posting, clean_text, normalized, stamp, timestamp, utcnow, web_url


def text_list(*values):
    return "; ".join(dict.fromkeys(text for value in values if (text := clean_text(value))))


def ranges(values):
    result = []
    for value in values or ():
        low = value.get("min", value.get("min_value", value.get("minValue")))
        high = value.get("max", value.get("max_value", value.get("maxValue")))
        if low is None and high is None:
            continue
        unit = value.get("interval") or value.get("period") or value.get("unit") or ""
        currency = value.get("currency") or value.get("currency_type") or ""
        if low is None:
            amount = f"Up to {high:,g}" if isinstance(high, (int, float)) else f"Up to {high}"
        elif high is None:
            amount = f"From {low:,g}" if isinstance(low, (int, float)) else f"From {low}"
        else:
            amount = "–".join(f"{n:,g}" if isinstance(n, (int, float)) else str(n) for n in (low, high))
        result.append(" ".join(str(part) for part in (amount, currency, unit) if part).strip()
                      + ("" if currency else " (currency not specified)"))
    return "; ".join(dict.fromkeys(result))


def listed(payload, key=None):
    rows = payload if key is None else payload.get(key)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise RequestError("Unexpected listing format")
    return rows


def posting(source, external_id, title, location, description, url, **kwargs):
    company = clean_text(kwargs.pop("company", "")) or source.company
    title = clean_text(title)
    url = web_url(url)
    if external_id is None or external_id == "" or not title or not company or not url:
        raise RequestError("Listing missing required job ID, company, title or URL")
    return Posting(str(external_id), title, company, clean_text(location), clean_text(description), url, **kwargs)


def greenhouse(source, http):
    url = f"https://boards-api.greenhouse.io/v1/boards/{source.board}/jobs?content=true"
    result = []
    for row in listed(http.json(url), "jobs"):
        original = timestamp(row.get("first_published"))
        description = row.get("content") or ""
        # Greenhouse escapes its inline job HTML in the JSON representation.
        if "&lt;" in description:
            description = unescape(description)
        company = row.get("company_name") or source.company
        location = row.get("location") or {}
        offices = [o.get("location") for o in row.get("offices") or []] if not location.get("name") else []
        employment = row.get("employment") or {}
        result.append(posting(
            source, row.get("id"), row.get("title"), text_list(location.get("name"), *offices),
            description, row.get("absolute_url"), company=company,
            original_at=original, original_precision="date" if len(original) == 10 else "timestamp" if original else "",
            updated_at=timestamp(row.get("updated_at")), closes_at=timestamp(row.get("application_deadline"), end_of_day=True),
            requisition=str(row.get("requisition_id") or row.get("internal_job_id") or ""),
            employment=clean_text(employment.get("name") or employment.get("type") or "") if isinstance(employment, dict)
            else clean_text(employment),
        ))
    return result


def lever(source, http):
    endpoint = f"https://api.lever.co/v0/postings/{source.board}"
    result = []
    ids = set()
    limit = 100
    for skip in range(0, 10000, limit):
        rows = listed(http.json(endpoint + "?" + urlencode({"mode": "json", "limit": limit, "skip": skip})))
        for row in rows:
            if row.get("id") in ids:
                raise RequestError("Lever pagination repeated a posting")
            ids.add(row.get("id"))
            categories = row.get("categories") or {}
            sections = [clean_text(section.get("text")) + "\n" + clean_text(section.get("content"))
                        for section in row.get("lists") or []]
            main = clean_text(row.get("descriptionBodyPlain") or row.get("descriptionPlain") or row.get("description"))
            # Some payloads include the qualifications in both the description and lists.
            description = "\n".join([main, *(section for section in sections if section not in main),
                                     clean_text(row.get("additionalPlain") or row.get("additional"))])
            created = row.get("createdAt")
            activity = ""
            if isinstance(created, (int, float)) and 0 < created < 253402300799000:
                activity = stamp(datetime.fromtimestamp(created / 1000, UTC))
            result.append(posting(
                source, row.get("id"), row.get("text"),
                text_list(categories.get("location"), *(categories.get("allLocations") or [])), description,
                row.get("hostedUrl"), apply_url=web_url(row.get("applyUrl")),
                workplace=clean_text(row.get("workplaceType")), employment=clean_text(categories.get("commitment")),
                activity_at=activity, activity_label="Lever record creation" if activity else "",
                salary=ranges([row["salaryRange"]]) if row.get("salaryRange") else "",
            ))
        if len(rows) < limit:
            return result
    raise RequestError("Lever pagination safety limit exceeded")


def postal_address(address):
    if not address:
        return ""
    address = address.get("postalAddress", address)
    parts = [clean_text(address.get(field)) for field in ("addressLocality", "addressRegion", "addressCountry")]
    if parts[2].casefold() == "ca":
        parts[2] = "Canada"
    return ", ".join(dict.fromkeys(part for part in parts if part))


def ashby(source, http):
    endpoint = f"https://api.ashbyhq.com/posting-api/job-board/{source.board}?includeCompensation=true"
    result = []
    for row in listed(http.json(endpoint), "jobs"):
        if row.get("isListed") is False:
            continue
        apply = web_url(row.get("applyUrl"))
        job_url = web_url(row.get("jobUrl"))
        locations = [row.get("location"), postal_address(row.get("address"))]
        for secondary in row.get("secondaryLocations") or []:
            locations.extend([secondary.get("location"), postal_address(secondary.get("address"))])
        activity = timestamp(row.get("publishedAt"))
        salary = ""
        compensation = row.get("compensation") or {}
        if row.get("shouldDisplayCompensationOnJobPostings") is not False:
            salary = clean_text(compensation.get("scrapeableCompensationSalarySummary"))
            if not salary:
                salary = ranges([part for part in compensation.get("summaryComponents", [])
                                 if normalized(part.get("compensationType", "")) in {"salary", "base",
                                                                                     "base salary"}])
        result.append(posting(
            source, row.get("id") or job_url, row.get("title"), text_list(*locations),
            row.get("descriptionPlain") or row.get("descriptionHtml"), job_url,
            apply_url=apply, workplace=clean_text(row.get("workplaceType")) or ("Remote" if row.get("isRemote") else ""),
            employment=clean_text(row.get("employmentType")), activity_at=activity,
            activity_label="Ashby last published" if activity else "", salary=salary,
        ))
    return result


def bamboohr(source, http):
    # These are the employer's applicant-facing careers resources.
    base = f"https://{source.board}.bamboohr.com/careers"
    listing_url = f"{base}/list"
    http.check_robots(listing_url)
    index = http.json(listing_url)
    rows = listed(index, "result")
    if (index.get("meta") or {}).get("totalCount") != len(rows):
        raise RequestError("BambooHR careers listing is incomplete")
    result = []
    for row in rows:
        identifier = str(row.get("id", ""))
        if not re.fullmatch(r"[0-9]+", identifier):
            raise RequestError("BambooHR listing has an invalid posting ID")
        url = f"{base}/{identifier}"
        detail_url = f"{url}/detail"
        http.check_robots(detail_url)
        try:
            detail = http.json(detail_url)["result"]["jobOpening"]
        except RequestError as exc:
            if exc.status in {404, 410}:
                continue
            raise
        state = normalized(clean_text(detail.get("jobOpeningStatus")))
        location = detail.get("location") or row.get("location") or {}
        ats_location = detail.get("atsLocation") or row.get("atsLocation") or {}
        place = ", ".join(filter(None, (
            clean_text(ats_location.get("city") or location.get("city")),
            clean_text(ats_location.get("province") or ats_location.get("state") or location.get("state")),
            clean_text(ats_location.get("country") or location.get("addressCountry")),
        )))
        original = timestamp(detail.get("datePosted"))
        location_type = detail.get("locationType")
        if location_type is None:
            location_type = row.get("locationType")
        arrangement = {"0": "On-site", "1": "Remote", "2": "Hybrid"}.get(str(location_type), "")
        if not arrangement and row.get("isRemote") in (True, "1"):
            arrangement = "Remote"
        compensation = detail.get("compensation")
        result.append(posting(
            source, identifier, detail.get("jobOpeningName") or row.get("jobOpeningName"),
            place, detail.get("description"), url, workplace=arrangement,
            employment=clean_text(detail.get("employmentStatusLabel") or row.get("employmentStatusLabel")),
            original_at=original, original_precision="date" if len(original) == 10 else "timestamp" if original else "",
            salary=clean_text(compensation) if isinstance(compensation, str) else "",
            closed=bool(state and state != "open"),
        ))
    return result


def smartrecruiters(source, http):
    endpoint = f"https://api.smartrecruiters.com/v1/companies/{source.board}/postings"
    result = []
    ids = set()
    limit = 100
    for offset in range(0, 10000, limit):
        params = urlencode({"limit": limit, "offset": offset, "country": "ca"})
        payload = http.json(endpoint + "?" + params)
        total = payload.get("totalFound")
        if type(total) is not int or total < 0:
            raise RequestError("SmartRecruiters response missing posting count")
        rows = listed(payload, "content") if total or "content" in payload else []
        if not rows and offset < total:
            raise RequestError("SmartRecruiters pagination ended before the reported count")
        for row in rows:
            identifier = row.get("id")
            if not identifier or identifier in ids:
                raise RequestError("Invalid SmartRecruiters pagination or posting ID")
            ids.add(identifier)
            try:
                detail = http.json(endpoint + "/" + quote(str(identifier), safe=""))
            except RequestError as exc:
                if exc.status == 404:
                    continue
                raise
            location = detail.get("location") or row.get("location") or {}
            city_region = ", ".join(clean_text(location[field]) for field in ("city", "region")
                                    if location.get(field))
            place = text_list(city_region, "Canada" if not city_region and location.get("country", "").lower() == "ca" else "")
            sections = (detail.get("jobAd") or {}).get("sections") or {}
            description = "\n".join(clean_text(part.get("title")) + "\n" + clean_text(part.get("text"))
                                    for part in sections.values() if isinstance(part, dict))
            released = timestamp(detail.get("releasedDate") or row.get("releasedDate"))
            employment = detail.get("typeOfEmployment") or row.get("typeOfEmployment") or {}
            result.append(posting(
                source, identifier, detail.get("name") or row.get("name"), place, description,
                detail.get("postingUrl") or detail.get("applyUrl"), apply_url=web_url(detail.get("applyUrl")),
                workplace="Remote" if location.get("remote") else "", employment=clean_text(employment.get("label")),
                activity_at=released, activity_label="SmartRecruiters posting release" if released else "",
                closed=detail.get("active") is False,
                requisition=str(detail.get("refNumber") or row.get("refNumber") or ""),
            ))
        if offset + len(rows) >= total:
            return result
    raise RequestError("SmartRecruiters pagination safety limit exceeded")


def feed_date(value):
    iso = timestamp(value)
    if iso or not value:
        return iso
    try:
        parsed = parsedate_to_datetime(value)
        return stamp(parsed) if parsed.tzinfo is not None else ""
    except (ValueError, TypeError, OverflowError):
        return ""


def feed_rows(raw):
    if re.search(br"<!\s*(?:DOCTYPE|ENTITY)", raw, re.I) or b"\x00" in raw:
        raise RequestError("Feed contains an unsupported XML declaration or encoding")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise RequestError("Invalid RSS/Atom XML") from exc
    for element in root.iter():
        element.tag = element.tag.split("}")[-1]
    if root.tag == "rss" and root.find("channel") is not None:
        return root.findall("./channel/item")
    if root.tag == "feed":
        return root.findall("./entry")
    raise RequestError("Unexpected RSS/Atom document format")


def rss(source, http):
    http.check_robots(source.url)
    result = []
    for item in feed_rows(http.request(source.url)):
        fields = {element.tag: (element.text or "").strip() for element in item}
        title = fields.get("title", "")
        company = fields.get("company") or source.company
        if not company:
            title, separator, company = title.rpartition(" at ")
            if not separator:
                raise RequestError("RSS entry lacks company information")
        url = next((link.get("href") or link.text for link in item.findall("link")
                    if link.get("rel", "alternate") == "alternate"), "")
        pub_date = feed_date(fields.get("pubDate") or fields.get("published") or fields.get("date"))
        original = feed_date(fields.get("datePosted")) or (pub_date if source.feed_dates_are_original else "")
        activity = pub_date if not original else ""
        content = fields.get("encoded") or fields.get("description") or fields.get("content") or fields.get("summary") or ""
        location = fields.get("location") or fields.get("jobLocation") or fields.get("category") or ""
        if source.board.startswith("startup-jobs-"):
            # Startup Jobs puts the location on the last description line, not in an RSS field.
            lines = clean_text(content).splitlines()
            location = lines[-1].split(" · ", 1)[0].strip() if lines else ""
        # This public new-grad feed places the employer location in its summary.
        if not location and source.board == "new-grad-jobs":
            summary = re.fullmatch(r"New grad role at " + re.escape(company) + r" in (.+?)\. Category: (.+)",
                                   clean_text(content), re.I)
            if summary:
                location = summary[1]
                content = f"Source category: {summary[2]}"
        direct_link = web_url(fields.get("applyUrl")) or (web_url(url) if source.feeds_direct_links else "")
        if direct_link and any(urlsplit(direct_link).hostname.endswith(domain) for domain in (
            ".indeed.com", ".linkedin.com", ".glassdoor.com", ".ziprecruiter.com", ".wellfound.com"
        )):
            direct_link = ""
        # The startup feed emits day-precision indexing dates at midnight UTC.
        if activity and source.board == "startupsnorth" and activity[11:19] == "00:00:00":
            activity = activity[:10]
        result.append(posting(
            source, fields.get("guid") or fields.get("id") or url, title, location, content, url,
            company=company, apply_url=direct_link, direct=False, original_at=original,
            original_precision="date" if len(original) == 10 else "timestamp" if original else "",
            activity_at=activity, activity_label="RSS publication date" if activity else "",
            updated_at=feed_date(fields.get("updated")), closes_at=timestamp(fields.get("validThrough"), end_of_day=True),
            salary=clean_text(fields.get("salary")), employment=clean_text(fields.get("employmentType")),
            workplace=clean_text(fields.get("workplaceType")),
        ))
    return result


def jobbank_summary(value, label):
    match = re.search(r"<strong>\s*" + re.escape(label) + r":\s*</strong>\s*(.*?)(?:<br\s*/?>|$)",
                      value, re.I | re.S)
    return clean_text(match[1]) if match else ""


def jobbank(source, http):
    """Read Job Bank's public, paginated search feed with its robots crawl delay."""
    endpoint = "https://www.jobbank.gc.ca/jobsearch/feed/jobSearchRSSfeed"
    query = source.board.replace("-", " ")
    result = {}
    for page in range(1, 6):
        url = endpoint + "?" + urlencode({"searchstring": query, "locationstring": "", "page": page})
        http.check_robots(url)
        entries = feed_rows(http.request(url))
        for entry in entries:
            title = entry.findtext("title")
            summary = entry.findtext("summary") or ""
            link = next((item.get("href") for item in entry.findall("link")
                         if item.get("rel") == "alternate"), "")
            link = web_url(link)
            if not link or urlsplit(link).hostname != "www.jobbank.gc.ca" or not re.fullmatch(
                r"/jobsearch/jobposting/\d+", urlsplit(link).path
            ):
                raise RequestError("Job Bank feed entry has an unexpected job link")
            activity = feed_date(entry.findtext("updated"))
            row = posting(
                source, link.rsplit("/", 1)[-1], title, jobbank_summary(summary, "Location"), "", link,
                company=jobbank_summary(summary, "Employer"),
                salary=jobbank_summary(summary, "Salary"),
                activity_at=activity, activity_label="Job Bank feed updated" if activity else "",
                direct=False,
            )
            result[row.external_id] = row
        if len(entries) < 100:
            return list(result.values())
    logging.warning('{"event":"source_truncated","source":"%s","pages":5}', source.name)
    return list(result.values())


def jobicy(source, http):
    """Public seven-day remote feed; omitted jobs are not evidence of closure."""
    endpoint = "https://jobicy.com/api/jobs"
    result = []
    seen = set()
    cursor = ""
    for _ in range(100):
        params = {"count": 100, "geo": source.board}
        if cursor:
            params["cursor"] = cursor
        payload = http.json(endpoint + "?" + urlencode(params))
        if payload.get("success") is not True or payload.get("statusCode") != 200:
            raise RequestError("Jobicy returned an unsuccessful feed response")
        rows = listed(payload, "jobs")
        if payload.get("jobCount") != len(rows):
            raise RequestError("Jobicy feed count does not match page contents")
        for row in rows:
            identifier = row.get("id")
            if identifier in seen:
                raise RequestError("Jobicy pagination repeated a posting")
            seen.add(identifier)
            salary = ranges([{"min": row.get("salaryMin"), "max": row.get("salaryMax"),
                              "currency": row.get("salaryCurrency"), "period": row.get("salaryPeriod")}])
            published = timestamp(row.get("pubDate"))
            result.append(posting(
                source, identifier, row.get("jobTitle"), row.get("jobGeo"),
                row.get("jobDescription") or row.get("jobExcerpt"), row.get("url"),
                company=row.get("companyName"), workplace="Remote",
                employment=text_list(*(row.get("jobType") or [])), salary=salary,
                activity_at=published, activity_label="Jobicy publication date" if published else "",
                closes_at=timestamp(row.get("expiryDate"), end_of_day=True), direct=False,
            ))
        if not payload.get("hasMore"):
            return result
        next_cursor = payload.get("nextCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
            raise RequestError("Jobicy pagination is incomplete")
        cursor = next_cursor
    raise RequestError("Jobicy pagination safety limit exceeded")


def hackernews(source, http):
    """YC startup ads explicitly published through the official Hacker News API."""
    base = "https://hacker-news.firebaseio.com/v0"
    ids = http.json(base + "/jobstories.json")
    if not isinstance(ids, list) or any(type(identifier) is not int for identifier in ids):
        raise RequestError("Unexpected Hacker News job ID list")
    result = []
    cutoff = utcnow() - timedelta(days=14)
    for identifier in ids:
        row = http.json(f"{base}/item/{identifier}.json")
        if not isinstance(row, dict) or row.get("id") != identifier:
            raise RequestError("Hacker News job record is missing or invalid")
        if row.get("deleted") or row.get("dead"):
            continue
        created = row.get("time")
        if type(created) is not int or created <= 0:
            raise RequestError("Hacker News job record has no valid date")
        instant = datetime.fromtimestamp(created, UTC)
        if instant < cutoff:
            break
        headline = clean_text(row.get("title"))
        body = clean_text(row.get("text"))
        hiring = re.search(r"\s+(?:is\s+)?hiring\s+(?:a|an|for)\s+", headline, re.I)
        if not hiring:
            continue
        company, role = headline[:hiring.start()], headline[hiring.end():]
        company = re.sub(r"\s*\(YC\s+[^)]*\)", "", company, flags=re.I).strip()
        if not re.search(r"\bYC\s+[A-Z]\d{2,4}\b", headline, re.I):
            continue
        evidence = headline + "\n" + body
        place = next((name for name in ("Toronto", "Ottawa", "Waterloo", "Kitchener", "Ontario", "Canada")
                      if re.search(r"\b" + name + r"\b", evidence, re.I)), "")
        if place and re.search(r"\bremote\b", evidence, re.I):
            place = "Remote, " + place
        url = web_url(row.get("url")) or f"https://news.ycombinator.com/item?id={identifier}"
        result.append(posting(source, identifier, role, place, body or headline, url,
                              company=company, activity_at=stamp(instant),
                              activity_label="Hacker News submission date", direct=False))
    return result


def newgradgithub(source, http):
    """Daily public Canada new-grad list; extracted dates are not employer post dates."""
    url = "https://raw.githubusercontent.com/grind-fyi/Software-NewGrad-Canada/master/README.md"
    http.check_robots(url)
    raw = http.request(url).decode("utf-8")
    if "## All Postings" not in raw or "| Company | Role | Location | Extracted |" not in raw:
        raise RequestError("New-grad list format changed")
    result = []
    seen = set()
    for line in raw.splitlines():
        if not line.startswith("|"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 7:
            continue
        _, _, company, role, location, extracted, _ = parts
        match = re.fullmatch(r"\[(.+?)\]\((https://[^\s)]+)\)", role)
        if not match or company.casefold() == "company unavailable":
            continue
        link = web_url(match[2])
        if not link or link in seen:
            continue
        seen.add(link)
        activity = timestamp(extracted)
        if not activity:
            raise RequestError("New-grad list has an invalid extraction date")
        result.append(posting(
            source, link, match[1], location, "Listed in a Canadian new-grad software jobs feed.", link,
            company=company.strip("*"), workplace="Remote" if re.search(r"\bremote\b", location, re.I) else "",
            activity_at=activity, activity_label="New-grad feed extraction date", direct=False,
        ))
    if not result:
        raise RequestError("New-grad list has no readable postings")
    return result


def openjobsdata(source, http):
    """Daily newly seen ATS jobs from a public, employer-linked dataset."""
    url = "https://raw.githubusercontent.com/ConorsCode/open-jobs-data/main/data/new-jobs.json"
    http.check_robots(url)
    rows = listed(http.json(url))
    result = []
    invalid = 0
    for row in rows:
        platform = clean_text(row.get("platform"))
        company = clean_text(row.get("company"))
        job_id = row.get("jobId")
        apply_url = web_url(row.get("applyUrl"))
        if not platform or not company or not job_id or not row.get("title") or not apply_url or "undefined" in apply_url:
            invalid += 1
            continue
        locations = row.get("locations") or []
        if not isinstance(locations, list) or any(not isinstance(place, str) for place in locations):
            raise RequestError("Open Jobs Data row has invalid locations")
        original = timestamp(row.get("postedAt"))
        first_seen = timestamp(row.get("firstSeenAt"))
        result.append(posting(
            source, f"{platform}:{company}:{job_id}", row.get("title"), text_list(*locations),
            text_list(row.get("department")), apply_url, company=company, apply_url=apply_url,
            workplace="Remote" if row.get("isRemote") is True else "",
            employment=clean_text(row.get("employmentType")), original_at=original,
            original_precision="date" if len(original) == 10 else "timestamp" if original else "",
            activity_at=first_seen, activity_label="Syndicated feed first seen" if first_seen else "",
            direct=False,
        ))
    if invalid:
        logging.warning('{"event":"source_rows_skipped","source":"openjobsdata:new-jobs","count":%d}', invalid)
    if rows and not result:
        raise RequestError("Open Jobs Data has no valid employer postings")
    return result


ADAPTERS = {
    "greenhouse": greenhouse,
    "lever": lever,
    "ashby": ashby,
    "bamboohr": bamboohr,
    "smartrecruiters": smartrecruiters,
    "rss": rss,
    "jobbank": jobbank,
    "jobicy": jobicy,
    "hackernews": hackernews,
    "newgradgithub": newgradgithub,
    "openjobsdata": openjobsdata,
    "emailalerts": emailalerts,
}


def fetch(source, http):
    try:
        return ADAPTERS[source.kind](source, http)
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RequestError(f"Unexpected {source.kind} listing format ({type(exc).__name__})") from exc
