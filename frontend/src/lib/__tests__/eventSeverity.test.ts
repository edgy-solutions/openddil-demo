import { describe, expect, it } from 'vitest';
import { classifySeverity, matchesSeverityFilter } from '../eventSeverity';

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
