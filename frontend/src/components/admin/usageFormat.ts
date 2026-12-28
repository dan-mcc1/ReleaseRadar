import type { UserAction, UserUsage } from "../../hooks/api/useAdminUsage";
import { ADM } from "../AdminLayout";

export const USAGE_STATUS: Record<UserUsage["status"], { label: string; color: string }> = {
  using: { label: "USING IT", color: ADM.primary },
  new: { label: "NEW", color: ADM.blue },
  never_started: { label: "NEVER STARTED", color: ADM.textMuted },
  quiet: { label: "GONE QUIET", color: ADM.amber },
};

/** A "2026-12-28" day as local midnight, not UTC (which is the day before). */
function localDay(day: string): Date {
  return new Date(`${day}T00:00:00`);
}

export function formatDay(day: string): string {
  return localDay(day).toLocaleDateString(undefined, {
    month: "short",
    day: "numeric",
    year: "numeric",
  });
}

export function daysAgo(day: string | null): string {
  if (!day) return "never seen";
  const today = new Date();
  today.setHours(0, 0, 0, 0);
  const days = Math.round((today.getTime() - localDay(day).getTime()) / 86_400_000);
  if (days <= 0) return "today";
  if (days === 1) return "yesterday";
  return days < 60 ? `${days} days ago` : formatDay(day);
}

const VERB: Record<Exclude<UserAction["kind"], "episode">, string> = {
  watchlist: "Added to watchlist",
  watching: "Started watching",
  watched: "Watched",
  favorite: "Favorited",
  review: "Reviewed",
};

export function describeAction(a: UserAction): string {
  if (a.kind === "episode") return `Watched ${a.count} episode${a.count === 1 ? "" : "s"}`;
  return VERB[a.kind];
}
