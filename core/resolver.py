"""Profile-grounded answer inference for application forms.

The answer bank answers questions it has already seen. This module
answers the rest from what the user has established elsewhere: bank
entries about the same SUBJECT, the ``facts:`` section of
profile_base.yaml, the resume selected for this job, the job's own
location and the application history.

Nothing here invents a fact. A sensitive question (citizenship,
sponsorship, clearance, convictions, licences held) is answered only
from a banked answer about the same subject. A missing profile fact
returns None and names the fact, so the job parks with an actionable
message. Skills carry the one deliberate default: a technology with no
evidence in the bank, resume or configured skills gets the LOWEST option
("0" / "No"), never a claim -- the convention the bank already uses for
every technology the user does not list.
"""
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from bisect import bisect_left
from functools import lru_cache
from importlib import import_module
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from rapidfuzz import fuzz

from .answers import best_option, truthy
from .classifier import DEFAULT_KNOWN_SKILLS, EEO_RE
from .scoring import resolve_track, term_in

# Not this rule's subject.
_NA = object()

# ------------------------------------------------------------ normalizing

_PREFIX = re.compile(r"^\s*\((?:also on form|from failed form)\)\s*", re.I)
_COUNTER = re.compile(r"\s*(?:invalid input\s*)?\d+\s*/\s*\d+\s+of\s+"
                      r"\d+\s+characters\s*$", re.I)
_BULLET = re.compile(r"^\s*(?:[-–—•·▪◦*]+|\d+[.)]|[a-z][.)])\s+", re.I)
_ASK = re.compile(r"\b(?:are you|do you|have you|will you|would you|"
                  r"can you|could you|did you|is this|does this|"
                  r"what is|what are|how many|how much)\b", re.I)
_REQUEST = re.compile(r"\b(?:please (?:indicate|select|confirm|specify|"
                      r"list|describe|provide|state)|indicate|"
                      r"select one|select the)\b", re.I)
_YES_NO_CUE = re.compile(r"^(?:are you|do you|have you|will you|would you|"
                         r"can you|could you|did you|were you|is this|"
                         r"does this|are there|if you'll require)\b", re.I)
_NEGATION = re.compile(r"\b(?:not|never|without|none|neither|nor|"
                       r"unwilling|unable|cannot|don'?t|doesn'?t|didn'?t|"
                       r"aren'?t|isn'?t|won'?t|can'?t)\b", re.I)
_NUMBER = re.compile(r"\b\d+(?:\.\d+)?\b")
# Spelled-out counts forms use ('at least three of the past five years').
# 'one' is left out: 'one of its subsidiaries' is not a count.
_NUMWORDS = {"two": "2", "three": "3", "four": "4", "five": "5",
             "six": "6", "seven": "7", "eight": "8", "nine": "9",
             "ten": "10", "sixteen": "16", "seventeen": "17",
             "eighteen": "18"}
_TENSE = (("past", re.compile(r"\b(?:did you|have you ever|ever been|ever "
                              r"had|previously|in the past)\b", re.I)),
          ("future", re.compile(r"\b(?:future|will you|would you|"
                                r"someday)\b", re.I)),
          ("now", re.compile(r"\b(?:now|currently|today|at this time|"
                             r"right now)\b", re.I)))


def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower()).strip()


