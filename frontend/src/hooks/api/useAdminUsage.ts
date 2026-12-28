import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { queryKeys } from "./queryKeys";
import { checkedFetch, queryFetch } from "./queryFetch";
import { useAuthUser } from "../useAuthUser";

/** Totals over real users: not admins, not accounts marked "don't count". */
export interface UsageSummary {
  real_users: number;
  used_this_week: number;
  came_back: number;
  never_added: number;
  /** First day visits were recorded; null until there is one. */
  visits_since: string | null;
}

export interface UserUsage {
  status: "using" | "new" | "never_started" | "quiet";
  last_active: string | null;
  active_days: number;
  actions: number;
}

export interface UserAction {
  kind: "watchlist" | "watching" | "watched" | "episode" | "favorite" | "review";
  content_type: string;
  content_id: number;
  title: string | null;
  at: string;
  count: number;
}

export interface UserActivityData {
  /** Null when Firebase couldn't be read. */
  sign_in: { providers: string[]; email: string | null; email_verified: boolean } | null;
  actions: UserAction[];
  visits: string[];
}

export function useUsageSummary() {
  const user = useAuthUser();
  return useQuery({
    queryKey: queryKeys.adminUsage(),
    queryFn: ({ signal }) => queryFetch<UsageSummary>("/admin/usage", { signal }),
    enabled: !!user,
  });
}

/** Reload everything on the admin page that's open. */
export function useRefreshAdmin() {
  const queryClient = useQueryClient();
  return () => queryClient.invalidateQueries({ queryKey: ["admin"] });
}

export function useUserActivity(userId: string) {
  return useQuery({
    queryKey: queryKeys.adminUserActivity(userId),
    queryFn: ({ signal }) =>
      queryFetch<UserActivityData>(`/admin/users/${userId}/activity`, { signal }),
  });
}

export function useSetUserExcluded() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ userId, excluded }: { userId: string; excluded: boolean }) =>
      checkedFetch(`/admin/users/${userId}/exclude`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ excluded }),
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["admin", "users"] });
      queryClient.invalidateQueries({ queryKey: queryKeys.adminUsage() });
    },
  });
}
