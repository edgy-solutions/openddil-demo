"""Link control behind an adapter: conditions in, one mechanism out.

The PEP's link routes speak in conditions ("sever", "delay", "throttle"),
not in any one mechanism's terms. An adapter turns a condition into the
mechanism's own calls and reads the link's state back from the mechanism
every time; nothing is remembered here about what was imposed.

Stdlib only, like the rest of the gateway.
"""
from __future__ import annotations

import json
import logging
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable, Protocol

events = logging.getLogger("openddil.link")

# Each value's inclusive upper bound, the same bounds the /proxies/ body has.
BOUNDS = {"delay_ms": 60000, "jitter_ms": 60000, "rate_kb_s": 1000000}


class AdapterUnavailable(Exception):
    """A connection-level fault while talking to the adapter's mechanism."""


@dataclass(frozen=True)
class Condition:
    """The complete desired state of one link."""
    sever: bool = False
    delay_ms: int = 0
    jitter_ms: int = 0
    rate_kb_s: int = 0

    def names(self) -> tuple[str, ...]:
        out = []
        if self.sever:
            out.append("sever")
        if self.delay_ms > 0 or self.jitter_ms > 0:
            out.append("delay")
        if self.rate_kb_s > 0:
            out.append("throttle")
        return tuple(sorted(out))

    def as_dict(self) -> dict:
        return {"sever": self.sever, "delay_ms": self.delay_ms,
                "jitter_ms": self.jitter_ms, "rate_kb_s": self.rate_kb_s}


@dataclass(frozen=True)
class Lift:
    """Remove every condition from the link."""


@dataclass(frozen=True)
class Unsupported:
    """A well-formed condition no adapter imposes yet (loss, silence, budget)."""
    name: str


@dataclass(frozen=True)
class Applied:
    status: int
    body: bytes = b""


@dataclass(frozen=True)
class Refused:
    """The mechanism's own non-2xx answer, relayed as it came."""
    status: int
    body: bytes = b""


@dataclass(frozen=True)
class Healthy:
    pass


@dataclass(frozen=True)
class Lost:
    reason: str


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_links_body(payload) -> Condition | Lift | Unsupported:
    """A /links/<id> POST body -> Condition, Lift or Unsupported, or raise
    ValueError(reason). As strict as the /proxies/ body: no coercion, no
    stray keys, no mixing of the shapes."""
    if not isinstance(payload, dict) or not payload:
        raise ValueError("body must be a non-empty JSON object")
    keys = set(payload)
    if "lift" in keys:
        if keys != {"lift"} or payload["lift"] is not True:
            raise ValueError("lift must be true and the only key")
        return Lift()
    if "sever" in keys:
        if keys != {"sever"} or payload["sever"] is not True:
            raise ValueError("sever must be true and the only key")
        return Condition(sever=True)
    if keys & set(BOUNDS):
        unknown = keys - set(BOUNDS)
        if unknown:
            raise ValueError("unknown key: " + ", ".join(sorted(unknown)))
        values = {}
        for key, bound in BOUNDS.items():
            value = payload.get(key, 0)
            if not _is_int(value):
                raise ValueError(f"{key} must be an integer")
            if not 0 <= value <= bound:
                raise ValueError(f"{key} must be between 0 and {bound}")
            values[key] = value
        if not any(values.values()):
            raise ValueError("at least one of delay_ms, jitter_ms, rate_kb_s must be over 0")
        return Condition(**values)
    if keys == {"loss_ratio"}:
        value = payload["loss_ratio"]
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or not 0 <= value <= 1:
            raise ValueError("loss_ratio must be a number between 0 and 1")
        return Unsupported("loss")
    if keys == {"silence"}:
        if payload["silence"] is not True:
            raise ValueError("silence must be true")
        return Unsupported("silence")
    if keys == {"bytes", "period_s"}:
        if not all(_is_int(payload[k]) and payload[k] > 0 for k in keys):
            raise ValueError("bytes and period_s must be positive integers")
        return Unsupported("budget")
    raise ValueError("body is not a link condition")


class LinkAdapter(Protocol):
    name: str

    def capabilities(self, link_id: str) -> frozenset: ...
    def current(self, link_id: str) -> Condition | None: ...
    def apply(self, link_id: str, condition: Condition) -> Applied | Refused: ...
    def lift(self, link_id: str) -> Applied | Refused: ...
    def health(self) -> Healthy | Lost: ...


