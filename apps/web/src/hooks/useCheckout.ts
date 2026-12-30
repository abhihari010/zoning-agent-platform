import { useEffect, useState } from "react";
import { ApiError, createCheckoutSession } from "../api";

// Single source of truth for "redirect to a Stripe page" (checkout, or the
// billing page when given createPortalSession), reused by the account menu,
// the locked-deliverable panel, the daily-limit banner, and the header plan
// badge. Success navigates away (pending stays true); failure resets pending
// so the button never gets stuck in a spinner.
export function useCheckout(createSession = createCheckoutSession) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Back from Stripe can restore this page as it was left, still "Redirecting…".
  useEffect(() => {
    const onShow = (event: PageTransitionEvent) => {
      if (event.persisted) setPending(false);
    };
    window.addEventListener("pageshow", onShow);
    return () => window.removeEventListener("pageshow", onShow);
  }, []);

  async function start() {
    setPending(true);
    setError(null);
    try {
      const url = await createSession();
      window.location.assign(url);
    } catch (checkoutError) {
      setPending(false);
      if (checkoutError instanceof ApiError && checkoutError.status === 503) {
        setError("Billing isn't available yet — check back soon.");
        return;
      }
      setError(
        checkoutError instanceof Error
          ? checkoutError.message
          : "Could not reach the billing page.",
      );
    }
  }

  return { pending, error, start };
}
