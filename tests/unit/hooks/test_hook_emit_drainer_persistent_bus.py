# SPDX-FileCopyrightText: 2025 OmniNode.ai Inc.
# SPDX-License-Identifier: MIT

"""The hook-emit drainer reuses one Kafka bus for the life of the process (OMN-19518).

The defect, measured in the drainer log for 2026-09-25 00:00Z to 01:00Z: 1,274
events published, 1,292 bus starts and 2,584 SCRAM authentications -- a new
producer and two logins for every event. The drainer handed each record to
``HandlerEventEmitEffect.handle()`` with no publish adapter, so the handler
built a fresh ``KafkaEventPublisher`` per call, and that publisher starts and
closes an ``EventBusKafka`` per record.

What each test pins
-------------------
* AC1 -- N records through the real drainer emitter and the real emit handler
  start the bus once. The only fake is ``EventBusKafka`` itself, patched at the
  symbol the publisher imports, so the test exercises the drainer's actual
  wiring rather than a stand-in for it.
* AC2 -- a failure on a reused bus is retried once on a fresh bus; a failure on
  a fresh bus is reported and the next publish starts a new one; a cancelled
  publish (the handler's timeout) discards the bus; shutdown closes it.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, ClassVar

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).parent.parent.parent.parent
_LIB_DIR = _REPO_ROOT / "plugins" / "onex" / "hooks" / "lib"
if str(_LIB_DIR) not in sys.path:
    sys.path.insert(0, str(_LIB_DIR))

import hook_emit_drainer as drainer  # noqa: E402
import hook_emit_journal as journal  # noqa: E402

event_bus_kafka = pytest.importorskip("omnibase_infra.event_bus.event_bus_kafka")
pytest.importorskip(
    "omnimarket.nodes.node_event_emit_effect.handlers.handler_event_emit_effect"
)


class FakeBus:
    """Stands in for ``EventBusKafka``: counts lifecycle calls, fails on demand."""

    starts: ClassVar[int] = 0
    closes: ClassVar[int] = 0
    publishes: ClassVar[list[str]] = []
    # Each entry is consumed by one publish call: None succeeds, an exception
    # instance is raised. An empty plan means every publish succeeds.
    plan: ClassVar[list[BaseException | None]] = []

    def __init__(self, config: Any = None) -> None:
        self.config = config
        self.started = False

    @classmethod
    def reset(cls) -> None:
        cls.starts = 0
        cls.closes = 0
        cls.publishes = []
        cls.plan = []

    async def start(self) -> None:
        FakeBus.starts += 1
        self.started = True

    async def publish(self, *, topic: str, **_: Any) -> None:
        assert self.started, "publish on a bus that was never started"
        if FakeBus.plan:
            outcome = FakeBus.plan.pop(0)
            if outcome is not None:
                raise outcome
        FakeBus.publishes.append(topic)

    async def close(self) -> None:
        FakeBus.closes += 1
        self.started = False


@pytest.fixture
def fake_bus(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type[FakeBus]:
    FakeBus.reset()
    monkeypatch.setattr(event_bus_kafka, "EventBusKafka", FakeBus)
    monkeypatch.setenv("KAFKA_BOOTSTRAP_SERVERS", "fake-broker:9092")
    monkeypatch.setenv("ONEX_EMIT_EFFECT_SPOOL_DIR", str(tmp_path / "spool"))
    monkeypatch.delenv("ONEX_EMIT_EFFECT_SPOOL_ONLY", raising=False)
    return FakeBus


def _record(i: int) -> journal.JournalRecord:
    return journal.JournalRecord(
        event_id=f"record-{i}",
        event_type="tool.executed",
        payload={
            "session_id": "9787a4a3-ec49-4819-8bdc-5044efb94550",
            "tool_name": "Bash",
            "duration_ms": i,
            "interrupted": False,
            "hook_source": "post_tool_use",
            "working_directory": "workspace",
        },
        correlation_id="9787a4a3-ec49-4819-8bdc-5044efb94550",
        queued_at=journal.datetime.now(journal.UTC),
    )


def test_many_records_start_the_bus_once(fake_bus: type[FakeBus]) -> None:
    emitter = drainer._Emitter()
    try:
        results = [emitter.publish(_record(i)) for i in range(5)]
        assert results == [True] * 5
        assert fake_bus.publishes, "nothing reached the bus"
        assert fake_bus.starts == 1, (
            f"{fake_bus.starts} bus starts for 5 records: a producer and a SCRAM "
            "login per event is the defect"
        )
        assert fake_bus.closes == 0, "the bus must outlive each record"
    finally:
        emitter.close()


def test_a_failure_on_a_reused_bus_is_retried_once_on_a_fresh_bus(
    fake_bus: type[FakeBus],
) -> None:
    emitter = drainer._Emitter()
    try:
        assert emitter.publish(_record(0)) is True
        fake_bus.plan = [ConnectionError("broker dropped the idle connection")]
        assert emitter.publish(_record(1)) is True, (
            "a stale reused connection must not cost the record a 30s backoff"
        )
        assert fake_bus.starts == 2
    finally:
        emitter.close()


def test_a_failure_on_a_fresh_bus_is_reported_and_the_next_publish_rebuilds(
    fake_bus: type[FakeBus],
) -> None:
    emitter = drainer._Emitter()
    try:
        fake_bus.plan = [ConnectionError("broker unreachable")]
        assert emitter.publish(_record(0)) is None, "a real failure must surface"
        starts_after_failure = fake_bus.starts
        assert emitter.publish(_record(1)) is True
        assert fake_bus.starts == starts_after_failure + 1, (
            "a bus that failed must be discarded, never reused"
        )
    finally:
        emitter.close()


def test_shutdown_closes_the_bus(fake_bus: type[FakeBus]) -> None:
    emitter = drainer._Emitter()
    assert emitter.publish(_record(0)) is True
    emitter.close()
    assert fake_bus.closes == fake_bus.starts == 1


def test_spool_only_opt_out_still_publishes_nothing(
    fake_bus: type[FakeBus], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The handler's declared opt-out keeps working when the drainer injects a bus."""
    monkeypatch.setenv("ONEX_EMIT_EFFECT_SPOOL_ONLY", "1")
    emitter = drainer._Emitter()
    try:
        assert emitter.publish(_record(0)) is None
        assert fake_bus.starts == 0
    finally:
        emitter.close()


