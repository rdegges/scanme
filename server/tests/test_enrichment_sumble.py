"""Sumble people search (spec ENR-1): the benchmark's name and employer vectors, the search ->
reveal flow, the status-code map, and the polling and backoff deadlines. Every request goes to
an in-process fake; a real connection fails the test (see enrichment_fakes)."""

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.core.sumble import (
    REVEAL_CONFIDENCE,
    SumbleClient,
    SumbleError,
    clean_name,
    initial_name,
    normalize_company,
    same_employer,
    same_name,
)
from tests.enrichment_fakes import FakeClock, SumbleFake, hits, refuse_network, revealed

pytestmark = pytest.mark.usefixtures("refuse_network")
__all__ = ["refuse_network"]

# --- Benchmark vectors (internal/sumble names_test.go, names_edge_test.go, search tests) -----

SAME_NAME = [
    ("Chris", "Warren", "Chris Warren, CISSP, SACP", True),
    ("Chris", "Navarro", "Christopher Navarro", True),
    ("Christopher", "Navarro", "Chris Navarro", True),
    ("Chris", "Navarro", "Ferris Navarro", False),
    ("James", "Holt", "Mohamed Mohamed Ali Mohamed", False),
    ("Bill", "Gates", "William Gates III", True),
    ("Kate", "Marsh", "Katherine (Kate) Marsh", True),
    ("Tom", "Reed", "Tom Reed", True),
    ("Ann", "Lee", "Ann Lée", True),
    ("Ann", "Lee", "Anne Leeson", False),
    ("Al", "Lee", "Alan Lee", False),
    ("Ann", "Lee", "Anna Lee", False),
    ("Dan", "Lee", "Dana Lee", False),
    ("Dan", "Lee", "Daniel Lee", True),
    ("Alex", "Lee", "Alexandra Lee", True),
    ("Maria", "de la Cruz", "Maria de la Cruz", True),
    ("Maria", "de la Cruz", "Maria Cruz", False),
    ("Tom", "", "Tom Reed", False),
    ("Tom", "Reed", "Reed", False),
    ("Tom", "Reed", "Dr. Tom Reed PhD", False),
    # Edge cases.
    ("Anna", "Lee", "Ann Lee", False),
    ("Alex", "Lee", "Alexander Lee", True),
    ("Matt", "Quill", "Matthew Quill", True),
    ("Tom", "Lee", "Thomas Lee", True),
    ("Ed", "Lee", "Edward Lee", True),
    ("William", "Gates", "Bill Gates", True),
    ("Bill", "Gates", "Will Gates", False),
    ("Bob", "Smith", 'Robert "Bob" Smith', True),
    ("Ann", "Lee", "Ann Marie Lee", True),
    ("Ann", "Lee", "Ann M. Lee", True),
    ("Ann", "Lee", "Lee Ann", False),
    ("Ann", "Lee", "Ann Lee-Smith", False),
    ("Ann", "Smith-Jones", "Ann Smith-Jones", True),
    ("Ann", "Lee", "ANN LEE", True),
    ("Ann", "Lee", "Ann Lee Jr.", True),
    ("Ann", "Lee", "Ann Lee (she/her)", True),
    ("Ann", "Lee", "Ann Lee [Acme]", True),
    ("Ann", "Lee", "Lee, Ann", True),
    ("Ann", "Lee", "Lee, CISSP", False),
    ("Sean", "O'Connor", "Sean O’Connor", True),
    ("Paul", "Lee", "Paula Lee", False),
    ("Chris", "Lee", "Christopher Lee", True),
    ("Ann", "Lee", "", False),
    ("Ann", "Lee", "CISSP, CISM", False),
    ("Ann", "Lee", "   ", False),
    ("", "Lee", "Ann Lee", False),
    ("Zoë", "Brontë", "Zoe Bronte", True),
    ("Jose", "Garcia", "José García", True),
]


@pytest.mark.parametrize(("first", "last", "profile", "want"), SAME_NAME)
def test_same_name_vectors(first, last, profile, want):
    assert same_name(first, last, profile) is want


@pytest.mark.parametrize(
    ("profile", "want"),
    [
        ("Chris Warren, CISSP, SACP", ["chris", "warren"]),
        ("Dr. Tom Reed PhD", ["dr", "tom", "reed"]),
        ("Katherine (Kate) Marsh", ["katherine", "marsh"]),
        ("Ann Lee MBA CPA", ["ann", "lee"]),
        ("", []),
    ],
)
def test_clean_name_vectors(profile, want):
    assert clean_name(profile) == want