def _tidy(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip(" *•:?.!")


def _full_question(question: str) -> str:
    """The question without harvest prefixes, bullets and counters."""
    q = _PREFIX.sub("", (question or "").strip())
    q = _BULLET.sub("", _COUNTER.sub("", q))
    return re.sub(r"\s+", " ", q).strip(" *•:")


def core_question(question: str) -> str:
    """The question without harvest prefixes, bullets and character
    counters. Employers often wrap the ask in a long preamble; start at
    the last sentence that carries the question itself."""
    q = _full_question(question)
    sentences = re.split(r"(?<=[.!?])\s+", q)
    if len(sentences) > 1:
        for rx in (_ASK, _REQUEST):
            hits = [i for i, s in enumerate(sentences) if rx.search(s)]
            if hits:
                return " ".join(sentences[hits[-1]:]).strip(" *•:")
    return q


def _numbers(text: str) -> Set[str]:
    """Digits and spelled-out counts a text carries."""
    out = set(_NUMBER.findall(text or ""))
    low = (text or "").lower()
    out.update(n for w, n in _NUMWORDS.items()
               if re.search(r"\b" + w + r"\b", low))
    return out


def _tense(text: str) -> Set[str]:
    """Time frames a question asks about. A bank entry about 'now or in
    the future' answers a question about either; one about the future
    alone does not answer a question about now."""
    return {name for name, rx in _TENSE if rx.search(text or "")}


def _yes(flag) -> str:
    return "Yes" if flag else "No"


def _as_bool(value, default: Optional[bool] = None) -> Optional[bool]:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("yes", "true", "1", "on"):
            return True
        if s in ("no", "false", "0", "off"):
            return False
    return default


# ------------------------------------------------------------ categories

# A tag is a SUBJECT a question can be about. Two questions about
# different subjects are never the same question however alike the
# wording -- that is what stops "citizen" borrowing "authorized".
_TAG_PATTERNS: Tuple[Tuple[str, str], ...] = (
    ("felony", r"\bfelon|\bconvict|criminal (?:record|history|offen)|"
               r"\boffense\b|ever been charged"),
    ("drug_test", r"drug (?:test|screen)"),
    ("background_check", r"background (?:check|investigation|screening|"
                         r"verification)|criminal background|"
                         r"consumer report"),
    ("clearance", r"clearance|top secret|ts/?sci|public trust|\bcac\b|"
                  r"\bnipr\b"),
    ("citizenship", r"\bcitizen|\bcitizenship\b|\bnational of\b|"
                    r"permanent resident|green ?card|naturaliz"),
    ("export_control", r"export control|\bu\.?s\.? person\b|\bitar\b|"
                       r"ear regulations"),
    # 'opt out' and 'non-competition' are not visa words.
    ("visa_sponsorship", r"sponsor|\bh-?1b\b|\bvisa\b|stem opt|"
                         r"\bopt\b(?!\s*-?(?:out|in)\b)|\bpetition\b|"
                         r"work permit|immigration status"),
    # Work status only: 'I authorize Acme to contact my prior employers'
    # is a consent, not a question about the user's status.
    ("work_authorization", r"authori[sz]ed to work|work authori[sz]|"
                           r"authori[sz]ation (?:to|for) (?:work|employment)|"
                           r"legally authorized|eligible to work|right to work|"
                           r"legally work|employment eligibility|"
                           r"authori[sz]ation status"),
    ("government_service", r"u\.?s\.? (?:federal )?government|"
                           r"(?:federal|state|local) govern|armed forces|"
                           r"\bmilitary\b|federal agenc"),
    ("non_compete", r"non-?compet[ei]|post[- ]employment obligation"),
    # "driver s license": the bank stores questions without apostrophes.
    ("driver_license", r"\bdriv(?:er|ing)['’]?s?\s+s?\s*licen[cs]e"),
    ("certification", r"certif(?:icate|ication)|\blicen[cs]e\b|"
                      r"\bcertified\b"),
    ("age", r"1[678] years|age of majority|legal age|years old|"
            r"years of age"),
    ("personal_id", r"date of birth|birth ?date|\bdob\b|social security|"
                    r"\bssn\b|passport number|national id|marital status|"
                    r"pregnan"),
    ("education", r"\bdegree\b|high school|diploma|graduate|graduat|"
                  r"enrolled|\bgpa\b|grade point|bachelor|associates?(?:'s)?|"
                  r"master'?s|\bph\.?d\b|doctorate|level of education|"
                  r"education level"),
)
_TAGS = tuple((tag, re.compile(rx, re.I)) for tag, rx in _TAG_PATTERNS)
_SENSITIVE = frozenset(tag for tag, _ in _TAG_PATTERNS) - {"education"}
_MISSING = {
    "felony": "your answer about criminal-record questions",
    "drug_test": "consent: drug_test",
    "background_check": "consent: background_check",
    "clearance": "your answer about security clearances (held or obtainable, and level)",
    "citizenship": "your citizenship answer",
    "export_control": "your answer about export-control (U.S. person) status",
    "visa_sponsorship": "your answer about visa sponsorship",
    "work_authorization": "your work-authorization answer",
    "government_service": "your answer about government or military employment",
    "non_compete": "your answer about non-compete obligations",
    "driver_license": "facts.driver_license",
    "certification": "facts.certifications",
    "age": "your answer about your age",
    "personal_id": "your answer to a personal-identification question",
    "education": "facts.highest_degree",
}
# A question carrying one of these is never answered by similarity: the
# wording itself says the subject is unusual.
_ODD = re.compile(r"\bdishonest|\blie\b|\blied\b|\blying\b|"
                  r"\bmislead|\bfraud|perjur", re.I)
_NAME_HINT = re.compile(r"\b(?:legal|full|first|last|given|family) name\b|"
                        r"\byour name\b", re.I)


def tags(text: str) -> Set[str]:
    return {tag for tag, rx in _TAGS if rx.search(text or "")}


def _bank_same_subject(text: str, ctx: "AnswerContext", allowed: Set[str],
                       ok: Optional[Callable] = None,
                       floor: float = 50) -> Optional[str]:
    """Banked answer to a question about the same subject.

    A bank entry qualifies only when every subject it mentions is one
    the question also carries, its negation, numbers and time frame
    agree, and (for a subject with extra rules) `ok` accepts it. The
    qualifying entries closest in wording must agree: when the banks
    contradict, the user settles it in facts, not here."""
    qneg = bool(_NEGATION.search(text))
    qnums = _numbers(text)
    qtense = _tense(text)
    qn = _norm(text)
    hits = []
    for bank_q, ans in ctx.bank:
        bt = ctx.bank_tags(bank_q)
        if not bt or not bt <= allowed:
            continue
        if bool(_NEGATION.search(bank_q)) != qneg:
            continue
        if _numbers(bank_q) != qnums:
            continue
        btense = _tense(bank_q)
        if not (btense <= qtense or qtense <= btense):
            continue
        if ok is not None and not ok(bank_q):
            continue
        score = max(fuzz.token_set_ratio(qn, _norm(bank_q)),
                    fuzz.token_sort_ratio(qn, _norm(bank_q)))
        hits.append((score, ans, bt == allowed))
    if not hits:
        return None
    # An entry about exactly the subjects asked outranks one about a
    # subject the preamble merely mentions: a "no clearance" entry must
    # not answer a question that asks about citizenship.
    if any(exact for _, _, exact in hits):
        hits = [h for h in hits if h[2]]
    top = max(s for s, _, _ in hits)
    near = [a for s, a, _ in hits if s >= top - 5 and top >= floor]
    if near and len({_norm(a) for a in near}) == 1:
        return near[0]
    return None


# ------------------------------------------------------------- location

_STATE_NAMES = (
    ("west virginia", "WV"), ("district of columbia", "DC"), ("washington dc",
    "DC"), ("washington d.c.", "DC"), ("new hampshire", "NH"),
    ("new jersey", "NJ"), ("new mexico", "NM"), ("new york", "NY"),
    ("north carolina", "NC"), ("north dakota", "ND"),
    ("rhode island", "RI"), ("south carolina", "SC"),
    ("south dakota", "SD"), ("washington state", "WA"),
    ("alabama", "AL"), ("alaska", "AK"), ("arizona", "AZ"),
    ("arkansas", "AR"), ("california", "CA"), ("colorado", "CO"),
    ("connecticut", "CT"), ("delaware", "DE"), ("florida", "FL"),
    ("georgia", "GA"), ("hawaii", "HI"), ("idaho", "ID"), ("illinois", "IL"),
    ("indiana", "IN"), ("iowa", "IA"), ("kansas", "KS"), ("kentucky", "KY"),
    ("louisiana", "LA"), ("maine", "ME"), ("maryland", "MD"),
    ("massachusetts", "MA"), ("michigan", "MI"), ("minnesota", "MN"),
    ("mississippi", "MS"), ("missouri", "MO"), ("montana", "MT"),
    ("nebraska", "NE"), ("nevada", "NV"), ("ohio", "OH"), ("oklahoma", "OK"),
    ("oregon", "OR"), ("pennsylvania", "PA"), ("tennessee", "TN"),
    ("texas", "TX"), ("utah", "UT"), ("vermont", "VT"),
    ("virginia", "VA"), ("wisconsin", "WI"), ("wyoming", "WY"),
)
_STATE_CODE = {name: code for name, code in _STATE_NAMES}
# Longer names first so "west virginia" is not also read as "virginia";
# a bare "washington" in a job posting means the capital.
_STATE_RES = [(re.compile(r"(?<!west )\b" + name + r"\b", re.I), code)
              for name, code in _STATE_NAMES]
_STATE_RES.append((re.compile(r"\bwashington\b(?! state)", re.I), "DC"))
# Two-letter codes only count in the position an address gives them
# (", CA" / "in CO" / "or NJ"), so "are you OK with" never reads as
# Oklahoma.
_ABBR = re.compile(r"(?:(?<=, )|(?<=,)|(?<=\()|(?<=in )|(?<=the )|"
                   r"\b(?:in|near|of|from|to|at|office|"
                   r"area|state|or)\s+)([A-Z]{2})\b")
_ABBR_CODES = {code for _, code in _STATE_NAMES}
_TITLE_ABBR = re.compile(r",\s*([A-Z][a-z])(?=\s+(?:for|in|to|at|and|or|"
                        r"area|office|region|position|role|job)\b|"
                        r"\s*[?.!*)]*$)")

_CITIES = (
    ("new york city", "NY"), ("new york", "NY"), ("nyc", "NY"),
    ("washington", "DC"), ("salt lake city", "UT"), ("kansas city", "MO"),
    ("oklahoma city", "OK"), ("new orleans", "LA"), ("san francisco", "CA"),
    ("san diego", "CA"), ("san jose", "CA"), ("los angeles", "CA"),
    ("las vegas", "NV"), ("el paso", "TX"), ("fort worth", "TX"),
    ("boston", "MA"), ("philadelphia", "PA"), ("pittsburgh", "PA"),
    ("chicago", "IL"), ("detroit", "MI"), ("atlanta", "GA"),
    ("miami", "FL"), ("orlando", "FL"), ("tampa", "FL"),
    ("dallas", "TX"), ("houston", "TX"), ("austin", "TX"),
    ("san antonio", "TX"), ("phoenix", "AZ"), ("tucson", "AZ"),
    ("denver", "CO"), ("colorado springs", "CO"), ("seattle", "WA"),
    ("portland", "OR"), ("minneapolis", "MN"), ("st. louis", "MO"),
    ("nashville", "TN"), ("memphis", "TN"), ("charlotte", "NC"),
    ("raleigh", "NC"), ("richmond", "VA"), ("baltimore", "MD"),
    ("milwaukee", "WI"), ("cleveland", "OH"), ("columbus", "OH"),
    ("cincinnati", "OH"), ("indianapolis", "IN"), ("louisville", "KY"),
    ("albuquerque", "NM"), ("hartford", "CT"), ("providence", "RI"),
    ("buffalo", "NY"), ("albany", "NY"), ("rochester", "NY"),
    ("birmingham", "AL"), ("little rock", "AR"), ("des moines", "IA"),
    ("omaha", "NE"), ("tulsa", "OK"), ("honolulu", "HI"),
    ("anchorage", "AK"), ("fayetteville", "NC"), ("norfolk", "VA"),
    ("arlington", "VA"), ("alexandria", "VA"), ("fairfax", "VA"),
    ("manassas", "VA"), ("reston", "VA"), ("tysons", "VA"),
    ("woodbridge", "VA"), ("fredericksburg", "VA"), ("charlottesville", "VA"),
    ("silver spring", "MD"), ("rockville", "MD"), ("bethesda", "MD"),
    ("germantown", "MD"), ("columbia", "MD"), ("annapolis", "MD"),
    ("frederick", "MD"),
)
_CITY_RES = tuple((re.compile(r"\b" + re.escape(city.strip()) + r"\b", re.I),
                   code) for city, code in _CITIES)
# Regions a question may name instead of states.
_REGIONS: Tuple[Tuple["re.Pattern[str]", Tuple[str, ...]], ...] = (
    (re.compile(r"\bdmv\b|\bdc metro(?:politan)?\b|\bmetropolitan washington\b|"
                r"\bwashington (?:dc |d\.c\. )?(?:metro|area)\b|"
                r"\bnational capital region\b|\bgreater washington\b", re.I),
     ("DC", "MD", "VA")),
)


def places(text: str) -> Set[str]:
    """US state codes a text names, by state, city, region or
    address-style abbreviation."""
    found = set()
    # "DMV (DC/MD/VA)": slash-separated codes read like an address list
    text = re.sub(r"\b([A-Z]{2})/(?=[A-Z]{2}\b)", r"\1, ", text or "")
    for rx, code in _STATE_RES:
        if rx.search(text):
            found.add(code)
    for rx, codes in _REGIONS:
        if rx.search(text):
            found.update(codes)
    for rx, code in _CITY_RES:
        if rx.search(text or ""):
            found.add(code)
    for m in _ABBR.finditer(text or ""):
        if m.group(1) in _ABBR_CODES:
            found.add(m.group(1))
    # "Mountlake Terrace, Wa for this position": title-case state after a
    # comma, but only where an address puts it (not "Hello, Or ...").
    for m in _TITLE_ABBR.finditer(text or ""):
        if m.group(1).upper() in _ABBR_CODES:
            found.add(m.group(1).upper())
    return found


# --------------------------------------------------------------- skills

# Canonical technology -> spellings that mean the same thing. Used only to
# find the SUBJECT of a skill question; whether the user has it is decided
# by the bank, the resume and the configured skills -- never by this list.
# Only unambiguous spellings belong here ("go", "flow" and a bare "ad" are
# ordinary English and would misread whole sentences as technologies).
TECH: Tuple[Tuple[str, ...], ...] = (
    ("microsoft 365", "m365", "office 365", "o365", "ms 365"),
    ("microsoft azure", "azure", "azure cloud"),
    ("aws", "amazon web services", "ec2", "s3", "aws lambda"),
    ("gcp", "google cloud", "bigquery"),
    ("active directory", "ad ds", "active directory domain services"),
    ("azure active directory", "azure ad", "microsoft entra", "entra id"),
    ("intune", "endpoint manager", "sccm", "mecm", "mdm"),
    ("exchange", "exchange online", "exchange server"),
    ("sharepoint", "sharepoint online"),
    ("microsoft teams", "ms teams"),
    ("onedrive", "one drive"),
    ("power platform", "power apps", "powerapps"),
    ("power automate", "powerautomate"),
    ("power bi", "powerbi"),
    ("powershell", "power shell"),
    ("python",), ("typescript",), ("javascript", "java script"),
    ("java", "jdk"), ("c++",), ("c#", "c sharp"), (".net", "asp.net"),
    ("php",), ("ruby",), ("golang", "google go"),
    ("react", "reactjs"), ("react native",), ("angular", "angularjs"),
    ("vue", "vue.js"), ("node.js", "nodejs"),
    ("html", "html5"), ("css",),
    ("rest api", "rest apis", "restful api", "restful apis", "apis", "api"),
    ("graphql",), ("soap",),
    ("sql", "mysql", "postgresql", "postgres", "t-sql", "sql server",
    "ssrs", "ssis", "oracle database", "database", "databases"),
    ("nosql", "mongodb", "redis", "elasticsearch", "kafka", "clickhouse",
    "dynamodb", "dynamo"),
    ("linux", "ubuntu", "red hat", "rhel", "centos", "debian", "suse"),
    ("windows", "windows 10", "windows 11", "windows desktop"),
    ("windows server", "server 2012", "server 2016", "server 2019",
    "server 2022"),
    ("macos", "mac os"),
    ("vmware", "vsphere", "vcenter", "esxi"), ("hyper-v", "hyperv"),
    ("docker", "containers", "containerization"),
    ("kubernetes", "kubernetes service", "openshift"),
    ("terraform", "infrastructure as code"),
    ("ansible",), ("puppet",), ("jenkins",), ("gitlab ci", "gitlab"),
    ("ci/cd", "cicd", "continuous integration", "continuous deployment",
    "ci cd"),
    ("devops", "azure devops", "devops services"),
    ("git", "github", "bitbucket"),
    ("agile", "scrum", "kanban"),
    ("itil", "itil v4", "itil foundation"),
    ("servicenow", "service now", "service-now"), ("zendesk",),
    ("jira", "confluence"), ("freshdesk",), ("bmc remedy",),
    ("dns",), ("dhcp",), ("vpn",), ("proxy",),
    ("firewall", "firewalls"), ("load balancing", "load balancer"),
    ("networking", "network administration", "network engineering",
    "network communications", "tcp/ip", "tcp ip", "subnetting",
    "routing protocols", "switching", "ospf", "bgp", "vlan", "lan", "wan"),
    ("cisco", "ccna", "ccnp", "cisco ios"), ("palo alto", "fortinet",
    "fortigate", "sonicwall"),
    ("wireshark",), ("nmap",),
    ("okta", "sso", "single sign-on", "single sign on"),
    ("mfa", "multi-factor", "multifactor", "duo"),
    ("cybersecurity", "cyber security", "infosec", "information security"),
    ("crowdstrike", "endpoint protection", "edr", "defender for endpoint"),
    ("penetration testing", "pen testing", "pentest", "ethical hacking"),
    ("siem", "splunk", "qradar", "logrhythm"),
    ("backup", "backups", "disaster recovery"),
    ("storage", "storage area network", "netapp"), ("nutanix",),
    ("endpoint management", "endpoint", "device management", "patching",
    "patch management"),
    ("group policy", "gpo"),
    ("it support", "technical support", "tech support", "help desk",
    "helpdesk", "service desk", "desktop support"),
    ("systems administration", "system administration", "sysadmin",
    "systems administrator", "server administration", "system admin"),
    ("troubleshooting", "trouble-shooting", "problem solving",
    "problem-solving"),
    ("hardware", "hardware troubleshooting"),
    ("imaging", "desktop imaging"), ("printer", "printers", "printing"),
    ("ticketing", "ticketing system", "ticketing tool"),
    ("av", "audio visual", "audiovisual", "av equipment", "a/v", "audio-visual"),
    ("broadcast", "broadcasting", "radio broadcasting", "television",
    "tv production"),
    ("camera", "cameras", "ip camera", "cctv"),
    ("access control", "access-control", "badge system"),
    ("voip", "voice over ip", "telephony", "cucm"),
    ("zoom",), ("webex",), ("ringcentral",),
    ("google workspace", "gsuite", "google suite"),
    ("salesforce", "salesforce administrator"), ("sap",),
    ("tableau", "looker"), ("excel", "microsoft excel"),
    ("machine learning", "deep learning", "data science"),
    ("data engineering", "etl", "data pipeline"),
    ("data analysis", "data analyst", "data analytics"),
    ("hpc", "high-performance computing", "slurm"),
    ("cloud", "cloud computing", "cloud infrastructure", "hybrid cloud"),
    ("on-premises", "on-prem", "on premise"),
    ("unit testing", "integration testing", "automated testing",
    "test automation", "selenium", "cypress", "playwright"),
    ("qa", "quality assurance", "manual testing", "software testing"),
    ("frontend", "front-end", "front end", "ui development"),
    ("backend", "back-end", "back end"), ("full stack", "full-stack"),
    ("llm", "rag", "large language model", "chatgpt", "anthropic claude"),
    ("ai", "artificial intelligence"),
    ("osha", "osha 30", "osha 10"), ("bicsi",),
    # Its own subject: "agentic automation" is an AI line of tools, and
    # reading it as "scripting" gave scripting the user's 0 years for it
    ("agentic automation", "agentic ai"),
    ("cat6", "structured cabling", "low voltage", "network cabling"),
    ("msp", "managed service provider"),
    ("customer service", "customer support", "customer-facing"),
    ("scripting", "automation", "script"),
    ("scala",), ("kotlin",), ("perl",), ("matlab",), ("django",),
    ("laravel",), ("nginx",), ("iis",), ("citrix",), ("veeam",), ("jamf",),
    ("oauth",), ("saml",), ("ldap",), ("hadoop",), ("android",), ("ios",),
)
# A multi-word technology must not be claimed by its last word when that
# word is another technology: "google cloud" is not "cloud", "hardware
# troubleshooting" is not "troubleshooting". Such a phrase is joined with
# underscores before matching, and that spelling joins its own group.
_JOINED: List[Tuple["re.Pattern[str]", str]] = []


def _join_shadowed_aliases() -> None:
    global TECH, _JOINED
    owner: Dict[str, tuple] = {}
    for _g in TECH:
        for _a in _g:
            if " " not in _a.lower():
                owner.setdefault(_a.lower(), _g)
    groups, joined = [], []
    for _g in TECH:
        extra = []
        for _a in _g:
            low = _a.lower()
            if " " in low and owner.get(low.rsplit(" ", 1)[-1]) not in (None, _g):
                token = re.sub(r"[^a-z0-9]+", "_", low)
                extra.append(token)
                joined.append((re.compile(r"(?<![\w.+])" + re.escape(low)
                                          + r"(?!\w)", re.I), token))
        groups.append(_g + tuple(extra) if extra else _g)
    TECH = tuple(groups)
    _JOINED = joined


_join_shadowed_aliases()


def _pre_mask(text: str) -> str:
    """Text with shadowed multi-word technologies joined into one word."""
    for _rx, _token in _JOINED:
        text = _rx.sub(_token, text or "")
    return text


_GROUP: List[Tuple["re.Pattern[str]", Tuple[str, ...]]] = []
for _group in TECH:
    _parts = []
    for _alias in _group:
        _esc = re.escape(_alias.lower()).replace(r"\ ", r"[\s\-]?")
        _esc = _esc.replace("/", r"/?")           # ci/cd == cicd
        if not _alias.startswith("."):            # node.js == nodejs
            _esc = _esc.replace(r"\.", r"\.?")
        _parts.append(_esc)
    _body = "|".join(sorted(_parts, key=len, reverse=True))
    _GROUP.append((re.compile(r"(?<![\w.+])(" + _body + r")(?!\w)", re.I),
                   _group))
_GROUP.sort(key=lambda pair: -len(pair[0].pattern))

_YEARS_Q = re.compile(r"\bhow many (?:\w+ ){0,3}years?\b|"
                      r"\bhow much experience\b|\bnumber of years\b", re.I)
_TOTAL_YEARS_RE = re.compile(
    r"how many (?:total |overall |professional )?years (?:of (?:work |"
    r"professional )?experience )?(?:do you )?have|total years of (?:work )?"
    r"experience|years of (?:professional |overall |total )?experience do "
    r"you have|how long have you worked", re.I)
_RATE_RE = re.compile(r"\brate (?:your|how would you rate)|how would you "
                      r"rate your|proficiency (?:level|rating)|skill level|"
                      r"self-?rate", re.I)
_SKILL_CUE = re.compile(r"experience|knowledge|proficien|familiar|skilled|"
                        r"expertise|comfortable|rate your|\bused\b|worked with|"
                        r"can you "
                        r"(?:manage|maintain|administer|support|install|"
                        r"configure|troubleshoot|deploy|develop|build|"
                        r"design|lead|conduct|handle|use|work)", re.I)
_SHORT_SKILL = re.compile(r"^[\w .+/#&(),'|-]{0,70}?\bexperience\b", re.I)
_INDUSTRY_RE = re.compile(r"\b[\w-]+(?:\s+[\w-]+){0,2}\s+"
                          r"(?:industry|industries|sector|markets?)\b", re.I)
# "... such as Puppet, Ansible and Chef": the examples are instances of
# the general subject before them, one known example is enough.
# No trailing \b: "(e.g., A, B)" and "(e.g. A, B)" are example lists too,
# and used to be read as one long list of requirements.
_EXAMPLES_SPLIT = re.compile(r"\b(?:such as|including|like|for example)\b"
                             r"|\be\.g\.|\binc\.|\beg\.", re.I)
# "such as / for example" name INSTANCES of the subject (any one is
# enough); "including" names PARTS of it (the subject decides).
_INSTANCE_CUE = re.compile(r"such as|for example|e\.g\.|eg\.|like|inc\.", re.I)
# These aliases prove nothing on their own: the words are ordinary
# English until a longer spelling or a configured skill says so.
_ALIAS_BLOCK = frozenset(("av", "a/v", "ai", "duo", "soap", "exchange",
                          "lan", "wan"))
_SUBJ_FILLER = frozenset(
    "a an the any some of in on with for to and or using use experience "
    "working work professional prior previous hands-on handson hand "
    "practical direct strong solid basic extensive significant relevant "
    "specific related following below listed named described various "
    "multiple different other more most least both all each this that "
    "these those your you have has do does did are is was were be been "
    "also should must can could would will may might need needed needs "
    "like comfortable familiar proficient skilled expert advanced "
    "environment environments tool tools etc eg e g".split())
_TECH_HEAD = re.compile(
    r"\b(?:tools?|software|system|systems|platforms?|languages?|frameworks?|"
    r"technolog\w+|tech|databases?|cloud|protocols?|apis?|applications?|"
    r"apps?|products?|solutions?|stack|automation|scripting|script|"
    r"development|engineering|testing|administration|admin|management|"
    r"configurations?|pipelines?|orchestration|infrastructure|librar\w+|"
    r"operating systems?|computing|analytics|networking|security)\b", re.I)
_GEN_CUE = re.compile(
    r"(?:do you have|have you had|do you possess|do you bring)\b[^.?]{0,60}?"
    r"\b(?:experience|knowledge|familiarity|proficiency|expertise|skills?|"
    r"background|understanding|exposure|certification)\b(?:\s+\w+){0,2}?"
    r"\s+(?:with|in|using|of|supporting|administering|maintaining|"
    r"developing|managing|troubleshooting|deploying|designing|building|"
    r"configuring|installing|doing|across|on)\s+(?P<a>.+)$"
    r"|\bexperience\s+(?:with|in|using|supporting|administering|maintaining|"
    r"developing|managing|troubleshooting|deploying|designing|building|"
    r"configuring|installing)\s+(?P<b>.+)$"
    r"|^\s*(?P<c>.+?)\s+experience\s*[?*]*$"
    r"|(?:have you used|did you use|have you worked with|used)\s+"
    r"(?P<d>.+?)\s+(?:before|previously|professionally)\b"
    r"|\bare you (?:comfortable|proficient|familiar|skilled|experienced|"
    r"confident)\s+(?:with|in|using)\s+(?P<e>.+)$", re.I)


def mentions(text: str) -> List[Tuple[int, str]]:
    """Technologies named in a text: (position, canonical) for each
    longest, non-overlapping alias."""
    text = _pre_mask(text)
    out, taken = [], []
    for rx, group in _GROUP:
        for m in rx.finditer(text or ""):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
            out.append((m.start(), group[0]))
    return sorted(out)


_ALIASES: Dict[str, Tuple[str, ...]] = {group[0]: group for group in TECH}
# Kinds of employer. A resume names tools, not the business model of the
# employer, so its silence says nothing: these are never answered "No".
_EMPLOYER_KIND = frozenset(("msp",))


def _canon_list(text: str) -> List[str]:
    """Canonical technologies in a text, in order, each once. 'automation
    industry' / 'MSP sector' are lines of business, not technologies."""
    out, seen = [], set()
    for _pos, canon in mentions(_INDUSTRY_RE.sub(" ", text or "")):
        if canon not in seen:
            seen.add(canon)
            out.append(canon)
    return out


def _split_examples(text: str) -> Tuple[str, bool, str]:
    """(head, has_examples, examples). A bracketed list "(e.g., A, B)"
    ends at the bracket: what follows it is part of the question, not an
    example -- "... routing protocols (e.g. TCP, BGP) and common internet
    applications" still asks about the applications."""
    m = _EXAMPLES_SPLIT.search(text or "")
    if not m:
        return text or "", False, ""
    head, tail = text[:m.start()], text[m.end():]
    if head.rstrip().endswith("("):
        close = tail.find(")")
        if close >= 0:
            head = head.rstrip()[:-1].rstrip() + " " + tail[close + 1:]
            tail = tail[:close]
    return head, True, tail


def _example_cue(text: str) -> str:
    """The words that introduced an example list, "" when there is none."""
    m = _EXAMPLES_SPLIT.search(text or "")
    return m.group(0) if m else ""


def _range_of(opt: str) -> Optional[Tuple[float, Optional[float]]]:
    """(low, high) years an option covers; high None = open ended."""
    o = (opt or "").lower().replace("–", "-").replace("—", "-")
    if re.search(r"\b(?:none|no experience|not applicable|n/a)\b", o):
        return (0.0, 0.0)
    per_year = 12.0 if re.search(r"\bmonths?\b", o) else 1.0
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to|through|thru)\s*(\d+(?:\.\d+)?)",
                  o)
    if m:
        return (float(m.group(1)) / per_year, float(m.group(2)) / per_year)
    m = (re.search(r"(\d+(?:\.\d+)?)\s*(?:\+|plus)(?!\w)", o)
         or re.search(r"(?:more than|over|at least|or more)\s*(\d+(?:\.\d+)?)",
                      o))
    if m:
        return (float(m.group(1)) / per_year, None)
    m = re.search(r"(?:less than|under|fewer than)\s*(\d+(?:\.\d+)?)", o)
    if m:
        return (0.0, float(m.group(1)) / per_year - 0.01)
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)?\b", o)
    if m:
        v = float(m.group(1)) / per_year
        return (v, v)
    return None


