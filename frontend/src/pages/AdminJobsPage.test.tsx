import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  useAdminJobs,
  useJobShows,
  useRetryJob,
  useRunJob,
  type AdminJob,
  type JobsOverview,
} from "../hooks/api/useAdminJobs";
import AdminJobsPage from "./AdminJobsPage";

vi.mock("../hooks/api/useAdminJobs", () => ({
  useAdminJobs: vi.fn(),
  useJobShows: vi.fn(),
  useRunJob: vi.fn(),
  useRetryJob: vi.fn(),
}));
vi.mock("../hooks/api/useUser", () => ({ useUserMe: () => ({ data: undefined }) }));

const runJob = vi.fn();
const retryJob = vi.fn();
const job = (task: string, label: string, more: Partial<AdminJob> = {}): AdminJob => ({
  task, label, description: "", warning: null, off: false, active: 0, queued_left: 0,
  last_run: null, next_run_at: null, ...more,
});

function open(more: Partial<JobsOverview> = {}) {
  vi.mocked(useAdminJobs).mockReturnValue({
    data: {
      version: "abcdef1234", started_at: "2026-12-28T20:00:00Z", queue_on: true, busy: false, failed: [],
      jobs: [
        job("refresh_show", "Refresh one show", { warning: "This can email people." }),
        job("refresh_streaming", "Check streaming", { warning: "This can notify people." }),
        job("update_vote_averages", "Update ratings"),
        job("dispatch_show_refreshes", "Refresh all", { queued_left: 12 }),
      ],
      ...more,
    },
    isError: false, isFetching: false, refetch: vi.fn(),
  } as never);
  render(<MemoryRouter><AdminJobsPage /></MemoryRouter>);
}

const rowOf = (label: string) => within(screen.getByRole("heading", { name: label }).closest("li")!);

beforeEach(() => {
  runJob.mockClear();
  retryJob.mockClear();
  vi.mocked(useRunJob).mockReturnValue({ mutate: runJob, isPending: false, isError: false } as never);
  vi.mocked(useRetryJob).mockReturnValue({ mutate: retryJob, isPending: false, isError: false } as never);
  vi.mocked(useJobShows).mockReturnValue({ data: [{ id: 7, name: "The Bear", year: 2022 }] } as never);
});

describe("AdminJobsPage", () => {
  it("shows the live version", () => {
    open();
    expect(screen.getByText("abcdef1")).toBeInTheDocument();
    expect(screen.getByText("Nothing has failed.")).toBeInTheDocument();
  });

  it("runs a quiet job right away", () => {
    open();
    fireEvent.click(rowOf("Update ratings").getByRole("button", { name: "Run" }));
    expect(runJob).toHaveBeenCalledWith({ task: "update_vote_averages", show_id: undefined });
  });

  it("asks before a job that can email people", () => {
    open();
    const row = rowOf("Check streaming");
    fireEvent.click(row.getByRole("button", { name: "Run" }));
    expect(runJob).not.toHaveBeenCalled();
    expect(row.getByText("This can notify people.")).toBeInTheDocument();
    fireEvent.click(row.getByRole("button", { name: "Cancel" }));
    fireEvent.click(row.getByRole("button", { name: "Run" }));
    fireEvent.click(row.getByRole("button", { name: "Run anyway" }));
    expect(runJob).toHaveBeenCalledTimes(1);
  });

  it("refreshes the show that was picked", async () => {
    open();
    const row = rowOf("Refresh one show");
    expect(row.getByRole("button", { name: "Run" })).toBeDisabled();
    fireEvent.change(row.getByRole("searchbox"), { target: { value: "bear" } });
    fireEvent.click(await row.findByRole("button", { name: "The Bear (2022)" }));
    fireEvent.click(row.getByRole("button", { name: "Run" }));
    fireEvent.click(row.getByRole("button", { name: "Run anyway" }));
    expect(runJob).toHaveBeenCalledWith({ task: "refresh_show", show_id: 7 });
  });

  it("can't start what's already going", () => {
    open();
    const row = rowOf("Refresh all");
    expect(row.getByText("Going now, 12 left")).toBeInTheDocument();
    expect(row.getByRole("button", { name: "Run" })).toBeDisabled();
  });

  it("says so when the queue is off, and runs nothing", () => {
    open({ queue_on: false });
    expect(screen.getByText(/job queue is off/i)).toBeInTheDocument();
    for (const b of screen.getAllByRole("button", { name: "Run" })) expect(b).toBeDisabled();
  });

  it("retries a failed job, asking first if it can send something", () => {
    const failed = { about: null, error: "boom", finished_at: "2026-12-28T20:00:00Z" };
    open({ failed: [
      { ...failed, id: 1, label: "Send digest", about: "@dad", may_send: true },
      { ...failed, id: 2, label: "Prune cache", may_send: false },
    ] });
    fireEvent.click(rowOf("Prune cache").getByRole("button", { name: "Retry" }));
    expect(retryJob).toHaveBeenCalledWith(2);
    const row = rowOf("Send digest");
    fireEvent.click(row.getByRole("button", { name: "Retry" }));
    expect(retryJob).toHaveBeenCalledTimes(1);
    fireEvent.click(row.getByRole("button", { name: "Retry anyway" }));
    expect(retryJob).toHaveBeenCalledWith(1);
  });
});
