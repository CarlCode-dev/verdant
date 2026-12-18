"use client";

import { useEffect, useState } from "react";
import type { IncidentFeed } from "./incidents";

export function useIncidents(intervalMs = 30000) {
  const [feed, setFeed] = useState<IncidentFeed | null>(null);

  useEffect(() => {
    let alive = true;
    const load = async () => {
      try {
        const res = await fetch("/api/incidents", { cache: "no-store" });
        const data: IncidentFeed = await res.json();
        if (alive) setFeed(data);
      } catch {
        if (alive) {
          setFeed({ state: "offline", incidents: [], checkedAt: new Date().toISOString() });
        }
      }
    };
    load();
    const id = setInterval(load, intervalMs);
    return () => {
      alive = false;
      clearInterval(id);
    };
  }, [intervalMs]);

  return feed;
}
