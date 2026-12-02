"""Hypothesis drives random transitions against a real SQLite store and a model."""

import asyncio
import shutil
import tempfile
from collections.abc import Coroutine
from pathlib import Path
from typing import TypeVar

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule

from oncer.core.errors import IllegalTransitionError, StatusConflictError
from oncer.core.models import ActionPatch, EventType, ListFilter, Mode, NewAction
from oncer.core.redact import redact
from oncer.core.status import ALLOWED_EDGES, Status
from oncer.store import SqliteStore

T = TypeVar("T")

ACTION_IDS = ["act_a", "act_b", "act_c"]


class LedgerTransitions(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.directory = Path(tempfile.mkdtemp())
        self.store = self.run(SqliteStore.open(self.directory / "oncer.db"))
        self.statuses: dict[str, Status] = {}
        self.attempts: dict[str, int] = {}
        self.status_changes: dict[str, int] = {}

    def run(self, coroutine: Coroutine[object, object, T]) -> T:
        return self.loop.run_until_complete(coroutine)

    @rule(action_id=st.sampled_from(ACTION_IDS))
    def create(self, action_id: str) -> None:
        new = NewAction(
            action_id=action_id,
            action_type="demo.create",
            connector="demo",
            business_keys=redact({"id": action_id}, ()),
            payload_hash="h",
            mode=Mode.ENFORCE,
        )
        self.run(self.store.get_or_create(new))
        self.statuses.setdefault(action_id, Status.PENDING)
        self.attempts.setdefault(action_id, 0)
        self.status_changes.setdefault(action_id, 0)

    @precondition(lambda self: bool(self.statuses))
    @rule(
        data=st.data(),
        from_=st.sets(st.sampled_from(list(Status)), min_size=1),
        to=st.sampled_from(list(Status)),
        increment=st.booleans(),
    )
    def transition(
        self, data: st.DataObject, from_: set[Status], to: Status, increment: bool
    ) -> None:
        action_id = data.draw(st.sampled_from(sorted(self.statuses)))
        current = self.statuses[action_id]
        patch = ActionPatch(increment_attempts=increment)
        try:
            self.run(self.store.transition(action_id, from_, to, patch))
        except StatusConflictError:
            assert current not in from_
            return
        except IllegalTransitionError:
            assert current in from_
            assert (current, to) not in ALLOWED_EDGES
            return
        assert current in from_
        assert (current, to) in ALLOWED_EDGES
        self.statuses[action_id] = to
        self.attempts[action_id] += int(increment)
        self.status_changes[action_id] += 1

    @invariant()
    def store_matches_model(self) -> None:
        rows = self.run(self.store.list(ListFilter()))
        assert {row.action_id: row.status for row in rows} == self.statuses
        assert {row.action_id: row.attempts for row in rows} == self.attempts

    @invariant()
    def one_status_event_per_successful_transition(self) -> None:
        for action_id, expected in self.status_changes.items():
            events = self.run(self.store.events(action_id))
            changes = [e for e in events if e.type is EventType.STATUS_CHANGED]
            assert len(changes) == expected
            assert events[0].type is EventType.INTENT_RECORDED

    def teardown(self) -> None:
        self.run(self.store.close())
        self.loop.close()
        shutil.rmtree(self.directory)


LedgerTransitions.TestCase.settings = settings(
    max_examples=40, stateful_step_count=25, deadline=None
)
TestLedgerTransitions = LedgerTransitions.TestCase
