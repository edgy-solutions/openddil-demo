"""One label, end to end: ingest stamp -> projector -> store -> gateway, switch on, H1 fixture.

Two telemetry records go through the real chain, one stage at a time:

  1. stamp    dynamic-mappings/label-stamp.yaml, run on redpanda-connect, under the
              first-dimension policy. `h1` is the fixture's h1_only case; `nation_only` is
              the fixture's release_bdr_no_holder case (the first-dimension policy refuses a
              record with no dims at all, so the nation-only record carries the empty holder
              set the fixture uses for it).
  2. project  the stamped JSON becomes an EntityTelemetryEvent (contracts, Provenance.label),
              is serialised, decoded by the projector's ProtoDecoder as its config wires the
              telemetry topic, and handed to telemetry_latest.handle.
  3. store    the projector's own PostgresPool.execute (build_sql and its parameter binding,
              asyncpg) writes each Write to a Postgres that already holds every stack
              migration; the store's label trigger verifies the body and registers the key.
  4. gateway  gateway/pep.py with the label-key switch on: row_filter per fixture viewer,
              run as a WHERE on the real telemetry_latest_state.
  5. as before  the switch off: row_filter is policy_predicate.

THE ONE GAP: the Electric shape read is not exercised. The gateway's registry read
(`_follow_shape("label_registry", ...)`) is replaced by a stand-in that reads label_registry
from Postgres directly, in the row shape `_registry_row` accepts.

Structure: one test function per stage, chained by module-scoped fixtures, so a failure names
its stage and the later stages report an error rather than a misleading second failure.

Nothing here prints or logs a label body, a nation value or a holds value. Assertion messages
carry case names, viewer names and counts only; comparisons are made into booleans first so
the assertion rewriter never renders an operand.

Environment (all four required, or the module skips; with OPENDDIL_E2E_REQUIRED=1 a missing
one FAILS, which is what CI sets):
  OPENDDIL_E2E_PG_DSN         a Postgres with every stack migration applied
  OPENDDIL_E2E_RPC            the redpanda-connect binary
  OPENDDIL_E2E_PROJECTOR_SRC  the projector's src directory
  OPENDDIL_E2E_CONTRACTS_PY   the contracts gen/python directory
"""
from __future__ import annotations

import asyncio
import base64
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_NEEDED = ("OPENDDIL_E2E_PG_DSN", "OPENDDIL_E2E_RPC",
           "OPENDDIL_E2E_PROJECTOR_SRC", "OPENDDIL_E2E_CONTRACTS_PY")
_MISSING = [v for v in _NEEDED if not os.environ.get(v)]
if _MISSING:
    _why = "label end-to-end test needs " + ", ".join(_MISSING)
    if os.environ.get("OPENDDIL_E2E_REQUIRED") == "1":
        pytest.fail("OPENDDIL_E2E_REQUIRED=1 but " + _why, pytrace=False)
    pytest.skip(_why, allow_module_level=True)

import psycopg2  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
GATEWAY = ROOT / "gateway"
CHAIN = GATEWAY / "testdata" / "first_dimension_chain.json"
POLICY_JSON = GATEWAY / "testdata" / "policy-first-dimension.json"
STAMP_HELPERS = HERE / "test_label_stamp_blobl.py"

DSN = os.environ["OPENDDIL_E2E_PG_DSN"]
RPC = os.environ["OPENDDIL_E2E_RPC"]
PROJECTOR_SRC = os.environ["OPENDDIL_E2E_PROJECTOR_SRC"]
CONTRACTS_PY = os.environ["OPENDDIL_E2E_CONTRACTS_PY"]

TOPIC_MESSAGE = "openddil.telemetry.v1.EntityTelemetryEvent"  # projector_config.yaml, telemetry-latest-state
TABLE = "telemetry_latest_state"
CHAIN_DOC = json.loads(CHAIN.read_text(encoding="utf-8"))
VIEWERS = {v["name"]: v for v in CHAIN_DOC["viewers"]}
CASES = {c["name"]: c for c in CHAIN_DOC["cases"]}
KEY = {n: c["expect"]["label_key"] for n, c in CASES.items() if "label_key" in c["expect"]}

# record name -> (asset id, fixture case name)
RECORDS = {"h1": ("e2e-h1", "h1_only"),
           "nation_only": ("e2e-nation-only", "release_bdr_no_holder")}
