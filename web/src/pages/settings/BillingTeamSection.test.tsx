import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { BillingTeamSection } from "./BillingTeamSection";
import { BillingSeatChange } from "./BillingSeatChange";
import {
  acceptTeamInvite,
  inviteTeamMember,
  removeTeamMember,
  previewSeatChange,
  confirmSeatChange,
} from "@/lib/billingApi";

vi.mock("@/lib/billingApi", () => ({
  acceptTeamInvite: vi.fn(),
  inviteTeamMember: vi.fn(),
  removeTeamMember: vi.fn(),
  revokeTeamInvite: vi.fn(),
  previewSeatChange: vi.fn(),
  confirmSeatChange: vi.fn(),
}));
afterEach(() => {
  cleanup();
  vi.resetAllMocks();
});
const team = {
  owner_id: "owner",
  role: "owner" as const,
  seats: 3,
  assigned: 2,
  reserved: 0,
  members: [{ user_id: "alice", joined_at: 1 }],
  invitations: [],
};

describe("paid team membership", () => {
  it("creates an email-bound invitation and confirms removal", async () => {
    const reload = vi.fn();
    vi.mocked(inviteTeamMember).mockResolvedValue({
      url: "https://app.test/settings/billing?team_invite=test",
    });
    vi.mocked(removeTeamMember).mockResolvedValue({ removed: true });
    render(
      <BillingTeamSection team={team} currentUserId="owner" invitation={null} reload={reload} />,
    );
    await userEvent.type(screen.getByLabelText("Teammate email"), "bob@example.test");
    await userEvent.click(screen.getByRole("button", { name: "Create invitation" }));
    expect(inviteTeamMember).toHaveBeenCalledWith("bob@example.test");
    expect(await screen.findByLabelText("Invitation link")).toHaveValue(
      "https://app.test/settings/billing?team_invite=test",
    );
    await userEvent.click(screen.getByRole("button", { name: "Remove member" }));
    expect(removeTeamMember).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Confirm removal" }));
    expect(removeTeamMember).toHaveBeenCalledWith("alice");
  });
  it("accepts an invitation explicitly", async () => {
    const reload = vi.fn();
    vi.mocked(acceptTeamInvite).mockResolvedValue({} as never);
    render(<BillingTeamSection invitation="synthetic-token" reload={reload} />);
    expect(acceptTeamInvite).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole("button", { name: "Join team" }));
    expect(acceptTeamInvite).toHaveBeenCalledWith("synthetic-token");
    expect(reload).toHaveBeenCalled();
  });
  it("does not offer owner management to a teammate", () => {
    render(
      <BillingTeamSection
        team={{ ...team, role: "member", members: undefined }}
        currentUserId="alice"
        invitation={null}
        reload={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Create invitation" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Remove member" })).toBeNull();
    expect(screen.getByRole("button", { name: "Leave team" })).toBeInTheDocument();
  });
});

it("shows the invoice preview and waits for confirmation before changing seats", async () => {
  vi.mocked(previewSeatChange).mockResolvedValue({
    quote: "signed-preview",
    seats: 4,
    amount_due: 1250,
    currency: "usd",
    unit_amount: 2500,
    expires_at: 9999999999,
  });
  vi.mocked(confirmSeatChange).mockResolvedValue({
    summary: {} as never,
    pending: true,
    invoice_url: "https://invoice.stripe.test/test",
  });
  render(<BillingSeatChange seats={3} minimum={3} reload={vi.fn()} />);
  const input = screen.getByLabelText("New paid seat quantity");
  await userEvent.clear(input);
  await userEvent.type(input, "4");
  await userEvent.click(screen.getByRole("button", { name: "Preview change" }));
  expect(await screen.findByText(/Invoice preview: \$12.50/)).toBeInTheDocument();
  expect(confirmSeatChange).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button", { name: "Confirm seat change" }));
  expect(confirmSeatChange).toHaveBeenCalledWith("signed-preview");
  expect(await screen.findByRole("status")).toHaveTextContent("Payment is pending");
  expect(screen.getByRole("link", { name: "Complete payment on Stripe" })).toHaveAttribute(
    "href",
    "https://invoice.stripe.test/test",
  );
});
