from calendar import month_name, month_abbr
from datetime import date
from functools import lru_cache
from pathlib import Path
import re

from .models import Match, clean_text, normalized, observation_time

NON_ONTARIO = re.compile(
    r"\b(?:qu[eé]bec|qc|british columbia|bc|alberta|ab|manitoba|mb|saskatchewan|sk|"
    r"nova scotia|ns|new brunswick|nb|newfoundland|prince edward island|pei|yukon|"
    r"vancouver|calgary|edmonton|montr[eé]al|halifax|winnipeg|united kingdom|uk|"
    r"united states|usa|united states of america|california|massachusetts|england|"
    r"australia|germany|france|europe|india|ukraine|poland|romania|new zealand)\b", re.I
)
FOREIGN_CODES = re.compile(r",\s*(?:MA|VT|NY|NJ|PA|MI|IL|OH|WI|TX|WA|FL|CO|NC|GA|VA|NH|AZ|OR)\b")
AMBIGUOUS_CITIES = {"london", "cambridge", "burlington", "hamilton", "paris", "windsor", "york",
                    "richmond", "perth", "orleans", "georgetown", "milton", "kingston",
                    "lincoln", "concord", "aurora", "bradford", "newmarket", "gta", "woodstock"}
SENIOR = re.compile(r"\b(?:senior|sr|staff|principal|distinguished|director|manager|"
                    r"vice president|vp|head of|chief)\b|\b(?:lead|tech lead)$|"
                    r"^(?:lead|tech lead)\b|\b(?:engineering|technical|software|team) lead\b")
HIGH_LEVEL = re.compile(r"\b(?:engineer|developer|scientist|analyst|programmer) (?:iii|iv|v|[3-9])\b")
LEVEL_TWO = re.compile(r"\b(?:(?:engineer|developer|scientist|analyst|programmer) (?:ii|[2])|level 2|"
                       r"sde ?2|intermediate|mid level)\b")
EARLY = re.compile(r"\b(?:new grad(?:uate)?s?|recent grads?|recent graduates?|university graduates?|"
                   r"early career|entry level|graduate level|campus hire|junior|jr|associate (?:software|developer|engineer|data)|"
                   r"(?:engineer|developer|programmer|sde) (?:i|1)|graduate (?:software|engineer|developer))\b")
TARGET_ROLE = re.compile(
    r"\b(?:programmer|sre|devops|sdet|mlops|qa engineer|quality automation|"
    r"(?:software|(?:back|front|full) ?(?:end|stack)|data|ai|ml|llm|automation|cloud|platform|"
    r"reliability|infrastructure|security|machine learning|robotics|web|mobile|android|ios|"
    r"systems|integration|product|application|applications|customer) (?:engineering|engineer|developer)|"
    r"(?:engineer|developer) (?:software|backend|frontend|full stack|data|machine learning)|"
    r"research engineer|developer advocate|data scientist|applied scientist|technical consultant|"
    r"ml researcher|research scientist|ai researcher|devex engineer|it analyst|developpeur(?:se)? logiciel|ingenieur logiciel|ai solution engineer|solutions architect)\b"
)
UNRELATED = re.compile(r"\b(?:account executive|sales representative|business development representative|"
                       r"revops|deal desk|revenue operations|data annotation specialist|recruiter|recruiting coordinator|administrative assistant|office administrator|"
                       r"financial analyst|retail associate|customer service representative|"
                       r"warehouse associate|software tester manual)\b")
TECH_TITLE = re.compile(r"\b(?:engineer|developer|technical|technologist|engineering|analyst|specialist|"
                        r"consultant|researcher|scientist|programmer|automation|quality|systems|solutions)\b")
PREFERRED = re.compile(r"\b(?:preferred|desirable|nice to have|bonus|a plus|asset|ideally|advantageous)\b", re.I)
NUMBER_WORDS = dict(zip(("zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
                         "nine", "ten"), range(11)))
