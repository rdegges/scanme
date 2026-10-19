"""Sumble people search for email enrichment (lead pipeline spec ENR-1).

One lookup is the beta plain-language people search, "<first last> at <company>", then the
name alone when nobody fits; each returns up to five people with their current employers.
Only a person with the badge name at the badge employer is revealed, and only when exactly
one fits: a reveal of a namesake would put a stranger's address on the lead. The search and
the reveal both run as async jobs that are polled by request_id until a deadline.

Status codes: 400, 404 and 422 are Sumble refusing the query itself, so the answer is "not
found"; 401 and 403 (bad key, no beta access) are a non-retryable failure; 408, 425, 429, 5xx,
and timeouts are retried with backoff inside the deadline and are retryable after it.

Only the badge name and company are sent. The optional badge details are not: the benchmark
dropped job-title searches because they added cost and found nobody new, and the search
returns no title or location to break a tie on.

The name and employer rules are a port of the enrichment benchmark's, with its test vectors.
"""

from __future__ import annotations

import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

# Sumble returns no confidence or verification status, and in the benchmark its reveals
# matched the answer key about 70% of the time, so a reveal alone is a review candidate.
REVEAL_CONFIDENCE = 0.80
SEARCH_LIMIT = 5
_MAX_ATTEMPTS = 6
_RETRY_STATUSES = frozenset({408, 425, 429})
_REJECTED_STATUSES = frozenset({400, 404, 422})
_FORBIDDEN_STATUSES = frozenset({401, 403})


class SumbleError(Exception):
    """A failed lookup. `code` is safe to store: it never carries a response body."""

    def __init__(self, code: str, *, retryable: bool, forbidden: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable
        self.forbidden = forbidden


@dataclass
class SumbleAnswer:
    """One lookup's outcome. `email` is None when nobody was revealed; `source_url` is the
    matched person's Sumble profile; `note` explains the outcome for logs-free debugging."""

    email: str | None = None
    source_url: str | None = None
    note: str = ""
    credits: int = 0
    queries: list[str] = field(default_factory=list)


# --- Text rules (ports of the benchmark's lead and sumble packages) ---------------------------


def _collapse(s: str) -> str:
    return " ".join(s.split())


def fold(s: str) -> str:
    """Lowercase and strip diacritics so "José" and "jose" compare equal."""
    decomposed = unicodedata.normalize("NFD", s)
    stripped = "".join(c for c in decomposed if unicodedata.category(c) != "Mn")
    return _collapse(unicodedata.normalize("NFC", stripped).lower())


_LEGAL_SUFFIXES = frozenset(
    {
        "inc", "incorporated", "llc", "ltd", "limited", "corp", "corporation", "co", "company",
        "plc", "gmbh", "ag", "sa", "bv", "nv", "pty", "lp", "llp", "group", "holdings",
    }
)  # fmt: skip


def _strip_punct(s: str) -> str:
    # Go's [^\p{L}\p{N} ]+ -> " ": keep letters, numbers and spaces.
    return "".join(c if (c.isalnum() or c == " ") else " " for c in s)


def normalize_company(name: str) -> str:
    """Collapse legal-suffix and punctuation variants so "ACME, Inc." and "Acme" match. A name
    that is only suffixes ("Group Inc") keeps them, so distinct employers never share ""."""
    words = _strip_punct(fold(name)).split()
    base = " ".join(words)
    if len(words) > 1 and words[0] == "the":
        words = words[1:]
    while words and words[-1] in _LEGAL_SUFFIXES:
        words = words[:-1]
    if not words:
        return base
    return " ".join(words)


_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)+$"
)


def valid_email(s: str | None) -> bool:
    """A syntax check only (a plain addr-spec with a dotted domain); it proves nothing about
    deliverability."""
    return bool(s) and _EMAIL_RE.match(s) is not None


_PAREN_RE = re.compile(r"\([^)]*\)|\[[^\]]*\]")
# Post-nominal tokens people append to profile names.
_CREDENTIALS = frozenset(
    {
        "cissp", "cism", "cisa", "crisc", "cgeit", "ccsp", "oscp", "osce", "gcih", "gpen",
        "ceh", "cpa", "mba", "phd", "md", "pmp", "jd", "esq", "jr", "sr", "ii", "iii", "iv",
        "sacp", "casp",
    }
)  # fmt: skip

