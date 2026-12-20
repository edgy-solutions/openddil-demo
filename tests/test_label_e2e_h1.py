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

Stages 6 to 12 widen the same path:

  6   a site declaration supplies the dimension. No label_* metadata is injected: asset_declaration
      rows are inserted, and redpanda-connect runs declared-label.yaml and label-stamp.yaml, both
      unmodified, as one pipeline (see the note on what stands in for sim_dis_mapping, below).
  7   cm-service carries the body: events/asset_cm.py, from the stamped record to the CloudEvent.
  8   tactical-agents carries the body: algorithm_runtime/outputs.py, anomaly and posture events.
  9   /reports/mine under the key rule, switch on: the PEP route and reports_view.
  10  the egress routes under the key rule, switch on: pane_api's own SQL, then the PEP route.
  11  a nation-only record, stamped under the nation-only policy, is admitted to both viewers.
  12  a record under the old policy id is still admitted after the new policy set is active.

Stage 6 leaves out of the base config's edge mapper everything but declared_label and label_stamp,
and puts one small mapping of the test's own where sim_dis_mapping sits: sim_dis_mapping needs a
DIS Entity State record, /ontology/releasability.yaml and the ontology lookups, none of which the
label path uses. The test's mapping does what sim_dis_mapping does with a declaration (the nation
pair, label_source, label_declaration_id, and the label_declared_under and label_dims lines, which are
checked below to be copies of sim-dis-mapping.yaml's own). The Kafka input, the kind and force gates,
the protobuf encode and the output switch are left out. Stage 7, 8 and 10 run the sibling code in a
subprocess, because the siblings and the projector each have a module named `metrics`.

Environment (all required, or the module skips; with OPENDDIL_E2E_REQUIRED=1 a missing one FAILS,
which is what CI sets):
  OPENDDIL_E2E_PG_DSN         a Postgres with every stack migration applied
  OPENDDIL_E2E_RPC            the redpanda-connect binary
  OPENDDIL_E2E_PROJECTOR_SRC  the projector's src directory
  OPENDDIL_E2E_CONTRACTS_PY   the contracts gen/python directory
  OPENDDIL_E2E_CM_SRC         openddil-cm-service's src directory
  OPENDDIL_E2E_TA_SRC         openddil-tactical-agents' edge directory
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
           "OPENDDIL_E2E_PROJECTOR_SRC", "OPENDDIL_E2E_CONTRACTS_PY",
           "OPENDDIL_E2E_CM_SRC", "OPENDDIL_E2E_TA_SRC")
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
CM_SRC = os.environ["OPENDDIL_E2E_CM_SRC"]
TA_SRC = os.environ["OPENDDIL_E2E_TA_SRC"]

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


# ======================================================================= stages 6 to 12
import hashlib  # noqa: E402
import re  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.parse  # noqa: E402
import urllib.request  # noqa: E402
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer  # noqa: E402

import yaml  # noqa: E402
from psycopg2.extras import Json  # noqa: E402

MAPPINGS = ROOT / "dynamic-mappings"
DECLARED_LABEL = MAPPINGS / "declared-label.yaml"
LABEL_STAMP = MAPPINGS / "label-stamp.yaml"
SIM_MAPPING = MAPPINGS / "sim-dis-mapping.yaml"
TESTDATA = GATEWAY / "testdata"
POLICY_NATION_ONLY = TESTDATA / "policy-nation-only.json"
SET_BEFORE = TESTDATA / "policy-set-before.json"
SET_AFTER = TESTDATA / "policy-set-after.json"
EGRESS_DIR = ROOT / "egress"
SUBJECT = {name: f"s-{name}" for name in VIEWERS}
BY_SUBJECT = {SUBJECT[name]: v["viewer"] for name, v in VIEWERS.items()}
JSON_MARK = "E2E_JSON "


def _posix(p) -> str:
    return str(p).replace("\\", "/")


def _exec(what: str, sql: str, params: tuple = ()) -> None:
    conn = psycopg2.connect(DSN)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(sql, params)
    except psycopg2.Error as exc:
        pytest.fail(_db_error(what, exc), pytrace=False)
    finally:
        conn.close()


