import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  auth: { currentUser: null as unknown },
  listeners: new Set<(user: unknown) => void>(),
  // The app's user row; null until /user/create makes it.
  row: null as Record<string, unknown> | null,
  // The username the server gives the account; null when it has no email.
  username: null as string | null,
  createFails: false,
  banned: false,
}));

const firebaseUser = {
  uid: "u1",
  email: "a@example.com",
  emailVerified: true,
  getIdToken: async () => "token",
};

vi.mock("./firebase", () => ({ auth: h.auth, firebaseApp: {} }));
vi.mock("firebase/auth", async (original) => ({
  ...(await original<typeof import("firebase/auth")>()),
  onAuthStateChanged: (_auth: unknown, cb: (user: unknown) => void) => {
    h.listeners.add(cb);
    queueMicrotask(() => cb(h.auth.currentUser));
    return () => h.listeners.delete(cb);
  },
  signOut: async () => {
    h.auth.currentUser = null;
    h.listeners.forEach((cb) => cb(null));
  },
  signInWithPopup: async () => {
    h.auth.currentUser = firebaseUser;
    h.listeners.forEach((cb) => cb(firebaseUser));
    return { user: firebaseUser };
  },
}));
vi.mock("./components/InstallBanner", () => ({ default: () => null }));
vi.mock("./components/NavBar", () => ({ default: () => null }));
vi.mock("./components/SpotlightTourImpl", () => ({ default: () => <div>welcome tour</div> }));
vi.mock("./pages/CalendarPage", () => ({ default: () => <div>calendar page</div> }));

import App from "./App";

const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms));

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

async function fakeApi(input: RequestInfo | URL, init?: RequestInit) {
  const url = String(input);
  if (url.includes("/user/account-status")) {
    await wait(30);
    return json({ is_banned: h.banned, is_suspended: false });
  }
  if (url.includes("/user/check-email-banned")) return json({ banned: false });
  if (url.includes("/user/check-username")) {
    return json({ available: true });
  }
  if (url.includes("/user/create")) {
    await wait(60);
    if (h.createFails) return json({}, 500);
    h.row ??= { id: "u1", email: "a@example.com", username: h.username, onboarding_completed: false };
    return json(h.row);
  }
  if (url.includes("/user/update-username")) {
    h.row = { ...h.row, username: JSON.parse(String(init?.body)).new_username };
    return json(h.row);
  }
  if (url.includes("/user/me")) return h.row ? json(h.row) : json({}, 404);
  return json({});
}

function open(path: string) {
  window.history.pushState({}, "", path);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <App />
    </QueryClientProvider>,
  );
}

async function signInWithGoogle() {
  open("/signIn");
  fireEvent.click(await screen.findByRole("button", { name: /google/i }, { timeout: 5000 }));
  // Long enough for every request to land: the page must survive them.
  await act(() => wait(300));
}

describe("SSO sign-up", () => {
  beforeEach(() => {
    h.auth.currentUser = null;
    h.listeners.clear();
    h.row = null;
    h.username = null;
    h.createFails = false;
    h.banned = false;
    window.scrollTo = vi.fn();
    vi.stubGlobal("fetch", fakeApi);
  });
  afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
  });

  it("goes straight to the app when the server named the account", async () => {
    h.username = "moviefan";
    await signInWithGoogle();
    expect(await screen.findByText("calendar page")).toBeInTheDocument();
  }, 20000);

  it("asks for a username when the server could not name the account", async () => {
    await signInWithGoogle();
    expect(screen.getByText(/choose a username/i)).toBeInTheDocument();
    expect(screen.queryByText("welcome tour")).not.toBeInTheDocument();

    fireEvent.change(screen.getByPlaceholderText(/letters, numbers/i), { target: { value: "new_name" } });
    const button = screen.getByRole("button", { name: "Continue" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    expect(await screen.findByText("calendar page")).toBeInTheDocument();
    expect(await screen.findByText("welcome tour")).toBeInTheDocument();
  }, 20000);

  it("shows the error when creating the account fails", async () => {
    h.createFails = true;
    await signInWithGoogle();
    expect(screen.getByText(/couldn't finish signing you in/i)).toBeInTheDocument();
  }, 20000);

  it("still blocks a banned account", async () => {
    h.banned = true;
    await signInWithGoogle();
    expect(screen.queryByText(/choose a username/i)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /google/i })).not.toBeInTheDocument();
  }, 20000);
});