# A short first name -> formal names it commonly stands for. Only listed pairs match: a
# generic prefix rule joins different people (Paul/Paula, Eric/Erica, Ann/Anna).
NICKNAMES: dict[str, tuple[str, ...]] = {
    "chris": ("christopher", "christian", "christine", "christina"),
    "alex": ("alexander", "alexandra"), "fran": ("francis", "frances", "francesca"),
    "dom": ("dominic",), "vince": ("vincent",), "manny": ("manuel",), "rafa": ("rafael",),
    "josh": ("joshua",), "jake": ("jacob",), "nate": ("nathan", "nathaniel"),
    "stan": ("stanley",), "phil": ("philip", "phillip"), "doug": ("douglas",),
    "ray": ("raymond",), "len": ("leonard",), "russ": ("russell",), "walt": ("walter",),
    "wes": ("wesley",), "cam": ("cameron",), "kris": ("kristopher", "kristen", "kristina"),
    "jess": ("jessica",), "mandy": ("amanda",), "theo": ("theodore",), "gerry": ("gerald",),
    "jerry": ("gerald", "jerome"), "larry": ("lawrence",),
    "bill": ("william",), "will": ("william",), "liam": ("william",),
    "bob": ("robert",), "bobby": ("robert",), "rob": ("robert",), "robbie": ("robert",),
    "dick": ("richard",), "rick": ("richard",), "rich": ("richard",),
    "jim": ("james",), "jimmy": ("james",), "jamie": ("james",),
    "jack": ("john",), "johnny": ("john",),
    "peggy": ("margaret",), "maggie": ("margaret",), "meg": ("margaret",),
    "kate": ("katherine", "catherine", "kathryn"), "katie": ("katherine", "catherine", "kathryn"),
    "kathy": ("katherine", "catherine", "kathryn"), "cathy": ("catherine",),
    "beth": ("elizabeth",), "liz": ("elizabeth",), "betty": ("elizabeth",),
    "ted": ("edward", "theodore"), "ned": ("edward",), "eddie": ("edward",),
    "tony": ("anthony",), "chuck": ("charles",), "charlie": ("charles",),
    "hank": ("henry",), "harry": ("henry", "harold"), "sandy": ("sandra", "alexander"),
    "sasha": ("alexander", "alexandra"),
    "andy": ("andrew",), "drew": ("andrew",), "mike": ("michael",), "mick": ("michael",),
    "dave": ("david",), "steve": ("steven", "stephen"), "joe": ("joseph",),
    "tom": ("thomas",), "tim": ("timothy",), "matt": ("matthew",), "nick": ("nicholas",),
    "greg": ("gregory",), "jeff": ("jeffrey",), "ben": ("benjamin",),
    "sam": ("samuel", "samantha"), "dan": ("daniel",), "danny": ("daniel",),
    "pat": ("patrick", "patricia"), "jen": ("jennifer",), "jenny": ("jennifer",),
    "sue": ("susan",), "debbie": ("deborah",), "vicky": ("victoria",), "becky": ("rebecca",),
    "abby": ("abigail",), "ken": ("kenneth",), "don": ("donald",), "ron": ("ronald",),
    "max": ("maxwell", "maximilian"), "zac": ("zachary",), "zach": ("zachary",),
    "nat": ("nathan", "nathaniel", "natalie"), "fred": ("frederick",), "art": ("arthur",),
    "ed": ("edward", "edwin"), "gabe": ("gabriel",), "jon": ("jonathan",), "val": ("valerie",),
}  # fmt: skip

_APOSTROPHES = str.maketrans({"’": "'", "‘": "'", "`": "'"})


def _tokens(s: str) -> list[str]:
    out = []
    for t in fold(s.translate(_APOSTROPHES)).split():
        t = t.strip(".,")
        if t and t not in _CREDENTIALS:
            out.append(t)
    return out


def clean_name(name: str) -> list[str]:
    """A profile name's name tokens in "first ... last" order, without bracketed asides or
    credentials. Text after a comma is credentials ("Chris Warren, CISSP") unless it holds a
    real name, in which case the name is "Last, First" ("Warren, Chris")."""
    name = _PAREN_RE.sub(" ", name)
    head, sep, rest = name.partition(",")
    toks = _tokens(head)
    if sep:
        tail = _tokens(rest)
        if tail:
            return tail + toks
    return toks


def _first_name_matches(a: str, b: str) -> bool:
    if a == b:
        return True
    return b in NICKNAMES.get(a, ()) or a in NICKNAMES.get(b, ())


