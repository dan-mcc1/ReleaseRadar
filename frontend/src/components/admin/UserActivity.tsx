import { useSetUserExcluded, useUserActivity } from "../../hooks/api/useAdminUsage";
import { ADM, Btn } from "../AdminLayout";
import { describeAction, formatDay } from "./usageFormat";

const PROVIDERS: Record<string, string> = {
  password: "Email and password",
  "google.com": "Google",
  "apple.com": "Apple",
  "facebook.com": "Facebook",
  "microsoft.com": "Microsoft",
};

const heading = {
  fontFamily: ADM.mono,
  fontSize: 10,
  color: ADM.textMuted,
  letterSpacing: "0.1em",
  margin: "0 0 6px",
  fontWeight: 400,
} as const;

const line = { fontFamily: ADM.sans, fontSize: 12, color: ADM.text, margin: "0 0 4px" } as const;

interface Props {
  user: { id: string; subscription_tier: string; excluded: boolean };
}

/** What one person has been doing, under their row on the Users page. */
export default function UserActivity({ user }: Props) {
  const { data, isLoading, isError, refetch } = useUserActivity(user.id);
  const exclude = useSetUserExcluded();
  const isAdmin = user.subscription_tier === "admin";

  return (
    <div
      style={{
        display: "grid",
        gridTemplateColumns: "2fr 1fr",
        gap: 18,
        padding: "14px 16px",
        background: ADM.surface2,
        border: `1px solid ${ADM.borderStrong}`,
        borderTop: "none",
      }}
    >
      <section>
        <h3 style={heading}>RECENT ACTIVITY</h3>
        {isLoading ? (
          <p style={line}>Loading…</p>
        ) : isError || !data ? (
          <p style={line}>
            Couldn't load their activity.{" "}
            <Btn size="xs" color="ghost" onClick={() => refetch()}>
              Try again
            </Btn>
          </p>
        ) : data.actions.length === 0 ? (
          <p style={line}>Nothing added or watched yet.</p>
        ) : (
          <ul style={{ listStyle: "none", margin: 0, padding: 0, maxHeight: 260, overflowY: "auto" }}>
            {data.actions.map((a) => (
              <li
                key={`${a.kind}-${a.content_type}-${a.content_id}-${a.at}`}
                style={{
                  display: "grid",
                  gridTemplateColumns: "150px 150px 1fr",
                  gap: 10,
                  padding: "3px 0",
                  fontSize: 12,
                  fontFamily: ADM.sans,
                }}
              >
                <span style={{ color: ADM.textMuted }}>
                  {new Date(a.at).toLocaleString(undefined, {
                    month: "short",
                    day: "numeric",
                    year: "numeric",
                    hour: "numeric",
                    minute: "2-digit",
                  })}
                </span>
                <span style={{ color: ADM.textMuted }}>{describeAction(a)}</span>
                <span style={{ color: ADM.text }}>{a.title ?? `${a.content_type} ${a.content_id}`}</span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <section>
        <h3 style={heading}>SIGN-IN</h3>
        {data &&
          (data.sign_in ? (
            <>
              <p style={line}>
                {data.sign_in.providers.map((p) => PROVIDERS[p] ?? p).join(", ") || "No sign-in method"}
              </p>
              <p style={{ ...line, overflowWrap: "anywhere" }}>
                {data.sign_in.email
                  ? `${data.sign_in.email} (${data.sign_in.email_verified ? "verified" : "not verified"})`
                  : "No email"}
              </p>
            </>
          ) : (
            <p style={line}>Couldn't read this from Firebase.</p>
          ))}

        <h3 style={{ ...heading, marginTop: 14 }}>DAYS THEY OPENED IT</h3>
        {data && (
          <p style={line}>{data.visits.length ? data.visits.map(formatDay).join(" · ") : "None recorded"}</p>
        )}

        <h3 style={{ ...heading, marginTop: 14 }}>USAGE TOTALS</h3>
        {isAdmin ? (
          <p style={line}>Admins are never counted.</p>
        ) : (
          <label style={{ ...line, display: "flex", alignItems: "center", gap: 8, cursor: "pointer" }}>
            <input
              type="checkbox"
              checked={exclude.isPending ? exclude.variables.excluded : user.excluded}
              disabled={exclude.isPending}
              onChange={(e) => exclude.mutate({ userId: user.id, excluded: e.target.checked })}
              style={{ accentColor: ADM.primary }}
            />
            Don't count this account
          </label>
        )}
        {exclude.isError && (
          <p role="alert" style={{ ...line, color: ADM.rose }}>
            Couldn't save that. Try again.
          </p>
        )}
      </section>
    </div>
  );
}