def _too_large() -> BaseException:
    """The transport's shape: its own wrapper raised from aiokafka's error."""
    from aiokafka.errors import MessageSizeTooLargeError

    try:
        raise MessageSizeTooLargeError("the message is 1580199 bytes")
    except MessageSizeTooLargeError as cause:
        wrapper = RuntimeError("payload exceeds the configured max_request_size")
        wrapper.__cause__ = cause
        return wrapper


def test_an_oversized_payload_keeps_the_bus_and_is_not_retried(
    fake_bus: type[FakeBus],
) -> None:
    """OMN-19513: a size refusal says nothing about the connection.

    On 2026-10-16 one 1.58 MB hook event sat in the emit handler's spool and was
    retried behind every record the drainer published. Each retry discarded the
    reused bus and retried on a fresh one, so every published record paid two
    producer starts and four SCRAM logins, publishing slowed from about 6 to
    about 1 event per second and the journal grew past 64,000 records.
    """
    emitter = drainer._Emitter()
    try:
        assert emitter.publish(_record(0)) is True
        fake_bus.plan = [_too_large()]
        assert emitter.publish(_record(1)) is drainer.BROKER_REFUSED, "unsent"
        assert fake_bus.starts == 1, (
            f"{fake_bus.starts} bus starts: a deterministic size refusal must "
            "not discard the bus or be retried on a fresh one"
        )
        assert emitter.publish(_record(2)) is True
        assert fake_bus.starts == 1, "the healthy bus must be reused afterwards"
        assert fake_bus.closes == 0
    finally:
        emitter.close()


def test_an_oversized_payload_on_a_fresh_bus_keeps_the_bus() -> None:
    import hook_emit_bus
    from aiokafka.errors import MessageSizeTooLargeError

    FakeBus.reset()

    async def scenario() -> None:
        proxy = hook_emit_bus.PersistentBus(FakeBus)
        await proxy.start()
        FakeBus.plan = [MessageSizeTooLargeError("too large")]
        with pytest.raises(MessageSizeTooLargeError):
            await proxy.publish(topic="t", key=None)
        await proxy.start()
        await proxy.publish(topic="t", key=None)
        await proxy.shutdown()

    asyncio.run(scenario())
    assert FakeBus.starts == 1
    assert FakeBus.closes == 1, "only the shutdown closes the bus"
    assert FakeBus.publishes == ["t"]


def test_a_cancelled_publish_discards_the_bus() -> None:
    """The handler's timeout cancels the publish; the bus it was on is suspect."""
    import hook_emit_bus

    class HangingBus(FakeBus):
        async def publish(self, *, topic: str, **_: Any) -> None:
            await asyncio.sleep(60)

    FakeBus.reset()
    buses: list[FakeBus] = []

    def factory() -> FakeBus:
        bus = HangingBus() if not buses else FakeBus()
        buses.append(bus)
        return bus

    async def scenario() -> None:
        proxy = hook_emit_bus.PersistentBus(factory)
        await proxy.start()
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(proxy.publish(topic="t", key=None), timeout=0.05)
        for _ in range(3):  # let the scheduled close of the discarded bus run
            await asyncio.sleep(0)
        await proxy.start()
        await proxy.publish(topic="t", key=None)
        await proxy.shutdown()

    asyncio.run(scenario())
    assert len(buses) == 2, "the cancelled bus was reused"
    assert FakeBus.starts == 2
    assert FakeBus.closes == 2, "the discarded bus and the live one are both closed"
    assert FakeBus.publishes == ["t"]


