import { act, cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("@/lib/identity", () => ({ authenticatedFetch: vi.fn() }));
const route = vi.hoisted(() => ({ query: "" }));
vi.mock("@/lib/routing", () => ({ useSearchParams: () => [new URLSearchParams(route.query)] }));
vi.mock("sonner", () => ({ toast: { success: vi.fn(), message: vi.fn(), error: vi.fn() } }));
vi.mock("@/lib/accountsApi", () => ({ getMe: vi.fn(), resendVerification: vi.fn() }));

import { authenticatedFetch } from "@/lib/identity";
import { getMe, resendVerification } from "@/lib/accountsApi";
import userEvent from "@testing-library/user-event";
import { BillingSection } from "./BillingSection";

const BILLING_UNSUBSCRIBED = {
  enabled: true,
  plans: [{ key: "pro", included_credit_usd: 20, max_concurrent_roots: 1, min_seats: 1 }],
  markup_percent: 20,
  default_overage_cap_usd: 50,
  grace_days: 7,
  plan: null,
  seat_status: "none",
  credit: null,
};

function mockRoutes(trial: unknown, trialStatus = 200) {
  vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
    const path = String(url);
    if (path.endsWith("/v1/billing")) {
      return new Response(JSON.stringify(BILLING_UNSUBSCRIBED), { status: 200 });
    }
    if (path.endsWith("/v1/funded-trial")) {
      return new Response(trial === null ? "" : JSON.stringify(trial), { status: trialStatus });
    }
    throw new Error(`unexpected fetch ${path}`);
  });
}

afterEach(() => {
  cleanup();
  vi.resetAllMocks();
  vi.useRealTimers();
  route.query = "";
});

function mockMe(account: Record<string, unknown> | null) {
  vi.mocked(getMe).mockResolvedValue(account as never);
}

describe("BillingSection trial credit", () => {
  it("shows a welcome trial grant to an unsubscribed member", async () => {
    mockRoutes({
      enabled: true,
      status: "active",
      funding: "trial",
      capabilities: ["coding", "compute", "inference"],
      allowance_usd: 3,
      spent_usd: 0.5,
      reserved_usd: 0,
      remaining_usd: 2.5,
      expires_at: Math.floor(new Date("2026-11-15T00:00:00Z").getTime() / 1000),
    });
    render(<BillingSection />);
    const panel = await screen.findByTestId("billing-trial-credit");
    expect(panel).toHaveTextContent("$2.50 of $3.00 remaining");
    expect(panel).toHaveTextContent("expires");
    // Subscribing is still offered alongside the credit.
    expect(screen.getByText(/Subscribe to pro/)).toBeInTheDocument();
  });

  it("hides the panel when no trial grant is active", async () => {
    mockRoutes({ enabled: false, capabilities: [], remaining_usd: 0 });
    render(<BillingSection />);
    await screen.findByTestId("billing-section");
    expect(screen.queryByTestId("billing-trial-credit")).toBeNull();
  });

  it("hides the panel and keeps billing usable when the trial route is absent", async () => {
    mockRoutes(null, 404);
    render(<BillingSection />);
    await screen.findByTestId("billing-section");
    expect(screen.queryByTestId("billing-trial-credit")).toBeNull();
    expect(screen.getByText(/Subscribe to pro/)).toBeInTheDocument();
  });

  it("asks an unverified member to confirm their email and can resend the link", async () => {
    mockRoutes({
      enabled: false,
      capabilities: [],
      remaining_usd: 0,
      welcome_grant: { allowance_usd: 3, expires_in_days: 7 },
    });
    mockMe({ id: "carol", is_admin: false, email: "carol@example.org", email_verified_at: null });
    vi.mocked(resendVerification).mockResolvedValue({ ok: true });
    render(<BillingSection />);
    const panel = await screen.findByTestId("billing-verify-email");
    expect(panel).toHaveTextContent("carol@example.org");
    expect(panel).toHaveTextContent("$3.00");
    expect(screen.queryByTestId("billing-trial-credit")).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "Resend link" }));
    expect(resendVerification).toHaveBeenCalledTimes(1);
  });

  it("does not ask for confirmation once the email is verified or when none was given", async () => {
    mockRoutes({
      enabled: false,
      capabilities: [],
      remaining_usd: 0,
      welcome_grant: { allowance_usd: 3, expires_in_days: 7 },
    });
    mockMe({
      id: "dave",
      is_admin: false,
      email: "dave@example.org",
      email_verified_at: 1794000000,
    });
    render(<BillingSection />);
    await screen.findByTestId("billing-section");
    expect(screen.queryByTestId("billing-verify-email")).toBeNull();
    cleanup();
    mockMe({ id: "invited", is_admin: false, email: null, email_verified_at: null });
    render(<BillingSection />);
    await screen.findByTestId("billing-section");
    expect(screen.queryByTestId("billing-verify-email")).toBeNull();
  });
});

it("refreshes after checkout until the webhook activates the seat", async () => {
  vi.useFakeTimers();
  route.query = "checkout=success";
  let reads = 0;
  vi.mocked(authenticatedFetch).mockImplementation(async (url) => {
    if (String(url).endsWith("/v1/billing")) {
      reads += 1;
      return new Response(
        JSON.stringify({
          ...BILLING_UNSUBSCRIBED,
          ...(reads > 1 ? { seat_status: "active", plan: "pro" } : {}),
        }),
      );
    }
    return new Response(JSON.stringify({ enabled: false }));
  });
  await act(async () => {
    render(<BillingSection />);
  });
  expect(screen.getByRole("status")).toHaveTextContent("Waiting for payment confirmation");
  expect(screen.getByRole("button", { name: "Subscribe to pro" })).toBeDisabled();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(2000);
  });
  expect(screen.getByText("pro · Active")).toBeInTheDocument();
  expect(screen.queryByRole("status")).toBeNull();
  await act(async () => {
    await vi.advanceTimersByTimeAsync(60000);
  });
  expect(reads).toBe(2);
});