@pytest.mark.parametrize(
    ("first", "last", "profile", "want"),
    [
        ("Brandon", "Glaze", "Brandon G.", True),
        ("Brandon", "Glaze", "Brandon G", True),
        ("Brandon", "Glaze", "brandon g.", True),
        ("Chris", "Glaze", "Christopher G.", True),
        ("Ann", "Égal", "Ann E.", True),
        ("Ann", "O'Brien", "Ann O.", True),
        ("Ann", "Lee", "Ann L. CISSP", True),
        ("Ann", "van Dyk", "Ann V.", True),
        ("Brandon", "Glaze", "Brandon Gl.", False),
        ("Brandon", "Glaze", "B. Glaze", False),
        ("Brandon", "Glaze", "Brandon K.", False),
        ("Brandon", "Glaze", "Brandy G.", False),
        ("Brandon", "Glaze", "Brandon", False),
        ("Brandon", "Glaze", "Brandon J. G.", False),
        ("Brandon", "Glaze", "", False),
        ("", "Glaze", "Brandon G.", False),
        ("Brandon", "", "Brandon G.", False),
    ],
)
def test_initial_name_vectors(first, last, profile, want):
    assert initial_name(first, last, profile) is want


@pytest.mark.parametrize(
    ("badge", "employer", "want"),
    [
        ("JetBlue Airways", "JetBlue", True),
        ("Micron", "Micron Technology", True),
        ("ACME, Inc.", "Acme Corp", True),
        ("Arrow ECS AG", "Arrow Electronics", False),
        ("Meta", "Metabase", False),
        ("AXIS Capital - (Cyber Insurance Partner)", "AXIS (AXIS Capital)", True),
        ("ABinBev", "AB InBev", True),
        ("American Assets Trust", "American Express", False),
        ("Evan Quah", "Caterpillar Inc.", False),
        ("Acme", "", False),
        ("", "Acme", False),
        # Edge cases.
        ("Société Générale", "Societe Generale SA", True),
        ("The Home Depot", "Home Depot", True),
        ("(AXIS Capital)", "AXIS Capital", True),
        ("Acme (Corp", "Acme Corp", True),
        ("Acme Group", "Acme", True),
        ("Meta", "Meta Platforms, Inc.", True),
        ("Meta", "Metamask", False),
        ("Snyk", "Synk", False),
        ("Inc.", "Acme Inc.", False),
        ("Acme", "()", False),
        ("Siemens (USA)", "Toyota USA", False),
        ("Acme (US)", "US Bank", False),
        ("Acme (formerly Globex)", "Globex", False),
        ("Acme", "Self-employed (Acme alumni)", False),
        ("AXIS (AXIS Capital)", "Axis Communications", False),
    ],
)
def test_same_employer_vectors(badge, employer, want):
    assert same_employer(badge, employer) is want


def test_normalize_company_keeps_suffix_only_names():
    assert normalize_company("ACME, Inc.") == "acme"
    assert normalize_company("The Company Store") == "company store"
    assert normalize_company("Group Inc") == "group inc"


# --- Search -> reveal flow ------------------------------------------------------------------


def client(fake: SumbleFake, clock: FakeClock | None = None) -> SumbleClient:
    clock = clock or FakeClock()
    return SumbleClient(
        "test-key",
        "https://api.sumble.test/v9",
        transport=fake.transport(),
        poll_interval=2.0,
        clock=clock,
        sleep=clock.sleep,
    )


def find(fake, first="Ann", last="Lee", company="Acme", clock=None, budget=200.0):
    clock = clock or FakeClock()
    return client(fake, clock).find(first, last, company, deadline=clock() + budget)