def _delete_in(table: str, column: str, ids: list[str], missing_ok: bool = False) -> None:
    """missing_ok: the table may not exist at the pinned stack (asset_declaration_history arrives with
    stack #12; the workflow pins #11). Then there is nothing to clean."""
    conn = psycopg2.connect(DSN)
    try:
        with conn, conn.cursor() as cur:
            if missing_ok:
                cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f'public."{table}"',))
                if not cur.fetchone()[0]:
                    return
            cur.execute(f'DELETE FROM "{table}" WHERE "{column}" = ANY(%s)', (list(ids),))
    finally:
        conn.close()


def _body_text(rec: dict) -> str:
    return base64.b64decode(rec["provenance"]["label"]["body"]).decode("utf-8")


def _same_label(a: dict, b: dict) -> bool:
    """True when two records carry the same label key and the same label body. A boolean, so
    nothing of either reaches a message."""
    la, lb = a["provenance"]["label"], b["provenance"]["label"]
    return bool(la["key"] == lb["key"] and _body_text(a) == _body_text(b))


def _expected(vname: str) -> set[str]:
    """Record names (keys of RECORDS) the fixture says this viewer is admitted to."""
    return {n for n, (_a, case) in RECORDS.items() if case in VIEWERS[vname]["admitted"]}


def _seen_assets(pep_module, viewer: dict, assets: list[str]) -> set[str]:
    """Which of `assets` this viewer's telemetry_latest_state row filter lets through."""
    f = pep_module.row_filter(viewer)
    rows = _rows(f"SELECT asset_id FROM {TABLE} WHERE ({f}) AND asset_id = ANY(%s)", (list(assets),))
    return {a for (a,) in rows}


def _stamp_docs(tmp, docs: list[dict], **processor) -> list[dict]:
    """The real label-stamp.yaml, one record per doc, under `processor` (policy_path or policy_set)."""
    h = _load_helpers()
    r = subprocess.run([RPC, "blobl", h._processor(**processor)],
                       input="\n".join(json.dumps(d) for d in docs), text=True, encoding="utf-8",
                       capture_output=True, cwd=tmp, timeout=120)
    _check(r.returncode == 0, f"redpanda-connect exited {r.returncode} stamping {len(docs)} records")
    out = [json.loads(ln) for ln in r.stdout.splitlines()]
    _check(len(out) == len(docs), f"{len(out)} stamp results for {len(docs)} records")
    return out


def _projector_path() -> None:
    for p in (CONTRACTS_PY, PROJECTOR_SRC):
        if p not in sys.path:
            sys.path.insert(0, p)


def _project_and_store(records: dict[str, dict]) -> None:
    """Stages 2 and 3 for further records: asset id -> stamped record. The projector's decoder,
    handler and pool, as in `projected` and `stored`."""
    _projector_path()
    from decoders import ProtoDecoder  # noqa: PLC0415
    from google.protobuf import json_format  # noqa: PLC0415
    from handlers import telemetry_latest  # noqa: PLC0415
    from openddil.telemetry.v1 import telemetry_pb2  # noqa: PLC0415
    from persistence import PostgresPool  # noqa: PLC0415

    decoder = ProtoDecoder(TOPIC_MESSAGE)
    writes = {}
    for asset, rec in records.items():
        msg = json_format.ParseDict({"asset": rec["asset"], "provenance": rec["provenance"]},
                                    telemetry_pb2.EntityTelemetryEvent())
        write = telemetry_latest.handle(asset, decoder.decode(msg.SerializeToString()))
        _check(write is not None, f"asset {asset}: the handler wrote nothing")
        writes[asset] = write

    async def run():
        pool = PostgresPool(DSN)
        await asyncio.wait_for(pool.connect(), timeout=60)
        try:
            for asset, write in writes.items():
                try:
                    await pool.execute(write)
                except Exception as exc:  # noqa: BLE001
                    pytest.fail(_db_error(f"asset {asset}: the projector's write failed", exc), pytrace=False)
        finally:
            await pool.close()

    asyncio.run(run())


def _subprocess_json(script: str, payload: dict, what: str, env: dict | None = None) -> dict:
    """Runs `script` in a fresh interpreter (the siblings and the projector each have a module
    named `metrics`, so they cannot share one) with `payload` on stdin; it prints one line,
    JSON_MARK plus a JSON object. stderr and stdout are never shown."""
    r = subprocess.run([sys.executable, "-I", "-c", script], input=json.dumps(payload), text=True,
                       encoding="utf-8", capture_output=True, timeout=180,
                       env={**os.environ, **(env or {})})
    lines = [ln for ln in r.stdout.splitlines() if ln.startswith(JSON_MARK)]
    _check(r.returncode == 0 and len(lines) == 1,
           f"{what}: the subprocess exited {r.returncode} and printed {len(lines)} result lines")
    return json.loads(lines[0][len(JSON_MARK):])