def _numeric(value: float, opts: List[str]):
    """A year count the way the form wants it: the option whose range
    holds the value, else the number itself."""
    if not opts:
        return str(int(value)) if value == int(value) else f"{value:g}"
    best, best_width = None, None
    for i, opt in enumerate(opts):
        span = _range_of(opt)
        if span is None:
            continue
        low, high = span
        if value < low or (high is not None and value > high):
            continue
        width = (high - low) if high is not None else 99.0
        if best_width is None or width < best_width:
            best, best_width = i, width
    return best


def _skill_years_fact(canon: str, ctx: "AnswerContext") -> Optional[float]:
    """facts.skill_years: the count the user gave a technology."""
    table = ctx.facts.get("skill_years") or {}
    if not isinstance(table, dict):
        return None
    keys = {canon} | {_norm(a) for a in _ALIASES[canon]}
    for key, val in table.items():
        if _norm(str(key)) in keys:
            try:
                return float(val)
            except (TypeError, ValueError):
                return None
    return None


def bank_years(canon: str, ctx: "AnswerContext",
               question: str = "") -> Optional[float]:
    """Years the user banked for a technology, or None when the bank has
    no usable 'how many years with <technology>' entry -- or disagrees
    with itself about it. The entry closest in wording to this question
    decides; entries as close as it must agree."""
    qn = _norm(question)
    hits = []
    for bank_q, ans in ctx.bank:
        low = _tidy(bank_q).lower()
        if not re.search(r"\b(?:years?|yrs?)\b", low):
            continue
        if canon not in set(_canon_list(low)):
            continue
        span = _range_of(str(ans))
        if span is None:
            continue
        score = 100.0 if not qn else max(
            fuzz.token_set_ratio(qn, _norm(bank_q)),
            fuzz.token_sort_ratio(qn, _norm(bank_q)))
        hits.append((score, span[0]))
    if not hits:
        return None
    top = max(s for s, _ in hits)
    vals = {v for s, v in hits if s >= top - 5}
    return vals.pop() if len(vals) == 1 else None


def _tech_evidence(canon: str, ctx: "AnswerContext",
                   question: str = "") -> Tuple[str, Optional[float]]:
    """Where the user says they have a technology: ('fact'|'bank', years)
    when they gave a count -- an explicit 0 means no -- ('resume'|'config',
    None) when the resume or the configured skills name it, ('none', None)
    when nothing of theirs does."""
    v = _skill_years_fact(canon, ctx)
    if v is not None:
        return "fact", v
    v = bank_years(canon, ctx, question)
    if v is not None:
        return "bank", v
    # a plain "do you have experience with X?" the user answered Yes to
    # (work of its own: that is the user saying they have X), or No to
    for bank_q, a in ctx.bank:
        if canon not in set(_canon_list(bank_q)) \
                or _activity_words(_full_question(bank_q)):
            continue
        if truthy(a):
            return "bank", None
        if str(a).strip().lower() == "no":
            return "bank", 0.0
    aliases = _ALIASES[canon]
    strong = [a for a in aliases if a.lower() not in _ALIAS_BLOCK] or list(aliases)
    if any(term_in(a, ctx.resume_text) for a in strong):
        return "resume", None
    if any(canon in set(_canon_list(s))
           or any(term_in(a, s) for a in aliases) for s in ctx.skills):
        return "config", None
    return "none", None


def _tech_known(canon: str, ctx: "AnswerContext",
                question: str = "") -> bool:
    """Whether the user has a technology: an explicit count wins (an
    explicit 0 means no), then the resume, then the configured skills."""
    state, years = _tech_evidence(canon, ctx, question)
    return state != "none" and (years is None or years > 0)


def _years_for(canon: str, ctx: "AnswerContext",
               question: str = "") -> Optional[float]:
    """Years with a technology: a count the user gave, 0 for a technology
    nothing of theirs names, else None (evidenced but never counted)."""
    state, years = _tech_evidence(canon, ctx, question)
    if state == "none":
        if _norm(str(ctx.facts.get("unknown_skill", "minimum"))) == "park":
            return None
        return 0.0
    if years is not None:
        return years
    default = ctx.facts.get("unlisted_skill_years")
    if default is not None:
        try:
            return float(default)
        except (TypeError, ValueError):
            return None
    return None


# -------------------------------------------------------------- context

# Which other boards' answer banks may be consulted for a subject the
# site's own bank has not seen. The site's own entry always wins.
_SITE_BANKS = {"LinkedIn": ("hs", "indeed"), "Handshake": ("li", "indeed"),
               "Indeed": ("li", "hs")}


def _other_bank(module: str):
    try:
        return import_module(f"{module}.answers").load_answers() or []
    except Exception:
        return []


def _configured_skills(cfg: dict, job: dict) -> List[str]:
    """The user's own skill list for this job: the matching track's
    skills, then the general scoring skills."""
    out: List[str] = []
    try:
        _name, track = resolve_track(
            cfg, title=(job or {}).get("title") or "",
            search_group=str((job or {}).get("search_group") or ""))
        ts = (track or {}).get("skills")
        if isinstance(ts, dict):
            out.extend(ts.keys())
        elif isinstance(ts, list):
            out.extend(x for x in ts if isinstance(x, str))
    except Exception:
        pass
    scoring = (cfg.get("scoring") or {}).get("skills") or []
    out.extend(x for x in scoring if isinstance(x, str))
    seen: Set[str] = set()
    uniq = []
    for s in out:
        key = s.strip().lower()
        if key and key not in seen:
            seen.add(key)
            uniq.append(s.strip())
    return uniq


def _norm_company(name: str) -> str:
    n = _norm(re.sub(r"\b(?:inc|llc|ltd|corp|corporation|co|company|plc|"
                     r"llp|lp|pc|group|holdings?)\b\.?", " ", name or "",
                     flags=re.I))
    return re.sub(r"\s+", " ", n).strip()


@dataclass
class AnswerContext:
    """Everything the resolver may ground an answer in. Built once per
    application; `decisions` and `missing` are its audit trail."""
    facts: Dict = field(default_factory=dict)
    bank: List[Tuple[str, str]] = field(default_factory=list)
    resume_text: str = ""
    skills: List[str] = field(default_factory=list)
    profile: Dict = field(default_factory=dict)
    job: Dict = field(default_factory=dict)
    company: str = ""
    applied_companies: Set[str] = field(default_factory=set)
    today: date = field(default_factory=date.today)
    decisions: List[Tuple[str, str, str]] = field(default_factory=list)
    missing: List[str] = field(default_factory=list)
    why: str = ""
    # what the CURRENT question is waiting for ("" once it is answered):
    # the engine quotes it in the park message
    need: str = ""
    deferred: str = ""
    _tag_cache: Dict[str, Set[str]] = field(default_factory=dict, repr=False)

    def bank_tags(self, bank_q: str) -> Set[str]:
        got = self._tag_cache.get(bank_q)
        if got is None:
            got = tags(bank_q)
            self._tag_cache[bank_q] = got
        return got

    def park(self, what: str) -> None:
        """Name the fact that would have answered this and give up."""
        if what and what not in self.missing:
            self.missing.append(what)
        if what:
            self.need = what
        return None

    def fact_flag(self, key: str, default=None):
        """A yes/no profile fact; parks on facts.<key> when it is unset."""
        flag = _as_bool(self.facts.get(key, default))
        return flag if flag is not None else self.park(f"facts.{key}")

    def consents(self) -> Set[str]:
        return {str(c) for c in self.facts.get("consents") or []}

    def area(self) -> Set[str]:
        out = set()
        for item in self.facts.get("work_area_states") or []:
            key = _norm(str(item))
            if key:
                out.add(_STATE_CODE.get(key, key.upper()))
        return out


def build_context(cfg: dict, job: dict, resume_text: str, bank,
                  platform: str = "LinkedIn",
                  applied_companies: Sequence[str] = ()) -> AnswerContext:
    """Collect everything a form may be answered from. `bank` is the
    site's own (layered) answer bank; the other boards' banks follow it
    for subjects this one has not seen."""
    merged: List[Tuple[str, str]] = []
    seen: Set[str] = set()
    sources = [list(bank or [])]
    sources += [_other_bank(mod) for mod in _SITE_BANKS.get(platform, ())]
    for source in sources:
        for q, a in source:
            key = _norm(q)
            if key and key not in seen:
                seen.add(key)
                merged.append((q, a))
    job = job or {}
    skills = _configured_skills(cfg or {}, job)
    have = {s.lower() for s in skills}
    # skills the user has attested (classifier's baseline list): they
    # count as HAS -- never as '0 years' / 'No' -- but say nothing about
    # how long, so a year count for them still parks
    skills += [s for s in DEFAULT_KNOWN_SKILLS if s.lower() not in have]
    return AnswerContext(
        facts=dict((cfg or {}).get("facts") or {}),
        bank=merged,
        resume_text=resume_text or "",
        skills=skills,
        profile=dict((cfg or {}).get("profile") or {}),
        job=job,
        company=(job.get("company") or "").strip(),
        applied_companies={_norm_company(c) for c in applied_companies if c},
    )


# ------------------------------------------------------------ sensitive

_CLEAR_WORD = re.compile(r"clearance|top secret|ts/?sci|public trust", re.I)
_OBTAIN = re.compile(r"\bobtain|eligib|able to (?:get|acquire|secure)|"
                     r"willing to (?:get|acquire|secure)|capable of|"
                     r"apply for|clearance processing|clearance ready", re.I)
_HOLD = re.compile(r"\b(?:hold|holds|holding|possess|maintain|active|"
                   r"current|existing|granted|have)\b", re.I)
_LEVELS = ("top secret", "ts/sci", "ts-sci", "tssci", "ts sci", "secret",
           "confidential", "public trust", "suitability", "q clearance",
           "l clearance")
_EVER = re.compile(r"\bever\b|\bpreviously\b|\bin the past\b", re.I)
_FOREIGN = re.compile(r"\b(?:canada|mexico|united kingdom|\buk\b|ireland|"
                      r"germany|france|india|china|australia|japan|"
                      r"singapore|netherlands|brazil)\b", re.I)
_US_CITIZEN_ANS = re.compile(r"citizen|green ?card|permanent resident|^yes$",
                             re.I)
_CERT_WILLING = re.compile(r"willing to obtain|after being hired|willing to "
                           r"get|or able to obtain", re.I)
_WILLING = re.compile(r"willing|consent|agree|submit|undergo|authoriz|"
                      r"permit|comfortable", re.I)


def _levels(text: str) -> Set[str]:
    low = re.sub(r"\s+", " ", text.lower())
    return {lvl for lvl in _LEVELS if lvl in low}


def _last_sentence(text: str, rx: "re.Pattern[str]") -> str:
    parts = re.split(r"(?<=[.!?])\s+", text)
    for part in reversed(parts):
        if rx.search(part):
            return part
    return ""


def _cert_subject(low: str) -> str:
    """What a certification question is about."""
    m = (re.search(r"certifications?\s*[:?]\s*(.+)$", low)
         or re.search(r"(?:hold|have|possess)\s+(?:an?\s+)?(?:active\s+|"
                      r"current\s+)?(?:the\s+following\s+)?"
                      r"(?:license or certification\s*[:\-]\s*)?"
                      r"(.+?)(?:\s+certification|\s+certificate|\s+license)?"
                      r"\s*[?*]*$", low)
         or re.search(r"(?:are you|do you)\s+(?:a\s+|an\s+)?certified\s+"
                      r"(.+)$", low)
         or re.search(r"(?:are you|do you)\s+(?:a\s+|an\s+)?(.+?)\s*"
                      r"(?:-\s*)?certified", low))
    subject = m.group(1) if m else re.sub(r"^do you have\s+", "", low)
    return re.sub(r"\s+", " ", subject).strip(" ?*")