def test_one_search_with_name_and_company_then_reveal():
    fake = SumbleFake(search=hits("Ann Lee", "Acme Corp"), reveal=revealed(" Ann.Lee@ACME.com "))
    ans = find(fake, company="ACME, Inc.")
    assert ans.email == "ann.lee@acme.com"
    assert ans.source_url == "https://sumble.com/p/1"
    assert fake.queries == ["Ann Lee at ACME, Inc."]
    search = fake.bodies[0]
    # The beta search filter alone: no query expression, no organization scope.
    assert search["filter"] == {"search": "Ann Lee at ACME, Inc."}
    assert search["limit"] == 5
    assert "current_employer" in search["select"]["attributes"]
    assert fake.bodies[1] == {"people": [{"person_id": 1}], "select": {"attributes": ["email"]}}
    assert fake.requests[0].headers["authorization"] == "Bearer test-key"
    assert str(fake.requests[0].url) == "https://api.sumble.test/v9/people"
    assert ans.credits == 2 + 11
    assert REVEAL_CONFIDENCE == 0.80


def test_namesake_at_the_badge_employer_is_picked():
    fake = SumbleFake(
        search=hits("Sam Kowal", "Other Co", "Sam Kowal", "Acme Corporation"),
        reveal=revealed("sam@acme.com"),
    )
    ans = find(fake, "Sam", "Kowal")
    assert ans.email == "sam@acme.com" and fake.bodies[-1]["people"] == [{"person_id": 2}]


@pytest.mark.parametrize(
    "search",
    [
        hits("Sam Kowal", "Other Co", "Samuel Kowal", "Third Inc"),
        hits("Sam Kowal", "Acme", "Samuel Kowal", "Acme Corp"),
    ],
)
def test_no_single_match_at_the_employer_reveals_nothing(search):
    fake = SumbleFake(search=search)
    ans = find(fake, "Sam", "Kowal")
    assert ans.email is None and fake.reveals == 0


def test_name_match_only_at_another_employer_reveals_nothing():
    fake = SumbleFake(search=hits("Ann Lee", "Globex", "Anne Leeson", "Acme"))
    assert find(fake).email is None and fake.reveals == 0


def test_retries_with_the_name_alone():
    fake = SumbleFake(
        by_search={
            "Ann Lee at Acme": hits("Ann Smith", "Acme", "Bob Lee", "Acme"),
            "Ann Lee": hits("Ann Lee", "Other Co", "Ann Lee", "Acme Corp"),
        },
        reveal=revealed("ann.lee@acme.com"),
    )
    ans = find(fake)
    assert ans.email == "ann.lee@acme.com"
    assert fake.queries == ["Ann Lee at Acme", "Ann Lee"]
    assert "name-only" in ans.note


def test_no_retry_when_the_first_search_matches():
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    find(fake)
    assert fake.queries == ["Ann Lee at Acme"]


def test_last_initial_profile_only_when_alone_and_no_full_name():
    fake = SumbleFake(
        search=hits("Ann L.", "Acme", "Ann Smith", "Acme"), reveal=revealed("a@acme.com")
    )
    ans = find(fake)
    assert ans.email == "a@acme.com" and "initial" in ans.note
    for search in (
        hits("Ann L.", "Acme", "Ann L", "Acme"),
        hits("Ann L.", "Globex"),
        hits("Ann K.", "Acme"),
    ):
        fake = SumbleFake(search=search)
        assert find(fake).email is None and fake.reveals == 0
    fake = SumbleFake(
        search=hits("Ann L.", "Acme", "Ann Lee", "Acme"), reveal=revealed("a@acme.com")
    )
    ans = find(fake)
    assert ans.email == "a@acme.com" and "initial" not in ans.note


def test_ambiguous_first_search_stops():
    fake = SumbleFake(search=hits("Ann Lee", "Acme", "Ann Lee", "Acme Corp"))
    ans = find(fake)
    assert fake.queries == ["Ann Lee at Acme"] and fake.reveals == 0 and "ambiguous" in ans.note


@pytest.mark.parametrize("email", ["", "ann.lee", "ann lee@acme.com"])
def test_reveal_without_a_valid_email_is_none(email):
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed(email))
    assert find(fake).email is None


def test_consumer_reveal_is_returned_for_the_gate_to_label():
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@gmail.com"))
    assert find(fake).email == "ann.lee@gmail.com"


def test_hit_without_employer_is_not_revealed():
    body = {
        "credits_used": 2,
        "status": "succeeded",
        "people": [
            {"person_id": 1, "sumble_url": "u1", "attributes": {"name": "Ann Lee"}},
            {
                "person_id": 2,
                "sumble_url": "u2",
                "attributes": {"name": "Ann Lee", "current_employer": None},
            },
        ],
    }
    fake = SumbleFake(search=body)
    assert find(fake).email is None and fake.reveals == 0


