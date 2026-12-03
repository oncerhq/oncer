"""The demo CRM itself: its pages, API and faults, used over real HTTP."""

import asyncio
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from apps.demo_crm import Faults, Settings
from apps.demo_crm import __main__ as entry_point
from apps.demo_crm.faults import FaultState

CARLOS = {"name": "Carlos", "email": "carlos@example.com"}


@pytest.fixture
async def http(crm: str) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=crm, timeout=0.5) as client:
        yield client


@pytest.fixture
async def ui(crm: str) -> AsyncIterator[httpx.AsyncClient]:
    """A logged-in browser stand-in: forms and cookies over plain HTTP."""
    async with httpx.AsyncClient(base_url=crm, timeout=0.5) as client:
        await client.post("/login", data={"username": "demo", "password": "demo"})
        yield client


async def set_faults(http: httpx.AsyncClient, **faults: object) -> None:
    response = await http.post("/_admin/faults", json=faults)
    response.raise_for_status()


async def stored(http: httpx.AsyncClient, email: str = CARLOS["email"]) -> int:
    response = await http.get("/api/opportunities", params={"email": email})
    return len(response.json())


async def test_api_creates_and_finds_opportunities(http: httpx.AsyncClient) -> None:
    created = await http.post("/api/opportunities", json=CARLOS)
    assert created.status_code == 201
    found = await http.get("/api/opportunities", params={"email": CARLOS["email"]})
    assert found.json() == [{"id": created.json()["id"], **CARLOS}]


async def test_api_accepts_duplicates_unless_told_not_to(
    http: httpx.AsyncClient,
) -> None:
    for _ in range(2):
        assert (await http.post("/api/opportunities", json=CARLOS)).status_code == 201
    assert await stored(http) == 2

    await set_faults(http, reject_duplicates=True)
    assert (await http.post("/api/opportunities", json=CARLOS)).status_code == 409
    assert await stored(http) == 2


@pytest.mark.parametrize(
    "body", [{"name": "", "email": "a@b.c"}, {"name": "A", "email": "nope"}]
)
async def test_api_rejects_invalid_opportunities(
    http: httpx.AsyncClient, body: dict[str, str]
) -> None:
    assert (await http.post("/api/opportunities", json=body)).status_code == 422


@pytest.mark.parametrize(
    ("faults", "saved"),
    [
        ({"drop_response": True}, 1),
        ({"slow_save": 2}, 1),
        ({"drop_before_save": True}, 0),
    ],
)
async def test_lost_responses_time_out_with_or_without_a_save(
    http: httpx.AsyncClient, faults: dict[str, object], saved: int
) -> None:
    await set_faults(http, **faults)
    with pytest.raises(httpx.ReadTimeout):
        await http.post("/api/opportunities", json=CARLOS)
    assert await stored(http) == saved


async def test_error_after_commit_saves_and_answers_500(
    http: httpx.AsyncClient,
) -> None:
    await set_faults(http, error_after_commit=True)
    assert (await http.post("/api/opportunities", json=CARLOS)).status_code == 500
    assert await stored(http) == 1


async def test_a_fault_in_the_query_applies_to_that_request_only(
    http: httpx.AsyncClient,
) -> None:
    failed = await http.post(
        "/api/opportunities", params={"error_after_commit": "true"}, json=CARLOS
    )
    assert failed.status_code == 500
    assert (await http.post("/api/opportunities", json=CARLOS)).status_code == 201


async def test_times_limits_save_faults_to_the_next_saves(
    http: httpx.AsyncClient,
) -> None:
    await set_faults(
        http,
        error_after_commit=True,
        times=2,
        visibility_delay=0,
        reject_duplicates=False,
    )
    codes = [
        (await http.post("/api/opportunities", json=CARLOS)).status_code
        for _ in range(3)
    ]
    assert codes == [500, 500, 201]
    assert (await http.get("/_admin/faults")).json() == Faults().model_dump()


async def test_new_records_become_visible_after_the_delay(
    http: httpx.AsyncClient,
) -> None:
    await set_faults(http, visibility_delay=0.4)
    await http.post("/api/opportunities", json=CARLOS)
    assert await stored(http) == 0
    await asyncio.sleep(0.5)
    assert await stored(http) == 1


