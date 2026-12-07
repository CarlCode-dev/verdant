import Hero from "@/components/Hero";
import IncidentTimeline from "@/components/IncidentTimeline";
import StatusCards from "@/components/StatusCards";
import TechStrip from "@/components/TechStrip";

export default function Home() {
  return (
    <main className="flex flex-1 flex-col justify-center">
      <Hero />
      <StatusCards />
      <IncidentTimeline />
      <TechStrip />
    </main>
  );
}
