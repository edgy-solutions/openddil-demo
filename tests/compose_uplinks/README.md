# Severing one uplink

`sever_one_uplink.sh` checks that cutting one edge-to-HQ uplink in the compose
stack leaves the other two flowing.

It starts only `redpanda-hq`, the three edge brokers, `toxiproxy` and the three
`edge-hq-bridge-0N` services (`redpanda-init` comes with them as a dependency),
under a unique compose project name. A generated override file, written to a
temp dir, pins the images (redpanda `latest`, connect `4.91.0`, toxiproxy
`2.12.0`), clears every published host port, drops the bridges' fixed
`container_name`, and publishes only toxiproxy's admin port on
`127.0.0.1` with a port Docker picks. Services, listeners, proxies and connect
files are the repo's own. An EXIT trap runs `down -v --remove-orphans`.

Steps:

1. Produce one marked record per edge to `tactical-events`; wait until HQ has all three.
2. Disable `uplink-edge-02` through the toxiproxy admin API.
3. Produce a second marked record on each edge.
4. Assert HQ gets edge-01's and edge-03's second records, and that edge-02's has
   not arrived after the same wait.
5. Re-enable the proxy and report whether edge-02's record arrives.

Step 5 is reported, not asserted. The bridge configs set `max_retries: 0`. In
the Connect `kafka` output that means there is no limit on retries, not that a
failed write is dropped: the write is retried with backoff, and a batch that
gives up is handed back to the input, which sends it again. So a record produced
while the link is down is expected to be held and delivered after the restore,
and it can arrive more than once. The script prints `PASS` with the number of
copies HQ holds if it arrives, and an `INFO` line with the bridge's recent log
if it has not arrived within the wait; neither changes the exit code.

Each wait is 60 seconds (override with `WAIT=`). Needs docker compose v2.24 or
later (for `!reset` and `!override`), `curl`, and the images already pulled;
nothing is pulled.

The test starts containers and publishes a loopback port. On a shared test
machine it must run under that machine's test lock.

    bash tests/compose_uplinks/sever_one_uplink.sh
