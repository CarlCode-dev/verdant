import { connection, NextResponse } from "next/server";
import { fetchIncidents } from "@/lib/incidents";

export async function GET() {
  await connection();
  return NextResponse.json(await fetchIncidents());
}