# --------------------------------------------- stage 6: a declaration supplies the dimension
STAGE6 = {"h1": ("e2e6-h1", "h1_only"), "nation_only": ("e2e6-nation-only", "release_bdr_no_holder")}

# What the test's mapping does where sim_dis_mapping sits, for a declared asset. The last two lines
# are taken from sim-dis-mapping.yaml itself at run time, not copied here.
STANDIN = """\
let id = this.entity_id_urn
let declared = if meta("declared_originator") != null {
  {"originator_nation": meta("declared_originator"),
   "releasable_to": meta("declared_releasable").parse_json()}
} else { {} }
root.asset.asset_id = $id
root.provenance.edge_id = "E1"
root.provenance.region_id = "R1"
root.provenance.originator_nation = $declared.originator_nation.or(deleted())
root.provenance.releasable_to = $declared.releasable_to.or(deleted())
meta label_source = if $declared.length() > 0 { "asset_declaration" } else { deleted() }
meta label_declaration_id = if $declared.length() > 0 { $id } else { deleted() }
@@UNDER@@
@@DIMS@@
"""


def _sim_mapping_lines() -> tuple[str, str]:
    """The label_declared_under and label_dims lines of sim-dis-mapping.yaml, as they are there.
    The other two label_* lines are checked to still start from the declaration."""
    found: dict[str, str] = {}
    for ln in SIM_MAPPING.read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        for name in ("label_source", "label_declaration_id", "label_declared_under", "label_dims"):
            if s.startswith(f"meta {name} = ") and name not in found:
                found[name] = s
    _check(len(found) == 4, "stage 6: sim-dis-mapping.yaml no longer sets the four label_* metadata")
    _check('if $declared.length() > 0 { "asset_declaration" }' in found["label_source"],
           "stage 6: sim-dis-mapping.yaml's label_source no longer starts from the declaration")
    _check(found["label_declaration_id"].startswith("meta label_declaration_id = if $declared.length() > 0 ||"),
           "stage 6: sim-dis-mapping.yaml's label_declaration_id no longer starts from the declaration")
    return found["label_declared_under"], found["label_dims"]


def _pg_env() -> dict:
    u = urllib.parse.urlsplit(DSN)
    return {"PGHOST": u.hostname or "", "PGPORT": str(u.port or 5432),
            "PGUSER": urllib.parse.unquote(u.username or ""),
            "PGPASSWORD": urllib.parse.unquote(u.password or ""),
            "PGDATABASE": (u.path or "/").lstrip("/"), "PGSSLMODE": "disable"}


@pytest.fixture(scope="module")
def declared_stamped(tmp_path_factory):
    """record name -> the record after declared-label.yaml, a stand-in for sim_dis_mapping and
    label-stamp.yaml, run by redpanda-connect, with asset_declaration rows as the only input."""
    h = _load_helpers()
    tmp = tmp_path_factory.mktemp("stage6")
    policy = h._policy_file(tmp, h._chain_policy())
    under, dims = _sim_mapping_lines()
    cfg = tmp / "config.yaml"
    cfg.write_text(yaml.safe_dump({
        "http": {"enabled": False},
        "logger": {"level": "WARN"},
        "input": {"stdin": {}},
        "pipeline": {"threads": 1, "processors": [
            {"resource": "declared_label"},
            {"mapping": STANDIN.replace("@@UNDER@@", under).replace("@@DIMS@@", dims)},
            {"resource": "label_stamp"}]},
        "output": {"stdout": {}}}), encoding="utf-8", newline="\n")
    ids = [a for a, _c in STAGE6.values()]
    _delete_in("asset_declaration", "asset_id", ids)
    try:
        for a, case_name in STAGE6.values():
            case = CASES[case_name]
            _exec(f"stage 6, asset {a}: inserting the declaration",
                  "INSERT INTO asset_declaration (asset_id, unit, originator_nation, releasable_to, "
                  "declared_by, declared_at, source, edge_id, owning_tier, dims, declared_under) "
                  "VALUES (%s, 'e2e-unit', %s, %s::text[], 'e2e', now(), 'declare', 'E1', 'hub', "
                  "%s::jsonb, %s)",
                  (a, case["originator_nation"], case["releasable_to"] or [],
                   json.dumps(case["dims"]), case["expect"]["body"]["policy"]))
        env = {**os.environ, **_pg_env(), "OPENDDIL_LABEL_POLICY_FILE": _posix(policy)}
        env.pop("OPENDDIL_LABEL_POLICY_SET", None)
        r = subprocess.run(
            [RPC, "run", "-r", _posix(DECLARED_LABEL), "-r", _posix(LABEL_STAMP), _posix(cfg)],
            input="\n".join(json.dumps({"entity_id_urn": a}) for a in ids), text=True,
            encoding="utf-8", capture_output=True, cwd=tmp, timeout=180, env=env)
        _check(r.returncode == 0, f"stage 6: redpanda-connect run exited {r.returncode}")
        out = {}
        for ln in r.stdout.splitlines():
            if ln.startswith("{"):
                rec = json.loads(ln)
                out[rec["asset"]["asset_id"]] = rec
        _check(set(out) == set(ids), f"stage 6: {len(out)} records came out for {len(ids)} declarations")
        yield {name: out[a] for name, (a, _c) in STAGE6.items()}
    finally:
        _delete_in("asset_declaration", "asset_id", ids)
        _delete_in("asset_declaration_history", "asset_id", ids, missing_ok=True)