NUMBER = r"(?:\d{1,2}(?:\.\d)?|" + "|".join(NUMBER_WORDS) + r")"
YEARS = re.compile(
    rf"(?<![\d.])(?P<a>{NUMBER})(?:\s*(?:[-–—]|to|or)\s*(?P<b>{NUMBER}))?"
    r"\s*(?P<plus>\+|or more)?\s*(?:years?|yrs?)(?:\s+(?:of\s+)?(?:[\w/-]+\s+){0,7}experience\b|"
    r"\s+(?:with|in|working|building|developing|designing|writing|using)\b)", re.I
)
EXPLICIT_GRAD = re.compile(
    r"\b(?:class of 20\d{2}|20\d{2} (?:new )?grad(?:uate)?s?|"
    r"(?:graduat(?:e|es|ed|ing|ion)|degree completion)\b[^\n.!?]{0,65}?20\d{2}|"
    r"(?:new |college |university )?grad(?:uate)?s?\s+(?:class of\s+)?20\d{2}|"
    r"new grad(?:uate)?s?|recent (?:college |university )?grad(?:uate)?s?|"
    r"university graduates?|early career program|graduate program)\b", re.I
)
MONTHS = {name.casefold(): index for index in range(1, 13)
          for name in (month_name[index], month_abbr[index])}
MONTHS["sept"] = 9
MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))
DATE_EXPR = re.compile(
    rf"\b(?:(?P<iso>20\d{{2}}-\d{{2}}-\d{{2}})|(?P<month>{MONTH})\.?\s+"
    r"(?:(?P<day>\d{1,2})(?:st|nd|rd|th)?[,]?\s+)?(?P<year>20\d{2})|"
    rf"(?P<day_first>\d{{1,2}})\s+(?P<month_second>{MONTH})\.?\s+(?P<year_second>20\d{{2}})|"
    r"(?P<season>spring|summer|fall|autumn|winter)\s+(?P<season_year>20\d{2}))\b", re.I
)
START = re.compile(r"\b(?:start date|start(?:ing|s)? (?:on|in|by|no later than|before)|"
                   r"(?:must|able to|required to|available to|expected to|anticipated to|flexible to) start|"
                   r"program (?:start|begins)|(?:202[6-9]|203\d) intake|commenc(?:e|es|ement))\b", re.I)
FIXED_START = re.compile(r"\b(?:must|required|mandatory|fixed|no flexibility|non[- ]negotiable|"
                         r"program (?:starts|begins)|start date\s*[:–-]|"
                         r"start(?:ing|s)?\s+no later than)\b|\bstart date\s*[:–-]", re.I)
FLEXIBLE = re.compile(r"\b(?:flexible|negotiable|alternate|alternative|multiple start|preferred|"
                      r"or later|tentative|approximate|expected|anticipated)\b", re.I)
SKILL_NAMES = (
    "Python", "Java", "JavaScript", "TypeScript", "C++", "C#", "Go", "Golang", "Rust", "Ruby",
    "Kotlin", "Swift", "Scala", "SQL", "PostgreSQL", "MySQL", "Redis", "MongoDB", "DynamoDB",
    "Elasticsearch", "React", "Angular", "Vue", "Next.js", "Node.js", ".NET", "Spring Boot",
    "Django", "FastAPI", "GraphQL", "REST", "gRPC", "AWS", "Azure", "GCP", "Docker",
    "Kubernetes", "Terraform", "Linux", "Git", "GitHub Actions", "Jenkins", "Kafka",
    "Spark", "Databricks", "Snowflake", "dbt", "Airflow", "BigQuery", "PyTorch", "TensorFlow",
    "scikit-learn", "Hugging Face", "LangChain", "LangGraph", "MLflow", "CUDA", "OpenAI",
    "LLMs", "RAG", "CI/CD", "Playwright", "Cypress", "Selenium", "Cucumber", "Pandas", "NumPy",
)
SKILL_PATTERNS = [
    (skill, re.compile(rf"(?<![\w+#.]){re.escape(skill)}(?![\w+#])",
                       0 if skill == "Go" else re.I))
    for skill in SKILL_NAMES
]
SALARY = re.compile(
    r"(?<![\w])(?:(?:CAD|USD|CA\$|US\$)\s*)?\$?\s*\d[\d,]*(?:\.\d+)?\s*[kK]?"
    r"\s*(?:–|—|-|to)\s*(?:(?:CAD|USD|CA\$|US\$)\s*)?\$?\s*\d[\d,]*(?:\.\d+)?\s*[kK]?"
    r"(?:\s*(?:CAD|USD|Canadian dollars|per (?:year|hour)|/\s*(?:year|yr|hour|hr)))?", re.I
)


