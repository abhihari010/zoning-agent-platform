import { useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { requestJurisdictionSupport } from "../api";
import { useCoverage } from "../hooks/useCoverage";

export function RequestCoverage() {
  const { coverageByJurisdictionName } = useCoverage();
  // Filled from the coverage search on the landing page, e.g. ?place=Asheville, NC
  const [params] = useSearchParams();
  const searched = params.get("place") ?? "";
  const [place, setPlace] = useState(searched.replace(/,.*$/, "").trim());
  const [state, setState] = useState(
    /,\s*([A-Za-z]{2})\s*$/.exec(searched)?.[1].toUpperCase() ?? "",
  );
  const [comment, setComment] = useState("");
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event: FormEvent) {
    event.preventDefault();
    if (submitting) {
      return;
    }
    setError("");
    setNotice("");

    // People type "Richmond, VA" here even with a state field beside it.
    const cleanPlace = place.replace(/,.*$/, "").trim().replace(/\s+/g, " ");
    if (cleanPlace.length < 2) {
      setError("Enter a city, town, or county.");
      return;
    }
    const typedName = `${cleanPlace}, ${state.toUpperCase()}`;
    // A known place is sent under its own id, so its requests count together.
    const known = coverageByJurisdictionName.get(typedName.toLowerCase());
    const name = known?.name ?? typedName;
    if (known?.coverageStatus === "public_supported") {
      setNotice(`${name} is already covered. You can run a review there now.`);
      return;
    }

    setSubmitting(true);
    try {
      const result = await requestJurisdictionSupport({
        // The API requires an address; a place request has only the place.
        normalizedAddress: name,
        jurisdictionId: known?.jurisdictionId,
        jurisdictionName: name,
        comment: comment.trim() || null,
      });
      setNotice(
        result.status === "existing"
          ? `You’ve already requested ${name}.`
          : `Request received for ${name}.`,
      );
      setPlace("");
      setState("");
      setComment("");
    } catch (requestError) {
      setError(
        requestError instanceof Error
          ? requestError.message
          : "We couldn’t send your request. Try again.",
      );
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <>
      <div className="rounded-xl border border-dusk-line bg-dusk-panel p-6 shadow-raised md:p-8">
        <h1 className="font-display text-2xl font-bold tracking-display text-paper">
          Request coverage
        </h1>
        <p className="mt-2 text-sm font-light leading-6 text-dusk-soft">
          Tell us which place you need. Requests help us decide what to add next.
        </p>

        <form onSubmit={onSubmit} className="mt-6 space-y-4">
          <div className="grid grid-cols-[minmax(0,1fr)_88px] gap-3">
            <label className="field-label-dusk">
              City, town, or county
              <input
                className="field-dusk"
                required
                maxLength={200}
                value={place}
                onChange={(event) => setPlace(event.target.value)}
              />
            </label>
            <label className="field-label-dusk">
              State
              <input
                className="field-dusk uppercase placeholder:normal-case"
                required
                maxLength={2}
                pattern="[A-Za-z]{2}"
                title="Two-letter state code, such as VA"
                placeholder="VA"
                value={state}
                onChange={(event) => setState(event.target.value)}
              />
            </label>
          </div>
          <label className="field-label-dusk">
            What are you planning there? (optional)
            <textarea
              className="field-dusk resize-none"
              rows={3}
              maxLength={2000}
              value={comment}
              onChange={(event) => setComment(event.target.value)}
            />
          </label>

          {error && (
            <p
              role="alert"
              className="rounded-lg border border-verdict-stop/40 bg-verdict-stop/12 px-3 py-2.5 text-sm leading-5 text-verdict-stop"
            >
              {error}
            </p>
          )}
          {notice && (
            <p
              role="status"
              className="rounded-lg border border-spruce/25 bg-spruce/10 px-3 py-2.5 text-sm leading-5 text-dusk-soft"
            >
              {notice}
            </p>
          )}

          <button type="submit" disabled={submitting} className="btn-primary w-full py-3">
            {submitting ? "Sending…" : "Send request"}
          </button>
        </form>
      </div>
      <p className="mt-5 text-center text-sm text-dusk-soft">
        <Link to="/review" className="font-semibold text-spruce-bright hover:underline">
          Go to the review tool
        </Link>
      </p>
    </>
  );
}