def _cert_held(subject: str, ctx: "AnswerContext") -> bool:
    """Whether the user holds a certification: listed under
    facts.certifications, on a certification line of the resume, or
    banked as held."""
    drop = {"preferred", "required", "or", "and", "the", "certified",
            "certification", "current", "active"}
    subj = set(_norm(subject).split()) - drop
    for cert in ctx.facts.get("certifications") or []:
        c = set(_norm(str(cert)).split()) - drop
        if c and (c <= subj or subj <= c
                  or fuzz.token_set_ratio(_norm(str(cert)),
                                          _norm(subject)) >= 85):
            return True
    key = {t for t in subj if len(t) >= 3}
    for line in (ctx.resume_text or "").splitlines():
        if key and re.search(r"certif|licen[cs]e", line, re.I):
            words = set(_norm(line).split())
            if key <= words and fuzz.token_set_ratio(
                    _norm(line), _norm(subject)) >= 60:
                return True
    for bank_q, ans in ctx.bank:
        if key and "certification" in ctx.bank_tags(bank_q) \
                and key <= set(_norm(bank_q).split()) and truthy(ans):
            return True
    return False


def _clearance(text: str, ctx: "AnswerContext", allowed: Set[str]):
    """Held vs obtainable, level and 'ever' must all line up before one
    clearance question may borrow another's answer."""
    low = text.lower()
    obtain, hold = bool(_OBTAIN.search(low)), bool(_HOLD.search(low))
    ever = bool(_EVER.search(low))
    levels = _levels(low)

    def ok(bank_q: str) -> bool:
        if "clearance" not in ctx.bank_tags(bank_q):
            return False      # a government-employment entry is not a clearance
        b = bank_q.lower()
        b_obt, b_hold = bool(_OBTAIN.search(b)), bool(_HOLD.search(b))
        if obtain and not hold and not b_obt:
            return False
        if hold and not obtain and not b_hold:
            return False
        if bool(_EVER.search(b)) != ever:
            return False
        have = _levels(b)
        return not (levels and have and levels != have)

    ans = _bank_same_subject(text, ctx, allowed, ok, floor=40)
    if ans is not None:
        ctx.why = "bank: same clearance subject and sense"
        return ans
    return ctx.park(_MISSING["clearance"])


def _sensitive(full: str, core: str, qt: Set[str], ctx: "AnswerContext",
               opts: List[str], kind: str):
    low = full.lower()
    if _ODD.search(full):
        return ctx.park("your answer to this question (unusual wording)")
    own = tags(core)
    # The ask decides. A preamble that mentions a clearance does not turn
    # "do you meet the requirement of U.S. citizenship?" into a clearance
    # question -- the user's "no clearance" must not answer it.
    if "clearance" in qt and ("clearance" in own
                              or not (own & (_SENSITIVE - {"clearance"}))):
        text = core if _CLEAR_WORD.search(core) else (
            f"{core} {_last_sentence(low, _CLEAR_WORD)}")
        ans = _clearance(text, ctx, qt)
        if ans is not _NA:
            return ans
    allowed = own or qt          # the subject asked about, preamble aside
    if "certification" in qt and "driver_license" not in qt:
        banked = _bank_same_subject(full, ctx, allowed)
        if banked is not None:
            ctx.why = "bank: same certification"
            return banked
        if not _YES_NO_CUE.match(core.strip()):
            return _NA
        if _CERT_WILLING.search(low):
            return ctx.park("facts.willing_to_obtain_certification")
        if not isinstance(ctx.facts.get("certifications"), list):
            return ctx.park(_MISSING["certification"])
        held = _cert_held(_cert_subject(core.lower()), ctx)
        ctx.why = ("a certification you listed" if held
                   else "not among your certifications, resume or bank")
        return _yes(held)
    if qt & {"background_check", "drug_test"}:
        if _ATTEST.search(full):
            ans = _consent(full, core, ctx, opts, kind)
            if ans is not _NA:
                return ans
        banked = _bank_same_subject(core, ctx, allowed)
        if banked is not None:
            ctx.why = "bank: same subject"
            return banked
        wanted = {t for t in ("background_check", "drug_test") if t in qt}
        if wanted <= ctx.consents() and _WILLING.search(full):
            ctx.why = "consent you already gave"
            return "Yes"
        return ctx.park(", ".join(sorted(_MISSING[t] for t in qt)))
    banked = _bank_same_subject(core, ctx, allowed)
    if banked is not None:
        ctx.why = "bank: same subject"
        return banked
    if "driver_license" in qt and qt <= {"driver_license", "certification"}:
        flag = ctx.fact_flag("driver_license")
        return _yes(flag) if flag is not None else None
    if qt == {"export_control"} and re.search(r"\bu\.?s\.? person\b", full, re.I):
        citizens = [a for q, a in ctx.bank if "citizenship" in ctx.bank_tags(q)
                    and not _NEGATION.search(q)]
        if citizens and all(_US_CITIZEN_ANS.search(a) for a in citizens):
            ctx.why = "a U.S. citizen is a U.S. person under ITAR/EAR"
            return "Yes"
    if qt == {"work_authorization"} and _FOREIGN.search(full):
        return ctx.park("your answer about work authorization in that country")
    return ctx.park(", ".join(sorted(_MISSING[t] for t in qt if t in _MISSING)))


# ------------------------------------------------------------- consent

_ATTEST = re.compile(
    r"\b(?:i (?:hereby |also |do |fully )?(?:understand|agree|acknowledge|"
    r"certify|confirm|have read|have disclosed|accept|authorize|attest|"
    r"consent|give)|by (?:submitting|clicking|selecting|providing|applying|"
    r"checking|completing|typing|signing)|please (?:read|review|acknowledge|"
    r"confirm)|i have read|i expressly|we must fill|"
    r"do you (?:agree|consent|acknowledge|understand|confirm)|consent to)\b",
    re.I)
# Every attestation a form can ask for, named. One is answered "Yes"
# only when the user lists it under facts.consents.
_CONSENT_TYPES: Tuple[Tuple[str, str], ...] = (
    ("background_check", r"background (?:check|investigation|screening|"
                         r"verification)|consumer report|criminal background"),
    ("drug_test", r"drug (?:screen|test)|controlled substance test"),
    ("privacy_notice", r"privacy (?:policy|notice|practices)|data processing"),
    ("accuracy_certification",
     r"\bcertif|\battest|information\b[^.]{0,60}\b(?:is|are|be) (?:true|"
     r"accurate|complete|correct)|true and (?:complete|accurate|correct)|"
     r"accurate to the best|all of the above|statements?\b[^.]{0,30}\b"
     r"(?:true|accurate)|falsif"),
    ("sms", r"\bsms\b|text messages?|text communications|texting"),
    ("i9_documentation",
     r"form i-?9\b|documentation\b[^.]{0,80}\b(?:identity|eligib|authoriz|"
     r"right to work)|(?:proof|evidence) of\b[^.]{0,40}\b(?:citizen|residen|"
     r"authoriz|eligib|work)"),
    ("application_terms", r"application terms|terms of (?:the |this )?"
                          r"application|additional terms|terms and conditions|"
                          r"terms linked|terms available at"),
    ("retain_materials", r"retain (?:my|your|this|the) (?:application|"
                         r"information|materials|data|documents)|keep (?:my|"
                         r"your) (?:application|resume|materials)|retain"
                         r"[^.]{0,40}(?:future|other) (?:roles|positions|"
                         r"opportunities)"),
    ("contact_prior_employers", r"contact (?:my |your |any |all )?"
                                r"(?:prior|previous|former|current) "
                                r"(?:employers?|supervisors?)|contact employers"),
    ("transcripts_records", r"transcripts|school records|educational records|"
                            r"obtain .{0,30}records"),
    ("at_will_ack", r"terminated at will|at-will|no specified term|"
                    r"mutual consent"),
    ("conduct_policy_ack", r"report to (?:my|your) supervisor|harassed|"
                           r"harassment policy|code of conduct|report any "
                           r"(?:violation|misconduct)|report to management"),
    ("legal_notices", r"lie detector|polygraph|it is unlawful|unlawful in|"
                      r"pursuant to (?:the )?(?:minnesota|massachusetts|"
                      r"california|new york)|statute"),
    ("disclosure_attestation", r"i have disclosed|disclosed all|no (?:undisclosed|"
                               r"pending) (?:charges|lawsuit|obligations|"
                               r"actions)|not (?:currently )?(?:subject to|"
                               r"party to)|never been (?:terminated|dismissed|"
                               r"fired)|reasons? for leaving"),
    ("release_liability", r"release [^.]{0,40}from (?:any |all )?liability|"
                          r"waive [^.]{0,40}claims?"),
    ("electronic_signature", r"electronic signature|e-signature|typing my name|"
                             r"type your (?:full )?name[^.]{0,30}(?:signature|"
                             r"certif)|by signing|my signature"),
)
_AFFIRM_OPT = re.compile(r"^(?:i (?:agree|accept|acknowledge|understand|"
                         r"confirm|consent)|yes\b|agree|accept|acknowledge)", re.I)


def _consent(full: str, core: str, ctx: "AnswerContext", opts: List[str],
             kind: str):
    """Attestations: answered only with consents the user has already
    given. Anything else parks and names exactly what is being asked."""
    if not _ATTEST.search(full):
        return _NA
    wanted = {name for name, rx in _CONSENT_TYPES if re.search(rx, full, re.I)}
    if not wanted:
        if not ctx.deferred:
            ctx.deferred = ("consent: an attestation this build does not "
                            "recognise -- bank the question")
        return _NA
    if not wanted <= ctx.consents():
        return ctx.park("consent: " + ", ".join(sorted(wanted - ctx.consents())))
    ctx.why = "consent you already gave: " + ", ".join(sorted(wanted))
    plain_yes = any(re.match(r"\s*(?:yes|y)\b", o, re.I) for o in opts)
    if not plain_yes:
        # "I agree / I do not agree": only the index can say yes here
        for i, opt in enumerate(opts):
            if _AFFIRM_OPT.match(opt) and not _NEGATION.search(opt):
                return i
    return "Yes"


# --------------------------------------------------------- arrangement

_RESIDENCY_REQ = re.compile(
    r"requires current residency|must (?:currently )?(?:reside|be located|"
    r"live|be a resident)|current residents? only|local (?:candidates? )?only|"
    r"(?:relocat\w*|resid\w*)[^.]{0,60}will not be considered", re.I)
_COMMUTE = re.compile(r"\bcommut|able to reliably (?:travel|get|drive)\b|"
                      r"within (?:a )?\d+[- ](?:mile|minute|hour)|"
                      r"\d+ miles? of (?:the|our|this) (?:office|site)", re.I)
_LIVE_IN = re.compile(
    r"\b(?:located|live|lives|living|reside|resides|resided|residing|residency|"
    r"resident|local to|local candidate|based)\b[^.]{0,40}?\b(?:in|near|"
    r"within|around|outside|to)\b|\bare you local\b|\bwhere do you live\b|"
    r"\bcurrent location\b", re.I)
_WANT = re.compile(r"\b(?:willing|able|comfortable|open to|open|commit|"
                   r"confirm|understand|okay|ok with|accept|agree|can you|"
                   r"could you|prepared|happy to|meet this requirement|"
                   r"meet the)\b", re.I)
_GENERIC_ASK = re.compile(r"^(?:do you|are you|can you)\s+(?:meet|confirm|"
                          r"satisfy|fulfill|comply)\b", re.I)
_ONSITE = re.compile(
    r"\bon-?site\b|\bin[- ]office\b|office setting|in[- ]person (?:work|role|"
    r"position|employment)|worksite attendance|work from (?:our|the|this) "
    r"[^.?]{0,40}office|at (?:our|the|this) [^.?]{0,30}(?:office|facility|"
    r"headquarters|campus)\b|\b\d+ days (?:a|per) week", re.I)
_HYBRID_REMOTE = re.compile(r"(?:comfortable|willing|able|open|okay|ok|"
                            r"agree)\b[^.]{0,30}\b(?:hybrid|remote)", re.I)
_TRAVEL = re.compile(r"\btravel(?:ing|ling)?\b|\bwillingness to travel\b", re.I)
_SHIFTS = re.compile(r"shift work|willing to (?:work|do)[^.?]{0,25}shifts?|"
                     r"work (?:the |a |one of [^.?]{0,15})shifts?|"
                     r"overnight|night shift|rotating shift|weekend shift", re.I)
_OVERTIME = re.compile(r"\bovertime\b|extra hours|extended hours|beyond "
                       r"(?:regular|normal) hours", re.I)
_LONG = re.compile(r"minimum \d+[- ]month|commit to a minimum|\d+[- ]month "
                   r"(?:engagement|commitment)|long[- ]term commitment", re.I)
_CONTRACT = re.compile(
    r"\bcontract (?:role|position|job|work|basis|opportunity|assignment|"
    r"engagement|to hire)|\b\d+[- ]month contract|\btemp(?:orary)? (?:role|"
    r"position|job|work|assignment)|\bcontractor\b|\bw-?2\b|"
    r"\bpart[- ]time\b|\bfull[- ]time\b", re.I)
_ANY_SHIFT = re.compile(r"\b(?:any|all|both|either|no preference|flexible|"
                        r"open)\b", re.I)
_USA = re.compile(r"united states|\bu\.s\.|\busa\b|america", re.I)
# "within 50 miles of X", "the X metro area": wording about the user's
# AREA. A plain "do you live in <state>" is about the state the user
# lives in, which is one state, not the whole work area.
_SPREAD = re.compile(r"\bwithin\b|\bnear\b|\baround\b|\bmiles?\b|\bminutes?\b|"
                     r"\bdistance\b|metropolitan|\bmetro\b|\bregion\b|\barea\b",
                     re.I)
# "Have you resided in the U.S. for three of the past five years?" is a
# history question; where the user lives now does not answer it.
_HISTORY = re.compile(
    r"\bfor (?:at least )?(?:\w+[- ])+(?:past|last|previous|prior)|"
    r"\b(?:in|over|during|within) the (?:past|last|previous|prior)\b|"
    r"\bsince (?:19|20)\d\d\b|\bpast (?:\w+ )+years?\b|\bhow long\b|"
    r"\bnumber of years\b|\bhistorically\b", re.I)
_TRAVEL_TO_WORK = re.compile(
    r"travel(?:ing|ling)? to (?:the|our|this|your) (?:office|worksite|"
    r"location|campus|headquarters)\b", re.I)
_INTERNATIONAL = re.compile(
    r"internation|overseas|abroad|outside (?:of )?(?:the )?(?:u\.?s\.?|"
    r"united states|country)", re.I)
# A travel AMOUNT, tied to the word: "travel up to 25%", "25% travel",
# "travel 240 days per year". "Being 100% onsite" is not a travel amount.
_TRAVEL_AMOUNT = re.compile(
    r"travel(?:ing|ling)?[^%.;]{0,25}?(\d+(?:\.\d+)?)\s*(?:%|percent)"
    r"(?![^.?]{0,12}\b(?:on-?site|in[- ]office|remote|office)\b)"
    r"|(\d+(?:\.\d+)?)\s*(?:%|percent)\s*(?:of (?:the )?time\s*)?(?:of\s+)?travel"
    r"|travel(?:ing|ling)?[^.;]{0,25}?(\d+)\s*(days?|nights?|weeks?|months?)\s*"
    r"(?:a|an|per|each|every)\s*(week|month|year)", re.I)