def contains_phrase(text, phrase):
    return f" {phrase} " in f" {text} "


def workplace_for(job):
    known = normalized(job.workplace)
    if known in {"remote", "hybrid", "on site", "onsite"}:
        return {"remote": "Remote", "hybrid": "Hybrid", "on site": "On-site", "onsite": "On-site"}[known]
    for value in (job.location, job.title):
        if re.search(r"\b(?:hybrid|remote[- ]hybrid)\b", value, re.I):
            return "Hybrid"
        if re.search(r"\b(?:on[- ]?site|in office|in[- ]person)\b", value, re.I):
            return "On-site"
        if re.search(r"\b(?:remote(?:[- ](?:first|only|work))?|work from home)\b", value, re.I):
            return "Remote"
    for pattern, label in (
        (r"\b(?:hybrid (?:role|position|work(?:place| model| arrangement)?)|work hybrid)\b", "Hybrid"),
        (r"\b(?:on[- ]?site (?:role|position|workplace)|work (?:on[- ]?site|in (?:the )?office))\b", "On-site"),
        (r"\b(?:remote (?:role|position|workplace|first|only|in|within)|"
         r"work remotely|work from home|fully remote|100% remote|remotely from)\b", "Remote"),
    ):
        if re.search(pattern, job.description, re.I):
            return label
    return ""


@lru_cache(maxsize=16)
def locality_names(places):
    names = {normalized(place) for place in places}
    if "ontario" in names:
        file = Path(__file__).with_name("ontario_municipalities.txt")
        names.update(normalized(place) for place in file.read_text(encoding="utf-8").splitlines())
    names.discard("ontario")
    # Whole-field matching of municipality names avoids matching "York" in "New York".
    return frozenset(names)


def geography(job, places):
    segments = re.split(r"[;|/\n]|\s+\+\s+", job.location)
    cities = locality_names(places)
    ontario_enabled = any(normalized(place) == "ontario" for place in places)

    def is_local(segment):
        text = normalized(segment)
        if re.search(r"\bontario\s*,?\s*(?:ca|california|ny|new york|or|oregon)\b", segment, re.I):
            # ON, Canada is a province signal; Ontario, CA commonly denotes the California city.
            if not re.search(r"\bcanada\b", text):
                return False
        selectable = ontario_enabled and (
            contains_phrase(text, "ontario") or re.search(r"(?:,\s*ON\b|\(\s*ON\s*\))", segment)
            or segment.strip() == "ON"
            or re.search(r"\bON\s*[,(-]?\s*(?:CA|Canada)\b", segment)
        )
        if selectable:
            return True
        if NON_ONTARIO.search(segment) or FOREIGN_CODES.search(segment) or re.search(r"\bnew york\b", text):
            return False
        if re.search(r",\s*[A-Z]{2}\b", segment) and not re.search(r",\s*(?:ON|CA)\b", segment):
            return False
        for part in segment.split(","):
            city = re.sub(r"\b(?:remote|hybrid|on ?site|or|canada|office)\b", " ", normalized(part))
            city = " ".join(city.split())
            if city not in cities:
                continue
            if city not in AMBIGUOUS_CITIES:
                return True
            qualified_abroad = any(contains_phrase(normalized(other), city) and (
                NON_ONTARIO.search(other) or FOREIGN_CODES.search(other)
                or re.search(r"\b(?:virginia|washington|texas|iowa|connecticut|kentucky)\b", other, re.I)
            ) for other in segments if other != segment)
            if not qualified_abroad and (text == city or "canada" in text):
                return True
        return False

    local_location = any(is_local(segment) for segment in segments)
    if job.workplace != "Remote":
        return "Ontario location" if local_location else ""
    description = job.description
    location = job.location
    restrictions = [sentence for sentence in re.split(r"[\n.!?]", description)
                    if re.search(r"\b(?:must|only|required|eligible|hiring|based|available|excluding|except)\b",
                                 sentence, re.I)
                    and re.search(r"\b(?:located|reside|live|province|region|remote|based|residents|"
                                  r"eligible|canada|ontario)\b", sentence, re.I)]
    if not ontario_enabled and not local_location:
        return ""
    for text in [location, *restrictions]:
        if re.search(r"\b(?:excluding|except|outside of|not (?:in|including|eligible in))\s+(?:the province of\s+)?"
                     r"(?:ontario|on)\b", text, re.I):
            return ""
        if NON_ONTARIO.search(text) and not re.search(r"\b(?:ontario|on|across canada|all provinces)\b", text, re.I):
            restrictive = re.search(r"\b(?:must|only|required|exclusive(?:ly)?|limited to|based|reside|located)\b", text, re.I)
            exclusion = re.search(r"\b(?:excluding|except|outside of|or not in)\b", text, re.I)
            if restrictive and not exclusion:
                return ""
    if local_location:
        return "Ontario location"
    # Canada-wide remote wording in the location field is eligible. An office in
    # Canada or a right-to-work clause alone does not establish remote eligibility.
    for segment in segments:
        if re.search(r"\bcanada\b", segment, re.I) and not NON_ONTARIO.search(segment):
            if re.search(r"\b(?:remote|across|anywhere|nationwide|canada wide)\b", segment, re.I) or (
                normalized(segment) == "canada"
            ):
                return "Canada-wide remote location"
    for text in re.split(r"[.!?\n]", description):
        if is_local(text) and re.search(r"\b(?:remote(?:ly)?|work from home)\b", text, re.I) and re.search(
            r"\b(?:based|eligible|available|located|work from|remote(?:ly)? from|remote in|remote within|reside|residents|hire|hiring)\b",
            text, re.I
        ):
            return "Remote from Ontario"
        if re.search(r"\b(?:remote|work from home|work remotely)\b[^.!?\n]{0,60}"
                     r"\b(?:across|within|anywhere in|from|in) (?:all of )?Canada\b|"
                     r"\bCanada[- ](?:wide )?remote\b", text, re.I) and not NON_ONTARIO.search(text):
            return "Canada-wide remote location"
    return ""


