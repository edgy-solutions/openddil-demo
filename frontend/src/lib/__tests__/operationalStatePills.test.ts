// Pin the proto enum-name → pill mapping. The bug we caught in
// commit a96a226 was exactly this: GroundDiagnosticsCard had cases for
// 'POWER_STATE_OPERATE' and 'HEALTH_STATE_OK' which don't exist in the
// proto (proto says POWER_STATE_ON and HEALTH_STATE_NOMINAL). Every
// healthy sensor rendered the '—' fallback pill instead of green.
// These tests fail loud if someone reintroduces the wrong enum name OR
// drops a valid one.
import { describe, expect, it } from 'vitest';
import {
  powerPill, modePill, healthPill,
  NOT_REPORTED,
  PILL_OK, PILL_AMBER, PILL_RED, PILL_CYAN, PILL_SLATE,
} from '../operationalStatePills';

describe('powerPill — POWER_STATE_* enum mapping', () => {
  // Each test asserts both label AND class, so a regression that only
  // shifts the color (e.g. POWER_STATE_OFF accidentally goes to amber
  // instead of red) is caught.
  it('POWER_STATE_OFF -> red OFF', () => {
    expect(powerPill('POWER_STATE_OFF')).toEqual({ label: 'OFF', cls: PILL_RED });
  });
  it('POWER_STATE_SHUTTING_DOWN -> red SHUTTING DOWN', () => {
    expect(powerPill('POWER_STATE_SHUTTING_DOWN')).toEqual({ label: 'SHUTTING DOWN', cls: PILL_RED });
  });
  it('POWER_STATE_MAINTENANCE -> amber MAINTENANCE', () => {
    expect(powerPill('POWER_STATE_MAINTENANCE')).toEqual({ label: 'MAINTENANCE', cls: PILL_AMBER });
  });
  it('POWER_STATE_STANDBY -> slate STANDBY', () => {
    expect(powerPill('POWER_STATE_STANDBY')).toEqual({ label: 'STANDBY', cls: PILL_SLATE });
  });
  it('POWER_STATE_ON -> green ON (NOT POWER_STATE_OPERATE — that proto name does not exist)', () => {
    expect(powerPill('POWER_STATE_ON')).toEqual({ label: 'ON', cls: PILL_OK });
  });
  it('the wrong enum name POWER_STATE_OPERATE falls through to an amber pill with its short form', () => {
    // This is the regression test for the actual bug from commit 83d72c1.
    // If the case is reintroduced under POWER_STATE_OPERATE, this assertion
    // fails: it expects the wrong name to NOT match.
    expect(powerPill('POWER_STATE_OPERATE')).toEqual({ label: 'OPERATE', cls: PILL_AMBER });
  });
  it('null -> NOT REPORTED', () => {
    expect(powerPill(null)).toEqual(NOT_REPORTED);
  });
  it('UNSPECIFIED -> NOT REPORTED (proto-default)', () => {
    expect(powerPill('POWER_STATE_UNSPECIFIED')).toEqual(NOT_REPORTED);
  });
});

describe('modePill — FUNCTIONAL_MODE_* enum mapping', () => {
  it('FUNCTIONAL_MODE_IDLE -> slate IDLE', () => {
    expect(modePill('FUNCTIONAL_MODE_IDLE')).toEqual({ label: 'IDLE', cls: PILL_SLATE });
  });
  it('FUNCTIONAL_MODE_ACTIVE -> green ACTIVE', () => {
    expect(modePill('FUNCTIONAL_MODE_ACTIVE')).toEqual({ label: 'ACTIVE', cls: PILL_OK });
  });
  it('FUNCTIONAL_MODE_RECEIVE_ONLY -> cyan', () => {
    expect(modePill('FUNCTIONAL_MODE_RECEIVE_ONLY')).toEqual({ label: 'RECEIVE ONLY', cls: PILL_CYAN });
  });
  it('FUNCTIONAL_MODE_TRANSMIT_ONLY -> cyan', () => {
    expect(modePill('FUNCTIONAL_MODE_TRANSMIT_ONLY')).toEqual({ label: 'TRANSMIT ONLY', cls: PILL_CYAN });
  });
  it('FUNCTIONAL_MODE_SCAN -> green', () => {
    expect(modePill('FUNCTIONAL_MODE_SCAN')).toEqual({ label: 'SCAN', cls: PILL_OK });
  });
  it('FUNCTIONAL_MODE_TRACK -> green', () => {
    expect(modePill('FUNCTIONAL_MODE_TRACK')).toEqual({ label: 'TRACK', cls: PILL_OK });
  });
  it('null -> NOT REPORTED', () => {
    expect(modePill(null)).toEqual(NOT_REPORTED);
  });
});

