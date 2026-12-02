# Paid signup readiness audit — November 8, 2026

Release decision: **not ready to certify for unrestricted paid signup**. This is
an audit of the `wakevane-staging-recovery` checkout at `2a3a36af8` plus the
uncommitted fixes described below. No deployment was performed. Historical
handoffs report production billing enabled, but this run could not independently
check the live service, Stripe account, SMTP delivery or deployed revision.

## Fixes prepared in this checkout

- Subscription updates and invoice notifications reconcile current Stripe state.
  A delayed failure no longer disables a recovered subscription. A failure that
  arrives before checkout completion can create the billing profile correctly.
- Cancellation of an old subscription cannot revoke its replacement. A second
  active subscription is surfaced as a conflict instead of silently replacing
  the paid account mapping; this does not prevent a second Stripe purchase.
- Included credit is multiplied by purchased seat quantity. Changes preserve
  already-spent credit. Paid team members now draw from the owner’s pooled
  allowance; their usage remains attributed to their separate accounts.
- Owners can reserve seats with email-bound, single-use invitations, remove
  members, preview prorated seat changes and explicitly confirm payment.
  Invitations expire after seven days and require a verified matching email.
  Members cannot manage billing or overage, and removal invalidates their
  sponsored gateway credentials. Team billing does not grant access to private sessions.
- Seat increases use pending payment updates: unpaid capacity is not granted.
  Credit changes are prorated over the remaining period. Signup preserves the
  invitation destination through registration. Owners copy and send invitation links.
- Repeated/concurrent checkout requests share a durable pending request and a
  Stripe idempotency key; response-loss retries reuse the same parameters. The
  hosted URL is reused for the same plan/quantity. A different selection is
  refused while that checkout is pending. Provider state is reconciled before
  replacing an expired checkout; a completed payment is recovered even if its
  webhook is delayed. Users can explicitly close an unpaid checkout.
- Checkout return polls billing for up to approximately one minute, then keeps
  a manual status refresh available. Subscribe buttons are disabled on that
  pending return page to discourage paying twice.
- Bootstrap exports its portal configuration, and portal creation can explicitly
  select it. Existing environments must add `portal_configuration` to their
  billing JSON, or intentionally use a working Stripe default configuration.
- Startup validates both the API key and webhook signing secret. This is presence
  validation, not verification of credentials against Stripe.
- Overage now accumulates fractional cents per period and stores each report's
  whole-cent allocation before calling Stripe. Retries reuse that allocation;
  concurrent allocators cannot reuse the same fraction. Historical reported
  amounts are accounted for without silently refunding or re-reporting them.
  This requires migration `d0e1f2a3b4c5`; stop reporters during rollout and do
  not roll back to the old reporter after new allocations have been sent.
- Email confirmation with no new credit no longer falsely claims that the
  mailbox previously received credit; allowance caps can also cause that result.

## Remaining release blockers and gaps

| Area | Evidence and required work |
| --- | --- |
| Team rollout | Implemented locally: owner billing, verified-email invitations, capacity enforcement, pooled member funding, usage attribution and revocation. Apply `bt20261108a1` after `d0e1f2a3b4c5`; verify concurrent operations on the production database and the complete two-user browser journey. |
| Checkout reconciliation | Provider expiry/completion reconciliation and cancellation are implemented and regression-tested with a fake gateway. Verify against Stripe test mode, including response loss and delayed webhooks. Existing historical duplicate subscriptions need explicit reconciliation. |
| Overage rollout | The per-charge rounding defect is fixed locally. Validate migration and allocation locking on the production database engine, deploy the corrected reporter, and reconcile actual Stripe meter/invoice totals. The concurrency regression here ran on SQLite, not the production database. |
| Overage cap and reporting boundaries | Ledger settlement can exceed a reservation and records an overrun. Prove the advertised cap against actual settlement and invoice totals. Meter reporting currently omits the usage timestamp and identifies the customer from the current billing account; test delayed reporting across renewal/cancellation and Stripe acceptance/retry limits. |
| Signup and email | Verify public signup, real verification email delivery, expired links, resend, and welcome credit on the deployed release. Without an SMTP mailer, open signup falls back to no email verification; check live settings. Welcome issuance and its daily/source checks are separate transactions and require concurrency/abuse validation. |
| Account recovery | Forgotten-password recovery currently requires an administrator (`/auth/users/{id}/reset`). Add a verified-email self-service recovery flow or establish an explicit supported recovery process before promising fully self-service onboarding. |
| Subscription accounting | Validate initial payment, failed payment and recovery, renewal, canceled/expired access, plan changes and prorated seat changes. Current plan selection relies on metadata/account plan rather than the licensed Stripe price. |
| First useful paid workflow | Demonstrate that a newly verified paying account can launch a managed workflow with an available priced model, receive its output, and have compute/usage settled and sandbox resources stopped. Historical operator/trial runs do not prove this customer path. |
| Deployment and operations | Verify exact server/host revisions, database migration status, billing extras, live/test key separation, portal configuration, webhook deliveries, mail configuration, backup/restore and operational alerts. No current release receipt was available from this session. |