def test_unicode_and_hostile_company_text_is_sent_verbatim():
    fake = SumbleFake(search=hits("Jose Nunez", "Societe Generale SA"), reveal=revealed("j@sg.com"))
    assert find(fake, "José", "Núñez", "Société Générale").email == "j@sg.com"
    assert fake.queries[0] == "José Núñez at Société Générale"
    co = 'O\'Reilly "Media" \\ {x}'
    fake = SumbleFake(search=hits("Ann Lee", "O'Reilly Media"), reveal=revealed("ann@oreilly.com"))
    assert find(fake, company=co).email == "ann@oreilly.com"
    assert fake.queries[0] == "Ann Lee at " + co


# --- Status-code map ------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 404, 422])
def test_rejected_search_is_not_found(status):
    fake = SumbleFake(steps=[(status, {"detail": "bad search"})])
    ans = find(fake)
    assert ans.email is None and "rejected" in ans.note and len(fake.bodies) == 1


@pytest.mark.parametrize("status", [401, 403])
def test_auth_failure_is_forbidden_and_not_retryable(status):
    fake = SumbleFake(steps=[(status, {"detail": "beta"})])
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert err.value.forbidden and not err.value.retryable
    assert err.value.code == "sumble_forbidden"
    # The body (which can echo the query) never reaches the stored code.
    assert "beta" not in str(err.value)
    assert len(fake.bodies) == 1


def test_forbidden_on_the_name_only_search_is_still_an_error():
    fake = SumbleFake(steps=[(200, hits("Bob Lee", "Acme")), (403, {"detail": "beta"})])
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert err.value.forbidden and fake.queries == ["Ann Lee at Acme", "Ann Lee"]


def test_reveal_rejection_fails_the_lookup():
    fake = SumbleFake(steps=[(200, hits("Ann Lee", "Acme")), (400, {"detail": "no"})])
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert not err.value.retryable


@pytest.mark.parametrize("status", [408, 425, 429, 500, 502, 503])
def test_transient_statuses_are_retried_then_succeed(status):
    clock = FakeClock()
    fake = SumbleFake(
        steps=[
            (status, {}),
            (status, {}),
            (200, hits("Ann Lee", "Acme")),
            (200, revealed("ann.lee@acme.com")),
        ]
    )
    assert find(fake, clock=clock).email == "ann.lee@acme.com"
    assert clock.sleeps == [1.0, 2.0]


@pytest.mark.parametrize("status", [429, 503])
def test_transient_statuses_exhaust_into_a_retryable_error(status):
    clock = FakeClock()
    fake = SumbleFake(steps=[(status, {})] * 6)
    with pytest.raises(SumbleError) as err:
        find(fake, clock=clock)
    assert err.value.retryable and not err.value.forbidden
    assert len(fake.bodies) == 6 and clock.sleeps == [1.0, 2.0, 4.0, 8.0, 16.0]


def test_timeouts_and_connection_errors_are_retryable():
    clock = FakeClock()
    request = httpx.Request("POST", "https://api.sumble.test/v9/people")
    fake = SumbleFake(steps=[(0, httpx.ReadTimeout("slow", request=request))] * 6)
    with pytest.raises(SumbleError) as err:
        find(fake, clock=clock)
    assert err.value.retryable and err.value.code == "sumble_timeout"
    fake = SumbleFake(steps=[(0, httpx.ConnectError("down", request=request))] * 6)
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert err.value.retryable and err.value.code == "sumble_unavailable"


def test_other_client_errors_are_not_retryable():
    fake = SumbleFake(steps=[(409, {})])
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert not err.value.retryable and len(fake.bodies) == 1


def test_backoff_never_sleeps_past_the_deadline():
    clock = FakeClock()
    fake = SumbleFake(steps=[(503, {})] * 6)
    with pytest.raises(SumbleError) as err:
        find(fake, clock=clock, budget=5.0)
    # 1 s, then 2 s; the next 4 s wait would cross the 5 s deadline, so the lookup gives up.
    assert err.value.retryable and clock.sleeps == [1.0, 2.0] and len(fake.bodies) == 3


# --- Async jobs and the polling deadline ----------------------------------------------------


