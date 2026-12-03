from datetime import UTC, datetime

import pytest

from oncer.core.payload import Call
from oncer.core.spec import ActionSpec

MOMENT = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)


def make(**options: object) -> ActionSpec:
    return ActionSpec(
        action_type="crm.x",
        connector="crm",
        keys=lambda: {"a": 1},
        **options,  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    "options",
    [
        {"visibility_delay": -1},
        {"auto_retry_after_not_found": -1},
        {"reversibility": "maybe"},
        {"lease_ttl": 0},
        {"lease_wait": -1},
    ],
)
def test_rejects_invalid_options(options: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        make(**options)


def test_rejects_empty_type() -> None:
    with pytest.raises(ValueError):
        ActionSpec(action_type="", connector="crm", keys=lambda: {})


def test_buckets() -> None:
    assert make().bucket_at(MOMENT) is None
    assert make(time_bucket="hour").bucket_at(MOMENT) == "2026-12-02T10"
    assert (
        make(time_bucket=lambda m: f"w{m.isocalendar().week}").bucket_at(MOMENT)
        == "w49"
    )


@pytest.mark.parametrize("bad", ["", "  ", 7])
def test_bucket_function_must_return_text(bad: object) -> None:
    with pytest.raises(ValueError):
        make(time_bucket=lambda m: bad).bucket_at(MOMENT)


async def test_async_keys_function_is_awaited() -> None:
    async def keys(email: str) -> dict[str, str]:
        return {"email": email}

    spec = ActionSpec(action_type="crm.x", connector="crm", keys=keys)
    assert await spec.business_keys(Call(("a@b.c",), {}, {})) == {"email": "a@b.c"}


async def test_running_a_missing_probe_raises() -> None:
    with pytest.raises(ValueError):
        await make().run_probe(Call((), {}, {}), None)  # type: ignore[arg-type]