def test_6_a_declaration_supplies_the_dimension(declared_stamped):
    for name, (a, case_name) in STAGE6.items():
        rec = declared_stamped[name]
        label = rec["provenance"].get("label")
        _check(isinstance(label, dict) and bool(label.get("key")), f"stage 6, record {name}: no provenance.label")
        _check(not str(label["key"]).startswith("refused:"), f"stage 6, record {name}: the stamp refused")
        _check(rec["provenance"].get("label_source") == "asset_declaration",
               f"stage 6, record {name}: label_source is not asset_declaration")
        _check(rec["provenance"].get("label_declaration_id") == a,
               f"stage 6, record {name}: label_declaration_id is not the asset id")
        _check(label["key"] == KEY[case_name], f"stage 6, record {name}: key differs from the fixture's")
        body = json.loads(base64.b64decode(label["body"]).decode("utf-8"))
        _check(body == CASES[case_name]["expect"]["body"], f"stage 6, record {name}: body differs from the fixture's")


# ---------------------------------------------------------- stage 7: cm-service carries it
CM_SCRIPT = r'''
import json, sys
d = json.loads(sys.stdin.read())
for p in (d["cm_src"], d["contracts_py"]):
    sys.path.insert(0, p)
from google.protobuf import json_format
from openddil.telemetry.v1 import telemetry_pb2
from events import asset_cm
from as_maintained.persistence_model import AsMaintainedRecord
out = {}
for name, rec in d["records"].items():
    msg = json_format.ParseDict({"asset": rec["asset"], "provenance": rec["provenance"]},
                                telemetry_pb2.EntityTelemetryEvent())
    event = json_format.MessageToDict(msg)
    label = asset_cm._extract_label(event)
    nation, releasable = asset_cm._extract_releasability(event)
    record = AsMaintainedRecord(asset_id=rec["asset"]["asset_id"], originator_nation=nation,
                                releasable_to=releasable, label=label, edge_id="E1", region_id="R1")
    ce = json.loads(asset_cm._build_cloud_event(record, 0, 1, "detected", 1700000000000000000))
    data = ce.get("data", ce)
    if isinstance(data, str):
        data = json.loads(data)
    carried = data.get("label")
    out[name] = {"extracted": label is not None,
                 "carried": isinstance(carried, dict),
                 "key": carried.get("key") if isinstance(carried, dict) else None,
                 "body": carried.get("body") if isinstance(carried, dict) else None}
print("E2E_JSON " + json.dumps(out))
'''


def _carried_equals(got: dict, rec: dict) -> bool:
    want = rec["provenance"]["label"]
    return bool(got["carried"] and got["key"] == want["key"] and got["body"] == want["body"])


@pytest.fixture(scope="module")
def cm_carried(stamped):
    return _subprocess_json(CM_SCRIPT, {"cm_src": CM_SRC, "contracts_py": CONTRACTS_PY, "records": stamped},
                            "stage 7")


def test_7_cm_service_carries_the_label_to_its_event(stamped, cm_carried):
    for name in RECORDS:
        got = cm_carried[name]
        _check(got["extracted"], f"stage 7, record {name}: cm-service's _extract_label found no label")
        _check(got["carried"], f"stage 7, record {name}: the CloudEvent carries no label")
        _check(_carried_equals(got, stamped[name]),
               f"stage 7, record {name}: the CloudEvent's label key or body is not the stamped one")