_WORK_DAYS = {"day": 1.0, "night": 1.0, "week": 5.0, "month": 21.7, "year": 261.0}
_HEAVY_TRAVEL = 35.0        # percent at which "willing to travel" is no longer plain
# "Are you NOT willing to relocate?" / "not open to relocation".
_NO_RELOCATE = re.compile(
    r"\b(?:not|never|unwilling|unable|no)\b(?:\s+\w+){0,3}\s+relocat|"
    r"\b(?:cannot|can't|can not|won't|will not)\b(?:\s+\w+){0,2}\s+relocat|"
    r"relocat\w* is not\b|without relocat", re.I)
# "Are you willing to relocate at your own expense?": a commitment of
# money, which a willingness to move does not state.
_OWN_EXPENSE = re.compile(
    r"own expense|your expense|self[- ]?fund\w*|no relocation "
    r"(?:assist\w*|package|support|reimburse\w*)|without (?:a )?relocation "
    r"(?:assist\w*|package|support|reimburse\w*)|"
    r"(?:not|don't|do not) (?:offer|provide|pay|cover|fund)[^.]{0,25}relocat",
    re.I)
# "I will need relocation to work on-site." -- a statement to confirm.
_NEED_RELOCATION = re.compile(
    r"\b(?:i (?:will|would|do|'ll) (?:need|require) relocat|"
    r"relocation is (?:required|needed)|will you need relocat)", re.I)
# "How many miles do you reside from X?": a distance, which no fact holds.
_MILES_FROM = re.compile(
    r"\bmiles?\b[^.]{0,60}?\b(?:from|of|away from)\b|\bhow (?:far|many miles)\b",
    re.I)
# "Do you have reliable transportation?": having a way to get there.
_TRANSPORT = re.compile(
    r"reliable (?:transportation|transport|vehicle|means of)|\bown (?:a )?(?:car|"
    r"vehicle)|\btransportation\b|access to (?:a )?(?:vehicle|reliable)", re.I)


def _home_state(ctx: "AnswerContext") -> Optional[str]:
    """The state the user lives in, as a code; None when not in facts."""
    key = _norm(str(ctx.facts.get("state") or ""))
    if not key:
        return None
    return _STATE_CODE.get(key, key.upper() if len(key) == 2 else None)


def _travel_share(text: str) -> Optional[float]:
    """How much of the working time a question's travel amount is, as a
    percent of it; None when it names no amount."""
    top = None
    for m in _TRAVEL_AMOUNT.finditer(text or ""):
        if m.group(1) or m.group(2):
            share = float(m.group(1) or m.group(2))
        else:
            unit = m.group(4).lower().rstrip("s")
            share = (float(m.group(3)) * _WORK_DAYS[unit]
                     / _WORK_DAYS[m.group(5).lower()] * 100)
        top = share if top is None else max(top, share)
    return top


def _option_pct(opt: str) -> Optional[float]:
    """The percent a travel option names; "no travel" is zero."""
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", opt or "", re.I)
    if m:
        return float(m.group(1))
    if re.search(r"no travel|none\b|never|unwilling", opt or "", re.I):
        return 0.0
    return None


def _travel(full, core, ctx: "AnswerContext", opts: List[str]):
    """Willingness to travel from facts.travel. A form that names an
    amount is held to facts.travel_max_percent: up to it "Yes", past it
    "No". Without a limit, an ordinary amount is still the stated
    willingness and a heavy one (most of the working year) is parked."""
    low = full.lower()
    if _INTERNATIONAL.search(low):
        flag = ctx.fact_flag("travel_international")
        if flag is not None:
            ctx.why = "your international-travel preference"
            return _yes(flag)
        return None
    willing = _as_bool(ctx.facts.get("travel"))
    top = ctx.facts.get("travel_max_percent")
    try:
        top = None if top in (None, "") else float(top)
    except (TypeError, ValueError):
        top = None
    share = _travel_share(low)
    if share is None:
        # "What percentage are you willing to travel?": a list of amounts
        priced = [(p, i) for i, o in enumerate(opts)
                  for p in [_option_pct(o)] if p is not None]
        if priced:
            if top is None:
                return ctx.park("facts.travel_max_percent (how much of "
                                "your time you will travel)")
            within = [p for p in priced if p[0] <= top]
            if within:
                ctx.why = f"your travel limit ({top:g}%)"
                return max(within)[1]
            return ctx.park("facts.travel_max_percent (every option is "
                            "above your limit)")
        if willing is None:
            return ctx.park("facts.travel")
        ctx.why = "your travel preference"
        return _yes(willing)
    if top is None:
        if share >= _HEAVY_TRAVEL:
            return ctx.park(f"facts.travel_max_percent (the form asks "
                            f"about {share:.0f}% travel)")
        if willing is None:
            return ctx.park("facts.travel")
        ctx.why = "your travel preference"
        return _yes(willing)
    if willing is False:
        ctx.why = "your travel preference"
        return "No"
    ctx.why = f"your travel limit ({top:g}%)"
    return _yes(share <= top)


def _arrangement(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    """Where and when the job is worked: onsite, commuting, relocation,
    travel, shifts, contracts. Willingness comes from facts.*; 'do you
    live in X' is a fact and is answered from where the user is."""
    f, t, c = ctx.facts, full.lower(), core.lower()
    named = places(full)
    area = ctx.area()
    inside = bool(named & area)
    outside = bool(named - area) and not inside
    wants = bool(_WANT.search(c)) or bool(_GENERIC_ASK.match(c))
    home = _home_state(ctx)
    spread = bool(_SPREAD.search(t))

    def by_residence(phrase: str):
        """A requirement on where the user LIVES. Distance or region
        wording is about the area the user declared; a bare state list
        is answered by the one state the user lives in."""
        if spread:
            if not area:
                return ctx.park("facts.work_area_states")
            ctx.why = "you " + ("are" if inside else "are not") + " " + phrase
            return _yes(inside)
        if home is None:
            return ctx.park("facts.state")
        here = home in named
        ctx.why = "you " + ("" if here else "do not ") + "live " + phrase
        return _yes(here)

    if _RESIDENCY_REQ.search(t):
        if named:
            return by_residence("in the required area")
        if _USA.search(t):
            flag = ctx.fact_flag("reside_in_us")
            if flag is not None:
                ctx.why = "where you live"
                return _yes(flag)
        return ctx.park("facts.work_area_states")
    # "if you do not ALREADY LIVE near X, are you willing to relocate?"
    # negates the living, not the relocating: only a 'not' right before
    # the word does.
    if _NEED_RELOCATION.search(c):
        # "I will need relocation to work on-site": that is true only for
        # a job outside the user's area -- the job's own location decides
        where = places(str(ctx.job.get("location") or ""))
        if where and area:
            ctx.why = "the job is " + ("inside" if where & area else "outside") \
                + " your area"
            return _yes(not (where & area))
        return ctx.park("your relocation preference for this job's location")
    if "relocat" in c and not _NO_RELOCATE.search(c):
        # paying for the move oneself is more than being willing to move
        key = ("relocate_own_expense" if _OWN_EXPENSE.search(c)
               else "relocate")
        flag = ctx.fact_flag(key)
        if flag is not None:
            ctx.why = ("your answer about paying for the move yourself"
                       if key == "relocate_own_expense"
                       else "your relocation preference")
            return _yes(flag)
    if _COMMUTE.search(c) or (_COMMUTE.search(t) and _GENERIC_ASK.match(c)):
        if _TRANSPORT.search(c):
            # a car / a way to get there is a fact, not a willingness
            flag = ctx.fact_flag("reliable_transportation")
            if flag is None:
                return None
            ctx.why = "your transportation"
            return _yes(flag)
        if inside:
            ctx.why = "the workplace is in your area"
            return "Yes"
        if outside:
            flag = ctx.fact_flag("commute_outside_area")
        else:
            flag = ctx.fact_flag("commute")
        if flag is not None:
            ctx.why = "your commuting preference"
            return _yes(flag)
    if _MILES_FROM.search(c) and re.search(r"\b(?:live|reside|locat)\w*\b", c):
        return ctx.park("how far you live from that place")
    if (_LIVE_IN.search(c) or (_GENERIC_ASK.match(c) and _LIVE_IN.search(t))) \
            and not _ONSITE.search(c):
        if _HISTORY.search(t):
            return ctx.park("your answer about where you have lived "
                            "(residency history)")
        if named:
            return by_residence("there")
        if _USA.search(t):
            flag = ctx.fact_flag("reside_in_us")
            if flag is not None:
                ctx.why = "where you live"
                return _yes(flag)
        if not _YES_NO_CUE.match(c):
            return _NA               # "which state do you live in": a field
        return ctx.park("facts.state")
    if re.search(r"which [^.?]{0,25}(?:location|office|site)\b", c) and opts:
        want = str(ctx.job.get("location") or "")
        idx = best_option(want, opts) if want else None
        if idx is not None:
            return idx
        return ctx.park("your preferred work location")
    if _TRAVEL.search(t) and not _TRAVEL_TO_WORK.search(t) \
            and (wants or _YES_NO_CUE.match(c)):
        before = ctx.need
        ans = _travel(full, core, ctx, opts)
        if ans is not None:
            return ans
        if ctx.need and ctx.need != before:
            return None            # parked: no later rule may answer it
    if _ONSITE.search(t) and wants:
        flag = ctx.fact_flag("onsite")
        if flag is not None:
            ctx.why = "your onsite preference"
            return _yes(flag)
    if _HYBRID_REMOTE.search(c):
        flag = ctx.fact_flag("remote" if "remote" in c else "hybrid")
        if flag is not None:
            return _yes(flag)
    if _SHIFTS.search(t):
        if sum(1 for o in opts if "shift" in o.lower()) >= 2:
            for i, o in enumerate(opts):
                if _ANY_SHIFT.search(o):
                    return i
            return ctx.park("facts.preferred_shift")
        flag = ctx.fact_flag("shift_work")
        if flag is not None:
            return _yes(flag)
    if _OVERTIME.search(c):
        flag = ctx.fact_flag("overtime")
        if flag is not None:
            return _yes(flag)
    if _LONG.search(c):
        flag = ctx.fact_flag("long_commitment")
        if flag is not None:
            return _yes(flag)
    if _CONTRACT.search(c):
        flag = ctx.fact_flag("contract")
        if flag is not None:
            return _yes(flag)
    return _NA


# --------------------------------------------------------------- skills

# "3+ years", "at least 10 years", "five (5) years", "at least five
# years": digits or spelled out -- a requirement written in words used to
# go unnoticed and be answered from the technology alone.
_THRESHOLD_TAIL = re.compile(
    r"\b(\d{1,2}|" + "|".join(sorted(_NUMWORDS, key=len, reverse=True)) + r")"
    r"\s*(?:\((\d{1,2})\))?\s*(?:\+|plus|or more|or greater)?\s*"
    r"(?:years?|yrs?)\b", re.I)
_DOMAIN_RE = re.compile(r"years? (?:of|in)\s+(.+?)\s+(?:experience|"
                        r"background)\b", re.I)


def _threshold(low: str) -> Optional[float]:
    """'3+ years', 'at least 10 years', '5 years of ...': the least
    number of years the question demands, or None."""
    if re.search(r"within the last|in the past|recency|recently", low):
        return None
    nums = []
    for m in _THRESHOLD_TAIL.finditer(low):
        word = m.group(1).lower()
        try:
            nums.append(float(m.group(2) or (word if word.isdigit()
                                             else _NUMWORDS.get(word, "nan"))))
        except ValueError:
            continue
    return max(nums) if nums else None


def _counts_as_total(domain: str, ctx: "AnswerContext") -> Optional[str]:
    for d in ctx.facts.get("total_years_domains") or []:
        if domain and (term_in(str(d), domain) or term_in(domain, str(d))):
            return str(d)
    return None


def _total_years(ctx: "AnswerContext", opts: List[str], why: str):
    total = ctx.facts.get("total_years_experience")
    if total is None:
        return ctx.park("facts.total_years_experience")
    try:
        value = float(total)
    except (TypeError, ValueError):
        return ctx.park("facts.total_years_experience")
    ctx.why = why
    return _numeric(value, opts)


def _years_answer(techs: List[str], low: str, ctx: "AnswerContext",
                  opts: List[str]):
    """"How many years with X?" -- counts the user gave; a technology
    nothing of theirs names counts 0; one they have but never counted
    parks and names the fact."""
    if techs:
        vals = [_years_for(t, ctx, low) for t in techs]
        if any(v is None for v in vals) and not any(v == 0 for v in vals):
            t = next(t for t, v in zip(techs, vals) if v is None)
            return ctx.park(f"facts.skill_years.{t}")
        least = min(v for v in vals if v is not None)
        ctx.why = "smallest count among " + ", ".join(techs)
        return _numeric(least, opts)
    m = re.search(r"\bhave\s+(?:(?:with|in|using|of|doing|supporting|"
                  r"administering|maintaining|developing|managing|as|across|"
                  r"on)\s+)?(?P<subject>.+)$", low)
    if m:
        # years with something the technology list does not know
        subject = m.group("subject").strip(" ?*")
        if subject.strip(" ?*") not in ("you", "you currently"):
            return ctx.park(f"your years of {subject[:40]} experience")
    # "years of total/overall/professional work experience" is the total
    plain = re.sub(r"\b(?:total|overall|professional|general|work|"
                   r"full[- ]time)\b", "", low)
    if _TOTAL_YEARS_RE.search(re.sub(r"\s+", " ", plain)):
        return _total_years(ctx, opts, "your total years of experience")
    m = _DOMAIN_RE.search(low)
    domain = (m.group(1) if m else "").strip()
    d = _counts_as_total(domain, ctx)
    if d:
        return _total_years(ctx, opts, f"'{d}' counts as your total experience")
    return ctx.park(f"your years of {domain or 'that'} experience")


def _threshold_answer(need: float, techs: List[str], low: str,
                      ctx: "AnswerContext"):
    """"Do you have N+ years of ...?" -- a screen, not a count."""
    total = ctx.facts.get("total_years_experience")
    try:
        if total is not None and need > float(total):
            ctx.why = f"asks {need:g}+ years, you have {total}"
            return "No"
    except (TypeError, ValueError):
        pass
    if techs:
        vals = [_years_for(t, ctx, low) for t in techs]
        if any(v is None for v in vals):
            return ctx.park(f"facts.skill_years.{techs[0]}")
        least = min(v for v in vals if v is not None)
        ctx.why = f"you logged {least:g} year(s) with {', '.join(techs)}"
        return _yes(least >= need)
    m = _DOMAIN_RE.search(low)
    domain = (m.group(1) if m else "").strip()
    if not _counts_as_total(domain, ctx):
        return ctx.park(f"your years of {domain or 'that'} experience")
    ctx.why = f"'{domain}' counts as your total experience"
    return "Yes"


def _known_verdict(text: str, techs: List[str], ctx: "AnswerContext") -> bool:
    """Whether the user has the TECHNOLOGIES the question names. 'A and
    B' needs both, 'A or B' needs one. An example list that names PARTS
    ("including Teams and SharePoint") leaves the decision to the subject
    before it; one that names INSTANCES ("such as Puppet, Ansible") must
    itself contain something the user has -- "automation tools (e.g.
    Puppet, Ansible, Chef)" is not answered by knowing scripting."""
    head, has_tail, tail = _split_examples(text)
    main = [t for t in _canon_list(head) if t in techs]
    or_sem = bool(re.search(r"\bor\b", head, re.I)) \
        and not re.search(r"\band\b", head, re.I)
    flags = [_tech_known(t, ctx, text) for t in (main or (techs if not has_tail else []))]
    head_ok = any(flags) if or_sem else all(flags)
    if not has_tail:
        return head_ok
    tail_techs = _canon_list(tail)
    if not _INSTANCE_CUE.match(_example_cue(text)):
        return head_ok if main else any(
            _tech_known(t, ctx, text) for t in tail_techs)
    if main and not head_ok:
        return False
    if not any(_tech_known(t, ctx, text) for t in tail_techs):
        return False
    # "RHEL, CentOS, Ubuntu or Debian": alternatives, one is enough.
    # "TCP, UDP, ICMP, BGP, MPLS, etc.": a range the user must cover.
    if re.search(r"\bor\b", tail, re.I):
        return True
    return not _unknown_names_in(tail, ctx)


# ------------------------------------------- what was done with a technology

_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[./+_-][A-Za-z0-9]+)*")
# Capitalised or all-caps words that are ordinary English or harmless:
# not the name of a technology the user might lack.
_NAME_STOP = frozenset(
    "i ii iii iv v vi vii viii ix x xi xii us usa it hr ip pc id ok no "
    "yes inc llc ltd corp co ba bs ma ms phd gpa agile scrum kanban lean "
    "devops itil itsm cmmc fedramp hipaa fisma nist pci sox osha eeoc "
    "ftc dhs".split())
