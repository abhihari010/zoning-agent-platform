import { useState } from "react";
import { Link } from "react-router-dom";
import type { JurisdictionCoverage } from "../../api";
import { STATE_NAMES } from "../../constants/states";
import { useCoverage } from "../../hooks/useCoverage";
import { Reveal } from "./Reveal";

const MAX_RESULTS = 6;

/** Lets "mount juliet" find "Mt. Juliet, TN" and "city of Salem" find "Salem, VA". */
function normalize(text: string) {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .replace(/\bmount\b/g, "mt")
    .replace(/\b(city|town) of\b/g, "")
    .trim();
}

/** "Richmond, VA" -> "Richmond", for lists already under a state heading. */
function placeName(item: JurisdictionCoverage) {
  return item.name.replace(/,\s*[A-Z]{2}$/, "");
}

function searchCoverage(coverage: JurisdictionCoverage[], query: string) {
  const wanted = normalize(query);
  const wantedWords = wanted.split(" ");
  const startsWith = (item: JurisdictionCoverage) =>
    normalize(item.name).startsWith(wanted) ? 0 : 1;
  return coverage
    .filter((item) => {
      // Word by word, so "Nashville, TN" finds "Nashville-Davidson County (Metro), TN".
      const words = normalize(
        `${item.name} ${STATE_NAMES[item.state ?? ""] ?? ""}`,
      ).split(" ");
      return wantedWords.every((wantedWord) =>
        words.some((word) => word.startsWith(wantedWord)),
      );
    })
    .sort((a, b) => startsWith(a) - startsWith(b) || a.name.localeCompare(b.name));
}

function statusFor(item: JurisdictionCoverage) {
  if (item.coverageStatus === "public_supported") {
    return { label: "Supported", tone: "text-verdict-ok" };
  }
  if (item.coverageStatus === "source_indexed") {
    return { label: "Being prepared", tone: "text-dusk-soft" };
  }
  return { label: "Not covered yet", tone: "text-dusk-faint" };
}

export function CoverageSection() {
  const {
    coverage,
    coverageMessage,
    publicSupportedCoverage,
    supportedStates,
    indexedCoverage,
  } = useCoverage();
  const [query, setQuery] = useState("");
  const typed = query.trim();
  const searching = coverage.length > 0 && normalize(query).length >= 2;
  const matches = searching ? searchCoverage(coverage, query) : [];
  const requestPath = typed
    ? `/request-coverage?place=${encodeURIComponent(typed)}`
    : "/request-coverage";

  return (
    <section id="coverage" className="border-t border-dusk-line">
      <div className="mx-auto max-w-shell px-4 py-20 md:px-8 md:py-28">
        <Reveal>
          <h2 className="max-w-2xl font-display text-[clamp(1.9rem,4vw,2.9rem)] font-semibold leading-[1.05] tracking-display text-paper">
            Honest about what we can and can&rsquo;t answer.
          </h2>
          <p className="mt-5 max-w-xl text-[16px] font-normal leading-[1.8] text-dusk-soft">
            Each jurisdiction is only marked supported once its ordinance is
            ingested and QA-checked. The rest are in progress, and you can
            request the ones you need.
          </p>
        </Reveal>

        <Reveal className="mt-12 max-w-3xl">
          <label className="field-label-dusk" htmlFor="coverage-search">
            Is your area covered?
          </label>
          <input
            id="coverage-search"
            type="search"
            className="field-dusk"
            placeholder="City, town, or county"
            autoComplete="off"
            maxLength={200}
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          <div role="status">
            {searching && matches.length === 0 && (
              <p className="mt-3 text-sm text-dusk-soft">
                &ldquo;{typed}&rdquo; isn&rsquo;t on our list yet.
              </p>
            )}
            {matches.length > 0 && (
              <ul className="mt-3 divide-y divide-dusk-line">
                {matches.slice(0, MAX_RESULTS).map((item) => {
                  const status = statusFor(item);
                  return (
                    <li
                      key={item.jurisdictionId}
                      className="flex items-baseline justify-between gap-4 py-2.5 text-[15px] text-paper"
                    >
                      {item.name}
                      <span className={`shrink-0 text-[13px] ${status.tone}`}>
                        {status.label}
                      </span>
                    </li>
                  );
                })}
              </ul>
            )}
            {matches.length > MAX_RESULTS && (
              <p className="mt-2 text-[13px] text-dusk-faint">
                {matches.length - MAX_RESULTS} more. Keep typing to narrow it down.
              </p>
            )}
          </div>
          <p className="mt-3 text-sm text-dusk-soft">
            Don&rsquo;t see your area?{" "}
            <Link
              to={`/signup?next=${encodeURIComponent(requestPath)}`}
              className="font-medium text-spruce-bright underline-offset-2 hover:underline"
            >
              Request coverage
            </Link>
            .
          </p>
        </Reveal>

        <Reveal className="mt-10 max-w-3xl">
          <p className="flex items-center gap-2 font-mono text-[11px] uppercase tracking-label text-verdict-ok">
            <span className="h-1.5 w-1.5 rounded-full bg-verdict-ok" />
            Supported now
          </p>
          {supportedStates.length === 0 && (
            <p className="mt-3 text-sm text-dusk-soft">
              {coverageMessage || "Loading coverage…"}
            </p>
          )}
          <div className="mt-3 divide-y divide-dusk-line border-y border-dusk-line empty:hidden">
            {supportedStates.map((state) => {
              const names = publicSupportedCoverage
                .filter((item) => item.state === state)
                .map(placeName)
                .sort((a, b) => a.localeCompare(b));
              return (
                <details key={state}>
                  <summary className="cursor-pointer py-3.5 text-[15px] font-medium text-paper marker:text-dusk-faint hover:text-spruce-bright">
                    {STATE_NAMES[state] ?? state}
                    <span className="tabular ml-2 text-[13px] font-normal text-dusk-soft">
                      {names.length}
                    </span>
                  </summary>
                  <ul className="columns-1 gap-6 pb-5 pl-4 text-sm leading-7 text-dusk-soft sm:columns-2 md:columns-3">
                    {names.map((name) => (
                      <li key={name} className="break-inside-avoid">
                        {name}
                      </li>
                    ))}
                  </ul>
                </details>
              );
            })}
          </div>
          {indexedCoverage.length > 0 && (
            <p className="mt-5 text-sm text-dusk-soft">
              Being prepared:{" "}
              {indexedCoverage
                .slice(0, 12)
                .map((item) => item.name)
                .join(" · ")}
            </p>
          )}
        </Reveal>
      </div>
    </section>
  );
}
