import { describe, expect, it } from 'vitest';
import {
  CONFIG_BANDS, LOGISTICS_BANDS, SEVERITY_FILTERS, classifySeverity, matchesSeverityFilter,
  type SeverityFilter,
} from '../eventSeverity';

describe('classifySeverity', () => {
  const rows: Array<[string | null, string, string]> = [
    ['LOGISTICS_SEVERITY_CRITICAL', 'logistics', 'critical'],
    ['LOGISTICS_SEVERITY_NON_OPERATIONAL', 'logistics', 'critical'],
    ['LOGISTICS_SEVERITY_DEGRADED', 'logistics', 'degraded'],
    ['LOGISTICS_SEVERITY_OK', 'logistics', 'ok'],
    ['CONFIG_STATUS_NOT_MISSION_CAPABLE', 'config', 'deviates'],
    ['CONFIG_STATUS_MAJOR_DISCREPANCY', 'config', 'deviates'],
    ['CONFIG_STATUS_MINOR_DISCREPANCY', 'config', 'deviates'],
    ['CONFIG_STATUS_IN_COMPLIANCE', 'config', 'ok'],
    ['LOGISTICS_SEVERITY_UNSPECIFIED', 'unknown', 'not_reported'],
    ['CONFIG_STATUS_UNSPECIFIED', 'unknown', 'not_reported'],
    [null, 'unknown', 'not_reported'],
    ['SOMETHING_ELSE_CRITICAL', 'unknown', 'not_reported'],
  ];
  it.each(rows)('%s -> %s / %s, raw kept', (raw, axis, band) => {
    expect(classifySeverity(raw)).toEqual({ axis, band, raw });
  });
});

describe('matchesSeverityFilter', () => {
  const log = classifySeverity('LOGISTICS_SEVERITY_DEGRADED');
  const cfg = classifySeverity('CONFIG_STATUS_MAJOR_DISCREPANCY');
  const none = classifySeverity(null);

  it('ALL matches everything, including not reported', () => {
    expect([log, cfg, none].every((c) => matchesSeverityFilter('ALL', c))).toBe(true);
  });
  it('a logistics filter never matches a config event', () => {
    expect(matchesSeverityFilter('LOGISTICS_DEGRADED', log)).toBe(true);
    expect(matchesSeverityFilter('LOGISTICS_DEGRADED', cfg)).toBe(false);
    expect(matchesSeverityFilter('LOGISTICS_CRITICAL', classifySeverity('LOGISTICS_SEVERITY_NON_OPERATIONAL'))).toBe(true);
  });
  it('config deviates matches only config deviations', () => {
    expect(matchesSeverityFilter('CONFIG_DEVIATES', cfg)).toBe(true);
    expect(matchesSeverityFilter('CONFIG_DEVIATES', log)).toBe(false);
    expect(matchesSeverityFilter('CONFIG_DEVIATES', none)).toBe(false);
  });
});

describe('bare severity tokens', () => {
  it('keeps the two vocabularies disjoint', () => {
    const overlap = Object.keys(LOGISTICS_BANDS).filter((k) => k in CONFIG_BANDS);
    expect(overlap).toEqual([]);
  });

  it.each([
    ['CRITICAL', 'critical'],
    ['NON_OPERATIONAL', 'critical'],
    ['DEGRADED', 'degraded'],
    ['OK', 'ok'],
    ['NOMINAL', 'ok'],
  ])('bare %s is a logistics band', (tok, band) => {
    expect(classifySeverity(tok)).toEqual({ axis: 'logistics', band, raw: tok });
  });

  it.each([
    ['NOT_MISSION_CAPABLE', 'deviates'],
    ['MAJOR_DISCREPANCY', 'deviates'],
    ['MINOR_DISCREPANCY', 'deviates'],
    ['IN_COMPLIANCE', 'ok'],
  ])('bare %s is a config band', (tok, band) => {
    expect(classifySeverity(tok)).toEqual({ axis: 'config', band, raw: tok });
  });

  it('handles lower case and whitespace, keeping raw unchanged', () => {
    expect(classifySeverity('  critical ')).toEqual({ axis: 'logistics', band: 'critical', raw: '  critical ' });
    expect(classifySeverity('in_compliance')).toMatchObject({ axis: 'config', band: 'ok' });
  });

  it.each(['MAJOR', 'MINOR', 'WARNING', '', 'SOME_OTHER_CRITICAL', 'FOO_BAR'])(
    '%j stays unknown / not_reported',
    (tok) => {
      expect(classifySeverity(tok)).toEqual({ axis: 'unknown', band: 'not_reported', raw: tok });
    },
  );

  it('a not_reported row matches no filter option except ALL', () => {
    const c = classifySeverity('MAJOR');
    const matching = SEVERITY_FILTERS.map((f) => f.value as SeverityFilter)
      .filter((f) => matchesSeverityFilter(f, c));
    expect(matching).toEqual(['ALL']);
  });
});