# A capitalised word right after one of these, and not followed by
# another capitalised word, is a name -- not the first word of a
# sentence and not a title-cased phrase ("Configuration Management
# Solutions").
_NAME_CONNECTOR = frozenset(
    "such as example like including e g eg used use using".split())
# Words that only carry the ask ("do you have hands-on experience
# with ...") or describe a job in general terms: they name no work of
# their own.
_PREPS = frozenset("in by for on at with across within throughout under "
                   "over into from to per among against via".split())
_ASK_WORDS = _SUBJ_FILLER | _NAME_STOP | frozenset(
    "hands years year yrs time times days day daily basis week weeks month "
    "months need needs required require preferred prefer desired good "
    "knowledge skill skills level levels setting settings type kind sort "
    "wide full part role roles position job team teams site sites office "
    "remote onsite hybrid customer customers user users end asset assets "
    "device devices data business businesses enterprise large small "
    "complex modern scale similar well able less least very much many "
    "only just even ever what when where which than them they then "
    "there here have been being was were will would shall might must "
    "should could also else other another same own new old high low "
    "tools tool software system systems platform platforms language "
    "languages framework frameworks technologies technology tech database "
    "databases cloud protocol protocols application applications apps "
    "products product solutions solution stack automation scripting "
    "script scripts development engineering testing administration "
    "management configuration configurations pipeline pipelines "
    "orchestration infrastructure library libraries computing analytics "
    "security server servers client clients network networks component "
    "components hardware software workstation desktop laptop machine "
    "operating "
    "machines program programs project projects task tasks process "
    "processes operations operational reporting documentation standards "
    "policies procedures best practices industry field domain area "
    "grade common typical general current modern existing deep broad "
    "core key main primary major minor standard standards protocols "
    "method methods methodology approach approaches framework "
    "either neither whether from into onto over under within without "
    "about against between through during before after above below "
    "again further once here there along across around toward towards "
    "upon having doing done make made utilize utilizing understanding "
    "exposure background expertise unable capable competent yours ours "
    "shall used uses utilize utilized wrote".split())
_IRREGULAR = {"written": "writ", "wrote": "writ", "writes": "writ", "led": "lead",
              "built": "build", "ran": "run", "made": "make", "gave": "give",
              "sent": "send", "held": "hold", "kept": "keep", "did": "do",
              "done": "do", "saw": "see", "won": "win", "found": "find",
              "left": "leave", "met": "meet", "paid": "pay", "sold": "sell",
              "took": "take", "taught": "teach", "brought": "bring",
              "thought": "think", "sought": "seek", "caught": "catch",
              "bought": "buy", "understood": "understand", "troubleshot":
              "troubleshoot"}
# Endings that only change the tense or number of a word, and endings that
# make another word of the same family ('administration', 'administrator').
_INFLECT = (("ings", ""), ("ing", ""), ("ies", "y"), ("ied", "y"),
            ("ed", ""), ("es", ""), ("s", ""), ("ysis", "yz"))
_DERIVE = ("ations", "ation", "ions", "ion", "ments", "ment", "ance",
           "ence", "ers", "er", "ors", "or")
# Stems whose other stem is not made by an ending.
_FAMILIES = {"maintain": ("mainten",), "mainten": ("maintain",),
             "solv": ("solut",), "solut": ("solv",),
             "oper": ("operat",), "operat": ("oper",),
             "analyz": ("analys",), "analys": ("analyz",)}
# "How you see yourself" is the user's to say.
_DISPOSITION = re.compile(
    r"\b(?:do you (?:enjoy|like|love|prefer|thrive)|are you (?:someone|a "
    r"person) who|are you passionate|do you consider yourself|would you "
    r"describe yourself|are you (?:an? )?(?:self-starter|quick learner|fast "
    r"learner|team player|problem[- ]solver|detail[- ]oriented|hands-on))\b",
    re.I)


def _mask_tech(text: str) -> str:
    """The text with every technology the list knows blanked out."""
    text = _pre_mask(text)
    taken = []
    for rx, _group in _GROUP:
        for m in rx.finditer(text or ""):
            if any(a < m.end() and m.start() < b for a, b in taken):
                continue
            taken.append((m.start(), m.end()))
    out = list(text or "")
    for a, b in taken:
        out[a:b] = " " * (b - a)
    return "".join(out)


def _is_a_name(word: str, prev: str, before: str, following: str) -> bool:
    if re.search(r"[a-z][A-Z]", word):             # IaC, SoapUI, PoE, OpenAI
        return True
    if re.fullmatch(r"[A-Z0-9][A-Z0-9/.+-]{2,}", word) \
            and sum(c.isalpha() for c in word) >= 3:    # RDS, PLM, MFA
        return True
    listed = before.strip() in ("(", ",", ":", "/", ";", '"')
    # "Windows, OS X, Linux, etc.": only a capitalised word can be a name
    if not word[:1].isupper() or not (listed or prev in _NAME_CONNECTOR):
        return False
    # "Configuration Management Solutions": a title-cased phrase, unless
    # the word starts a list item ("..., Cache, Oracle and ...")
    return listed or not following[:1].isupper()


def _name_known(name: str, ctx: "AnswerContext") -> bool:
    key = name.lower()
    if len(key) < 3 or key in _NAME_STOP:
        return True
    return (term_in(key, ctx.resume_text)
            or any(term_in(key, str(s).lower()) for s in ctx.skills)
            or term_in(key, _positive_bank_text(ctx)))


def _unknown_names_in(text: str, ctx: "AnswerContext") -> List[str]:
    masked = _mask_tech(text)
    words = [(m.group(0), m.start()) for m in _TOKEN.finditer(masked)]
    out = []
    for i, (word, pos) in enumerate(words):
        prev = words[i - 1][0].lower() if i else ""
        following = words[i + 1][0] if i + 1 < len(words) else ""
        if not _is_a_name(word, prev, masked[max(0, pos - 2):pos], following):
            continue
        if word.lower() not in _NAME_STOP and not _name_known(word, ctx):
            out.append(word)
    return out


def _unknown_names(text: str, ctx: "AnswerContext") -> List[str]:
    """Proper names the technology list does not know (IaC, Pigment,
    Amazon RDS). In an 'or' list one member the user has is enough."""
    lists = [_unknown_names_in(part, ctx) for part in re.split(r"\s+or\s+", text)]
    return [] if any(not u for u in lists) else min(lists, key=len)


def _skeletons(word: str) -> frozenset:
    """Every stem a word is built on: 'testing' gives test, 'planning'
    gives plan, 'administering' gives administer and administ."""
    todo = [_IRREGULAR.get(word.lower(), word.lower())]
    seen = set()
    while todo:
        w = todo.pop()
        if not w or w in seen:
            continue
        seen.add(w)
        if len(w) >= 3 and w[-1] == w[-2] and w[-1] not in "aeiou"                 and w[-1] != "s":
            todo.append(w[:-1])                 # planning -> plan
        if w.endswith("e") and len(w) > 4:
            todo.append(w[:-1])                 # manage, managed, managing
        for suf, put in _INFLECT:
            if w.endswith(suf) and len(w) - len(suf) >= 4:
                todo.append(w[:len(w) - len(suf)] + put)
        for suf in _DERIVE:
            if w.endswith(suf) and len(w) - len(suf) >= 5:
                todo.append(w[:len(w) - len(suf)])
    seen |= {f for s in list(seen) for f in _FAMILIES.get(s, ())}
    return frozenset(seen)


def _related(a: str, b: str) -> bool:
    """Two stems of one word: the same, or one a little longer than the
    other ('administ' and 'administr'). 'rout' and 'router' are not."""
    if len(a) > len(b):
        a, b = b, a
    return a == b or (len(a) >= 6 and len(b) <= len(a) + 2
                      and b.startswith(a))


@lru_cache(maxsize=32)
def _text_stems(text: str):
    """The stems of every word of a text, ready for a lookup."""
    stems = set()
    for m in _TOKEN.finditer(text or ""):
        stems |= _skeletons(m.group(0))
    return frozenset(stems), tuple(sorted(stems))


def _word_in(word: str, text: str) -> bool:
    have, ordered = _text_stems(text)
    for s in _skeletons(word):
        if s in have:
            return True
        if len(s) < 6:
            continue
        for k in range(max(6, len(s) - 2), len(s)):    # a shorter form
            if s[:k] in have:
                return True
        i = bisect_left(ordered, s)                    # a longer form
        while i < len(ordered) and ordered[i].startswith(s):
            if len(ordered[i]) <= len(s) + 2:
                return True
            i += 1
    return False


def _supported(word: str, texts) -> bool:
    return any(_word_in(word, t) for t in texts)


def _same_word(a: str, b: str) -> bool:
    return any(_related(x, y) for x in _skeletons(a) for y in _skeletons(b))


def _positive_bank_text(ctx: "AnswerContext") -> str:
    """The questions the user answered Yes to (or with years above 0):
    what they have said they have."""
    out = []
    for q, a in ctx.bank:
        a = str(a).strip()
        if truthy(a):
            out.append(q.lower())
        else:
            try:
                if float(a) > 0:
                    out.append(q.lower())
            except ValueError:
                pass
    return " ".join(out)


def _activity_words(text: str) -> List[str]:
    """The work a question asks about, beyond knowing the technology:
    what is left once technologies, product names, the ask itself and
    generic job words are removed."""
    masked = _mask_tech(text)
    words = [(m.group(0), m.start()) for m in _TOKEN.finditer(masked)]
    out = []
    for i, (word, pos) in enumerate(words):
        prev = words[i - 1][0].lower() if i else ""
        following = words[i + 1][0] if i + 1 < len(words) else ""
        if _is_a_name(word, prev, masked[max(0, pos - 2):pos], following):
            continue          # a product name is not work the user did
        for w in word.lower().split("-"):       # hands-on, real-time
            if len(w) >= 4 and not w.isdigit() and w not in _ASK_WORDS:
                out.append((w, prev.lower(), following.lower()))
    # An adverb is not work, and the participle it modifies is a
    # description when a preposition follows it ("systems commonly
    # deployed in enterprises") -- not when its object does ("regularly
    # deployed applications").
    work = []
    for i, (w, prev, following) in enumerate(out):
        if len(w) >= 5 and w.endswith("ly"):
            continue
        if i and len(prev) >= 5 and prev.endswith("ly") \
                and following.strip("?,.*:;") in _PREPS:
            continue
        work.append(w)
    return work


def _activity_check(head: str, ctx: "AnswerContext"):
    """('ok', []) when knowing the technology is all the question asks;
    ('no', [bank question]) when the user already answered No to the same
    work; ('park', [words]) when nothing of theirs says they have done it.
    Knowing JavaScript does not make "have you written automated tests?"
    a Yes -- the user's own bank says it is not."""
    texts = (ctx.resume_text.lower(),
             " ".join(str(s).lower() for s in ctx.skills),
             _positive_bank_text(ctx))
    best = None
    for part in re.split(r"\s+or\s+", head):      # the easiest alternative
        words = _activity_words(part)
        unsupported = [w for w in words if not _supported(w, texts)]
        if not unsupported:
            return "ok", []
        if best is None or len(unsupported) < len(best[1]):
            best = (words, unsupported)
    words, unsupported = best
    if len(unsupported) * 2 < len(words):
        return "ok", []
    for bank_q, ans in ctx.bank:
        if str(ans).strip().lower() != "no":
            continue
        said = _activity_words(_full_question(bank_q))
        if said and all(any(_same_word(w, x) for x in words) for w in said):
            return "no", [bank_q]
    return "park", unsupported


def _verdict_answer(known: bool, ctx: "AnswerContext", why: str = ""):
    if known:
        ctx.why = "the technology is in your resume, configured skills or bank"
        return "Yes"
    if _norm(str(ctx.facts.get("unknown_skill", "minimum"))) == "park":
        return ctx.park("facts.unknown_skill")
    ctx.why = why or "no evidence of it in your resume, skills or bank"
    return "No"


def _technical_looking(subject: str, original: str) -> bool:
    """Whether a subject outside the technology list still reads as a
    tool or technology rather than, say, 'a team environment'."""
    if _TECH_HEAD.search(subject) or re.search(r"\d", subject):
        return True
    words = re.findall(r"[A-Za-z][A-Za-z0-9.+#/-]*", original or "")
    if any(re.fullmatch(r"[A-Z0-9.#+/]{3,}", w) and re.search(r"[A-Z]{2}", w)
           for w in words):
        return True                                   # an all-caps acronym
    mid = [w for w in words[1:] if w]
    return bool(mid) and any(w[0].isupper() for w in mid) \
        and not all(w[0].isupper() for w in words if w)


def _phrase_known(phrase: str, ctx: "AnswerContext") -> bool:
    words = [w for w in re.findall(r"[a-z0-9.+#]+", phrase.lower())
             if w not in _SUBJ_FILLER]
    if not words:
        return False
    if term_in(" ".join(words), ctx.resume_text):
        return True
    if len(words) > 1 and term_in(" ".join(words[-2:]), ctx.resume_text):
        return True
    return any(term_in(s, phrase) for s in ctx.skills)


