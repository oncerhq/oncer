"""Hypothesis drives workers taking, renewing and losing leases against a model."""

import asyncio
import shutil
import tempfile
from collections.abc import Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TypeVar

from fakes import FakeClock
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from oncer.core.errors import LeaseLostError, StatusConflictError
from oncer.core.models import ActionPatch, Mode, NewAction
from oncer.core.redact import redact
from oncer.core.status import Status
from oncer.store import SqliteStore

T = TypeVar("T")

ACTION_IDS = ["act_a", "act_b"]
WORKERS = ["w1", "w2", "w3"]
TTL = 10.0
START = datetime(2026, 12, 3, 10, 0, tzinfo=UTC)


@dataclass
class ModelLease:
    owner: str
    expires: float


class LeasedWorkers(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.directory = Path(tempfile.mkdtemp())
        self.clock = FakeClock()
        self.clock.current = START
        self.store = self.run(
            SqliteStore.open(self.directory / "oncer.db", clock=self.clock)
        )
        self.seconds = 0.0
        self.statuses = dict.fromkeys(ACTION_IDS, Status.PENDING)
        self.leases: dict[str, ModelLease] = {}
        for action_id in ACTION_IDS:
            new = NewAction(
                action_id=action_id,
                action_type="demo.create",
                connector="demo",
                business_keys=redact({"id": action_id}, ()),
                payload_hash="h",
                mode=Mode.ENFORCE,
            )
            self.run(self.store.get_or_create(new))

    def run(self, coroutine: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(coroutine)

    def live_holder(self, action_id: str) -> str | None:
        lease = self.leases.get(action_id)
        return lease.owner if lease and lease.expires > self.seconds else None

    @rule(seconds=st.sampled_from([1.0, 4.0, 9.0, 11.0]))
    def advance(self, seconds: float) -> None:
        self.seconds += seconds
        self.clock.current = START + timedelta(seconds=self.seconds)

    @rule(worker=st.sampled_from(WORKERS), action_id=st.sampled_from(ACTION_IDS))
    def acquire(self, worker: str, action_id: str) -> None:
        outcome = self.run(self.store.acquire_leases(action_id, (), worker, TTL))
        holder = self.live_holder(action_id)
        if holder is not None and holder != worker:
            assert outcome == "action_busy"
            return
        assert outcome == "acquired"
        if self.statuses[action_id] is Status.IN_FLIGHT:
            self.statuses[action_id] = Status.UNKNOWN
        self.leases[action_id] = ModelLease(worker, self.seconds + TTL)

    @rule(worker=st.sampled_from(WORKERS), action_id=st.sampled_from(ACTION_IDS))
    def renew(self, worker: str, action_id: str) -> None:
        renewed = self.run(self.store.renew_leases(action_id, (), worker, TTL))
        lease = self.leases.get(action_id)
        assert renewed == (lease is not None and lease.owner == worker)
        if renewed:
            self.leases[action_id] = ModelLease(worker, self.seconds + TTL)

    @rule(worker=st.sampled_from(WORKERS), action_id=st.sampled_from(ACTION_IDS))
    def release(self, worker: str, action_id: str) -> None:
        self.run(self.store.release_leases(action_id, (), worker))
        lease = self.leases.get(action_id)
        if lease is not None and lease.owner == worker:
            del self.leases[action_id]

    @rule(
        worker=st.sampled_from(WORKERS),
        action_id=st.sampled_from(ACTION_IDS),
        step=st.sampled_from(
            [
                ({Status.PENDING, Status.FAILED}, Status.IN_FLIGHT),
                ({Status.IN_FLIGHT}, Status.COMMITTED),
                ({Status.IN_FLIGHT}, Status.FAILED),
                ({Status.IN_FLIGHT}, Status.UNKNOWN),
                ({Status.UNKNOWN}, Status.FAILED),
            ]
        ),
    )
    def fenced_write(
        self, worker: str, action_id: str, step: tuple[set[Status], Status]
    ) -> None:
        from_, to = step
        lease = self.leases.get(action_id)
        try:
            self.run(
                self.store.transition(action_id, from_, to, ActionPatch(), owner=worker)
            )
        except LeaseLostError:
            assert lease is None or lease.owner != worker
            return
        except StatusConflictError:
            assert lease is not None and lease.owner == worker
            assert self.statuses[action_id] not in from_
            return
        assert lease is not None and lease.owner == worker
        assert self.statuses[action_id] in from_
        self.statuses[action_id] = to

    @rule()
    def recover(self) -> None:
        recovered = self.run(self.store.recover_expired())
        expected = [
            action_id
            for action_id in ACTION_IDS
            if self.statuses[action_id] is Status.IN_FLIGHT
            and self.live_holder(action_id) is None
        ]
        assert recovered == expected
        for action_id in expected:
            self.statuses[action_id] = Status.UNKNOWN
        self.leases = {
            key: lease
            for key, lease in self.leases.items()
            if lease.expires > self.seconds
        }
        for action_id in ACTION_IDS:
            if self.statuses[action_id] is Status.IN_FLIGHT:
                assert self.live_holder(action_id) is not None

    @invariant()
    def store_matches_model(self) -> None:
        for action_id in ACTION_IDS:
            assert (
                self.run(self.store.get(action_id)).status is self.statuses[action_id]
            )

    def teardown(self) -> None:
        self.run(self.store.close())
        self.loop.close()
        shutil.rmtree(self.directory)


LeasedWorkers.TestCase.settings = settings(max_examples=60, stateful_step_count=30)
test_leased_workers = LeasedWorkers.TestCase