class NoneAdapter:
    """No mechanism at this tier: nothing can be imposed, nothing is read."""
    name = "none"

    def capabilities(self, link_id: str) -> frozenset:
        return frozenset()

    def current(self, link_id: str) -> Condition | None:
        return None

    def apply(self, link_id: str, condition: Condition) -> Refused:
        return Refused(404, json.dumps({"error": "no link control at this tier"}).encode())

    def lift(self, link_id: str) -> Refused:
        return self.apply(link_id, Condition())

    def health(self) -> Healthy:
        return Healthy()


def request(base_url: str, method: str, path: str, body: dict | None = None,
            timeout: float = 5) -> tuple[int, bytes]:
    """One request to the mechanism. A non-2xx answer is returned like a 2xx;
    only a connection-level failure raises (urllib's own errors)."""
    headers = {"User-Agent": "openddil-pep"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base_url + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


LATENCY_TOXIC = "link_latency"
BANDWIDTH_TOXIC = "link_bandwidth"


def _parse_proxy(body: bytes) -> tuple[dict, dict]:
    """The mechanism's answer for one proxy -> (proxy, its toxics by name).
    The one place an answer is checked for shape: anything that is not the
    documented shape raises AdapterUnavailable, naming the type of the bad
    value and never the value itself."""
    try:
        proxy = json.loads(body)
    except ValueError as exc:
        raise AdapterUnavailable(f"unreadable proxy: {exc}") from exc
    if not isinstance(proxy, dict):
        raise AdapterUnavailable(f"unreadable proxy: answer is {type(proxy).__name__}, not object")
    # The real proxy answers "toxics": [] for a proxy with no toxic (measured
    # against toxiproxy 2.12.0), so a missing key or a null is not a proxy
    # with nothing imposed: it is an answer that cannot be read.
    if "toxics" not in proxy:
        raise AdapterUnavailable("unreadable proxy: toxics is missing")
    raw = proxy["toxics"]
    if not isinstance(raw, list):
        raise AdapterUnavailable(f"unreadable proxy: toxics is {type(raw).__name__}, not list")
    out = {}
    for t in raw:
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        if name is not None and not isinstance(name, str):
            raise AdapterUnavailable(f"unreadable proxy: toxic name is {type(name).__name__}")
        attrs = t.get("attributes")
        if attrs is not None and not isinstance(attrs, dict):
            raise AdapterUnavailable(
                f"unreadable proxy: toxic attributes is {type(attrs).__name__}, not object")
        out[name] = t
    return proxy, out


def _attr(toxic, key: str) -> int:
    attrs = toxic.get("attributes") if isinstance(toxic, dict) else None
    value = attrs.get(key) if isinstance(attrs, dict) else None
    return value if _is_int(value) else 0


class ToxiproxyAdapter:
    """Toxiproxy's HTTP API. One proxy per link; two fixed toxics on it
    (`link_latency`, `link_bandwidth`); anything else on the proxy is not ours
    and is ignored."""
    name = "toxiproxy"

    def __init__(self, base_url: str, proxy_name_for: Callable[[str], str]):
        self.base_url = base_url.rstrip("/")
        self.proxy_name_for = proxy_name_for

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, bytes]:
        try:
            return request(self.base_url, method, path, body)
        except Exception as exc:  # noqa: BLE001 -- any transport fault
            raise AdapterUnavailable(str(exc)) from exc

    def capabilities(self, link_id: str) -> frozenset:
        return frozenset({"sever", "delay", "throttle"})

    def current(self, link_id: str) -> Condition | None:
        """Read from the mechanism, every time. None for a proxy it does not know."""
        status, body = self._call("GET", "/proxies/" + self.proxy_name_for(link_id))
        if status == 404:
            return None
        if not 200 <= status < 300:
            raise AdapterUnavailable(f"upstream answered {status}")
        proxy, toxics = _parse_proxy(body)
        return Condition(
            sever=proxy.get("enabled") is False,
            delay_ms=_attr(toxics.get(LATENCY_TOXIC), "latency"),
            jitter_ms=_attr(toxics.get(LATENCY_TOXIC), "jitter"),
            rate_kb_s=_attr(toxics.get(BANDWIDTH_TOXIC), "rate"))

    def apply(self, link_id: str, condition: Condition) -> Applied | Refused:
        """Make the proxy match `condition`, the complete desired state. A
        second identical apply makes no change. The first non-2xx answer
        stops the sequence and is returned."""
        return self._sync(link_id, condition, touch_enabled=True)

    def lift(self, link_id: str) -> Applied | Refused:
        """Enabled, and neither toxic present."""
        return self.apply(link_id, Condition())

    def set_toxics(self, link_id: str, condition: Condition) -> Applied | Refused:
        """Match the two toxics only, leaving the proxy's enabled state as it
        is. (The /proxies/ alias sets them independently of sever.)"""
        return self._sync(link_id, condition, touch_enabled=False)

    def set_enabled(self, link_id: str, enabled: bool) -> Applied | Refused:
        """One POST of `enabled`, the mechanism's answer relayed as it came.
        Toxics are untouched. For the /proxies/ alias."""
        status, body = self._call("POST", "/proxies/" + self.proxy_name_for(link_id),
                                  {"enabled": enabled})
        return Applied(status, body) if 200 <= status < 300 else Refused(status, body)

    def _sync(self, link_id: str, condition: Condition, *, touch_enabled: bool) -> Applied | Refused:
        base = "/proxies/" + self.proxy_name_for(link_id)
        status, body = self._call("GET", base)
        if not 200 <= status < 300:
            return Refused(status, body)
        proxy, present = _parse_proxy(body)
        enabled_now = proxy.get("enabled") is not False
        last = Applied(status, body)

        calls = []
        # A sever leaves the toxics as they are and only disables the proxy:
        # lifting the sever restores the link with its toxics.
        if not condition.sever:
            # Upstream is the client-to-server direction: the child's bridge
            # is the client and produces to the parent, so that is the data
            # direction.
            desired = (
                (LATENCY_TOXIC, "latency",
                 {"latency": condition.delay_ms, "jitter": condition.jitter_ms},
                 condition.delay_ms > 0 or condition.jitter_ms > 0),
                (BANDWIDTH_TOXIC, "bandwidth", {"rate": condition.rate_kb_s},
                 condition.rate_kb_s > 0),
            )
            for name, kind, attributes, want in desired:
                if name in present and want:
                    have = (present[name].get("attributes") or {})
                    if all(have.get(k) == v for k, v in attributes.items()):
                        continue
                    calls.append(("POST", f"{base}/toxics/{name}", {"attributes": attributes}))
                elif want:
                    calls.append(("POST", f"{base}/toxics",
                                  {"name": name, "type": kind, "stream": "upstream",
                                   "toxicity": 1.0, "attributes": attributes}))
                elif name in present:
                    calls.append(("DELETE", f"{base}/toxics/{name}", None))
        # Toxics first, so a link comes back up already carrying its condition.
        if touch_enabled and enabled_now == condition.sever:
            calls.append(("POST", base, {"enabled": not condition.sever}))

        for call in calls:
            status, body = self._call(*call)
            if not 200 <= status < 300:
                return Refused(status, body)
            last = Applied(status, body)
        return last

    def health(self) -> Healthy | Lost:
        try:
            status, _body = request(self.base_url, "GET", "/version")
        except Exception as exc:  # noqa: BLE001
            return Lost(str(exc))
        return Healthy() if 200 <= status < 300 else Lost(f"version answered {status}")


