import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  useSetUserExcluded,
  useUsageSummary,
  useUserActivity,
  type UserActivityData,
} from "../../hooks/api/useAdminUsage";
import UsageSummary from "./UsageSummary";
import UserActivity from "./UserActivity";
import { daysAgo } from "./usageFormat";

vi.mock("../../hooks/api/useAdminUsage", () => ({
  useUsageSummary: vi.fn(),
  useUserActivity: vi.fn(),
  useSetUserExcluded: vi.fn(),
}));

const mutate = vi.fn();
const activity: UserActivityData = {
  sign_in: { providers: ["google.com"], email: "a@example.com", email_verified: true },
  actions: [
    { kind: "episode", content_type: "tv", content_id: 1, title: "The Bear", at: "2026-12-28T20:00:00Z", count: 6 },
    { kind: "watchlist", content_type: "movie", content_id: 2, title: null, at: "2026-12-27T20:00:00Z", count: 1 },
  ],
  visits: ["2026-12-28"],
};

function showUser(data: Partial<UserActivityData> = {}, tier = "free") {
  vi.mocked(useUserActivity).mockReturnValue({ data: { ...activity, ...data } } as never);
  render(<UserActivity user={{ id: "u1", subscription_tier: tier, excluded: false }} />);
}

beforeEach(() => {
  mutate.mockClear();
  vi.mocked(useSetUserExcluded).mockReturnValue({ mutate, isPending: false, isError: false } as never);
});

describe("UsageSummary", () => {
  it("shows the totals and when visits started", () => {
    vi.mocked(useUsageSummary).mockReturnValue({
      data: { real_users: 20, used_this_week: 4, came_back: 6, never_added: 9, visits_since: "2026-12-28" },
      isError: false,
    } as never);
    render(<UsageSummary />);
    for (const n of ["20", "4", "6", "9"]) expect(screen.getByText(n)).toBeInTheDocument();
    expect(screen.getByText(/counted from Dec 28, 2026/)).toBeInTheDocument();
  });

  it("says so when it can't load", () => {
    vi.mocked(useUsageSummary).mockReturnValue({ data: undefined, isError: true } as never);
    render(<UsageSummary />);
    expect(screen.getByText(/couldn't load usage/i)).toBeInTheDocument();
  });
});

describe("UserActivity", () => {
  it("lists what they did, how they sign in and when they visited", () => {
    showUser();
    expect(screen.getByText("Watched 6 episodes")).toBeInTheDocument();
    expect(screen.getByText("The Bear")).toBeInTheDocument();
    expect(screen.getByText("movie 2")).toBeInTheDocument();
    expect(screen.getByText("Google")).toBeInTheDocument();
    expect(screen.getByText("a@example.com (verified)")).toBeInTheDocument();
    expect(screen.getByText("Dec 28, 2026")).toBeInTheDocument();
  });

  it("still shows the rest without Firebase or any activity", () => {
    showUser({ sign_in: null, actions: [], visits: [] });
    expect(screen.getByText(/couldn't read this from firebase/i)).toBeInTheDocument();
    expect(screen.getByText(/nothing added or watched/i)).toBeInTheDocument();
    expect(screen.getByText("None recorded")).toBeInTheDocument();
  });

  it("marks an account as not counted", () => {
    showUser();
    fireEvent.click(screen.getByRole("checkbox", { name: /don't count/i }));
    expect(mutate).toHaveBeenCalledWith({ userId: "u1", excluded: true });
  });

  it("offers no switch for admins", () => {
    showUser({}, "admin");
    expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  });
});

describe("daysAgo", () => {
  it("reads a day as local, not UTC", () => {
    vi.useFakeTimers({ now: new Date(2026, 11, 28, 21, 0) });
    expect(daysAgo("2026-12-28")).toBe("today");
    expect(daysAgo("2026-12-27")).toBe("yesterday");
    expect(daysAgo("2026-12-16")).toBe("12 days ago");
    expect(daysAgo(null)).toBe("never seen");
    vi.useRealTimers();
  });
});