# ------------------------------------------------- stage 8: tactical-agents carries it
TA_SCRIPT = r'''
import json, sys
d = json.loads(sys.stdin.read())
for p in (d["ta_src"], d["contracts_py"]):
    sys.path.insert(0, p)
from google.protobuf import json_format
from openddil.telemetry.v1 import telemetry_pb2
from algorithm_runtime import outputs
from algorithm_runtime.declaration import OutputDecl
PAYLOAD = {"summary": "s", "evidence": {}}
TPAYLOAD = {"prev": {"posture": "moving", "posture_since": 1.0, "motion": "moving", "motion_since": 1.0},
            "new": {"posture": "emplaced", "posture_since": 100.0, "motion": "stopped", "motion_since": 99.0},
            "deploy_signal": True, "speed": 0.0}
decl = OutputDecl(kind="anomaly", topic="t", direction="out", event_type="x.y", severity="WARN")
def pick(ev):
    data = ev.get("data", ev)
    if isinstance(data, str):
        data = json.loads(data)
    lab = data.get("label")
    return {"carried": isinstance(lab, dict),
            "key": lab.get("key") if isinstance(lab, dict) else None,
            "body": lab.get("body") if isinstance(lab, dict) else None}
out = {}
for name, rec in d["records"].items():
    src = json_format.ParseDict({"asset": rec["asset"], "provenance": rec["provenance"]},
                                telemetry_pb2.EntityTelemetryEvent())
    out[name] = {
        "anomaly": pick(outputs._anomaly_event(src, PAYLOAD, decl, unit="u", version="1",
                                               config_hash="h", tier="edge-test")),
        "posture": pick(outputs._transition_event(src, TPAYLOAD, "edge-test"))}
print("E2E_JSON " + json.dumps(out))
'''


@pytest.fixture(scope="module")
def ta_carried(stamped):
    return _subprocess_json(TA_SCRIPT, {"ta_src": TA_SRC, "contracts_py": CONTRACTS_PY, "records": stamped},
                            "stage 8")


def test_8_tactical_agents_carry_the_label_to_their_events(stamped, ta_carried):
    for name in RECORDS:
        for kind in ("anomaly", "posture"):
            got = ta_carried[name][kind]
            _check(got["carried"], f"stage 8, record {name}: the {kind} event carries no label")
            _check(_carried_equals(got, stamped[name]),
                   f"stage 8, record {name}: the {kind} event's label key or body is not the stamped one")


# ------------------------------------------------ the PEP behind HTTP, for stages 9 and 10
class _FakeTopaz(BaseHTTPRequestHandler):
    """The fixture's viewers: nations from the viewer's nation, holds from the rest of it."""

    def log_message(self, *a):
        pass

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        viewer = BY_SUBJECT.get(json.loads(body["input"])["subject"])
        nations = viewer["nation"] if viewer else []
        x = {"allow": bool(nations), "allowed_nations": nations,
             "holds": {k: v for k, v in (viewer or {}).items() if k != "nation"},
             "subject_known": viewer is not None, "policy_version": "p1",
             "corpus_version": "c1", "role": "supervisor"}
        out = json.dumps({"response": {"result": [{"bindings": {"x": x}}]}}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


def _serve(handler) -> ThreadingHTTPServer:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _call(url: str, subject: str) -> tuple[int, bytes]:
    req = urllib.request.Request(url)
    req.add_header("X-OpenDDIL-Subject", subject)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


@pytest.fixture
def front(stored, pep, monkeypatch, tmp_path):
    """The real PEP request handler on a loopback port, in header mode, tier hub, switch on, with the
    fixture's four viewers behind a stand-in Topaz. `rig["episodes"]` is what the failure_episodes
    shape returns; every other shape read is the Postgres stand-in of stage 4."""
    rig = {"episodes": []}

    def follow(table, where, columns, default_key):
        if table == "failure_episodes":
            return [dict(r) for r in rig["episodes"]]
        if table == "asset_cm_state":
            return []
        return _pg_follow_shape(table, where, columns, default_key)

    rel = tmp_path / "releasability.yaml"
    rel.write_text("# c\nnations:\n  ATL:\n    name: Atlantia\n  BDR:\n    name: Borduria\n"
                   "default_originator_nation: null\nassets: {}\n", encoding="utf-8")
    bdir = tmp_path / "baselines"
    bdir.mkdir()
    topaz = _serve(_FakeTopaz)
    monkeypatch.setattr(pep, "TOPAZ", f"http://127.0.0.1:{topaz.server_port}")
    monkeypatch.setattr(pep, "AUTH_MODE", "header")
    monkeypatch.setattr(pep, "_follow_shape", follow)
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "PEP_TIER", "hub")
    monkeypatch.setattr(pep, "LABELED_TABLES", set(pep.LABELED_TABLES) | {TABLE})
    monkeypatch.setattr(pep, "RELEASABILITY_FILE", str(rel))
    monkeypatch.setattr(pep, "BASELINES_DIRS", str(bdir))
    monkeypatch.setattr(pep, "REPORTS_CACHE_S", 0.0)
    pep._reports_cache.clear()
    srv = _serve(pep.Pep)
    rig["base"] = f"http://127.0.0.1:{srv.server_port}"
    rig["pep"] = pep
    try:
        yield rig
    finally:
        for s in (srv, topaz):
            s.shutdown()
        pep._reports_cache.clear()