def same_name(first: str, last: str, profile: str) -> bool:
    """Whether a profile name plausibly is the badge: the last name matches exactly (every
    word, at the end), and the first name is the same or a listed nickname."""
    toks = clean_name(profile)
    want = fold(last.translate(_APOSTROPHES)).split()
    f = fold(first)
    if len(toks) < len(want) + 1 or not want or not f:
        return False
    if toks[len(toks) - len(want) :] != want:
        return False
    return _first_name_matches(f, toks[0])


def initial_name(first: str, last: str, profile: str) -> bool:
    """Whether a profile shows the badge first name and only the last initial ("Brandon G.")."""
    toks = clean_name(profile)
    want = fold(last.translate(_APOSTROPHES)).split()
    if len(toks) != 2 or not want or len(toks[1]) != 1:
        return False
    return toks[1][0] == want[0][0] and _first_name_matches(fold(first), toks[0])


_PAREN_PART_RE = re.compile(r"\(([^)]*)\)")


def _contains_words(s: str, sub: str) -> bool:
    words = s.split()
    return all(w in words for w in sub.split())


def badge_names(badge: str) -> list[str]:
    """The badge company without its parenthesized asides. An aside replaces it only when it
    spells the name out ("AXIS (AXIS Capital)" is "axis capital"), and stands in for it when
    the badge is only an aside."""
    outside = normalize_company(_PAREN_PART_RE.sub(" ", badge))
    inside = [n for m in _PAREN_PART_RE.findall(badge) if (n := normalize_company(m))]
    if not outside:
        return inside
    expansions = [n for n in inside if _contains_words(n, outside)]
    return expansions or [outside]


def same_employer(badge: str, employer: str) -> bool:
    """Whether Sumble's employer name is the badge company: one contains the other as whole
    words ("JetBlue Airways" / "JetBlue", not "Meta" / "Metabase"), or they are equal without
    spaces ("ABinBev"). Parenthesized text is an aside, not a name."""
    b = normalize_company(_PAREN_PART_RE.sub(" ", employer))
    if not b:
        return False
    for a in badge_names(badge):
        if f" {b} " in f" {a} " or f" {a} " in f" {b} " or a.replace(" ", "") == b.replace(" ", ""):
            return True
    return False


# --- Client ----------------------------------------------------------------------------------


@dataclass
class _Hit:
    person_id: int
    url: str
    name: str
    employer: str