def _subject_answer(m, ctx: "AnswerContext"):
    """A skill question about something outside the technology list
    ('Have you used INNERGY before?'). Known only when the resume or a
    configured skill names it; otherwise 'No' -- but only when the
    subject really is a technology."""
    idx = next(i for i, g in enumerate(m.groups()) if g)
    shown = m.group(idx + 1)
    subject = shown.strip(" ?*")
    cut = re.search(r"\s*(?:such as|including|,? or other|,? or similar|"
                    r"\betc\b|;|\band (?:your|the) ability\b)", subject, re.I)
    subject = (subject[:cut.start()] if cut else subject).strip(" ?,")
    if re.search(r"\b(?:this|that|these|those)\b[^.]{0,10}\b(?:role|position|"
                 r"job|company|industry|field)\b|our (?:company|team|"
                 r"organization)", subject, re.I):
        return _NA
    if not _technical_looking(subject.lower(), shown):
        return _NA
    techs = _canon_list(subject)
    known = (_known_verdict(subject, techs, ctx) if techs
             else _phrase_known(subject, ctx))
    return _verdict_answer(known, ctx)


def _rating(techs: List[str], ctx: "AnswerContext", opts: List[str]):
    """"Rate your proficiency with X" on a numeric scale."""
    if not techs or not opts:
        return ctx.park("facts.rating_known_skill")
    known = all(_tech_known(t, ctx) for t in techs)
    if known:
        score = ctx.facts.get("rating_known_skill")
        if score is None:
            return ctx.park("facts.rating_known_skill")
    else:
        nums = [(i, float(m.group(1))) for i, o in enumerate(opts)
                if (m := re.match(r"\s*(\d+)", o))]
        if not nums:
            return ctx.park("facts.rating_known_skill")
        score = min(n for _, n in nums)
    for i, o in enumerate(opts):
        if re.match(r"\s*" + re.escape(str(int(score))) + r"\b", o):
            return i
    return ctx.park("facts.rating_known_skill")


def _multiselect(core: str, opts: List[str], ctx: "AnswerContext"):
    """A checkbox list of technologies: the ones the user has."""
    if tags(core) & _SENSITIVE or not re.search(
            r"experience|skills?|proficien|familiar|knowledge|worked with|"
            r"technolog|tools?", core, re.I):
        return _NA
    picked = []
    for opt in opts:
        techs = _canon_list(opt)
        if techs and all(_tech_known(t, ctx, core) for t in techs):
            picked.append(opt)
    ctx.why = "options naming technologies you have"
    return picked