# --------------------------------------------------------- stage 9: /reports/mine, key rule
def _episode(name: str, key: str) -> dict:
    return {"episode_id": f"E-{name}", "detected_at": "2026-11-01 10:00:00+00",
            "asset_id": ASSET[name], "component": "c1", "fault_code": "F-1",
            "cleared_at": "2026-11-01 11:00:00+00", "cleared_by": "x", "resolution": "r",
            "sources": json.dumps([{"reported_by": s, "source": "manual", "reported_at": "2026-11-01T09:00:00Z"}
                                   for s in SUBJECT.values()]),
            "originator_nation": "ATL", "releasable_to": "{}",
            "edge_id": "edge-t", "region_id": None, "label_key": key}


def test_9_reports_mine_follows_the_key_rule(front):
    pep = front["pep"]
    keys = dict(_rows(f"SELECT asset_id, label_key FROM {TABLE} WHERE asset_id = ANY(%s)", (list(ASSET.values()),)))
    _check(set(keys) == set(ASSET.values()), "stage 9: the stored rows are not both there")
    front["episodes"] = [_episode(n, keys[a]) for n, a in ASSET.items()]
    for vname, v in VIEWERS.items():
        status, raw = _call(f"{front['base']}/reports/mine", SUBJECT[vname])
        _check(status == 200, f"stage 9, viewer {vname}: /reports/mine answered {status}")
        reports = json.loads(raw)["reports"]
        withheld = [r for r in reports if [s["state"] for s in r["states"]] == ["report withheld"]]
        shown = {r["episode_id"] for r in reports if r not in withheld}
        want = {f"E-{n}" for n in _expected(vname)}
        _check(shown == want, f"stage 9, viewer {vname}: saw {sorted(shown)}, fixture admits {sorted(want)}")
        _check(len(withheld) == len(ASSET) - len(want),
               f"stage 9, viewer {vname}: {len(withheld)} withheld, wanted {len(ASSET) - len(want)}")
        # The same answer from the rule itself, record by record.
        admitted = set(pep._admitted_keys(v["viewer"]))
        for n, a in ASSET.items():
            hidden = pep.reports_view._hidden({"labels": {"label_key": keys[a]}}, v["viewer"]["nation"],
                                              admitted=admitted)
            _check(hidden == (n not in _expected(vname)),
                   f"stage 9, viewer {vname}, record {n}: reports_view._hidden says {hidden}")


# ----------------------------------------------------------- stage 10: the egress routes
INTAKE_KIND = "e2e-label"
PANE_SCRIPT = r'''
import asyncio, json, sys
d = json.loads(sys.stdin.read())
sys.path.insert(0, d["egress"])
import pane_api
by_pointer = asyncio.run(pane_api._fetch_rows_by_pointer(d["kind"], "/asset_id", d["assets"]))
by_kind = asyncio.run(pane_api._fetch_records_by_kind(d["kind"]))
out = {"pointer": {r["key"]: r["labels"] for r in by_pointer},
       "kind": {r["key"]: r for r in by_kind}}
print("E2E_JSON " + json.dumps(out, default=str))
'''


