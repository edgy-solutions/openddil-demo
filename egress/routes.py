"""routes.py — the egress route table (ADR-0043).

One gate serves one destination (see gate.py's module docstring on why); a
deployment with several destinations now needs several gates sharing one
consumer, and this module is where that table and its fan-out loop live.

ENV FALLBACK, ON PURPOSE
When `OPENDDIL_EGRESS_ROUTES_PATH` is unset there is exactly one route, built
from the same env vars main.py has always read (`SOURCE_TOPIC`, `SINK_TOPIC`,
`DESTINATION`, `GROUP`), with name `None` and kind `None`. Today's single-
destination deployment is then unchanged: same group id, same subscription,
same decision JSON — this table is additive, not a migration every chart has
to make on the same day.

PER-ROUTE GROUP IS RESERVED, NOT SUPPORTED
Separate consumer groups per route would mean separate offsets, separate
rebalances and a subscription that is no longer "one consumer, one commit
per message" — a bigger design than this pass needs. A route file that asks
for one is refused at load, naming the entry, rather than silently ignored.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Callable, Iterable, Mapping

from openddil_labels import lk1

import delivery
import eligibility
from gate import Decision, EgressGate, REASON_UNDECODABLE, new_decision_id

log = logging.getLogger("egress.routes")

# The same env vars main.py has always read for the single-destination
# deployment. Centralised here so the env-fallback route and any future
# caller agree on one definition rather than two that can drift apart.
SOURCE_TOPIC = os.getenv("OPENDDIL_EGRESS_SOURCE_TOPIC", "asset-logistics-status")
SINK_TOPIC = os.getenv("OPENDDIL_EGRESS_SINK_TOPIC", "egress-c2-status")
DESTINATION = os.getenv("OPENDDIL_EGRESS_DESTINATION", "system:c2-stand-in-atl")
GROUP = os.getenv("OPENDDIL_EGRESS_GROUP", "egress-gate-c2")


class RouteError(ValueError):
    """The route table failed to load. The message names the entry."""


@dataclass(frozen=True)
class Route:
    """One row of the table: a source topic, a destination, a sink topic.

    `group` is carried only so a file that sets it can be refused by name —
    see the module docstring. It is always `None` on a `Route` that made it
    past `load_routes`.
    """

    name: str | None
    source_topic: str
    destination: str
    sink_topic: str
    kind: str | None = None
    group: str | None = None
    # One-way routes (ADR-0061 Decision 5; spec piece 1). Read only when
    # `one_way` is true. `declared_label_key` is the lk1 key compiled from
    # `declared_label` at load.
    one_way: bool = False
    handoff_topic: str | None = None
    manifest_every_records: int | None = None
    manifest_every_s: int | None = None
    declared_label: Mapping | None = None
    declared_label_key: str | None = None
    declared_by: str | None = None


def _entry_label(entry: object, index: int) -> str:
    if isinstance(entry, Mapping) and entry.get("name") is not None:
        return repr(entry["name"])
    return f"entry #{index}"


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _one_way_fields(
    label: str, entry: Mapping, kind: object, kind_schemas: Mapping[str, Mapping] | None,
) -> dict:
    """Checks 1b, 1d and 1f for one one-way entry. Returns the Route fields."""
    problems: list[str] = []
    if not isinstance(kind, str) or not kind:
        problems.append("kind")
    handoff = entry.get("handoff_topic")
    if not isinstance(handoff, str) or not handoff:
        problems.append("handoff_topic")
    manifest = entry.get("manifest")
    every_records = every_s = None
    if isinstance(manifest, Mapping):
        every_records, every_s = manifest.get("every_records"), manifest.get("every_s")
    if not (_is_int(every_records) and 1 <= every_records <= 1000
            and _is_int(every_s) and 1 <= every_s <= 3600):
        problems.append("manifest")
    declared_label = entry.get("declared_label")
    if not isinstance(declared_label, Mapping):
        problems.append("declared_label")
    declared_by = entry.get("declared_by")
    if not isinstance(declared_by, str) or not declared_by.strip():
        problems.append("declared_by")
    if problems:
        raise RouteError(f"{label}: one_way route has missing or malformed field(s) {problems}")

    if kind_schemas is None:
        raise RouteError(
            f"{label}: a one-way route cannot be loaded without the kind schemas")
    eligible, reasons = eligibility.kind_eligibility(kind_schemas.get(kind))
    if not eligible:
        raise RouteError(f"{label}: kind {kind!r} is not eligible for a one-way route: {reasons}")

    label_key = None
    try:
        body = declared_label
        nation = body["dims"]["nation"]
        compiled = lk1.compile_lk1(body["policy"], nation["author"], nation["release"])
        if compiled is not None and lk1.verify(compiled[0], dict(body)):
            label_key = compiled[0]
    except Exception:  # noqa: BLE001 -- any shape that does not compile is refused below
        label_key = None
    if label_key is None:
        raise RouteError(f"{label}: declared_label does not compile as an lk1 label body")

    return dict(
        one_way=True, handoff_topic=handoff,
        manifest_every_records=every_records, manifest_every_s=every_s,
        declared_label=declared_label, declared_label_key=label_key,
        declared_by=declared_by,
    )


def _check_cross_route(routes: list[Route], labels: list[str]) -> None:
    """Checks 1c and 1e, once every entry has loaded."""
    # 1c: a one-way route's handoff_topic is its own, and no one else's.
    for i, route in enumerate(routes):
        if not route.one_way:
            continue
        for j, other in enumerate(routes):
            clash = route.handoff_topic == other.sink_topic or (
                j != i and route.handoff_topic == other.handoff_topic)
            if clash:
                where = "its own" if j == i else f"{labels[j]}'s"
                raise RouteError(
                    f"{labels[i]}: handoff_topic {route.handoff_topic!r} is reused "
                    f"({where} sink_topic or handoff_topic, {labels[j]})")
    # 1e: one destination is one-way on every route or on none.
    by_destination: dict[str, list[int]] = {}
    for i, route in enumerate(routes):
        by_destination.setdefault(route.destination, []).append(i)
    for destination, idx in by_destination.items():
        if len({routes[i].one_way for i in idx}) > 1:
            names = ", ".join(labels[i] for i in idx)
            raise RouteError(
                f"destination {destination!r} is one-way on some routes and not on "
                f"others; refused: {names}")


def load_routes(
    path: str | os.PathLike | None,
    known_kinds: Iterable[str] = (),
    kind_schemas: Mapping[str, Mapping] | None = None,
) -> list[Route]:
    """Load the route table.

    `path` is `OPENDDIL_EGRESS_ROUTES_PATH`'s value (or `None`/empty when
    unset, in which case the single env-derived route is returned — see the
    module docstring). `known_kinds` is the set of kind names `kinds.py` has
    actually loaded; a route naming any other kind fails to load, naming the
    entry. `kind_schemas` maps kind -> raw schema; a one-way route needs it for
    its eligibility check (1d).
    """
    if not path:
        return [Route(
            name=None, source_topic=SOURCE_TOPIC, destination=DESTINATION,
            sink_topic=SINK_TOPIC, kind=None, group=None,
        )]

    known = set(known_kinds)
    raw = json.loads(Path(path).read_text())
    if not isinstance(raw, list):
        raise RouteError(f"{path}: routes file must be a JSON list of route entries")

    routes: list[Route] = []
    labels: list[str] = []
    seen_names: set[object] = set()
    for index, entry in enumerate(raw):
        label = _entry_label(entry, index)
        if not isinstance(entry, Mapping):
            raise RouteError(f"{label}: route entry must be a JSON object")

        name = entry.get("name")
        if name in seen_names:
            raise RouteError(f"{label}: duplicate route name")
        seen_names.add(name)

        if entry.get("group") is not None:
            raise RouteError(f"{label}: per-route group is not supported in this pass")

        kind = entry.get("kind")
        if kind is not None and kind not in known:
            raise RouteError(f"{label}: unknown kind {kind!r}")

        missing = [f for f in ("source_topic", "destination", "sink_topic") if f not in entry]
        if missing:
            raise RouteError(f"{label}: missing required field(s) {missing}")

        one_way = entry.get("one_way", False)
        if not isinstance(one_way, bool):
            raise RouteError(f"{label}: one_way must be true or false")
        extra = _one_way_fields(label, entry, kind, kind_schemas) if one_way else {}

        routes.append(Route(
            name=name,
            source_topic=entry["source_topic"],
            destination=entry["destination"],
            sink_topic=entry["sink_topic"],
            kind=kind,
            group=None,
            **extra,
        ))
        labels.append(label)
    _check_cross_route(routes, labels)
    return routes


def run_once(
    consumer,
    producer,
    *,
    routes_by_topic: Mapping[str, list[Route]],
    gates: Mapping[Route, EgressGate],
    decode: Callable[[bytes], Mapping],
    poll_timeout: float,
) -> bool:
    """Poll once. Decide the message by every route whose source topic
    matches, log one decision per matching route, produce to each admitted
    sink confirmed delivered, then commit once.

    Returns `True` when a message was processed, `False` on an empty poll
    (a consumer error counts as empty — it is logged and left for the next
    poll), so the caller can just keep calling this until told to stop.

    Raises `delivery.DeliveryFailed` when an admitted route's sink write is
    not confirmed delivered — `main.py`'s caller has no `try/except` around
    this call, on purpose: the same fail-stop shape `assembler.py` uses for
    an exhausted postgres retry. The DECISION for that route was already
    logged (the decision was made); what did not happen is the commit a few
    lines down, so this message's offset is retried from the last commit
    after a restart rather than being skipped.

    No `confluent_kafka` import here: `consumer` and `producer` are used only
    through `.poll`, `.error`, `.topic`, `.key`, `.value`, `.commit` and
    `.produce` — the exact seam a fake object can stand in for, the same way
    test_gate.py injects the PDP answer instead of fetching it.
    """
    msg = consumer.poll(poll_timeout)
    if msg is None:
        return False
    if msg.error():
        log.warning("consumer error: %s", msg.error())
        return False

    key = msg.key().decode("utf-8", "replace") if msg.key() else None
    matching = routes_by_topic.get(msg.topic(), [])

    try:
        record = decode(msg.value())
    except Exception as exc:  # noqa: BLE001
        # THE UNDECODABLE PATH IS PER ROUTE: the record was never evaluated
        # by any of them, but every matching route still gets its own
        # logged decision saying so — nothing is dropped silently.
        for route in matching:
            gate = gates[route]
            decision = Decision(
                decision_id=new_decision_id(), allowed=False,
                reason=REASON_UNDECODABLE, record_class="undecodable",
                destination=gate.destination, destination_nations=gate.nations,
                label=None, key=key, policy_version=gate.policy_version,
                corpus_version=gate.corpus_version, detail=str(exc),
                route=route.name,
            )
            gate.counts[REASON_UNDECODABLE] = gate.counts.get(REASON_UNDECODABLE, 0) + 1
            EgressGate.log(decision)
    else:
        for route in matching:
            gate = gates[route]
            decision = replace(gate.decide(record, key=key), route=route.name)
            EgressGate.log(decision)
            if decision.allowed:
                # Forwarded byte for byte — see gate.py's module docstring on
                # why the gate decides and never re-encodes. Raises before
                # the commit below if the broker never confirms it.
                try:
                    # produces: @config:OPENDDIL_EGRESS_ROUTES_PATH.sink_topic ; ${OPENDDIL_EGRESS_SINK_TOPIC:-egress-c2-status}
                    delivery.send_one(producer, route.sink_topic, msg.value(), msg.key())
                except delivery.DeliveryFailed as exc:
                    log.error(
                        "sink delivery failed: route=%s key=%s error=%s",
                        route.name, key, exc.error,
                    )
                    raise

    consumer.commit(msg, asynchronous=False)
    return True