describe('healthPill — HEALTH_STATE_* enum mapping', () => {
  it('HEALTH_STATE_NOMINAL -> green NOMINAL (NOT HEALTH_STATE_OK)', () => {
    expect(healthPill('HEALTH_STATE_NOMINAL')).toEqual({ label: 'NOMINAL', cls: PILL_OK });
  });
  it('HEALTH_STATE_DEGRADED -> amber', () => {
    expect(healthPill('HEALTH_STATE_DEGRADED')).toEqual({ label: 'DEGRADED', cls: PILL_AMBER });
  });
  it('HEALTH_STATE_FAULT -> red', () => {
    expect(healthPill('HEALTH_STATE_FAULT')).toEqual({ label: 'FAULT', cls: PILL_RED });
  });
  it('HEALTH_STATE_FAILED -> red', () => {
    expect(healthPill('HEALTH_STATE_FAILED')).toEqual({ label: 'FAILED', cls: PILL_RED });
  });
  it('the wrong enum name HEALTH_STATE_OK falls through to an amber pill with its short form', () => {
    // Companion regression test to powerPill's POWER_STATE_OPERATE case.
    expect(healthPill('HEALTH_STATE_OK')).toEqual({ label: 'OK', cls: PILL_AMBER });
  });
  it('null -> NOT REPORTED', () => {
    expect(healthPill(null)).toEqual(NOT_REPORTED);
  });
});

// Sanity: severity-aligned color constants haven't been silently swapped.
// If someone renames PILL_OK to point at the amber class, every other
// downstream check fails — but this catches it directly with a one-line
// readable assertion.
describe('PILL_* color constants are stable severity anchors', () => {
  it('PILL_OK uses the emerald palette', () => {
    expect(PILL_OK).toContain('emerald');
  });
  it('PILL_AMBER uses the amber palette', () => {
    expect(PILL_AMBER).toContain('amber');
  });
  it('PILL_RED uses the rose palette', () => {
    expect(PILL_RED).toContain('rose');
  });
  it('PILL_CYAN uses the cyan palette', () => {
    expect(PILL_CYAN).toContain('cyan');
  });
  it('PILL_SLATE uses the slate palette', () => {
    expect(PILL_SLATE).toContain('slate');
  });
});

describe('NOT REPORTED is distinct from nominal', () => {
  it('every axis gives NOT REPORTED for null and for UNSPECIFIED', () => {
    for (const pill of [
      powerPill(null), modePill(null), healthPill(null),
      powerPill('POWER_STATE_UNSPECIFIED'),
      modePill('FUNCTIONAL_MODE_UNSPECIFIED'),
      healthPill('HEALTH_STATE_UNSPECIFIED'),
    ]) {
      expect(pill).toEqual(NOT_REPORTED);
    }
    expect(NOT_REPORTED.label).toBe('NOT REPORTED');
    expect(NOT_REPORTED.title).toBe('source made no claim');
    expect(NOT_REPORTED.cls).toContain('border-dashed');
    expect(NOT_REPORTED.cls).toContain('italic');
  });
  it('its label differs from the nominal pill and it is not green', () => {
    expect(healthPill(null).label).not.toBe(healthPill('HEALTH_STATE_NOMINAL').label);
    expect(NOT_REPORTED.cls).not.toContain('emerald');
  });
  it('an unknown token is amber with its short form, on each axis', () => {
    expect(modePill('FUNCTIONAL_MODE_STANDOFF')).toEqual({ label: 'STANDOFF', cls: PILL_AMBER });
    expect(healthPill('HEALTH_STATE_LIMPING')).toEqual({ label: 'LIMPING', cls: PILL_AMBER });
    expect(powerPill('SOMETHING')).toEqual({ label: 'SOMETHING', cls: PILL_AMBER });
  });
});