Stripe does not guarantee event delivery order. The reconciliation fixes follow
its [webhook guidance](https://docs.stripe.com/webhooks#event-ordering); they do
not provide cross-worker transactional serialization for different events.

## Validation completed

- Five newly added regression cases failed against the original billing code
  and passed after correction.
- Expanded backend suite: **151 passed** (billing, signup email, welcome grants,
  funded-trial ledger/routes and account revocation). Provider operations use a
  fake Stripe gateway; these are not proof of live SDK or payment behavior.
- Broader initial backend run: **142 passed, 1 failed**. The failure was
  `test_cli_accounts_login_happy_path_stores_token`, which raised an OS
  `PermissionError` after reporting successful login in this sandbox.
- Final billing-only regression run after adding the checkout/join race guard: **41 passed**.
- Frontend login, registration, billing/account API and billing/team components: **44 passed**.
- TypeScript build-mode checking, focused frontend lint, Python Ruff checks,
  Pyrefly checking of changed billing, team, account and ledger modules,
  and the production Vite build passed. Vite emitted large-chunk warnings.
- The sandbox disallows the retry plugin's local socket and global process
  enumeration. Backend runs disabled the retry/xdist plugins and replaced only
  the teardown process-reaper call with a no-op for these in-process tests.
  No production behavior or test assertions were mocked away for that workaround.
- Browser capture was unavailable because the browser access host was unavailable.
  Shell DNS access to production failed, and the web tool could not open the app.
  These are verification limitations, not evidence that production is down.

## Verification follow-up — November 8, 2026

Requested external acceptance checks were attempted again against this checkout
(`2a3a36af834d0447af5ae18ff4d79268ad8ff4eb` plus the uncommitted billing changes).
**No live acceptance gate has been marked passed and no deployment was made.**

| Check | Observed result | Status |
| --- | --- | --- |
| Migration chain on disposable SQLite | Upgraded from the pre-change revision `c9d0e1f2a3b4` to the single head `bt20261108a1`; checked new tables, composite workspace keys and charge columns; repeated upgrade preserved a synthetic checkout. Disposable downgrade/re-upgrade also passed. | Passed locally |
| PostgreSQL migration syntax | Both migrations compiled to PostgreSQL SQL without errors. No PostgreSQL connection was made. | Compilation passed; database execution unverified |
| Deployed database / revision | `railway status` returned `Unauthorized. Please login with railway login`. No database URL is available in the execution environment. | Blocked |
| Stripe payment and webhook delivery | Stripe CLI configuration exists, but the CLI could not open it without a prohibited chmod. DNS resolution of `api.stripe.com` also failed. The Python runtime has no Stripe SDK installed. No payment was attempted and no webhook receipt was obtained. | Blocked |
| Real verification email | No reachable staging deployment, confirmed test inboxes or mail delivery receipt was available. Existing mailer tests prove configuration behavior only. | Unverified |
| Two-user browser journey | Computer-use inventory reports `The browser access host is unavailable`. Local loopback bind raised `PermissionError: Operation not permitted`, preventing an isolated local server. | Blocked before the journey |
| Public service reachability | Shell DNS resolution for `app.wakevane.com` failed; the web reader could not access `/v1/info`. This does not establish that the service is down. | Unverified |

Local evidence from this follow-up is stored outside the tracked tree at
`/private/tmp/wakevane-release-verification/migrations.log` and
`/private/tmp/wakevane-release-verification/postgres-migration.sql`.
The disposable database was removed after verification. No credentials were
printed or copied into evidence. No live charges, outbound test emails or
production database mutations were performed.

To resume external acceptance: restore authenticated deployment access and
browser/network access, identify the staging URL and two controlled test email
inboxes, and deploy the candidate with its migrations to isolated staging.
Then perform the numbered acceptance journey below with Stripe test mode.
A real-money production payment remains a separate explicitly authorized check.

## Browser verification follow-up — November 8, 2026

Chrome's native application interface works even though its browser connector
and the shell's network access remain unavailable. The previous blanket browser
access limitation is superseded by the following direct observations:

- Existing staging URL: https://egm-staging-production.up.railway.app . Its
  login page loads, and `/v1/info` reports open signup and managed sandboxes
  enabled, with server version `0.20.0.dev0`.
- Railway project `wakevane-egm-staging-20261103`, environment named
  `production`, has the staging server and Postgres online. The environment
  name alone must not be used to infer payment mode.
- Active server deployment: `92aef4e9-3235-403b-915a-fa23741c7cec`.
  Image: `ghcr.io/juanpasaflipz/wakevane-staging-server@sha256:1990cd3ac83c6160dd95a40209ccc15c16243828cb2dc9d522528bf3185c9818`.
- Railway's database viewer shows **`a7b8c9d0e1f2`** in `alembic_version`.
  Its table list has `billing_accounts` and `billing_events`, but no
  `billing_checkouts`, `billing_seats` or `billing_invites`. This is a concrete
  deployment gap: the new candidate's migration head is `bt20261108a1`.
- Stripe's signed-in CLI authorization page says access was granted. Its test
  dashboard is accessible and explicitly says no real transactions are processed.
  The active test product `WakeVane seat` has three prices.
- Test webhook destination
  `https://egm-staging-production.up.railway.app/v1/billing/webhooks/stripe`
  is active for five events. Its visible history shows two successful deliveries
  on November 6 at 22:43:59 CST: `checkout.session.completed` and `invoice.paid`.
  The checkout response is HTTP 200 with `handled: true`; the event shows
  `livemode: false`. These are historical test-mode receipts, not a new paid
  signup test or proof of the candidate build's accounting.
- The connected Gmail inbox contains a November 8 verification email from
  `WakeVane <hello@wakevane.com>` to `juan@injupe.com`, subject
  `Confirm your WakeVane email`, for `wv-probe-3`. Its verification link points
  to `app.wakevane.com`. This confirms an actual delivery for that earlier
  signup; no link was consumed, and it does not prove delivery to the `hello`
  inbox or the new staging signup journey.

No settings, payments, account credentials, database rows or deployments were
changed during this inspection. The remaining immediate gate is publishing and
deploying the candidate build and migrations to staging; browser access alone
does not move the uncommitted local changes into the deployed image. Once the
candidate is deployed, rerun the complete two-account acceptance journey below.

## Reproduce and release acceptance

From this checkout with its development dependencies installed:

```sh
.venv/bin/python -m pytest tests/server/test_billing.py tests/server/test_signup_email.py tests/server/test_funded_trial_welcome.py tests/stores/test_funded_trial_store.py --reruns 0 -q
cd web
./node_modules/.bin/vitest run src/pages/settings/BillingSection.test.tsx src/lib/billingApi.test.ts src/lib/accountsApi.test.ts
./node_modules/.bin/tsc -b
./node_modules/.bin/vite build
```

Use an isolated staging account and Stripe test mode for the full journey:

1. Open a private browser, register, receive and open the verification email.
   Check welcome-credit behavior and sign out/in.
2. Subscribe through Checkout with Stripe test payment details. On return,
   confirm pending activation becomes Active without another payment, and the
   ledger matches the purchased quantity and configured included credit.
3. Run a real managed task, inspect its output and settled usage, then verify
   cleanup. Record the exact build and account-specific evidence.
4. Open Manage billing; verify card management, invoice history and cancellation.
5. Exercise webhook retries, reordered events, failed renewal/recovery and
   period rollover. Check Stripe state, app state and ledger together.
6. Invite a second verified account, accept through signup, run a funded task,
   verify owner/member usage views, remove the member and reject its old gateway
   token. Preview then confirm a seat increase; test failed payment and occupied
   seat reductions. Resolve the remaining accounting and operational gates above.
7. After deployment, have the owner complete an explicitly authorized live
   purchase and verify its invoice/webhooks and funded workflow. Never infer live
   success from a test-mode checkout or an expired unpaid session.
