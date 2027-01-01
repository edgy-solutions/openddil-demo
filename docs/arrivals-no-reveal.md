# Arrivals lookups: not showing that a hidden correlation exists

Applies to `GET /arrivals`, `GET /arrivals/summary` and `POST /arrivals/declare`
in the gateway. Off by default.

## The switch

| Variable | Default | Meaning |
|---|---|---|
| `OPENDDIL_ARRIVALS_NO_REVEAL` | `false` | `true` turns the behaviour below on. |
| `OPENDDIL_ARRIVALS_TYPED_ROLES` | empty | Roles CSV. Roles allowed to declare a typed-in serial when the switch is on. Meant for roles that see every correlation at the edge. |

With the switch off, nothing changes.

## What it changes when on

- **Lists.** Both lists read `asset_correlation` and `asset_declaration`
  through the viewer's own row filter, as the `asset_fielding` read already is.
  A correlation the viewer is not served no longer takes its serial off
  "expected" (or off "overdue"), in the list or in the summary counts. A
  declaration the viewer is not served no longer hides an undeclared telemetry
  row the viewer is served. Cost: one filtered read per table per request.
- **Declare, typed-in serial.** A role not in `OPENDDIL_ARRIVALS_TYPED_ROLES`
  gets 403, cause `typed-in serials are not open to this role; declare by
  confirming an expected arrival`. A listed role keeps today's 409 for a taken
  serial, whoever holds it.
- **Declare, expect-confirm.** If the serial is taken by a correlation the
  caller is served, the answer stays 409. If it is taken by a correlation the
  caller is not served, the answer is the 404 used for a fielding row that is
  not an open expected arrival (`confirm_serial is not an open expected arrival
  at this edge`, same body keys). The decision line keeps the true reason,
  `serial taken by a correlation the caller is not served`.

## Residual

A caller who sees the expected row in the list and then gets "not open" can
infer that something happened to it. That is the same answer as a withdrawn
expectation, so it is not proof of a correlation.

## Not in this build

- A pending declare (a 202 for every serial the caller cannot see as taken).
  The projector's `asset_correlation` handler upserts by `serial`, so a
  forwarded clash would replace the held row; it needs a pending store the
  gateway does not have.
- The chart value that sets the switch. That is a helm follow-up.