# --- events -----------------------------------------------------------------

def log_condition_event(kind: str, *, decision_id: str, link_id: str,
                        condition: Condition, source: str) -> None:
    """`kind` is "imposed" or "lifted". One line on openddil.link, a JSON
    object after the event name. This is a log record, not telemetry."""
    payload = {"decision_id": decision_id, "link_id": link_id,
               "conditions": list(condition.names()), **condition.as_dict(),
               "source": source}
    events.info("openddil.link.condition_%s %s", kind, json.dumps(payload, sort_keys=True))


_last_health: dict = {}
_health_lock = threading.Lock()


def check_health(adapter, key: str = "") -> Healthy | Lost:
    """adapter.health(), logging `adapter_lost` / `adapter_found` once per
    change from the last value seen for this adapter (and `key`, e.g. its URL).
    The first look counts as found: a healthy start logs nothing."""
    result = adapter.health()
    ident = (adapter.name, key)
    with _health_lock:
        was_lost = _last_health.get(ident, False)
        is_lost = isinstance(result, Lost)
        _last_health[ident] = is_lost
    if is_lost and not was_lost:
        events.warning("openddil.link.adapter_lost %s", json.dumps(
            {"source": adapter.name, "reason": result.reason}, sort_keys=True))
    elif was_lost and not is_lost:
        events.info("openddil.link.adapter_found %s", json.dumps(
            {"source": adapter.name, "reason": "health check answered"}, sort_keys=True))
    return result
