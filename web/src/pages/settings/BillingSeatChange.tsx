import { useState } from "react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { previewSeatChange, confirmSeatChange, type SeatQuote } from "@/lib/billingApi";

function amount(value: number, currency: string) {
  const formatter = new Intl.NumberFormat(undefined, { style: "currency", currency });
  return formatter.format(value / 10 ** (formatter.resolvedOptions().maximumFractionDigits ?? 2));
}
export function BillingSeatChange({
  seats,
  minimum,
  reload,
}: {
  seats: number;
  minimum: number;
  reload: () => Promise<unknown>;
}) {
  const [quantity, setQuantity] = useState(seats);
  const [quote, setQuote] = useState<SeatQuote | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [invoice, setInvoice] = useState<string | null>(null);
  return (
    <section className="space-y-3 rounded-lg border p-4" aria-label="Change paid seats">
      <h3 className="font-medium">Change paid seats</h3>
      <p className="text-sm text-muted-foreground">
        Preview the invoice before confirming. Seat charges and included usage credit are prorated
        for the remaining billing period. Remove assigned members and revoke pending invitations
        before reducing seats.
      </p>
      {error && (
        <p role="alert" className="text-destructive text-sm">
          {error}
        </p>
      )}
      {notice && (
        <p role="status" className="text-sm">
          {notice}
        </p>
      )}
      {invoice && (
        <a className="underline text-sm" href={invoice} target="_blank" rel="noopener noreferrer">
          Complete payment on Stripe
        </a>
      )}
      <form
        className="flex gap-2"
        onSubmit={async (event) => {
          event.preventDefault();
          setBusy(true);
          setError("");
          setNotice("");
          setQuote(null);
          try {
            setQuote(await previewSeatChange(quantity));
          } catch (cause) {
            setError(cause instanceof Error ? cause.message : "Could not preview seats.");
          } finally {
            setBusy(false);
          }
        }}
      >
        <Input
          aria-label="New paid seat quantity"
          type="number"
          min={minimum}
          max={500}
          step={1}
          required
          value={quantity}
          onChange={(event) => {
            setQuantity(Number(event.target.value));
            setQuote(null);
          }}
          disabled={busy}
        />
        <Button variant="outline" disabled={busy || quantity === seats}>
          Preview change
        </Button>
      </form>
      {quote && (
        <div className="space-y-2">
          <p className="text-sm">
            Change to {quote.seats} seats. Invoice preview:{" "}
            {amount(quote.amount_due, quote.currency)}.
          </p>
          {quote.unit_amount !== null && (
            <p className="text-sm">
              Recurring seat charge: {amount(quote.unit_amount * quote.seats, quote.currency)} per
              month, plus any enabled usage overage.
            </p>
          )}
          <Button
            disabled={busy}
            onClick={async () => {
              setBusy(true);
              setError("");
              try {
                const result = await confirmSeatChange(quote.quote);
                setQuote(null);
                setInvoice(result.invoice_url);
                setNotice(
                  result.pending
                    ? "Payment is pending. Your current seats stay in place until Stripe confirms payment."
                    : "Paid seat quantity updated.",
                );
                await reload();
              } catch (cause) {
                setError(cause instanceof Error ? cause.message : "Could not change seats.");
              } finally {
                setBusy(false);
              }
            }}
          >
            Confirm seat change
          </Button>
        </div>
      )}
    </section>
  );
}