@pytest.fixture(scope="module")
def pane_rows(stamped):
    """The stamped records as intake_records rows (the generic record store the egress pane reads),
    read back through the pane's own two fetch functions in a subprocess."""
    assets = list(ASSET.values())
    _delete_in("intake_records", "key", assets)
    try:
        for name, a in ASSET.items():
            rec = stamped[name]
            body = {"asset_id": a}
            _exec(f"stage 10, record {name}: inserting the intake row",
                  "INSERT INTO intake_records (kind, key, originator_nation, releasable_to, owning_tier, "
                  "body, body_sha256, decision, decided_at, label_key, label) "
                  "VALUES (%s, %s, %s, %s::text[], 'hub', %s, %s, %s, now(), %s, %s)",
                  (INTAKE_KIND, a, rec["provenance"]["originator_nation"],
                   rec["provenance"].get("releasable_to") or [], Json(body),
                   hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest(),
                   Json({"allowed": True, "reason": None, "decision_id": f"d-{name}"}),
                   rec["provenance"]["label"]["key"], Json(json.loads(_body_text(rec)))))
        yield _subprocess_json(PANE_SCRIPT, {"egress": _posix(EGRESS_DIR), "kind": INTAKE_KIND, "assets": assets},
                               "stage 10", env={"POSTGRES_DSN": DSN, "LOG_LEVEL": "WARNING"})
    finally:
        _delete_in("intake_records", "key", assets)


def test_10_pane_rows_found_by_pointer_carry_their_label_key(stamped, pane_rows):
    for name, a in ASSET.items():
        labels = pane_rows["pointer"].get(a)
        _check(labels is not None, f"stage 10, record {name}: _fetch_rows_by_pointer returned no row")
        _check(labels.get("label_key") == stamped[name]["provenance"]["label"]["key"],
               f"stage 10, record {name}: the row's label_key is not the stamped key")


def test_10_pane_rows_listed_by_kind_carry_their_label_key(stamped, pane_rows):
    for name, a in ASSET.items():
        row = pane_rows["kind"].get(a)
        _check(row is not None, f"stage 10, record {name}: _fetch_records_by_kind returned no row")
        _check("label_key" in row,
               f"stage 10, record {name}: the row _fetch_records_by_kind returns has no label_key")
        _check(row.get("label_key") == stamped[name]["provenance"]["label"]["key"],
               f"stage 10, record {name}: the row's label_key is not the stamped key")