# OMN-27707: a publish timeout is transient, a broker refusal is not.


class _ScriptedHandler:
    """Handler stub: ``TimeoutError`` or a refusal for one class, success otherwise."""

    def __init__(self, *, fail_type: str, fail_with: str) -> None:
        self.fail_type = fail_type
        self.fail_with = fail_with
        self.published: list[str] = []

    def handle(self, request: Any) -> Any:
        if request.event_type == self.fail_type:
            if self.fail_with == "timeout":
                raise TimeoutError("publish timed out")
            raise ConnectionError("broker refused")
        self.published.append(request.event_type)

        class _Result:
            published = True

        return _Result()


def _scripted_emitter(handler: _ScriptedHandler) -> drainer._Emitter:
    emitter = drainer._Emitter()
    emitter._handler = handler

    class _Request:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    emitter._request_cls = _Request
    return emitter


def _seed_two_classes(jdir: Path) -> None:
    journal.append(jdir, event_type="hook.event", payload={"i": 0}, correlation_id=None)
    journal.append(
        jdir, event_type="tool.executed", payload={"i": 1}, correlation_id=None
    )


def test_a_publish_timeout_at_the_head_is_transient_never_a_refusal(
    tmp_path: Path,
) -> None:
    jdir = tmp_path / "journal"
    jdir.mkdir()
    _seed_two_classes(jdir)
    head = journal.list_pending(jdir)[0]
    emitter = _scripted_emitter(
        _ScriptedHandler(fail_type="hook.event", fail_with="timeout")
    )
    counts = {head.path.name: drainer.DEFAULT_QUARANTINE_AFTER_FAILURES - 1}
    refused: dict[str, str] = {}
    published, failed, dead = drainer.drain_once(
        jdir, emitter, failure_counts=counts, refused_event_types=refused
    )
    assert (published, dead) == (0, 0)
    assert failed == 2
    assert head.path.exists(), "the head must stay in the journal"
    assert not (jdir / "quarantine").exists() or not list(
        (jdir / "quarantine").iterdir()
    )
    assert refused == {}, "a timeout must not mark the class refused"
    assert counts == {head.path.name: drainer.DEFAULT_QUARANTINE_AFTER_FAILURES - 1}
    # Once the broker answers, the head and the later class both publish.
    emitter._handler.fail_type = "none"
    assert drainer.drain_once(jdir, emitter, failure_counts=counts)[0] == 2


def test_a_typed_broker_refusal_at_the_head_is_still_quarantined_and_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    jdir = tmp_path / "journal"
    jdir.mkdir()
    _seed_two_classes(jdir)
    pending = journal.list_pending(jdir)
    head, later = pending[0], pending[1]
    emitter = _scripted_emitter(
        _ScriptedHandler(fail_type="hook.event", fail_with="refused")
    )
    monkeypatch.setattr(
        drainer, "_broker_answers_behind_the_head", lambda *a, **k: later
    )
    counts = {head.path.name: drainer.DEFAULT_QUARANTINE_AFTER_FAILURES - 1}
    refused: dict[str, str] = {}
    _, _, dead = drainer.drain_once(
        jdir, emitter, failure_counts=counts, refused_event_types=refused
    )
    assert dead == 1
    assert not head.path.exists()
    assert list((jdir / "quarantine").iterdir()), "the head must be quarantined"
    assert "hook.event" in refused


def test_real_handler_timeout_at_the_head_is_never_counted_or_refused(
    fake_bus: type[FakeBus], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real handler swallows a bus ``TimeoutError`` into ``published=False``."""

    async def publish(self: FakeBus, *, topic: str, **_: Any) -> None:
        if "hook-event" in topic:
            raise TimeoutError("publish timed out")
        FakeBus.publishes.append(topic)

    monkeypatch.setattr(fake_bus, "publish", publish)
    jdir = tmp_path / "journal"
    jdir.mkdir()
    for i, event_type in enumerate(("hook.event", "tool.executed")):
        journal.append(
            jdir,
            event_type=event_type,
            payload=_record(i).payload,
            correlation_id=_record(i).correlation_id,
        )
    head = journal.list_pending(jdir)[0]
    counts = {head.path.name: drainer.DEFAULT_QUARANTINE_AFTER_FAILURES - 1}
    refused: dict[str, str] = {}
    emitter = drainer._Emitter()
    try:
        outcome = drainer.drain_once(
            jdir, emitter, failure_counts=counts, refused_event_types=refused
        )
    finally:
        emitter.close()

    assert outcome == (0, 2, 0), f"{outcome=} refused={list(refused)}"
    assert head.path.exists(), "the head must stay in the journal"
    assert not (jdir / "quarantine").exists()
    assert refused == {}
    assert counts == {head.path.name: drainer.DEFAULT_QUARANTINE_AFTER_FAILURES - 1}