def test_pending_jobs_are_polled_by_request_id():
    clock = FakeClock()
    fake = SumbleFake(
        steps=[
            (200, {"credits_used": 1, "status": "pending", "request_id": "s1"}),
            (200, hits("Ann Lee", "Acme")),
            (200, {"status": "running", "request_id": "r1"}),
            (200, revealed("Ann.Lee@Acme.com")),
        ]
    )
    ans = find(fake, clock=clock)
    assert ans.email == "ann.lee@acme.com" and ans.credits == 1 + 2 + 11
    assert fake.bodies[1] == {"request_id": "s1"} and fake.bodies[3] == {"request_id": "r1"}
    assert "people" in fake.bodies[2]
    assert clock.sleeps == [2.0, 2.0]


def test_polling_stops_at_the_deadline():
    clock = FakeClock()
    pending = (200, {"status": "pending", "request_id": "s1"})
    fake = SumbleFake(steps=[pending] * 100)
    with pytest.raises(SumbleError) as err:
        find(fake, clock=clock, budget=9.0)
    assert err.value.retryable and err.value.code == "sumble_timeout"
    # Polls every 2 s and never sleeps past the 9 s budget.
    assert sum(clock.sleeps) < 9.0 and len(fake.bodies) == 5


def test_failed_job_and_missing_request_id_are_retryable():
    for step in ({"status": "failed"}, {"status": "pending"}):
        fake = SumbleFake(steps=[(200, step)])
        with pytest.raises(SumbleError) as err:
            find(fake)
        assert err.value.retryable


@pytest.mark.parametrize(
    "body",
    [["not", "an", "object"], {}, {"status": "succeeded"}, {"people": None},
     {"status": "succeeded", "people": {"person_id": 1}}],
)  # fmt: skip
def test_garbage_response_is_retryable(body):
    fake = SumbleFake(steps=[(200, body)])
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert err.value.retryable and err.value.code == "sumble_bad_response"


def test_an_empty_people_list_is_a_clean_miss():
    empty = (200, {"credits_used": 0, "status": "succeeded", "people": []})
    fake = SumbleFake(steps=[empty, empty])
    assert find(fake).email is None and len(fake.bodies) == 2


def test_expired_deadline_sends_nothing():
    clock = FakeClock()
    fake = SumbleFake(steps=[])
    with pytest.raises(SumbleError) as err:
        client(fake, clock).find("Ann", "Lee", "Acme", deadline=clock() - 1)
    assert err.value.retryable and fake.bodies == []


# --- Settings -------------------------------------------------------------------------------


def test_sumble_base_url_must_be_https():
    assert Settings(_env_file=None).sumble_base_url == "https://api.sumble.com/v9"
    configured = Settings(sumble_base_url="https://sumble.example/v9/", _env_file=None)
    assert configured.sumble_base_url == "https://sumble.example/v9"
    for bad in ("http://api.sumble.com/v9", "api.sumble.com", "https://", ""):
        with pytest.raises(ValidationError):
            Settings(sumble_base_url=bad, _env_file=None)


@pytest.mark.parametrize(
    "bad",
    [
        "https://api.sumble.com:abc/v9",  # does not parse: the port is not a number
        "https://[::1/v9",  # does not parse: an unclosed IPv6 host
        "https://api.sum\x00ble.com/v9",  # does not parse: a control character
        "ftp://api.sumble.com/v9",  # another scheme
        "HTTP://api.sumble.com/v9",  # plain http in any case
        "https:///v9",  # no host
        "https://user:pass@api.sumble.com/v9",  # userinfo
        "https://user@api.sumble.com/v9",  # userinfo without a password
        "https://api.sumble.com/v9?key=x",  # query
        "https://api.sumble.com/v9#frag",  # fragment
    ],
)
def test_sumble_base_url_rejects(bad):
    with pytest.raises(ValidationError, match="SUMBLE_BASE_URL"):
        Settings(sumble_base_url=bad, _env_file=None)


def test_sumble_base_url_accepts_a_port_and_a_path():
    configured = Settings(sumble_base_url=" https://sumble.example:8443/v9/ ", _env_file=None)
    assert configured.sumble_base_url == "https://sumble.example:8443/v9"


def test_enrichment_provider_values():
    assert Settings(_env_file=None).enrichment_provider == "disabled"
    for v in ("disabled", "stub", "waterfall", "sumble"):
        assert Settings(enrichment_provider=v.upper(), _env_file=None).enrichment_provider == v
    assert Settings(enrichment_provider="", _env_file=None).enrichment_provider == "disabled"
    with pytest.raises(ValidationError):
        Settings(enrichment_provider="zoominfo", _env_file=None)


