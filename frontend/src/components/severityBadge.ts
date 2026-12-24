export function severityBadge(sev: string | undefined): { label: string; cls: string } {
  switch (sev) {
    case 'LOGISTICS_SEVERITY_OK':
      return { label: 'OK', cls: 'bg-emerald-500/20 text-emerald-400 border-emerald-500/50' };
    case 'LOGISTICS_SEVERITY_DEGRADED':
      return { label: 'DEGRADED', cls: 'bg-amber-500/20 text-amber-400 border-amber-500/50' };
    case 'LOGISTICS_SEVERITY_CRITICAL':
      return { label: 'CRITICAL', cls: 'bg-rose-500/20 text-rose-400 border-rose-500/50' };
    case 'LOGISTICS_SEVERITY_NON_OPERATIONAL':
      return { label: 'NON-OPERATIONAL', cls: 'bg-rose-700/30 text-rose-300 border-rose-700/60' };
    default:
      return { label: 'NO LOGISTICS STATE', cls: 'bg-slate-700/40 text-slate-400 border-slate-600' };
  }
}
