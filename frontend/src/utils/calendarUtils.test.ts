import { describe, expect, it } from "vitest";
import { airInstant, episodeAirInstant, hasAirTime } from "./calendarUtils";

const show = { air_time: "21:00", air_timezone: "America/New_York" };

describe("episode air times", () => {
  it("prefers the episode's exact time over the show's", () => {
    const ep = { air_date: "2026-12-10", air_at: "2026-12-11T02:30:00Z", showData: show };
    expect(episodeAirInstant(ep)?.toISOString()).toBe("2026-12-11T02:30:00.000Z");
  });

  it("falls back to the show's air time on its zone", () => {
    const ep = { air_date: "2026-12-10", air_at: null, showData: show };
    expect(episodeAirInstant(ep)?.toISOString()).toBe("2026-12-11T02:00:00.000Z");
  });

  it("an exact time counts as timed on a show with none", () => {
    const untimed = { air_time: null, air_timezone: null };
    expect(hasAirTime({ air_date: "2026-12-10", air_at: "2026-12-10T08:00:00Z", showData: untimed })).toBe(true);
    expect(hasAirTime({ air_date: "2026-12-10", showData: untimed })).toBe(false);
  });

  it("ignores an unparseable exact time", () => {
    expect(airInstant("2026-12-10", "21:00", "America/New_York", "not a date")?.toISOString()).toBe(
      "2026-12-11T02:00:00.000Z",
    );
  });
});
