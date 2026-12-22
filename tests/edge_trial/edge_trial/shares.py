"""The "proposed" retention profile: a size limit per topic from the retention class shares."""

CLASS_SHARES = {"P0": 0.25, "P1": 0.13, "P2": 0.33, "compacted": 0.29}
OVERHEAD = 0.07
WEEK_MS = 7 * 24 * 3600 * 1000


def plan(topics, disk_bytes, class_shares=None, overhead=OVERHEAD):
    """topics: {name: {"class", "partitions"}}. Returns {name: {...}} with retention.bytes.

    retention.bytes applies to each partition, so a topic's share is divided by its partition count.
    Topics without a class get no limit. Topics in a class split its share equally."""
    shares = class_shares or CLASS_SHARES
    usable = disk_bytes * (1 - overhead)
    per_class = {}
    for name, t in topics.items():
        if t.get("class") in shares:
            per_class.setdefault(t["class"], []).append(name)
    out = {}
    for name, t in topics.items():
        cls = t.get("class")
        if cls not in shares:
            out[name] = {"class": cls, "partitions": t["partitions"], "retention_bytes": None}
            continue
        topic_share = usable * shares[cls] / len(per_class[cls])
        out[name] = {
            "class": cls,
            "class_share": shares[cls],
            "topics_in_class": len(per_class[cls]),
            "partitions": t["partitions"],
            "topic_share_bytes": int(topic_share),
            "retention_bytes": int(topic_share / t["partitions"]),
        }
    return out


def configs(topics, profile, disk_bytes=None):
    """Final topic configs for a profile, and the plan ("today" has none)."""
    cfg = {n: dict(t["config"]) for n, t in topics.items()}
    if profile == "today":
        return cfg, None
    if profile != "proposed":
        raise ValueError("retention profile must be today or proposed")
    if not disk_bytes:
        raise ValueError("the proposed profile needs --disk-bytes")
    p = plan(topics, disk_bytes)
    for name, row in p.items():
        if row["class"] == "P1":
            cfg[name]["retention.ms"] = str(WEEK_MS)
        if row["retention_bytes"] is not None:
            cfg[name]["retention.bytes"] = str(row["retention_bytes"])
    return cfg, p
