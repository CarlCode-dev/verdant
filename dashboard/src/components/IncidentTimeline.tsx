"use client";

import { Bot, CheckCircle2, CircleAlert, ListChecks, Timer, User, Zap } from "lucide-react";
import StatCard from "./StatCard";
import { useIncidents } from "@/lib/useIncidents";
import { formatDuration, summarize, type Incident } from "@/lib/incidents";

const SHOWN = 12;

function when(iso: string) {
  return new Date(iso).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function Row({ incident }: { incident: Incident }) {
  const auto = incident.source === "automation";
  const resolved = incident.resolved_at !== null;
  const SourceIcon = auto ? Bot : User;
  return (
    <li className="relative border-l border-cream/10 pb-4 pl-5 last:pb-0">
      <span
        className={`absolute -left-[5px] top-1.5 h-2.5 w-2.5 rounded-full ${
          resolved ? "bg-sage" : "bg-mint/50"
        }`}
      />
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <p className="text-[13px] text-cream">{incident.title}</p>
        <span className="inline-flex items-center gap-1 rounded-full bg-sage/10 px-2 py-0.5 text-[10px] text-mint">
          <SourceIcon size={11} />
          {incident.source}
        </span>
      </div>
      <p className="mt-0.5 text-[11px] text-mint/80">
        {when(incident.timestamp)}
        {" · "}
        {resolved ? (
          <span className="text-sage">
            recovered in {formatDuration(incident.recovery_seconds)}
          </span>
        ) : (
          <span>open</span>
        )}
      </p>
      {incident.description && (
        <p className="mt-1 line-clamp-2 text-[11px] text-mint/60">{incident.description}</p>
      )}
    </li>
  );
}

export default function IncidentTimeline() {
  const feed = useIncidents();
  const summary = summarize(feed?.incidents ?? []);
  const online = feed?.state === "online";
  const dash = "—";

  return (
    <section id="incidents" className="mx-auto w-full max-w-5xl px-7 py-6">
      <h2 className="mb-1 text-center text-sm font-medium text-cream">Incident timeline</h2>
      <p className="mb-4 text-center text-[11px] text-mint/70">
        live from the Incident Logger API: what broke, what the automation did, and
        how long recovery took
      </p>

      <div className="grid grid-cols-2 gap-3 md:grid-cols-4">
        <StatCard icon={ListChecks} label="incidents logged" value={online ? String(summary.total) : dash} />
        <StatCard
          icon={Zap}
          label="fixed by automation"
          value={online ? String(summary.autoResolved) : dash}
          good={online && summary.autoResolved > 0}
        />
        <StatCard
          icon={Timer}
          label="median time to recover"
          value={online ? formatDuration(summary.medianRecoverySeconds) : dash}
          good={online && summary.medianRecoverySeconds !== null}
        />
        <StatCard
          icon={summary.open ? CircleAlert : CheckCircle2}
          label="open incidents"
          value={online ? String(summary.open) : dash}
          good={online && summary.open === 0}
        />
      </div>

      <div className="mt-5 rounded-xl border border-cream/10 bg-cream/5 px-5 py-4">
        {feed === null ? (
          <p className="text-center text-[12px] text-mint">loading…</p>
        ) : !online ? (
          <p className="text-center text-[12px] text-mint">
            Cluster offline: the VM is shut down between demos to save cost, so there
            is no live timeline right now.
          </p>
        ) : feed.incidents.length === 0 ? (
          <p className="text-center text-[12px] text-mint">
            No incidents logged yet. Run the chaos suite to create some.
          </p>
        ) : (
          <ol>
            {feed.incidents.slice(0, SHOWN).map((incident) => (
              <Row key={incident.id} incident={incident} />
            ))}
          </ol>
        )}
      </div>
      {online && summary.total > 0 && (
        <p className="mt-2 text-center text-[11px] text-mint/60">
          stats cover the latest {summary.total} incidents; recovery time runs from
          the alert firing to the alert resolving
        </p>
      )}
    </section>
  );
}