def _skills(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    low = core.lower()
    if kind == "multiselect":
        return _multiselect(core, opts, ctx)
    techs = _canon_list(core) or _canon_list(full)
    if techs and set(techs) <= _EMPLOYER_KIND:
        # a resume names tools, not the business model of an employer:
        # its silence about MSPs is not a "No"
        return ctx.park("your answer about working for a managed service "
                        "provider (MSP)")
    yes_no = bool(_YES_NO_CUE.match(low) or re.search(r"\bdo you meet\b", low))
    if yes_no:
        need = _threshold(low)
        if need is not None:
            return _threshold_answer(need, techs, low, ctx)
    if _YEARS_Q.search(low):
        return _years_answer(techs, low, ctx, opts)
    if _RATE_RE.search(low):
        return _rating(techs, ctx, opts)
    if not techs:
        m = _GEN_CUE.search(core.strip())
        return _subject_answer(m, ctx) if m else _NA
    if not (yes_no or _SKILL_CUE.search(low) or _SHORT_SKILL.match(low)):
        return _NA
    return _skill_verdict(core, techs, ctx)


def _skill_verdict(core: str, techs: List[str], ctx: "AnswerContext"):
    """"Do you have experience with X?" is Yes only when the technology
    is the user's, no OTHER name in the question is unknown to them, and
    the work asked about is work they have said they do."""
    if _DISPOSITION.search(core):
        return ctx.park("your own words (how you see yourself)")
    head = _split_examples(core)[0]
    if not _known_verdict(core, techs, ctx):
        return _verdict_answer(False, ctx)
    unknown = _unknown_names(head, ctx)
    if unknown:
        return _verdict_answer(
            False, ctx, f"'{unknown[0]}' is not in your resume, skills or bank")
    status, detail = _activity_check(head, ctx)
    if status == "no":
        ctx.why = "you answered No to a question about the same work"
        return "No"
    if status == "park":
        return ctx.park("your experience with " + ", ".join(detail[:3]))
    return _verdict_answer(True, ctx)


# ------------------------------------------------------------- identity

_IDENTITY: Tuple[Tuple[str, str], ...] = (
    (r"\bmiddle (?:name|initial)\b", "middle_name"),
    # "first and last name" asks for both, not for whichever comes last
    (r"\b(?:first|last|given|family)\s*(?:and|/|&)\s*(?:last|first|family)\b",
     "full_name"),
    (r"\b(?:legal|full|complete|applicant|candidate) name\b|\byour name\b|^name\b",
     "full_name"),
    (r"\bfirst name\b|\bgiven name\b", "first_name"),
    (r"\blast name\b|\bsurname\b|\bfamily name\b", "last_name"),
    (r"\bpreferred name\b", "first_name"),
    (r"e-?mail", "email"),
    (r"phone type|type of phone", "phone_type"),
    (r"\b(?:phone|mobile|cell|tel[eé]fono|handynummer|handy|telephone)\b",
     "phone"),
    # one field for the whole address, not for its postcode alone -- but
    # "Address (Street, Apt, Suite ...)" is still only the street line
    (r"full (?:street )?address|street\s*(?:,|/|and)\s*city|"
     r"(?:street|address)[^)]{0,20}\bcity\b[^)]{0,20}\bstate\b|"
     r"(?:street|address)\b[^)?]{0,40}\bcity\b[^)?]{0,40}\bzip",
     "full_address"),
    (r"\b(?:current|home|present)\s+location\b", "city_state"),
    (r"city\s*(?:,|/|and)\s*state\s*(?:,|/|and)\s*country",
     "city_state_country"),
    (r"city\s*(?:,|/|and)\s*state\b", "city_state"),
    (r"\bzip(?: ?code)?\b|postal ?code|postcode", "postal_code"),
    (r"\bstate\b(?! university)|\bprovince\b", "state"),
    (r"\bcity\b|\bciudad\b|\bmunicipality\b", "city"),
    (r"\bcountry\b", "country"),
    (r"\baddress\b|\bstreet\b", "street_address"),
    (r"\blinkedin\b|\bli profile\b", "linkedin"),
    (r"\bwebsite\b|\bportfolio\b|\bgithub\b|personal site|\bblog\b", "website"),
    (r"school name|name of (?:your )?school|university attended|"
     r"\binstitution\b|college attended", "school"),
    (r"\bskills\b", "skills"),
)
_PHONE_CODE = re.compile(r"(?:phone|dialing|country) code", re.I)
_NOT_A_FIELD = re.compile(r"\b(?:willing|comfortable|able to|experience|"
                          r"describe|explain|why\b|how\b|birth|born)\b",
                          re.I)
# A box's bare caption -- "Phone number", "First name" -- and nothing
# more: no question, no second thing asked for, no example.
_PLAIN_CAPTION = re.compile(r"[a-zà-ÿ' -]{1,40}", re.I)


def is_plain_caption(label: str) -> bool:
    """True for a box's bare caption ('Phone number', 'City'). Only then
    may the form engine's quick contact rule answer; anything with more
    to it goes through the full rules here, which know that 'City, State'
    asks for more than the city and that 'first and last name' is not
    the last name."""
    s = label.strip(" *:\t")
    return bool(s) and len(s.split()) <= 5 \
        and _PLAIN_CAPTION.fullmatch(s) is not None \
        and " and " not in s.lower() \
        and not _YES_NO_CUE.search(s) and not _NOT_A_FIELD.search(s)


# A second address line on its own ("Address Line 2", "Apt / Suite") is
# optional and left blank -- unless the label is the street line itself
# and only mentions that the apartment may be added to it.
_ADDRESS_2 = re.compile(r"address (?:line )?2\b|second (?:address )?line|"
                        r"\bapt\b|apartment|\bsuite\b|unit number|\bfloor\b")
_ADDRESS_1 = re.compile(r"\bstreet\b|address (?:line )?1\b|\bline 1\b|"
                        r"first (?:address )?line")
_COUNTRY_ALT = {"united states": ("US", "USA"), "united kingdom": ("UK",),
                "canada": ("CA",), "united arab emirates": ("UAE",)}


def _spellings(key: str, value: str) -> List[str]:
    """The ways a dropdown may spell the same identity value."""
    out = [value]
    if key == "state":
        code = _STATE_CODE.get(_norm(value))
        if code:
            out.append(code)
    if key == "country":
        out += [alt for name, alts in _COUNTRY_ALT.items()
                if _norm(value).startswith(name) for alt in alts]
    return out


def _identity_value(key: str, ctx: "AnswerContext"):
    """An identity field's value from the profile and facts, or a park
    naming the fact that is missing."""
    p, f = ctx.profile, ctx.facts
    simple = {
        "first_name": p.get("first_name"),
        "last_name": p.get("last_name"),
        "middle_name": f.get("middle_name"),
        "email": p.get("email") or f.get("email"),
        "phone": p.get("phone"),
        "phone_type": f.get("phone_type"),
        "postal_code": f.get("postal_code"),
        "state": f.get("state"),
        "city": p.get("city") or f.get("city"),
        "country": f.get("country"),
        "street_address": f.get("street_address"),
        "linkedin": f.get("linkedin"),
        "website": f.get("website"),
        "school": f.get("school"),
    }
    if key == "address2":
        return None
    if key == "email":
        email = p.get("email") or f.get("email")
        if email:
            return str(email)
        return ctx.park("facts.email (your email address is in none of your files)")
    if key == "full_name":
        parts = [x for x in (p.get("first_name"), f.get("middle_name"),
                             p.get("last_name")) if x]
        if parts:
            return " ".join(str(x) for x in parts)
        return ctx.park("profile.first_name")
    if key == "full_address":
        line = simple.get("street_address")
        place = [x for x in (simple.get("city"), simple.get("state"))
                 if x]
        if line and place:
            return ", ".join([str(line)] + [str(x) for x in place]
                             + ([str(simple["postal_code"])]
                                if simple.get("postal_code") else []))
        return ctx.park("facts.street_address" if not line else
                        "profile.city")
    if key in ("city_state", "city_state_country"):
        city, state = simple.get("city"), simple.get("state")
        if city and state:
            out = f"{city}, {state}"
            country = simple.get("country")
            if key == "city_state_country" and country:
                out += f", {country}"     # asked for all three: all three
            return out
        return ctx.park("profile.city" if not city else "facts.state")
    if key == "skills":
        if not ctx.skills:
            return ctx.park("scoring.skills")
        ctx.why = "your configured skills"
        return ", ".join(ctx.skills[:25])
    value = simple.get(key)
    if value is None or value == "":
        return ctx.park("profile." + key if key in ("first_name", "last_name",
                                                    "phone", "email", "city")
                        else "facts." + key)
    return str(value)


# a phone field that asks for ANOTHER number than the main one on file
_OTHER_NUMBER = re.compile(
    r"\b(?:secondary|alternate|alternative|other|work|office|business|"
    r"employer|daytime|home|landline)\b", re.I)
_PHONE_WORD = re.compile(r"\bphone|\bmobile|tel[eé]fono|telephone|handy",
                         re.I)


def _identity(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    """Plain identity fields: name, contact, address, links. Only for
    labels that are clearly a field, never for a question."""
    if kind not in ("text", "number", "select", "combo", "textarea",
                    "email", "tel", "url"):
        return _NA
    label = _tidy(core).strip("* ").strip()
    if len(label) > 90 or _YES_NO_CUE.search(label) \
            or _NOT_A_FIELD.search(label):
        return _NA
    if kind == "textarea" and len(label) > 40:
        return _NA               # an essay box with a prompt, not a field
    low = label.lower()
    if _PHONE_CODE.search(low):
        return _NA               # the engine's dialing-code rule owns it
    if _ADDRESS_2.search(low) and not _ADDRESS_1.search(low):
        # optional second line: left blank, nothing is missing
        ctx.need = "nothing - an optional second address line is left blank"
        return None
    if _PHONE_WORD.search(low) and _OTHER_NUMBER.search(low):
        # a secondary, work or home line is another number: the one on
        # file is the main one (it used to be typed into every such box)
        return ctx.park("a second phone number (only your main one is "
                        "on file)")
    for pattern, key in _IDENTITY:
        if re.search(pattern, low):
            value = _identity_value(key, ctx)
            if value is None:
                return None
            if kind == "select" and opts:
                for cand in _spellings(key, str(value)):
                    idx = best_option(cand, opts)
                    if idx is not None:
                        return idx
                return ctx.park(f"your {key.replace('_', ' ')} is not among "
                                f"this list's options")
            return value
    return _NA


# ------------------------------------------------------------ education

_DEGREES: Tuple[Tuple[str, str], ...] = (
    ("high school", r"\bhigh school\b|\bged\b|general education (?:diploma|"
                    r"development)"),
    ("associate", r"\bassociates?(?:'s)?\b"),
    ("bachelor", r"\bbachelor"),
    ("master", r"\bmaster(?! of)|\bmba\b"),
    ("doctorate", r"\bph\.?d\b|\bdoctorate\b"),
)
_RANK = {"high school": 1, "associate": 2, "bachelor": 3, "master": 4,
         "doctorate": 5}
_EDU_ASK = re.compile(r"\b(?:have|hold|possess|completed|earned|received|"
                      r"obtained)\b", re.I)
_ENROLLED = re.compile(r"\benrolled\b|current student|in progress|"
                       r"expected (?:graduation|degree)|recent graduate|"
                       r"graduat(?:ed|ion date)|\bgpa\b|\bmajor\b", re.I)
_FIELD_RE = re.compile(r"(?:degree|program)\b[^.]{0,25}\b(?:in|of)\s+[a-z]|"
                       r"field of study|major(?:ing)? in", re.I)


def _degree_ranks(text: str) -> Set[int]:
    clean = (text or "").replace("’", "'")
    return {_RANK[name] for name, rx in _DEGREES if re.search(rx, clean, re.I)}


def _education(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    """'Do you have a <degree>': answered from the highest degree the
    user holds. Enrolment and grades are the bank's business."""
    if "education" not in tags(full):
        return _NA
    low = core.strip().lower().replace("’", "'")
    if re.search(r"\benrolled\b|current student|currently a student|"
                 r"in progress", low):
        # "Are you currently enrolled in a degree program?": a yes/no the
        # user has on file. A named field of study ('program in Electrical
        # Engineering') is not inferred.
        if not _YES_NO_CUE.match(low):
            return _NA
        enrolled = _as_bool(ctx.facts.get("enrolled"))
        if enrolled is None or _FIELD_RE.search(low) \
                or re.search(r"\bgpa\b|graduat|expected", low):
            return _NA
        program = _degree_ranks(str(ctx.facts.get("enrolled_program") or ""))
        ranks = _degree_ranks(low)
        if not ranks or (program and ranks <= program):
            ctx.why = "your enrolment on file"
            return _yes(enrolled)
        return _NA
    if _ENROLLED.search(low):
        return _NA
    asked = _degree_ranks(low)
    if not asked and _EDU_LEVEL.search(low):
        # "What is your highest level of education?": the level the user
        # holds, as one of the options
        return _held_level(ctx, opts, low)
    if not _EDU_ASK.search(low) or not re.search(
            r"\bdegree\b|diploma|high school|\bged\b|level of education",
            low):
        return _NA
    held = _degree_ranks(str(ctx.facts.get("highest_degree") or ""))
    if not held:
        return ctx.park(_MISSING["education"])
    top, asked_top = max(held), max(asked)
    if asked_top > top:
        ctx.why = f"your highest degree is {ctx.facts.get('highest_degree')}"
        return "No"
    if asked_top == 1 or asked_top == top:
        if asked_top != 1 and _FIELD_RE.search(low):
            return ctx.park("facts.field_of_study")
        ctx.why = f"you hold a {ctx.facts.get('highest_degree')}"
        return "Yes"
    return ctx.park(_MISSING["education"])


# "What is your highest level of education?" names no degree of its own
_EDU_LEVEL = re.compile(
    r"level of education|education level|educational (?:level|attainment|"
    r"background)|highest (?:level|degree|diploma|education|schooling|"
    r"grade)(?: (?:completed|earned|received|obtained|achieved))?|"
    r"degree (?:level|completed|earned|received|obtained|achieved|"
    r"attained)|what is your education\b|"
    r"(?:describe|indicate|select|choose) (?:your|the )+(?:highest )?"
    r"(?:level of )?(?:education|degree)", re.I)


def _held_level(ctx: "AnswerContext", opts: List[str], low: str):
    """The highest degree on file, as one of the options offered."""
    held = str(ctx.facts.get("highest_degree") or "").strip()
    ranks = _degree_ranks(held)
    if not ranks:
        return ctx.park(_MISSING["education"])
    if not opts:
        ctx.why = f"your highest degree is {held}"
        return held
    if not any(_degree_ranks(o) for o in opts):
        return _NA            # not a choice between levels
    if _FIELD_RE.search(low):
        return ctx.park("facts.field_of_study")
    top = max(ranks)
    same = [i for i, o in enumerate(opts) if top in _degree_ranks(o)]
    if len(same) == 1:
        ctx.why = f"your highest degree is {held}"
        return same[0]
    if len(same) > 1:
        return ctx.park("which of these is your degree: "
                        + " / ".join(opts[i] for i in same[:5]))
    return ctx.park(f"an option for your highest degree ({held}); "
                    f"offered: {' / '.join(opts[:6])}")


# -------------------------------------------------------- prior employer

_GROUP_WORD = re.compile(r"subsidiar|affiliate|division|partner|associated|"
                         r"parent|family of companies|brands?", re.I)
_PRIOR = re.compile(
    r"\b(?:worked|work|working|employed|employment|hired)\b[^.?]{0,30}?\b"
    r"(?:for|at|by|with)\s+(?P<a>[^?]+?)(?:\s+before|\s+in the past|"
    r"\s+previously)?\s*[?*]*$"
    r"|\b(?:former|past) employee\b[^.?]{0,20}?\b(?:of|at|with)\s+"
    r"(?P<b>[^?]+?)[?*]*$"
    r"|\bapplied (?:for|to|at)\b[^.?]{0,20}?\b(?:at|to|with)\s+(?P<c>[^?]+?)"
    r"(?:\s+before|\s+in the past|\s+previously)?\s*[?*]*$", re.I)
_SELF_REF = re.compile(r"this company|our company|\bus before\b|here before|"
                       r"with us\b|our (?:organization|organisation|team)",
                       re.I)
_TIME_TAIL = re.compile(r"\s+(?:before|previously|in the past|ever)$", re.I)
_CURRENTLY = re.compile(r"\b(?:currently|now)\b", re.I)


def _company_names(tail: str) -> List[str]:
    """Proper-noun company names in '... at Wilson Elser in the past'."""
    text = _TIME_TAIL.sub("", _tidy(tail)).strip(" ?*,")
    if _GROUP_WORD.search(text):
        return []          # "or one of its subsidiaries": not answerable
    text = re.sub(r"^(?:or|and)\s+", "", text, flags=re.I)
    text = re.sub(r"applied (?:for|to)(?: a)? (?:a )?(?:job|position|role)?"
                  r"(?: at| to| with)?\s*", "", text, flags=re.I)
    names = [n.strip(" ,") for n in re.split(r",\s*|\s+or\s+", text)]
    return [n for n in names if len(n) > 1 and n[0].isupper()]


def _worked_at(name: str, ctx: "AnswerContext") -> bool:
    key = _norm_company(name)
    if not key:
        return False
    current = _norm_company(str(ctx.facts.get("current_employer") or ""))
    if current and (current == key or current in key or key in current):
        return True
    shown = name.strip(" .,")
    multi = len(key.split()) >= 2
    # One common word ("Switch", "Clark") is the company only when it
    # shows up capitalized in the middle of a resume line.
    rx = re.compile((r"(?<!\S)" if multi else r"(?<=\S)\s+")
                    + re.escape(shown) + r"(?![\w])", re.I if multi else 0)
    return bool(rx.search(ctx.resume_text))


def _prior_employer(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    """'Have you worked for X before?' -- from the resume, the current
    employer fact and JobPilot's own application history."""
    c = core.strip()
    m = _PRIOR.search(c)
    if not m or _canon_list(c) or not _YES_NO_CUE.match(c) \
            or not re.search(r"\b(?:ever|previously|before|former|past|"
                             r"currently|now)\b", c, re.I):
        return _NA          # only a yes/no about past or current employment
    tail = next(g for g in m.groups() if g)
    if _GROUP_WORD.search(tail):
        return ctx.park("your answer about that company and its affiliates")
    names = _company_names(tail)
    if not names:
        if _SELF_REF.search(c) and ctx.company:
            names = [ctx.company]
        else:
            return _NA
    applied = bool(re.search(r"\bapplied (?:for|to|at)\b", c, re.I))
    for name in names:
        if applied and _norm_company(name) in ctx.applied_companies:
            ctx.why = "in your JobPilot application history"
            return "Yes"
        if _worked_at(name, ctx):
            if _CURRENTLY.search(c) and not ctx.facts.get("current_employer"):
                return ctx.park("facts.current_employer")
            ctx.why = "named in your resume"
            return "Yes"
    ctx.why = "not in your resume or application history"
    return "No"


# ---------------------------------------------------------------- money

_MONEY = re.compile(r"\bsalar(?:y|ies)\b|compensation|expected pay|pay range|"
                    r"\bpay\b|\bctc\b|wages?|hourly rate|rate of pay|"
                    r"remuneration", re.I)
_POSTED_RANGE = re.compile(r"\$\s?[\d,]+|salary (?:outlined|listed|posted|"
                           r"stated)|compensation expectations for this role",
                           re.I)


def _money(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    if not _MONEY.search(core):
        return _NA
    low = core.lower()
    if _POSTED_RANGE.search(low):
        minimum = ctx.facts.get("min_salary")
        nums = [int(x.replace(",", "")) for x in
                re.findall(r"\$\s?([\d,]+)", low)]
        if minimum is None or not nums:
            return ctx.park("facts.min_salary")
        low_num = min(nums)
        if low_num >= float(minimum):
            ctx.why = f"the posted range starts above your minimum ({minimum})"
            return "Yes"
        if max(nums) < float(minimum):
            ctx.why = f"the posted range is below your minimum ({minimum})"
            return "No"
        return ctx.park("your view of this posted range")
    vals = [a for q, a in ctx.bank if _MONEY.search(q)]
    if vals and len({_norm(v) for v in vals}) == 1 and kind != "select":
        ctx.why = "your banked salary answer"
        return vals[0]
    return ctx.park("your salary answer")


# ---------------------------------------------------------------- start

_START = re.compile(r"start date|when can you start|earliest (?:available )?"
                    r"start|available to start|date available|availability "
                    r"date|begin (?:work|employment|on)|start work(?:ing)?|"
                    r"notice period|can you start|how soon can you start|"
                    r"when would you be able to start", re.I)
_IMMEDIATE = re.compile(r"immediate|right away|asap|anytime|any time", re.I)


def _start(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    low = core.lower()
    if not _START.search(low):
        return _NA
    value = ctx.facts.get("start_date")
    if value is None:
        return ctx.park("facts.start_date")
    value = str(value)
    soon = bool(_IMMEDIATE.search(value))
    if kind == "date":
        if not soon:
            return value          # the engine normalizes banked date formats
        ctx.why = "your 'immediately' availability, as a calendar date"
        return (ctx.today + timedelta(days=1)).isoformat()
    if opts:
        for i, opt in enumerate(opts):
            if soon and _IMMEDIATE.search(opt):
                return i
        return ctx.park("facts.start_date (no option matches it)")
    if _YES_NO_CUE.match(low):
        return _yes(soon) if re.search(r"start (?:immediately|now|asap)|"
                                       r"start right away", low) else _NA
    ctx.why = "your availability"
    return value


# ---------------------------------------------------------------- other

_LANGUAGE = re.compile(r"languages mentioned|following languages|"
                       r"\blanguages?\b[^.]{0,25}\b(?:other than|besides)\b",
                       re.I)
_RELATIVES = re.compile(r"\brelatives?\b|\bfamily members?\b|"
                        r"\bimmediate family\b", re.I)
_REFERRAL = re.compile(r"referred by|referral (?:code|source|name)|"
                       r"who referred you|employee referral", re.I)


def _languages(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    low = core.lower()
    if not re.search(r"\benglish\b|\blanguage\b", low):
        return _NA
    if _LANGUAGE.search(low):
        return ctx.park("your language proficiency")
    known = [str(x) for x in ctx.facts.get("languages") or []]
    if kind == "select" and opts and known \
            and re.match(r"^(?:select|choose|preferred|primary)\b", low):
        idx = best_option(known[0], opts)
        return idx if idx is not None else None
    return _NA


def _relatives(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    low = core.lower()
    if _RELATIVES.search(low):
        return ctx.park("facts.relatives_at_employer")
    if _REFERRAL.search(low):
        return ctx.park("facts.referral")
    return _NA


_RULES = (_consent, _arrangement, _skills, _education, _relatives,
          _prior_employer, _money, _start, _languages, _identity)


def _ordinary(full, core, ctx: "AnswerContext", opts: List[str], kind: str):
    if _DISPOSITION.search(core):
        # "do you enjoy ...", "are you a quick learner": how the user sees
        # themself is theirs to say, whatever words surround it
        return ctx.park("your own words (how you see yourself)")
    for rule in _RULES:
        ans = rule(full, core, ctx, opts, kind)
        if ans is not _NA:
            return ans
    if ctx.deferred:
        return ctx.park(ctx.deferred)
    if "education" in tags(full):
        return ctx.park("your education answer (enrolment, grades or field of study)")
    return None


# ----------------------------------------------------- options with claims

# "Yes, I am a U.S. citizen" -> ("Yes", "I am a U.S. citizen"); "Yes" -> ("Yes", "")
_POLARITY = re.compile(r"^\s*(yes|no)\b[\s,.;:\-]*(.*?)\s*$", re.I)
_PERSON = re.compile(
    r"^(?:i am|i'm|im|i have|i do not|do you|are you|have you)\s+", re.I)


def _claim_supported(claim: str, ctx: "AnswerContext") -> Optional[bool]:
    """Yes/No when the bank answers exactly this claim; None when it
    does not. A bank entry about a wider subject ("citizen OR permanent
    resident") does not settle which one."""
    if ctx is None:
        return None
    core = _norm(_PERSON.sub(" ", (claim or "").strip()))
    if not core:
        return None
    verdicts = {_as_bool(a) for q, a in ctx.bank
                if fuzz.ratio(core, _norm(_PERSON.sub(" ", (q or "").strip()))) >= 88}
    verdicts.discard(None)
    return verdicts.pop() if len(verdicts) == 1 else None


def option_for(question, answer, options, ctx
               ) -> Tuple[bool, Optional[int]]:
    """May a bare "Yes"/"No" be read as one of these options?

    Some forms qualify every answer: "Yes, I am a U.S. citizen" / "Yes, I
    am a permanent resident" / "Yes, I have a valid work visa". Matching a
    bare "Yes" ticks whichever comes first -- a claim the user never made.
    Such an option is safe only when it merely restates the answer to the
    question asked, or the user's bank answers its claim.

    Returns (True, index) to pick that option, (True, None) to park, and
    (False, None) when the ordinary matching should decide.
    """
    m = _POLARITY.match(str(answer or "").strip())
    if not m or m.group(2):
        return False, None        # not a Yes/No, or already a full option
    pol = m.group(1).lower()
    same = []
    for i, opt in enumerate(options or []):
        mo = _POLARITY.match(str(opt))
        if not mo or mo.group(1).lower() != pol:
            continue
        if not mo.group(2):
            return False, None    # a plain Yes/No option: ordinary matching
        same.append((i, mo.group(2)))
    if not same:
        return False, None
    qtags = tags(question or "")
    safe = []
    for i, claim in same:
        if not tags(claim) - qtags:
            safe.append(i)        # says nothing the question did not ask
        elif _claim_supported(claim, ctx) is (pol == "yes"):
            safe.append(i)
    claims = " / ".join(claim for _, claim in same[:4])
    if ctx is not None:
        ctx.park(f"several options fit ({claims})" if safe
                 else f"which of these is true for you: {claims}")
    return True, (safe[0] if len(safe) == 1 else None)


# ------------------------------------------------------------------ api

def _show(ans) -> str:
    if isinstance(ans, list):
        return ", ".join(ans)
    return str(ans)


_QUANTITY = re.compile(r"(\d+(?:\.\d+)?)\s*(?:years?|yrs?)?", re.I)


def infer(question, options, ctx, kind: str = "text"):
    """The answer to one form question, or None when nothing the user
    has said supports one.

    Returns the answer text, an option index (int) when the answer only
    makes sense as one of `options`, or a list of option labels for a
    multi-select. Whatever is parked is named in ctx.missing."""
    if ctx is None:
        return None
    # only this question's own gaps are named: a reason left behind by an
    # earlier question must not be given for a later one
    ctx.need = ""
    ctx.deferred = ""
    full = _full_question(question)
    if not full or EEO_RE.search(full):
        return None
    if kind == "textarea" and len(full) > 80 and not _ATTEST.search(full):
        return ctx.park("your own words (a free-text answer)")
    opts = [str(o).strip() for o in (options or []) if str(o).strip()]
    core = core_question(full)
    qt = tags(full)
    ctx.why = ""
    if qt & _SENSITIVE and not (qt == {"personal_id"} and _NAME_HINT.search(full)):
        ans = _sensitive(full, core, qt, ctx, opts, kind)
    else:
        ans = _ordinary(full, core, ctx, opts, kind)
    if kind == "number" and isinstance(ans, str):
        # a yes/no or a phrase cannot be typed into a number box: keep a
        # bare quantity ("2", "2 years"), park anything else
        m = _QUANTITY.fullmatch(ans.strip())
        if m is None:
            return ctx.park("a number (what is on file for it says "
                            f"'{ans.strip()[:40]}' -- add the figure)")
        ans = m.group(1)
    if ans is None or ans is _NA:
        if not ctx.need:
            # every park says what it is waiting for
            ctx.park("your answer (nothing in your profile covers this question)")
        return None
    ctx.decisions.append((core[:100], _show(ans), ctx.why))
    return ans
