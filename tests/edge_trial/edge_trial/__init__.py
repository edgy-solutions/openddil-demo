"""Draft load generator for the edge trial (Kafka protocol only)."""
import json
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_json(kind, name):
    """Load scenarios/<name>.json, mappings/<name>.json or topics/<name>.json; a path also works."""
    p = pathlib.Path(name)
    if not p.suffix:
        p = ROOT / kind / f"{name}.json"
    return json.loads(p.read_text())