def experience_from(description):
    section_preferred = False
    found = []
    for line in re.split(r"\n+", description):
        if re.match(r"^(?:preferred|nice to have|desired|bonus|additional assets?)\b", line, re.I):
            section_preferred = True
        elif re.match(r"^(?:minimum|basic|required|essential|what you (?:need|bring)|"
                      r"qualifications|responsibilities|benefits)\b", line, re.I):
            section_preferred = False
        for clause in re.split(r"(?<=[.!?;])\s+", line):
            clause = re.split(r"\b(?:such as|e\.g\.)\b", clause, maxsplit=1, flags=re.I)[0]
            matches = list(YEARS.finditer(clause))
            if not matches:
                continue
            for index, match in enumerate(matches):
                prefix = clause[:match.start()] if index == 0 else clause[matches[index-1].end():match.start()]
                suffix = clause[match.end():matches[index+1].start()] if index+1 < len(matches) else clause[match.end():]
                before = re.split(r"[,;]|\bbut\b", prefix)[-1]
                later = re.split(r"[,;]|\bbut\b", suffix)[0]
                required = bool(re.search(r"\b(?:required|minimum|must have|at least)\b", before, re.I))
                preferred = not required and (section_preferred or bool(PREFERRED.search(before + " " + later)))
                value = match["a"].casefold()
                years = NUMBER_WORDS[value] if value in NUMBER_WORDS else float(value)
                if re.search(r"\b(?:up to|less than|no more than|at most)\s*$", before, re.I):
                    years = 0
                # An explicitly paired alternative qualification can lower the minimum.
                if index and re.search(r"\bor\b", prefix, re.I) and found and found[-1][2] == preferred:
                    previous, evidence, _ = found.pop()
                    found.append((min(previous, years), evidence + " or " + match.group(), preferred))
                else:
                    found.append((years, match.group().strip(), preferred))
    mandatory = [value for value, _, preferred in found if not preferred]
    evidence = list(dict.fromkeys(text + (" (preferred)" if preferred else "")
                                  for _, text, preferred in found))
    return max(mandatory, default=None), "; ".join(evidence)


