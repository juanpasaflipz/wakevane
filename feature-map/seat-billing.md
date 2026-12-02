# Paid seats and team billing

## Sub-features

- Individual checkout and activation; resume or close an unpaid checkout.
- Owner-paid seats with separate member logins and pooled usage.
- Email-bound invitations, acceptance after signup, removal and leaving.
- Owner-only payment settings, usage attribution and prorated seat confirmation.

## How to get to it (user POV)

Sign in and open Settings → Billing. A new buyer selects a plan and quantity.
An owner uses the team section to invite a verified email, copies the resulting
link and sends it to the recipient. A recipient opens that link, signs in or
creates an account, verifies their email, and explicitly accepts the invitation.
Owners preview a new seat quantity before confirming any charge. Members can
leave; owners can remove members after confirmation.

## Driving it with repro env

The generic mock environment does not prove Stripe payment behavior. Use an
isolated staging deployment configured with Stripe test mode, public signup,
verification email delivery, funded trial and billing features, and migrated
billing tables. Follow the acceptance journey in
[the readiness checklist](../docs/BILLING_READINESS.md#reproduce-and-release-acceptance).
Use two distinct verified accounts. Check that one member task appears in the
owner's usage totals, and that removal denies the member's old gateway token.
Test unpaid seat increases, occupied seat reductions and delayed checkout webhooks.

Backend coverage is in `tests/server/test_billing.py`,
`tests/stores/test_funded_trial_store.py` and account lifecycle tests. Component
coverage is in BillingSection, BillingTeamSection, LoginPage and RegisterPage
Vitest suites. These run independently of the reproduction browser environment.

## Gotchas

- The buyer consumes one seat; pending invitations also reserve capacity.
- Invitations expire after seven days and require the exact verified email.
- Membership provides funding, not access to other users' private sessions.
- Invites are copy-and-send links; no automatic team invitation email is sent.
- A pending individual checkout must be resolved before accepting a team seat.
- Preview does not charge. Added capacity activates only after successful payment.
- Use test mode for acceptance; never infer live payment success from mocks.

## Proof and coverage

Backend and component assertions pass locally. No browser recording or live
Stripe receipt was obtained: browser host access and shell network access were
unavailable in this environment. Visual acceptance, real email delivery, Stripe
SDK integration and production database concurrency remain release gates. The
readiness checklist records the evidence and limitations; this is not a release
receipt.