def test_10_egress_decisions_route_follows_the_key_rule(front, pane_rows):
    pep = front["pep"]
    records = [{"asset_id": a, "originator_nation": row["originator_nation"],
                "releasable_to": row["releasable_to"], "label_key": row["label_key"],
                "allowed": True, "reason": None,
                "decision_id": f"d-{a}"} for a, row in sorted(pane_rows["kind"].items())]
    # The real pane puts label_key on every decision record (egress/pane_api.py); the stand-in does too.
    _check(len(records) == len(ASSET), f"stage 10: the pane lists {len(records)} rows for {len(ASSET)} records")

    class Pane(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):  # noqa: N802
            out = json.dumps({"destination": "system:x", "policy_version": "p1", "corpus_version": "c1",
                              "admitted": len(records), "refused": 0, "records": records}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

    pane = _serve(Pane)
    was = pep.EGRESS_PANE
    try:
        pep.EGRESS_PANE = f"http://127.0.0.1:{pane.server_port}"
        for vname in VIEWERS:
            status, raw = _call(f"{front['base']}/egress/decisions?destination=system%3Ax", SUBJECT[vname])
            _check(status == 200, f"stage 10, viewer {vname}: /egress/decisions answered {status}")
            shown = {r["asset_id"] for r in json.loads(raw)["records"]}
            want = {ASSET[n] for n in _expected(vname)}
            _check(_names(shown) == _names(want),
                   f"stage 10, viewer {vname}: saw {sorted(_names(shown))}, fixture admits {sorted(_names(want))}")
    finally:
        pep.EGRESS_PANE = was
        pane.shutdown()


# ------------------------------------------ stages 11 and 12: the policy in force at the stamp
NATION_ONLY_POLICY_ID = json.loads(POLICY_NATION_ONLY.read_text(encoding="utf-8"))["policy"]["id"]
LATER = {"nation_policy": "e2e-nation-policy", "old": "e2e-old-policy", "new": "e2e-new-policy"}


def _decl_doc(asset: str, nation: str, releasable, dims, under: str) -> dict:
    prov = {"edge_id": "E1", "region_id": "R1", "originator_nation": nation}
    if releasable is not None:
        prov["releasable_to"] = releasable
    meta = {"label_source": "asset_declaration", "label_declaration_id": asset, "label_declared_under": under}
    if dims is not None:
        meta["label_dims"] = json.dumps(dims)
    return {"asset": {"asset_id": asset}, "provenance": prov, "meta": meta}


@pytest.fixture(scope="module")
def later(stored, tmp_path_factory):
    """Three more records, stored through the projector: one stamped under the nation-only policy
    alone; R_old stamped while the BEFORE policy set was active (nation-only); R_new, the h1_only
    case, stamped while the AFTER set was active (first-dimension)."""
    tmp = tmp_path_factory.mktemp("later")
    nation_only_policy = tmp / "policy-nation-only.yaml"
    nation_only_policy.write_text(yaml.safe_dump(json.loads(POLICY_NATION_ONLY.read_text(encoding="utf-8"))),
                                  encoding="utf-8", newline="\n")
    h1 = CASES["h1_only"]
    stamped_later = {
        "nation_policy": _stamp_docs(tmp, [_decl_doc(LATER["nation_policy"], "ATL", [], None, NATION_ONLY_POLICY_ID)],
                                     policy_path=_posix(nation_only_policy))[0],
        "old": _stamp_docs(tmp, [_decl_doc(LATER["old"], "ATL", [], None, NATION_ONLY_POLICY_ID)],
                           policy_set=_posix(SET_BEFORE))[0],
        "new": _stamp_docs(tmp, [_decl_doc(LATER["new"], h1["originator_nation"], h1["releasable_to"],
                                           h1["dims"], h1["expect"]["body"]["policy"])],
                           policy_set=_posix(SET_AFTER))[0]}
    for name, rec in stamped_later.items():
        label = rec["provenance"].get("label")
        _check(isinstance(label, dict) and bool(label.get("key")) and not str(label["key"]).startswith("refused:"),
               f"stages 11 and 12, record {name}: the stamp gave no usable label")
    ids = list(LATER.values())
    _delete_in(TABLE, "asset_id", ids)
    try:
        _project_and_store({LATER[n]: rec for n, rec in stamped_later.items()})
        yield stamped_later
    finally:
        _delete_in(TABLE, "asset_id", ids)


def test_11_a_nation_only_record_is_admitted_to_both_viewers(later, pep, monkeypatch):
    rec = later["nation_policy"]
    _check(json.loads(_body_text(rec))["policy"] == NATION_ONLY_POLICY_ID,
           "stage 11: the record was not stamped under the nation-only policy")
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    monkeypatch.setattr(pep, "LABEL_POLICIES", pep._load_label_policy_set(_posix(SET_BEFORE)))
    a = LATER["nation_policy"]
    for vname in ("atl_h1", "atl_no_holder"):
        seen = _seen_assets(pep, VIEWERS[vname]["viewer"], [a])
        _check(a in seen, f"stage 11, viewer {vname}: the nation-only record is not seen")


def test_12_a_record_under_the_old_policy_is_still_admitted_after_the_change(later, pep, monkeypatch):
    old, new = LATER["old"], LATER["new"]
    _check(json.loads(_body_text(later["old"]))["policy"] == NATION_ONLY_POLICY_ID,
           "stage 12: R_old was not stamped under the old policy")
    _check(json.loads(_body_text(later["new"]))["policy"] == CASES["h1_only"]["expect"]["body"]["policy"],
           "stage 12: R_new was not stamped under the new policy")
    monkeypatch.setattr(pep, "LABEL_KEY_FILTER", True)
    monkeypatch.setattr(pep, "LABEL_POLICY", None)
    monkeypatch.setattr(pep, "LABEL_POLICIES", pep._load_label_policy_set(_posix(SET_BEFORE)))
    before = {v: old in _seen_assets(pep, VIEWERS[v]["viewer"], [old]) for v in VIEWERS}
    _check(any(before.values()), "stage 12: no viewer sees R_old under the old policy set, so the check would be empty")
    monkeypatch.setattr(pep, "LABEL_POLICIES", pep._load_label_policy_set(_posix(SET_AFTER)))
    for vname, v in VIEWERS.items():
        after_old = old in _seen_assets(pep, v["viewer"], [old])
        _check(after_old or not before[vname],
               f"stage 12, viewer {vname}: saw R_old before the change and does not after it")
        after_new = new in _seen_assets(pep, v["viewer"], [new])
        want = "h1_only" in v["admitted"]
        _check(after_new == want, f"stage 12, viewer {vname}: R_new seen is {after_new}, fixture says {want}")
