export type Incident = {
  id: number;
  title: string;
  description: string;
  source: "manual" | "automation";
  timestamp: string;
  resolved_at: string | null;
  recovery_seconds: number | null;
};

export type IncidentFeed = {
  state: "online" | "offline";
  incidents: Incident[];
  checkedAt: string;
};

export type IncidentSummary = {
  total: number;
  automated: number;
  autoResolved: number;
  open: number;
  medianRecoverySeconds: number | null;
  fastestRecoverySeconds: number | null;
};

const LIMIT = 100;

export async function fetchIncidents(): Promise<IncidentFeed> {
  const base = process.env.VERDANT_URL;
  const checkedAt = new Date().toISOString();
  if (!base) return { state: "offline", incidents: [], checkedAt };
  try {
    const res = await fetch(`${base}/incidents?limit=${LIMIT}`, {
      signal: AbortSignal.timeout(4000),
      cache: "no-store",
    });
    if (!res.ok) return { state: "offline", incidents: [], checkedAt };
    const incidents: Incident[] = await res.json();
    return { state: "online", incidents, checkedAt };
  } catch {
    return { state: "offline", incidents: [], checkedAt };
  }
}

function median(values: number[]): number | null {
  if (values.length === 0) return null;
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2;
}

/** Recovery stats over automation incidents that were actually resolved. */
export function summarize(incidents: Incident[]): IncidentSummary {
  const automated = incidents.filter((i) => i.source === "automation");
  const recoveries = automated
    .map((i) => i.recovery_seconds)
    .filter((s): s is number => s !== null);
  return {
    total: incidents.length,
    automated: automated.length,
    autoResolved: recoveries.length,
    open: incidents.filter((i) => i.resolved_at === null).length,
    medianRecoverySeconds: median(recoveries),
    fastestRecoverySeconds: recoveries.length ? Math.min(...recoveries) : null,
  };
}

export function formatDuration(seconds: number | null): string {
  if (seconds === null) return "—";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  const m = Math.floor(seconds / 60);
  const s = Math.round(seconds % 60);
  return s ? `${m}m ${s}s` : `${m}m`;
}