ASSET = {name: a for name, (a, _c) in RECORDS.items()}
NAME_OF_ASSET = {a: name for name, a in ASSET.items()}
H1, NATION_ONLY = ASSET["h1"], ASSET["nation_only"]


def _check(cond: bool, msg: str) -> None:
    """An assertion whose failure shows the message and nothing else."""
    if not cond:
        pytest.fail(msg, pytrace=False)


def _load_helpers():
    spec = importlib.util.spec_from_file_location("label_stamp_helpers", STAMP_HELPERS)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _db_error(what: str, exc: BaseException) -> str:
    """What a database failure may say: the class and the SQLSTATE, never the text
    (a constraint message can quote the failing row)."""
    cause = exc.__cause__ or exc
    state = getattr(cause, "sqlstate", None) or getattr(cause, "pgcode", None)
    return f"{what}: {type(exc).__name__} sqlstate={state}"


def _rows(sql: str, params: tuple = ()) -> list[tuple]:
    conn = psycopg2.connect(DSN)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())
    finally:
        conn.close()


def _why_not_stamped(asset: str, rec: dict) -> str:
    """Why a stored key differs from the stamped one, in fixed codes only: the store's refusal
    reason, whether the row has a body, whether the key is the nation columns' own key, what the
    store's label_verify and label_nation_matches say of the stamped pair, the JSON type of the
    stamped body's release member and the row's releasable_to as null, empty or set, and
    label_refusal's reason and dimension names. No key, body or nation value is returned."""
    key = rec["provenance"]["label"]["key"]
    body = base64.b64decode(rec["provenance"]["label"]["body"]).decode("utf-8")
    (stored, has_body, is_columns_key, verify_reason, nation_ok, body_release, row_release), = _rows(
        f"SELECT CASE WHEN t.label_key LIKE 'refused:%%' THEN t.label_key ELSE 'not_refused' END, "
        f"t.label IS NOT NULL, "
        f"t.label_key IS NOT DISTINCT FROM label_key_of(t.originator_nation, t.releasable_to), "
        f"coalesce(label_verify(%s, %s::jsonb) ->> 'no_key', 'verified'), "
        f"coalesce(label_nation_matches(label_verify(%s, %s::jsonb) -> 'label', "
        f"t.originator_nation, t.releasable_to)::text, 'null'), "
        f"coalesce(jsonb_typeof(%s::jsonb #> '{{dims,nation,release}}'), 'absent'), "
        f"CASE WHEN t.releasable_to IS NULL THEN 'null' "
        f"WHEN cardinality(t.releasable_to) = 0 THEN 'empty' ELSE 'set' END "
        f"FROM {TABLE} t WHERE t.asset_id = %s",
        (key, body, key, body, body, asset))
    refusals = sorted(f"{r}/{d or '-'}" for r, d in _rows(
        "SELECT reason, dimension FROM label_refusal WHERE table_name = %s", (TABLE,)))
    return (f"stored={stored} row_has_body={has_body} is_nation_columns_key={is_columns_key} "
            f"store_verify_of_stamped_pair={verify_reason} nation_matches={nation_ok} "
            f"stamped_body_release={body_release} row_releasable_to={row_release} "
            f"label_refusal={refusals}")


def _delete_rows() -> None:
    conn = psycopg2.connect(DSN)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(f'DELETE FROM "{TABLE}" WHERE asset_id = ANY(%s)', (list(ASSET.values()),))
    finally:
        conn.close()


# ------------------------------------------------------------------ stage 1: stamp
@pytest.fixture(scope="module")
def stamped(tmp_path_factory):
    """record name -> the record as the real label-stamp.yaml leaves it."""
    h = _load_helpers()
    tmp = tmp_path_factory.mktemp("stamp")
    policy = h._policy_file(tmp, h._chain_policy())
    docs = []
    for name, (asset_id, case_name) in RECORDS.items():
        case = CASES[case_name]
        prov = {"edge_id": "E1", "region_id": "R1", "originator_nation": case["originator_nation"]}
        if case["releasable_to"] is not None:
            prov["releasable_to"] = case["releasable_to"]
        docs.append({"asset": {"asset_id": asset_id}, "provenance": prov,
                     "meta": {"label_dims": json.dumps(case["dims"]),
                              "label_source": "asset_declaration",
                              "label_declaration_id": asset_id,
                              "label_declared_under": CASES[case_name]["expect"]["body"]["policy"]}})
    r = subprocess.run([RPC, "blobl", h._processor(policy)],
                       input="\n".join(json.dumps(d) for d in docs), text=True, encoding="utf-8",
                       capture_output=True, cwd=tmp, timeout=120)
    _check(r.returncode == 0, f"stage 1: redpanda-connect exited {r.returncode}")
    out = [json.loads(ln) for ln in r.stdout.splitlines()]
    _check(len(out) == len(docs), f"stage 1: {len(out)} results for {len(docs)} records")
    return dict(zip(RECORDS, out))