def test_a_real_connection_is_refused():
    with pytest.raises(AssertionError, match="real network"):
        SumbleClient("k", "https://api.sumble.test/v9").find("Ann", "Lee", "Acme", deadline=1e12)


# --- Hostile payloads, redirects, and per-request timeouts -----------------------------------


def test_malformed_hits_are_skipped_never_revealed():
    acme = {"name": "Acme"}
    body = {
        "status": "succeeded",
        "people": [
            {"person_id": True, "attributes": {"name": "Ann Lee", "current_employer": acme}},
            {"person_id": "7", "attributes": {"name": "Ann Lee", "current_employer": acme}},
            {"person_id": 8, "attributes": {"name": "Ann Lee", "current_employer": "Acme"}},
            {"person_id": 9, "attributes": ["Ann Lee"]},
            "not a person",
            None,
        ],
    }  # fmt: skip
    fake = SumbleFake(search=body)
    ans = find(fake)
    assert ans.email is None and fake.reveals == 0 and len(fake.queries) == 2


def test_reveal_with_an_empty_people_list_is_no_email():
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal={"status": "succeeded", "people": []})
    ans = find(fake)
    assert ans.email is None and "no email" in ans.note and fake.reveals == 1


def test_non_json_200_is_a_retryable_bad_response():
    def handler(request):
        return httpx.Response(200, content=b"<html>gateway</html>")

    c = SumbleClient("k", "https://api.sumble.test/v9", transport=httpx.MockTransport(handler))
    with pytest.raises(SumbleError) as err:
        c.find("Ann", "Lee", "Acme", deadline=c._clock() + 60)
    assert err.value.retryable and err.value.code == "sumble_bad_response"


def test_redirects_are_never_followed_so_the_key_stays_on_the_api_host():
    fake = SumbleFake(steps=[(307, {})])
    handler = fake.handler

    def redirect(request):
        handler(request)
        return httpx.Response(307, headers={"location": "https://evil.test/steal"})

    fake.handler = redirect  # type: ignore[method-assign]
    with pytest.raises(SumbleError) as err:
        find(fake)
    assert err.value.code == "sumble_http_307" and not err.value.retryable
    assert [r.url.host for r in fake.requests] == ["api.sumble.test"]


def test_each_request_timeout_shrinks_to_the_time_left():
    clock = FakeClock()
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    client(fake, clock).find("Ann", "Lee", "Acme", deadline=clock() + 12.5)
    timeouts = [r.extensions["timeout"]["read"] for r in fake.requests]
    assert timeouts == [12.5, 12.5]
    fake = SumbleFake(search=hits("Ann Lee", "Acme"), reveal=revealed("ann.lee@acme.com"))
    client(fake, clock).find("Ann", "Lee", "Acme", deadline=clock() + 500)
    assert [r.extensions["timeout"]["read"] for r in fake.requests] == [30.0, 30.0]


def test_all_caps_greek_profile_matches_the_badge():
    # Python's lowercasing knows the final sigma; the Go benchmark's does not, so this port
    # matches a profile the benchmark missed. Pinned so a "faithful" rewrite can't regress it.
    assert same_name("Ann", "Παπαδόπουλος", "ANN ΠΑΠΑΔΌΠΟΥΛΟΣ")
    assert same_employer("Ελληνικά Πετρέλαια", "ΕΛΛΗΝΙΚΑ ΠΕΤΡΕΛΑΙΑ Α.Ε.")


def test_a_corrupted_body_fails_as_a_sumble_error():
    # DEFECT PROOF. `find` documents "Raises SumbleError on a failed lookup", and the job maps
    # only SumbleError to a stored code and a retry decision. A 200 whose gzip body is corrupt
    # (a proxy, a truncated transfer) raises httpx.DecodingError, which is not a
    # TransportError, so it escapes raw and the waterfall stores it as a non-retryable
    # provider_error.
    def handler(request):
        return httpx.Response(200, content=b"\x00garbage", headers={"content-encoding": "gzip"})

    c = SumbleClient("k", "https://api.sumble.test/v9", transport=httpx.MockTransport(handler))
    with pytest.raises(SumbleError):
        c.find("Ann", "Lee", "Acme", deadline=c._clock() + 60)
