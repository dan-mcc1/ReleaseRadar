import { useEffect, useState, type ReactNode } from "react";
import { usePageTitle } from "../hooks/usePageTitle";
import {
  useAdminJobs,
  useJobShows,
  useRetryJob,
  useRunJob,
  type AdminJob,
  type FailedJob,
  type JobShow,
  type JobsOverview,
} from "../hooks/api/useAdminJobs";
import AdminLayout, { ADM, Btn, TopBar } from "../components/AdminLayout";
import ConfirmButton from "../components/admin/ConfirmButton";

const muted = { fontFamily: ADM.sans, fontSize: 12, color: ADM.textMuted, margin: 0 } as const;
const row = {
  display: "grid",
  columnGap: 16,
  alignItems: "center",
  padding: "10px 14px",
  borderBottom: `1px solid ${ADM.border}`,
} as const;

function when(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "numeric",
    minute: "2-digit",
  });
}

function Notice({ children }: { children: ReactNode }) {
  return (
    <p
      role="status"
      style={{
        margin: 0,
        padding: "8px 12px",
        borderRadius: 6,
        background: ADM.amberSoft,
        color: ADM.amber,
        fontFamily: ADM.sans,
        fontSize: 12.5,
      }}
    >
      {children}
    </p>
  );
}

function progress(job: AdminJob): string | null {
  if (job.queued_left && job.starts_at) return `${job.queued_left} waiting, starting ${when(job.starts_at)}`;
  if (job.queued_left) return `Going now, ${job.queued_left} left`;
  if (job.active) return job.active > 1 ? `Going now, ${job.active} left` : "Going now";
  return null;
}