async def test_reset_clears_records_and_faults(http: httpx.AsyncClient) -> None:
    await http.post("/api/opportunities", json=CARLOS)
    await set_faults(http, drop_response=True)
    assert (await http.post("/_admin/reset")).json() == {"reset": True}
    assert await stored(http) == 0
    assert (await http.get("/_admin/faults")).json() == Faults().model_dump()


async def test_pages_need_a_login(http: httpx.AsyncClient) -> None:
    for path in ("/opportunities", "/opportunities/new"):
        response = await http.get(path)
        assert response.status_code == 303
        assert response.headers["location"] == f"/login?next={path}"
    refused = await http.post("/opportunities/new", data=CARLOS)
    assert refused.status_code == 303
    assert (await http.get("/login")).status_code == 200


async def test_wrong_password_is_refused(http: httpx.AsyncClient) -> None:
    response = await http.post("/login", data={"username": "demo", "password": "x"})
    assert response.status_code == 401
    assert 'class="form-error"' in response.text


@pytest.mark.parametrize(
    ("next_path", "target"),
    [("/opportunities/new", "/opportunities/new"), ("//evil.example", "/")],
)
async def test_login_only_redirects_within_the_crm(
    http: httpx.AsyncClient, next_path: str, target: str
) -> None:
    response = await http.post(
        "/login", data={"username": "demo", "password": "demo", "next": next_path}
    )
    assert response.headers["location"] == target


async def test_form_save_shows_the_saved_id(ui: httpx.AsyncClient) -> None:
    form = await ui.get("/opportunities/new", params={"slow_save": "0"})
    assert 'action="/opportunities/new?slow_save=0"' in form.text
    saved = await ui.post("/opportunities/new", data=CARLOS)
    assert saved.status_code == 200
    assert '<span id="saved-id">1</span>' in saved.text
    search = await ui.get("/opportunities", params={"email": CARLOS["email"]})
    assert '<tr class="result" data-id="1">' in search.text
    assert 'class="result"' not in (await ui.get("/opportunities")).text


async def test_form_errors_and_faults(ui: httpx.AsyncClient) -> None:
    invalid = await ui.post("/opportunities/new", data={"name": "A", "email": "x"})
    assert invalid.status_code == 422
    assert 'class="form-error"' in invalid.text

    await set_faults(ui, reject_duplicates=True)
    await ui.post("/opportunities/new", data=CARLOS)
    duplicate = await ui.post("/opportunities/new", data=CARLOS)
    assert duplicate.status_code == 409
    assert "already exists" in duplicate.text

    await set_faults(ui)
    failed = await ui.post(
        "/opportunities/new", params={"error_after_commit": "true"}, data=CARLOS
    )
    assert failed.status_code == 500
    with pytest.raises(httpx.ReadTimeout):
        await ui.post("/opportunities/new", params={"drop_response": "1"}, data=CARLOS)


def test_faults_from_env_text() -> None:
    faults = Faults.from_text("slow_save=2&drop_response=true&unknown=1")
    assert (faults.slow_save, faults.drop_response) == (2.0, True)
    assert Faults.from_text("") == Faults()


def test_settings_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_CRM_DB", "/tmp/x.db")
    monkeypatch.setenv("DEMO_CRM_USER", "ana")
    monkeypatch.setenv("DEMO_CRM_PASSWORD", "pw")
    monkeypatch.setenv("DEMO_CRM_FAULTS", "visibility_delay=3")
    settings = Settings.from_env()
    assert settings == Settings(
        db_path=Path("/tmp/x.db"),
        username="ana",
        password="pw",
        faults=Faults(visibility_delay=3),
    )


def test_fault_state_counts_down_and_keeps_other_settings() -> None:
    state = FaultState(Faults(drop_response=True, visibility_delay=1, times=1))
    assert state.take_for_save().drop_response
    assert state.current() == Faults(visibility_delay=1)
    # Without save faults, `times` isn't consumed.
    state.set(Faults(visibility_delay=1, times=2))
    state.take_for_save()
    assert state.current().times == 2


def test_entry_point_serves_on_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    served: dict[str, object] = {}

    def fake_run(app: object, host: str, port: int) -> None:
        served.update(host=host, port=port)

    monkeypatch.setattr("uvicorn.run", fake_run)
    monkeypatch.setenv("DEMO_CRM_PORT", "8123")
    monkeypatch.setenv("DEMO_CRM_DB", str(Path(time.strftime("/tmp/crm-%s.db"))))
    entry_point.main()
    assert served == {"host": "127.0.0.1", "port": 8123}
