import base64
import json
import urllib.error
from urllib.request import Request, urlopen

from linkedin_job_checker.api import build_api
from linkedin_job_checker.parameters import SearchParameters
from linkedin_job_checker.sqlite_store import SqliteStore


def _basic(username: str, password: str) -> str:
    raw = base64.b64encode(f"{username}:{password}".encode())
    return "Basic " + raw.decode("ascii")


def _start(store, username="admin", password="s3cret", port=0):
    server = build_api(store, username, password, port)
    thread = __import__("threading").Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _get(server, path, username="admin", password="s3cret"):
    req = Request(
        f"http://{server.server_address[0]}:{server.server_address[1]}{path}",
        headers={"Authorization": _basic(username, password)},
    )
    with urlopen(req, timeout=5) as resp:
        return resp.status, json.loads(resp.read())


def _status(server, path, username="admin", password="s3cret"):
    req = Request(
        f"http://{server.server_address[0]}:{server.server_address[1]}{path}",
        headers={"Authorization": _basic(username, password)},
    )
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        return e.code


def test_no_password_means_no_server():
    store = SqliteStore(":memory:")
    assert build_api(store, "admin", "", 8080) is None


def test_missing_credentials_returns_401_with_basic_challenge():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        # Hit a non-/jobs path on purpose: the auth challenge must fire on
        # ANY path, and the WWW-Authenticate header is what makes browsers
        # (desktop and mobile) show their native login popup.
        req = Request(f"http://localhost:{server.server_address[1]}/")
        try:
            urlopen(req, timeout=5)
        except urllib.error.HTTPError as e:
            assert e.code == 401
            challenge = e.headers["WWW-Authenticate"]
            assert challenge.startswith("Basic ")
            assert "admin" in challenge
        else:
            raise AssertionError("expected 401")
    finally:
        server.shutdown()


def test_wrong_username_or_password_returns_401():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        assert _status(server, "/jobs", "wrong", "s3cret") == 401
        assert _status(server, "/jobs", "admin", "wrong") == 401
        assert _status(server, "/jobs", "admin", "s3cret") == 200
    finally:
        server.shutdown()


def test_custom_username_rejects_default():
    store = SqliteStore(":memory:")
    server = _start(store, username="boss")
    try:
        assert _status(server, "/jobs", "boss", "s3cret") == 200
        assert _status(server, "/jobs", "admin", "s3cret") == 401
    finally:
        server.shutdown()


def test_password_containing_colon_authenticates():
    store = SqliteStore(":memory:")
    server = _start(store, password="s3:cret")
    try:
        assert _status(server, "/jobs", "admin", "s3:cret") == 200
    finally:
        server.shutdown()


def test_non_ascii_password_round_trips():
    store = SqliteStore(":memory:")
    server = _start(store, password="pässwörd")
    try:
        assert _status(server, "/jobs", "admin", "pässwörd") == 200
        assert _status(server, "/jobs", "admin", "pässwördx") == 401
    finally:
        server.shutdown()


def test_malformed_authorization_returns_401():
    store = SqliteStore(":memory:")
    server = _start(store)
    try:
        base = f"http://localhost:{server.server_address[1]}/jobs"
        for header in [
            "Basic !!!not-base64!!!",          # non-alphabet garbage
            "Basic YQ",                         # valid alphabet, bad padding
            "Basic " + base64.b64encode(b"nocolonhere").decode(),
            "Bearer whatever",                  # wrong scheme
            "",                                 # empty value
        ]:
            req = Request(base, headers={"Authorization": header})
            try:
                urlopen(req, timeout=5)
            except urllib.error.HTTPError as e:
                assert e.code == 401, header
                assert e.headers["WWW-Authenticate"].startswith("Basic ")
            else:
                raise AssertionError(f"expected 401 for {header!r}")
    finally:
        server.shutdown()


def test_lists_jobs_with_string_ids_and_reasons():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1", title="Backend", job_url="https://ex/1")
    store.set_suitability(sid, "j-1", "SUITABLE", reason="matches")
    server = _start(store)
    try:
        status, body = _get(server, "/jobs?limit=10&offset=0")
        assert status == 200
        assert body["total"] == 1
        job = body["jobs"][0]
        assert isinstance(job["id"], str)
        assert job["title"] == "Backend"
        assert job["link"] == "https://ex/1"
        assert job["decision"] == "SUITABLE"
        assert job["decision_reason"] == "matches"
    finally:
        server.shutdown()


def test_missing_data_serializes_null():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")  # no title/link, unjudged
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["title"] is None
        assert job["link"] is None
        assert job["decision_reason"] is None
    finally:
        server.shutdown()


def test_jobs_include_fetched_at_location_date_and_remote():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(
        sid, "linkedin", "j-1",
        title="Backend", job_url="https://ex/1",
        location="Cairo, Egypt", date_posted="2026-12-01", is_remote=True,
    )
    store.set_suitability(sid, "j-1", "SUITABLE", reason="matches")
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["fetched_at"].endswith("Z")
        assert job["location"] == "Cairo, Egypt"
        assert job["date_posted"] == "2026-12-01"
        assert job["is_remote"] is True
    finally:
        server.shutdown()


def test_jobs_serialize_missing_new_fields_as_null():
    store = SqliteStore(":memory:")
    cid = store.upsert_criteria("go roles")
    sid = store.add_search(cid, SearchParameters(["linkedin"], "go", "Cairo"))
    store.mark_seen(sid, "linkedin", "j-1")  # no location/date/remote
    server = _start(store)
    try:
        _, body = _get(server, "/jobs")
        job = body["jobs"][0]
        assert job["location"] is None
        assert job["date_posted"] is None
        assert job["is_remote"] is None
    finally:
        server.shutdown()