def test_1_stamp_gives_both_records_a_label(stamped):
    for name, rec in stamped.items():
        label = rec["provenance"].get("label")
        _check(isinstance(label, dict) and bool(label.get("key")) and bool(label.get("body")),
               f"stage 1, record {name}: no provenance.label")
        _check(not str(label["key"]).startswith("refused:"), f"stage 1, record {name}: the stamp refused")
    for name, (_a, case_name) in RECORDS.items():
        got = stamped[name]["provenance"]["label"]
        _check(got["key"] == KEY[case_name], f"stage 1, record {name}: key differs from the fixture's")
        body = json.loads(base64.b64decode(got["body"]).decode("utf-8"))
        _check(body == CASES[case_name]["expect"]["body"], f"stage 1, record {name}: body differs from the fixture's")


# ---------------------------------------------------------------- stage 2: project
@pytest.fixture(scope="module")
def projected(stamped):
    """record name -> (decoded message dict, the projector's Write)."""
    for p in (CONTRACTS_PY, PROJECTOR_SRC):
        if p not in sys.path:
            sys.path.insert(0, p)
    from decoders import ProtoDecoder  # noqa: PLC0415 -- the paths above come first
    from google.protobuf import json_format  # noqa: PLC0415
    from handlers import telemetry_latest  # noqa: PLC0415
    from openddil.telemetry.v1 import telemetry_pb2  # noqa: PLC0415

    decoder = ProtoDecoder(TOPIC_MESSAGE)
    out = {}
    for name, rec in stamped.items():
        # The body is already base64 of the canonical JSON, which is how a proto `bytes` reads as JSON.
        msg = json_format.ParseDict({"asset": rec["asset"], "provenance": rec["provenance"]},
                                    telemetry_pb2.EntityTelemetryEvent())
        decoded = decoder.decode(msg.SerializeToString())
        out[name] = (decoded, telemetry_latest.handle(ASSET[name], decoded))
    return out


def test_2_project_writes_the_label_to_telemetry_latest_state(stamped, projected):
    for name, (decoded, write) in projected.items():
        _check(write is not None, f"stage 2, record {name}: the handler wrote nothing")
        _check(write.table == TABLE, f"stage 2, record {name}: the Write targets another table")
        want = stamped[name]["provenance"]["label"]["key"]
        _check(write.row.get("label_key") == want, f"stage 2, record {name}: label_key is not the stamped key")
        _check(isinstance(write.row.get("label"), dict), f"stage 2, record {name}: no label body in the row")
        body = json.loads(base64.b64decode(stamped[name]["provenance"]["label"]["body"]).decode("utf-8"))
        _check(write.row["label"] == body, f"stage 2, record {name}: the row's body is not the stamped body")


# ------------------------------------------------------------------- stage 3: store
@pytest.fixture(scope="module")
def stored(projected):
    """Executes each Write with the projector's own PostgresPool, then removes the rows on the way out."""
    from persistence import PostgresPool  # noqa: PLC0415 -- on the path since `projected`

    async def run():
        pool = PostgresPool(DSN)
        await asyncio.wait_for(pool.connect(), timeout=60)
        try:
            for name, (_decoded, write) in projected.items():
                try:
                    await pool.execute(write)
                except Exception as exc:  # noqa: BLE001
                    pytest.fail(_db_error(f"stage 3, record {name}: the projector's write failed", exc),
                                pytrace=False)
        finally:
            await pool.close()

    _delete_rows()
    try:
        asyncio.run(run())
        yield True
    finally:
        _delete_rows()


def test_3_store_holds_both_rows_and_both_keys(stamped, stored):
    rows = dict(_rows(f"SELECT asset_id, label_key FROM {TABLE} WHERE asset_id IN "
                      f"('{H1}', '{NATION_ONLY}')"))
    _check(set(rows) == set(ASSET.values()), "stage 3: not both rows exist")
    for name, asset in ASSET.items():
        if rows[asset] != stamped[name]["provenance"]["label"]["key"]:
            _check(False, f"stage 3, record {name}: stored label_key is not the stamped key; "
                          f"{_why_not_stamped(asset, stamped[name])}")
    registry = {k for (k,) in _rows("SELECT label_key FROM label_registry")}
    for name in RECORDS:
        _check(stamped[name]["provenance"]["label"]["key"] in registry,
               f"stage 3, record {name}: its key is not in label_registry")