def start_from(job):
    for line in re.split(r"\n|[!?]|(?<!\d)\.\s+(?=[A-Z])", job.title + "\n" + job.description):
        signal = START.search(line)
        title_date = line == job.title and re.search(r"\b(?:intake|cohort|new grad|graduate|early career)\b", line, re.I)
        if not signal and not title_date:
            continue
        value = DATE_EXPR.search(line, max(0, signal.start() - 20) if signal else 0)
        if title_date and not signal and re.search(r"\b(?:class of|graduat(?:es|ing|ion))\b", line, re.I):
            continue
        if not value:
            if re.search(r"\b(?:immediate(?:ly)?|as soon as possible|ASAP)\b", line, re.I):
                return line[:180], None, bool(FIXED_START.search(line) and not FLEXIBLE.search(line))
            continue
        try:
            if value["iso"]:
                day = date.fromisoformat(value["iso"])
                precision = "day"
            elif value["season"]:
                month = {"winter": 1, "spring": 3, "summer": 6, "fall": 9, "autumn": 9}[value["season"].casefold()]
                day = date(int(value["season_year"]), month, 1)
                precision = "season"
            else:
                month = MONTHS[(value["month"] or value["month_second"]).casefold()]
                day_number = value["day"] or value["day_first"]
                day = date(int(value["year"] or value["year_second"]), month, int(day_number or 1))
                precision = "day" if day_number else "month"
        except ValueError:
            continue
        fixed = not FLEXIBLE.search(line) and bool(FIXED_START.search(line) or (
            title_date and signal
        ))
        if precision == "season":
            fixed = False
        return value.group(), day, fixed
    return "", None, False


