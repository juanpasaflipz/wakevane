import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  acceptTeamInvite,
  inviteTeamMember,
  removeTeamMember,
  revokeTeamInvite,
  type BillingTeam,
} from "@/lib/billingApi";

export function BillingTeamSection({
  team,
  currentUserId,
  invitation,
  reload,
}: {
  team?: BillingTeam;
  currentUserId?: string;
  invitation: string | null;
  reload: () => Promise<unknown>;
}) {
  const [email, setEmail] = useState("");
  const [token, setToken] = useState(invitation ?? "");
  const [link, setLink] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [confirmRemoval, setConfirmRemoval] = useState<string | null>(null);
  const action = async (operation: () => Promise<unknown>) => {
    setBusy(true);
    setError("");
    try {
      await operation();
      await reload();
      setConfirmRemoval(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not update the team.");
    } finally {
      setBusy(false);
    }
  };
  const accept = () =>
    action(async () => {
      let value = token.trim();
      if (value.startsWith("https://") || value.startsWith("http://"))
        value = new URL(value).searchParams.get("team_invite") ?? "";
      await acceptTeamInvite(value);
      setToken("");
    });
  return (
    <section className="space-y-3 rounded-lg border p-4" aria-label="Team seats">
      <h3 className="font-medium">
        {team?.role === "member" ? `Team managed by ${team.owner_id}` : "Team seats"}
      </h3>
      <p className="text-sm text-muted-foreground">
        Each person uses their own login. Team members share usage credit; joining does not
        automatically share private sessions.
      </p>
      {error && (
        <p role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
      {team && team.seats > 0 && (
        <p className="text-sm">
          {team.assigned} of {team.seats} seats assigned · {team.reserved} reserved for invitations
        </p>
      )}
      {team?.role === "owner" && team.seats > 0 && (
        <>
          <form
            className="flex flex-wrap gap-2"
            onSubmit={(event) => {
              event.preventDefault();
              void action(async () => {
                const result = await inviteTeamMember(email);
                setLink(result.url);
                setEmail("");
              });
            }}
          >
            <Input
              aria-label="Teammate email"
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              required
              disabled={busy}
              placeholder="teammate@example.com"
            />
            <Button disabled={busy || team.assigned + team.reserved >= team.seats}>
              Create invitation
            </Button>
          </form>
          {link && (
            <div className="space-y-2">
              <p className="text-sm">
                Send this link to your teammate. They must sign in with the invited email and verify
                it before accepting. The invitation expires in seven days.
              </p>
              <Input
                aria-label="Invitation link"
                value={link}
                readOnly
                onFocus={(e) => e.target.select()}
              />
            </div>
          )}
          <ul className="space-y-2">
            <li className="text-sm">{team.owner_id} · Owner (you)</li>
            {team.members?.map((member) => (
              <li key={member.user_id} className="flex items-center justify-between gap-3 text-sm">
                {member.user_id}
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => {
                    if (confirmRemoval === member.user_id)
                      void action(() => removeTeamMember(member.user_id));
                    else setConfirmRemoval(member.user_id);
                  }}
                >
                  {confirmRemoval === member.user_id ? "Confirm removal" : "Remove member"}
                </Button>
              </li>
            ))}
            {team.invitations?.map((invite) => (
              <li key={invite.id} className="flex items-center justify-between gap-3 text-sm">
                {invite.email} · Invited
                <Button
                  variant="outline"
                  disabled={busy}
                  onClick={() => void action(() => revokeTeamInvite(invite.id))}
                >
                  Revoke invitation
                </Button>
              </li>
            ))}
          </ul>
          {confirmRemoval && (
            <p className="text-sm text-muted-foreground">
              Removing a member stops new team-funded work and frees their seat. Their personal
              account is retained.
            </p>
          )}
        </>
      )}
      {team?.role === "member" && currentUserId && (
        <Button
          variant="outline"
          disabled={busy}
          onClick={() => {
            if (confirmRemoval === currentUserId)
              void action(() => removeTeamMember(currentUserId));
            else setConfirmRemoval(currentUserId);
          }}
        >
          {confirmRemoval === currentUserId ? "Confirm leaving team" : "Leave team"}
        </Button>
      )}
      {team?.role !== "member" && (
        <form
          className="space-y-2"
          onSubmit={(event) => {
            event.preventDefault();
            void accept();
          }}
        >
          <label className="text-sm" htmlFor="team-invite-token">
            Have a team invitation?
          </label>
          <Input
            id="team-invite-token"
            placeholder="Paste your invitation link"
            value={token}
            disabled={busy}
            onChange={(e) => setToken(e.target.value)}
          />
          <Button variant="outline" disabled={busy || !token.trim()}>
            Join team
          </Button>
        </form>
      )}
    </section>
  );
}
