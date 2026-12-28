import { useUsageSummary } from "../../hooks/api/useAdminUsage";
import { ADM, Kpi } from "../AdminLayout";
import { formatDay } from "./usageFormat";

/** Is anyone using the app? Totals without admins and accounts marked
 * "don't count", at the top of the Console and Users pages. */
export default function UsageSummary() {
  const { data, isError } = useUsageSummary();
  const value = (n: number | undefined) => n ?? (isError ? "?" : "…");
  return (
    <section aria-label="Usage" style={{ padding: "14px 18px 8px", flexShrink: 0 }}>
      <div style={{ display: "grid", gridTemplateColumns: "repeat(4, 1fr)", gap: 8 }}>
        <Kpi label="Real users" value={value(data?.real_users)} sub="without admins and don't-counts" />
        <Kpi
          label="Used it this week"
          value={value(data?.used_this_week)}
          sub="opened it or added something"
          color={data?.used_this_week ? ADM.primary : undefined}
        />
        <Kpi label="Came back" value={value(data?.came_back)} sub="after the day they joined" />
        <Kpi label="Never added anything" value={value(data?.never_added)} sub="signed up only" />
      </div>
      <p style={{ margin: "8px 0 0", fontFamily: ADM.mono, fontSize: 10.5, color: ADM.textMuted }}>
        {isError
          ? "Couldn't load usage. Refresh to try again."
          : data?.visits_since
            ? `Visits are counted from ${formatDay(data.visits_since)}. Before that, only things people added.`
            : "No visits recorded yet, so this only counts things people added."}
      </p>
    </section>
  );
}