class SumbleClient:
    """The beta people search plus reveal over one httpx client. Blocking. `transport`,
    `clock` and `sleep` are injectable so tests run with no network and no real waits."""

    def __init__(
        self,
        api_key: str,
        base_url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        poll_interval: float = 2.0,
        request_timeout: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._transport = transport
        self._poll_interval = poll_interval
        self._request_timeout = request_timeout
        self._clock = clock
        self._sleep = sleep

    def find(self, first: str, last: str, company: str, *, deadline: float) -> SumbleAnswer:
        """Search, then reveal the one person with the badge name at the badge employer.
        `deadline` is an absolute `clock()` value. Raises SumbleError on a failed lookup."""
        ans = SumbleAnswer()
        full = f"{first} {last}".strip()
        with httpx.Client(transport=self._transport, follow_redirects=False) as http:
            for i, q in enumerate((f"{full} at {company}", full)):
                ans.queries.append(q)
                hits, rejected = self._search(http, q, ans, deadline)
                if rejected:
                    ans.note = "Sumble rejected the person search"
                    return ans
                exact, initial = [], []
                for h in hits:
                    if not same_employer(company, h.employer):
                        continue
                    if same_name(first, last, h.name):
                        exact.append(h)
                    elif initial_name(first, last, h.name):
                        initial.append(h)
                how = "search" if i == 0 else "name-only search"
                pick = exact
                if not exact:
                    pick, how = initial, how + ", last-initial profile"
                if len(pick) == 1:
                    return self._reveal(http, pick[0], ans, deadline, how)
                if len(pick) > 1:
                    ans.note = f"{how}: {len(pick)} people match at the badge employer, ambiguous"
                    return ans
        ans.note = "search: no person with the badge name at the badge employer"
        return ans

    def _search(
        self, http: httpx.Client, q: str, ans: SumbleAnswer, deadline: float
    ) -> tuple[list[_Hit], bool]:
        data = self._people(
            http,
            {
                "filter": {"search": q},
                "select": {"attributes": ["name", "current_employer"]},
                "limit": SEARCH_LIMIT,
            },
            ans,
            deadline,
        )
        if data is None:
            return [], True
        hits = []
        for p in _list(data.get("people")):
            attrs = p.get("attributes") if isinstance(p.get("attributes"), dict) else {}
            employer = attrs.get("current_employer")
            employer_name = employer.get("name") if isinstance(employer, dict) else None
            pid = p.get("person_id")
            if not isinstance(pid, int) or isinstance(pid, bool):
                continue
            hits.append(
                _Hit(
                    person_id=pid,
                    url=str(p.get("sumble_url") or ""),
                    name=str(attrs.get("name") or ""),
                    employer=str(employer_name or ""),
                )
            )
        return hits, False

    def _reveal(
        self, http: httpx.Client, hit: _Hit, ans: SumbleAnswer, deadline: float, how: str
    ) -> SumbleAnswer:
        data = self._people(
            http,
            {"people": [{"person_id": hit.person_id}], "select": {"attributes": ["email"]}},
            ans,
            deadline,
        )
        if data is None:
            # The reveal is not a query Sumble can refuse; treat a refusal like an outage.
            raise SumbleError("sumble_reveal_rejected", retryable=False)
        ans.source_url = hit.url or None
        people = _list(data.get("people"))
        attrs = people[0].get("attributes") if people else None
        email = attrs.get("email") if isinstance(attrs, dict) else None
        email = email.strip().lower() if isinstance(email, str) else ""
        if not valid_email(email):
            ans.note = f"{how}: person matched but Sumble has no email"
            return ans
        ans.email = email
        ans.note = f"{how}: matched at the badge employer"
        return ans

    def _people(
        self, http: httpx.Client, body: dict, ans: SumbleAnswer, deadline: float
    ) -> dict | None:
        """Start a /people job and poll it to completion. None means Sumble refused it."""
        while True:
            data = self._post(http, "/people", body, deadline)
            if data is None:
                return None
            credits = data.get("credits_used")
            if isinstance(credits, int) and not isinstance(credits, bool):
                ans.credits += credits
            status = data.get("status")
            if status in (None, "", "succeeded"):
                # A finished job always lists people (maybe none). Without the list, a garbled
                # answer would pass as a clean "not found" and never be retried.
                if not isinstance(data.get("people"), list):
                    raise SumbleError("sumble_bad_response", retryable=True)
                return data
            if status == "failed":
                raise SumbleError("sumble_job_failed", retryable=True)
            request_id = data.get("request_id")
            if not isinstance(request_id, str) or not request_id:
                raise SumbleError("sumble_job_without_request_id", retryable=True)
            body = {"request_id": request_id}
            if self._clock() + self._poll_interval >= deadline:
                raise SumbleError("sumble_timeout", retryable=True)
            self._sleep(self._poll_interval)

    def _post(self, http: httpx.Client, path: str, body: dict, deadline: float) -> dict | None:
        """One JSON request, retrying 408/425/429/5xx and timeouts with doubling backoff while
        the deadline allows. None means Sumble refused the query (400/404/422)."""
        wait = 1.0
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            remaining = deadline - self._clock()
            if remaining <= 0:
                raise SumbleError("sumble_timeout", retryable=True)
            failure = "sumble_unavailable"
            try:
                resp = http.post(
                    self._base_url + path,
                    json=body,
                    headers={"Authorization": "Bearer " + self._api_key},
                    timeout=min(self._request_timeout, remaining),
                )
                status = resp.status_code
            except httpx.DecodingError:
                # A corrupt body (bad gzip from a proxy, a cut transfer) is not a transport
                # error, but it is the same kind of transient fault.
                raise SumbleError("sumble_bad_response", retryable=True) from None
            except httpx.TransportError as exc:
                status = None
                if isinstance(exc, httpx.TimeoutException):
                    failure = "sumble_timeout"
            if status is not None:
                if status == 200:
                    try:
                        data = resp.json()
                    except (ValueError, httpx.DecodingError):
                        raise SumbleError("sumble_bad_response", retryable=True) from None
                    if not isinstance(data, dict):
                        raise SumbleError("sumble_bad_response", retryable=True)
                    return data
                if status in _REJECTED_STATUSES:
                    return None
                if status in _FORBIDDEN_STATUSES:
                    raise SumbleError("sumble_forbidden", retryable=False, forbidden=True)
                if not (status in _RETRY_STATUSES or status >= 500):
                    raise SumbleError(f"sumble_http_{status}", retryable=False)
            # Retryable: back off, but never past the deadline.
            if attempt == _MAX_ATTEMPTS or self._clock() + wait >= deadline:
                break
            self._sleep(wait)
            wait *= 2
        raise SumbleError(failure, retryable=True)


def _list(v: object) -> list[dict]:
    return [x for x in v if isinstance(x, dict)] if isinstance(v, list) else []
