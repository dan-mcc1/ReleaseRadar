import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "./queryKeys";
import { queryFetch } from "./queryFetch";
import { apiFetch } from "../../utils/apiFetch";
import { useAuthUser } from "../useAuthUser";

export interface AdminJob {
  task: string;
  label: string;
  description: string;
  /** What running it might send; set means ask first. */
  warning: string | null;
  /** Its feature is switched off on the server. */
  off: boolean;
  /** How many are waiting or running. */
  active: number;
  /** How many of the jobs it queued are still to go. */
  queued_left: number;
  /** When those will start, if none has yet. */
  starts_at: string | null;
  /** Null when none finished in the last 7 days. */
  last_run: { ok: boolean; finished_at: string } | null;
  next_run_at: string | null;
}

export interface FailedJob {
  id: number;
  label: string;
  about: string | null;
  error: string;
  finished_at: string;
  may_send: boolean;
}

/** How many of one kind of job finished; days are Eastern and include today. */
export interface JobTotals {
  task: string;
  label: string;
  today: number;
  week: number;
  month: number;
  /** In the last 30 days. */
  failed: number;
}

export interface JobsOverview {
  version: string | null;
  started_at: string;
  queue_on: boolean;
  busy: boolean;
  jobs: AdminJob[];
  failed: FailedJob[];
  /** Missing while the API is still on a version without it. */
  totals?: JobTotals[];
}

export interface JobShow {
  id: number;
  name: string;
  year: number | null;
}

const POLL_MS = 4000;

/** False when it was already waiting or running. */
type Queued = { queued: boolean };

/** POST, throwing the server's own reason when it refuses. */
async function post(path: string, body?: object): Promise<Queued> {
  const res = await apiFetch(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (!res.ok) {
    const detail = (await res.json().catch(() => null))?.detail;
    throw new Error(typeof detail === "string" ? detail : "That didn't work. Try again.");
  }
  return res.json();
}

export function useAdminJobs() {
  const user = useAuthUser();
  return useQuery({
    queryKey: queryKeys.adminJobs(),
    queryFn: ({ signal }) => queryFetch<JobsOverview>("/admin/jobs", { signal }),
    enabled: !!user,
    staleTime: 0,
    // Only while something is going, so an open tab doesn't keep the
    // database awake.
    refetchInterval: (query) => (query.state.data?.busy ? POLL_MS : false),
  });
}

export function useJobShows(search: string) {
  return useQuery({
    queryKey: queryKeys.adminJobShows(search),
    queryFn: ({ signal }) =>
      queryFetch<JobShow[]>(`/admin/jobs/shows?search=${encodeURIComponent(search)}`, { signal }),
    enabled: search !== "",
  });
}

export function useRunJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: { task: string; show_id?: number }) => post("/admin/jobs/run", body),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.adminJobs() }),
  });
}

export function useRetryJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: number) => post(`/admin/jobs/${jobId}/retry`),
    onSettled: () => queryClient.invalidateQueries({ queryKey: queryKeys.adminJobs() }),
  });
}