/** Find a tracked show by name and pick it. */
function ShowPicker({ picked, onPick }: { picked: JobShow | null; onPick: (s: JobShow | null) => void }) {
  const [text, setText] = useState("");
  const [search, setSearch] = useState("");
  useEffect(() => {
    const t = setTimeout(() => setSearch(text.trim()), 300);
    return () => clearTimeout(t);
  }, [text]);
  const { data: shows, isError } = useJobShows(search);
  const label = (s: JobShow) => (s.year ? `${s.name} (${s.year})` : s.name);

  if (picked) {
    return (
      <div style={{ marginTop: 6, display: "flex", gap: 8, alignItems: "center" }}>
        <span style={{ fontFamily: ADM.sans, fontSize: 12.5, color: ADM.text }}>{label(picked)}</span>
        <Btn size="xs" color="ghost" onClick={() => onPick(null)}>
          Change
        </Btn>
      </div>
    );
  }
  return (
    <div style={{ marginTop: 6 }}>
      <input
        type="search"
        aria-label="Find a tracked show"
        placeholder="Find a tracked show…"
        value={text}
        maxLength={100}
        onChange={(e) => setText(e.target.value)}
        style={{
          width: 240,
          padding: "5px 8px",
          background: ADM.bg,
          border: `1px solid ${ADM.borderStrong}`,
          borderRadius: 4,
          color: ADM.text,
          fontFamily: ADM.sans,
          fontSize: 12.5,
        }}
      />
      {search && isError && <p style={{ ...muted, marginTop: 6 }}>Couldn't search. Try again.</p>}
      {search && shows?.length === 0 && (
        <p style={{ ...muted, marginTop: 6 }}>Nobody tracks a show with that name.</p>
      )}
      {search && !!shows?.length && (
        <div style={{ display: "flex", flexWrap: "wrap", gap: 6, marginTop: 6 }}>
          {shows.map((s) => (
            <Btn key={s.id} size="xs" color="ghost" style={{ textTransform: "none" }} onClick={() => onPick(s)}>
              {label(s)}
            </Btn>
          ))}
        </div>
      )}
    </div>
  );
}

function JobRow({ job, queueOn }: { job: AdminJob; queueOn: boolean }) {
  const [show, setShow] = useState<JobShow | null>(null);
  const run = useRunJob();
  const needsShow = job.task === "refresh_show";
  const going = progress(job);
  return (
    <li style={{ ...row, gridTemplateColumns: "minmax(260px, 1fr) 190px 130px 270px" }}>
      <div>
        <h3 style={{ margin: 0, fontFamily: ADM.sans, fontSize: 13, fontWeight: 600, color: ADM.text }}>
          {job.label}
        </h3>
        <p style={muted}>{job.description}</p>
        {needsShow && <ShowPicker picked={show} onPick={setShow} />}
      </div>
      <p style={{ ...muted, color: going ? ADM.primary : job.last_run?.ok === false ? ADM.rose : ADM.textMuted }}>
        {going ??
          (job.last_run
            ? `${job.last_run.ok ? "Finished" : "Failed"} ${when(job.last_run.finished_at)}`
            : "None in the last week")}
      </p>
      <p style={muted}>{job.next_run_at ? when(job.next_run_at) : "Only by hand"}</p>
      <div style={{ textAlign: "right" }}>
        <ConfirmButton
          label="Run"
          warning={job.warning}
          disabled={
            !queueOn || job.off || run.isPending || (needsShow ? !show : !!going)
          }
          onConfirm={() => run.mutate({ task: job.task, show_id: show?.id })}
        />
        {job.off && <p style={{ ...muted, marginTop: 4 }}>Turned off on the server</p>}
        {run.isError && (
          <p role="alert" style={{ ...muted, marginTop: 4, color: ADM.rose }}>
            {run.error.message}
          </p>
        )}
        {run.data && !run.isPending && (
          <p role="status" style={{ ...muted, marginTop: 4 }}>
            {run.data.queued ? "Started" : "It's already going"}
          </p>
        )}
      </div>
    </li>
  );
}

function FailedRow({ job, queueOn }: { job: FailedJob; queueOn: boolean }) {
  const retry = useRetryJob();
  return (
    <li style={{ ...row, gridTemplateColumns: "minmax(200px, 1fr) minmax(200px, 2fr) 130px 270px" }}>
      <div>
        <h3 style={{ margin: 0, fontFamily: ADM.sans, fontSize: 13, fontWeight: 600, color: ADM.text }}>
          {job.label}
        </h3>
        {job.about && <p style={muted}>{job.about}</p>}
      </div>
      <p style={{ ...muted, fontFamily: ADM.mono, fontSize: 11, overflowWrap: "anywhere" }}>
        {job.error || "No error message"}
      </p>
      <p style={muted}>{when(job.finished_at)}</p>
      <div style={{ textAlign: "right" }}>
        <ConfirmButton
          label="Retry"
          warning={job.may_send ? "This can send an email or notification, maybe late." : null}
          disabled={!queueOn || retry.isPending}
          onConfirm={() => retry.mutate(job.id)}
        />
        {retry.isError && (
          <p role="alert" style={{ ...muted, marginTop: 4, color: ADM.rose }}>
            {retry.error.message}
          </p>
        )}
        {retry.data?.queued === false && !retry.isPending && (
          <p role="status" style={{ ...muted, marginTop: 4 }}>
            It's already going
          </p>
        )}
      </div>
    </li>
  );
}

function Columns({ names, grid }: { names: string[]; grid: string }) {
  return (
    <div
      aria-hidden
      style={{
        ...row,
        gridTemplateColumns: grid,
        padding: "7px 14px",
        background: ADM.surface2,
        fontFamily: ADM.mono,
        fontSize: 10,
        letterSpacing: "0.08em",
        color: ADM.textMuted,
      }}
    >
      {names.map((n, i) => (
        <span key={n} style={{ textAlign: i === names.length - 1 ? "right" : "left" }}>
          {n}
        </span>
      ))}
    </div>
  );
}

function Overview({ data }: { data: JobsOverview }) {
  const panel = {
    listStyle: "none",
    margin: 0,
    padding: 0,
    border: `1px solid ${ADM.border}`,
    borderRadius: 8,
    overflow: "hidden",
    background: ADM.surface,
  } as const;
  const title = { margin: "0 0 8px", fontFamily: ADM.sans, fontSize: 14, fontWeight: 600, color: ADM.text } as const;
  return (
    <>
      <p style={muted}>
        API version{" "}
        <span style={{ fontFamily: ADM.mono, color: ADM.text }}>{data.version?.slice(0, 7) ?? "unknown"}</span>,
        running since {when(data.started_at)}
      </p>
      {!data.queue_on && (
        <Notice>The job queue is off on this server, so jobs can't run. Set RUN_JOB_QUEUE to true to turn it on.</Notice>
      )}
      <section>
        <h2 style={title}>Run a job</h2>
        <div style={panel}>
          <Columns names={["JOB", "LAST RUN", "NEXT RUN", "RUN NOW"]} grid="minmax(260px, 1fr) 190px 130px 270px" />
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {data.jobs.map((j) => (
              <JobRow key={j.task} job={j} queueOn={data.queue_on} />
            ))}
          </ul>
        </div>
      </section>
      <section>
        <h2 style={title}>Failed in the last 30 days</h2>
        {data.failed.length === 0 ? (
          <p style={muted}>Nothing has failed.</p>
        ) : (
          <div style={panel}>
            <Columns
              names={["JOB", "ERROR", "FAILED", "TRY AGAIN"]}
              grid="minmax(200px, 1fr) minmax(200px, 2fr) 130px 270px"
            />
            <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
              {data.failed.map((j) => (
                <FailedRow key={j.id} job={j} queueOn={data.queue_on} />
              ))}
            </ul>
          </div>
        )}
      </section>
      {data.totals && <section>
        <h2 style={title}>How many ran</h2>
        {data.totals.length === 0 ? (
          <p style={muted}>Nothing has run in the last 30 days.</p>
        ) : (
          <div style={panel}>
            <table style={{ width: "100%", borderCollapse: "collapse", fontVariantNumeric: "tabular-nums" }}>
              <thead>
                <tr style={{ background: ADM.surface2 }}>
                  {["Job", "Today", "7 days", "30 days", "Failed in 30 days"].map((name, i) => (
                    <th key={name} scope="col" style={{ ...muted, padding: "7px 14px", fontWeight: 500, textAlign: i ? "right" : "left" }}>
                      {name}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {data.totals.map((t) => (
                  <tr key={t.task} style={{ borderTop: `1px solid ${ADM.border}` }}>
                    <th scope="row" style={{ ...muted, padding: "7px 14px", fontWeight: 500, color: ADM.text, textAlign: "left" }}>
                      {t.label}
                    </th>
                    {[t.today, t.week, t.month, t.failed].map((n, i) => (
                      <td key={i} style={{ ...muted, padding: "7px 14px", textAlign: "right", color: i === 3 && n ? ADM.rose : ADM.textMuted }}>
                        {n.toLocaleString()}
                      </td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>}
    </>
  );
}

export default function AdminJobsPage() {
  usePageTitle("Jobs — Admin");
  const { data, isError, isFetching, refetch } = useAdminJobs();
  return (
    <AdminLayout>
      <TopBar
        crumb="ADMIN /"
        title="Jobs"
        actions={
          <Btn color="ghost" size="xs" onClick={() => refetch()} disabled={isFetching}>
            REFRESH ↻
          </Btn>
        }
      />
      <div style={{ flex: 1, overflowY: "auto", padding: 18, display: "flex", flexDirection: "column", gap: 18 }}>
        {isError && <Notice>Couldn't load the jobs. Refresh to try again.</Notice>}
        {data ? <Overview data={data} /> : !isError && <p style={muted}>Loading…</p>}
      </div>
    </AdminLayout>
  );
}