# ----------------------------------------------------------------- stage 4: gateway
@pytest.fixture(scope="module")
def pep_module():
    os.environ["OPENDDIL_ELECTRIC_URL"] = "http://127.0.0.1:9"  # never called: the shape read is replaced
    os.environ["OPENDDIL_TOPAZ_URL"] = "http://127.0.0.1:9"
    os.environ.pop("OPENDDIL_OIDC_ISSUER", None)
    sys.path.insert(0, str(GATEWAY))
    sys.modules.pop("pep", None)
    import pep  # noqa: PLC0415 -- must follow the env above

    return pep


def _pg_follow_shape(table, where, columns, default_key):
    """Stand-in for the Electric shape read: label_registry from Postgres, the label as a JSON
    string (the shape `_registry_row` accepts). Nothing else is read through it."""
    if table != "label_registry":
        raise AssertionError(f"unexpected shape read of table {table}")
    return [{"label_key": k, "label": label if isinstance(label, str) else json.dumps(label)}
            for k, label in _rows("SELECT label_key, label FROM label_registry")]


@pytest.fixture
def pep(pep_module, monkeypatch):
    p = pep_module
    monkeypatch.setattr(p, "_label_registry_cache", None)
    monkeypatch.setattr(p, "_label_registry_failures", 0)
    monkeypatch.setattr(p, "_label_registry_next_try", 0.0)
    monkeypatch.setattr(p, "LABEL_REGISTRY_REFRESH_S", 0.0)
    monkeypatch.setattr(p, "LABEL_REGISTRY_MAX_STALE_S", 0.0)
    monkeypatch.setattr(p, "_follow_shape", _pg_follow_shape)
    monkeypatch.setattr(p, "LABEL_POLICY", p._load_label_policy(str(POLICY_JSON)))
    monkeypatch.setattr(p, "LABEL_POLICIES", None)
    return p


def _seen(pep_module, viewer: dict) -> set[str]:
    """The asset ids of the two e2e rows that this viewer's row filter lets through."""
    f = pep_module.row_filter(viewer)
    rows = _rows(f"SELECT asset_id FROM {TABLE} WHERE ({f}) AND asset_id IN ('{H1}', '{NATION_ONLY}')")
    return {a for (a,) in rows}


def _names(assets: set[str]) -> set[str]:
    return {NAME_OF_ASSET[a] for a in assets}


def test_4_gateway_with_the_switch_on_admits_by_key(stored, pep, monkeypatch):
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    no_holder = _names(_seen(pep, VIEWERS["atl_no_holder"]["viewer"]))
    _check(no_holder == {"nation_only"}, f"viewer atl_no_holder: saw {sorted(no_holder)}, wanted ['nation_only']")
    holder = _names(_seen(pep, VIEWERS["atl_h1"]["viewer"]))
    _check(holder == {"h1", "nation_only"}, f"viewer atl_h1: saw {sorted(holder)}, wanted ['h1', 'nation_only']")
    for vname, v in VIEWERS.items():
        seen = _seen(pep, v["viewer"])
        want = "h1_only" in v["admitted"]
        _check((H1 in seen) == want, f"viewer {vname}: h1_only row seen is {H1 in seen}, fixture says {want}")
        want = "release_bdr_no_holder" in v["admitted"]
        _check((NATION_ONLY in seen) == want,
               f"viewer {vname}: release_bdr_no_holder row seen is {NATION_ONLY in seen}, fixture says {want}")


# ---------------------------------------------------------------- stage 5: as before
def test_5_gateway_with_the_switch_off_is_the_nation_predicate(stored, pep, monkeypatch):
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", False)
    for vname in ("atl_h1", "atl_no_holder"):
        viewer = VIEWERS[vname]["viewer"]
        _check(pep.row_filter(viewer) == pep.policy_predicate(viewer["nation"]),
               f"viewer {vname}: the switch-off filter is not policy_predicate")
        _check(NATION_ONLY in _seen(pep, viewer), f"viewer {vname}: nation_only row not seen with the switch off")