def classify(job, prefs, now):
    if not job.closes_at:
        deadline = re.search(r"\b(?:application(?:s)? (?:deadline|close(?:s)?|due)|closing date|apply by)"
                             r"\b[^\n]{0,50}", job.description, re.I)
        if deadline and (known := DATE_EXPR.search(deadline.group())):
            try:
                if known["iso"]:
                    job.closes_at = date.fromisoformat(known["iso"]).isoformat()
                elif known["day"] or known["day_first"]:
                    month = MONTHS[(known["month"] or known["month_second"]).casefold()]
                    job.closes_at = date(int(known["year"] or known["year_second"]), month,
                                         int(known["day"] or known["day_first"])).isoformat()
            except ValueError:
                pass
    if job.closed or (job.closes_at and observation_time(job.closes_at, end_of_day=True) < now):
        return None, "closed_or_expired"
    title = normalized(job.title)
    if SENIOR.search(title) or HIGH_LEVEL.search(title) or re.search(
        r"\b(?:intern|internship|co op|part time)\b", title
    ):
        return None, "senior_or_non_full_time"
    job.workplace = workplace_for(job)
    if not job.employment:
        for mode, pattern in (("Full-time", r"full[- ]time"), ("Part-time", r"part[- ]time"),
                              ("Internship", r"internship"), ("Contract", r"contract position")):
            if re.search(rf"\b(?:employment type\s*:\s*|job type\s*:\s*|this is an?\s+)?{pattern}"
                         rf"(?:\s+(?:position|role|employment|job)\b|\s*$)", job.description, re.I | re.M):
                job.employment = mode
                break
    employment = normalized(job.employment).replace(" ", "")
    if employment.startswith(("intern", "parttime", "coop", "volunteer", "tempspartiel")):
        return None, "non_full_time_employment"
    if not prefs.include_contracts and any(word in employment for word in ("contract", "temporary", "fixedterm")):
        return None, "contract"
    for key, label in (("fulltime", "Full-time"), ("fixedterm", "Fixed-term contract"),
                       ("temporary", "Temporary"), ("contract", "Contract")):
        if employment == key:
            job.employment = label
            break
    location = geography(job, prefs.locations)
    unverified_alert_location = bool(job.alert_provider)
    if not location and not job.location and job.alert_region:
        location = "Ontario-targeted alert; job location unverified"
    elif location and job.alert_provider:
        location = f"Alert email mentions {job.location}; posting location unverified"
    if not location:
        return None, "outside_ontario_or_remote_eligibility_unknown"

    body = normalized(job.description)
    job_summary = normalized(job.description[:2200])
    evidence = [name for name, pattern in SKILL_PATTERNS if pattern.search(job.title + "\n" + job.description)]
    role = next((word for word in prefs.role_categories if contains_phrase(title, normalized(word))), None)
    technical_title = role or TARGET_ROLE.search(title)
    terms = [word for word in prefs.search_keywords if contains_phrase(body, normalized(word))]
    summary_evidence = any(contains_phrase(job_summary, normalized(word)) for word in terms)
    technical_description = (len(terms) + min(len(evidence), 2) >= prefs.description_threshold and (
        bool(terms) and (summary_evidence or TECH_TITLE.search(title))
    ))
    if (UNRELATED.search(title) and not role) or not (technical_title or technical_description):
        return None, "nontechnical_or_insufficient_technical_evidence"

    years, experience = experience_from(job.description)
    if years is not None and years > prefs.stretch_years:
        return None, "mandatory_experience_exceeds_threshold"
    graduation = ", ".join(dict.fromkeys(match.group().strip() for match in EXPLICIT_GRAD.finditer(
        job.title + "\n" + job.description
    )))
    start, start_day, fixed = start_from(job)
    if fixed and (start_day or now.astimezone(prefs.timezone).date()) < prefs.graduation_date:
        return None, "fixed_start_before_graduation"
    graduation_years = {int(year) for year in re.findall(r"20\d{2}", graduation)}
    target_year = prefs.graduation_date.year
    grad_match = target_year in graduation_years or bool(graduation_years and
        min(graduation_years) < target_year < max(graduation_years) and
        re.search(r"\b(?:to|through)\b|[–—-]", graduation)
    )
    vague_grad = graduation and not graduation_years
    early_title = bool(EARLY.search(title))
    level_two = bool(LEVEL_TWO.search(title))
    junior = early_title or grad_match or bool(vague_grad) or (years is not None and years <= prefs.entry_years)
    category = "Potential Match"
    if years is not None and years > prefs.entry_years:
        category = "Stretch Match"
    elif junior and not (graduation_years and not grad_match) and not (start_day and start_day < prefs.graduation_date):
        category = "Strong Match"
    if unverified_alert_location and category == "Strong Match":
        category = "Potential Match"

    factors = prefs.ranking_weights
    posted = observation_time(job.original_at or job.activity_at)
    age = max(0, (now - posted).total_seconds() / 86400) if posted else prefs.lookback_days
    score = round(
        factors["technical"] * (1 if technical_title else .68)
        + factors["experience"] * (1 if junior and category == "Strong Match" else .54 if years is None else .36)
        + factors["graduate"] * (1 if grad_match else .7 if vague_grad or early_title else .25 if not graduation else 0)
        + factors["start"] * (1 if start_day and start_day >= prefs.graduation_date else .5 if not start_day else 0)
        + factors["location"] * (1 if location == "Ontario location" else .9)
        + factors["recency"] * max(0, 1 - age / prefs.lookback_days)
        + factors.get("posting_evidence", 0) * (
            .55 * bool(job.direct) + .25 * bool(job.original_at) + .20 * bool(terms)
        )
        - (factors["experience"] * .2 if level_two and not early_title else 0)
    )
    why = [f"Technical work in {role or ', '.join(terms[:3])}" if (role or terms) else "Technical engineering role",
           location]
    if category == "Stretch Match":
        why.append(f"requires about {years:g} years of experience")
    elif grad_match:
        why.append(f"mentions graduation in {target_year}")
    elif early_title or vague_grad:
        why.append("early-career or graduate wording")
    elif years is not None:
        why.append(f"stated minimum of {years:g} years")
    else:
        why.append("minimum experience is unspecified")
    if level_two:
        why.append("level II or intermediate role")
    if start_day and start_day >= prefs.graduation_date:
        why.append("stated start is compatible with graduation")
    elif start_day:
        why.append("stated timing is earlier than graduation and may be flexible")
    if not job.salary:
        for line in job.description.splitlines():
            if re.search(r"\b(?:salary|compensation|pay range|base pay|CAD|USD)\b|\$\s*\d", line, re.I):
                if result := SALARY.search(line):
                    job.salary = clean_text(result.group()).strip()
                    if "$" in job.salary and not re.search(r"CAD|USD|CA\$|US\$|Canadian dollars", job.salary, re.I):
                        job.salary += " (currency not specified)"
                    break
    return Match(category, score, ". ".join([why[0], ", ".join(why[1:])]).rstrip(".") + ".",
                 experience, tuple(evidence), graduation, start), ""
