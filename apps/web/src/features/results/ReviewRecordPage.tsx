import { useEffect, useMemo, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import type { AnalyzeResponse } from "@zoning-agent/shared-schema";
import {
  analyzeProject,
  authMode,
  deleteProject,
  fetchProjectResult,
  type IntakeResponse,
  type JurisdictionCoverage,
  type ProjectSummary,
} from "../../api";
import type { ResultView } from "../../types/app";
import {
  buildChecklistDownload,
  downloadTextFile,
} from "../../utils/downloads";
import { coverageLabel } from "../../utils/resultLabels";
import { useFeedback } from "../../hooks/useFeedback";
import { useTrace } from "../../hooks/useTrace";
import { ClarificationPanel } from "./ClarificationModal";
import { ResultSection } from "./ResultSection";

// Read-only record of a saved review. Reached at /reviews/:projectId — either
// seeded with the result of a run that just finished (via location.state) or
// refetched from the API for deep links and the saved-reviews list.
export function ReviewRecordPage({
  projectId,
  projects,
  projectsLoading,
  coverage,
  isAdmin,
  isPro,
  projectsFailed,
  onRefresh,
  onDeleted,
}: {
  projectId: string;
  projects: ProjectSummary[];
  projectsLoading: boolean;
  coverage: JurisdictionCoverage[];
  isAdmin: boolean;
  isPro: boolean;
  projectsFailed: boolean;
  onRefresh: () => void;
  onDeleted: () => void;
}) {
  const navigate = useNavigate();
  const location = useLocation();
  const seededResult =
    (location.state as { result?: AnalyzeResponse } | null)?.result ?? null;
  const [result, setResult] = useState<AnalyzeResponse | null>(seededResult);
  const [loading, setLoading] = useState(!seededResult);
  const [error, setError] = useState<string | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [continuing, setContinuing] = useState(false);
  const [continueError, setContinueError] = useState("");
  const [resultView, setResultView] = useState<ResultView>("checklist");

  const summary =
    projects.find((project) => project.projectId === projectId) ?? null;
  const jurisdictionCoverage = coverage.find(
    (item) => item.jurisdictionId === summary?.jurisdictionId,
  );

  // Minimal intake shape so the trace/feedback hooks and checklist download
  // stay keyed to this saved project without a live intake round trip.
  const recordIntake = useMemo<IntakeResponse | null>(
    () =>
      summary
        ? {
            projectId: summary.projectId,
            normalizedAddress: summary.normalizedAddress,
            district: summary.district,
            status: "created",
            supportStatus: "supported",
            jurisdictionId: summary.jurisdictionId,
            jurisdictionName: summary.jurisdictionName,
            followUpQuestions: [],
          }
        : null,
    [summary],
  );

  const { trace, traceLoading } = useTrace({
    intake: recordIntake,
    result,
    phase: "done",
    isAdmin,
  });
  const {
    feedbackNote,
    setFeedbackNote,
    feedbackState,
    feedbackMessage,
    onSubmitFeedback,
  } = useFeedback(recordIntake);

  useEffect(() => {
    if (seededResult) {
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    setResult(null);
    setResultView("checklist");
    fetchProjectResult(projectId)
      .then((savedResult) => {
        if (!cancelled) {
          setResult(savedResult);
        }
      })
      .catch((loadError) => {
        if (!cancelled) {
          setError(
            loadError instanceof Error
              ? loadError.message
              : "Failed to load this review.",
          );
        }
      })
      .finally(() => {
        if (!cancelled) {
          setLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  // An upgrade unlocks the review that is already open.
  const locked = Boolean(result?.gated && isPro);
  useEffect(() => {
    if (!locked) {
      return;
    }
    let cancelled = false;
    fetchProjectResult(projectId)
      .then((unlocked) => {
        if (!cancelled) {
          setResult(unlocked);
        }
      })
      .catch(() => {}); // the locked review stays on screen
    return () => {
      cancelled = true;
    };
  }, [projectId, locked]);

  async function onAnswer(answers: Record<string, string>) {
    try {
      setContinuing(true);
      setContinueError("");
      setResult(await analyzeProject(projectId, answers));
      onRefresh();
    } catch (answerError) {
      setContinueError(
        answerError instanceof Error
          ? answerError.message
          : "Failed to continue this review.",
      );
    } finally {
      setContinuing(false);
    }
  }

  // At the daily limit the project is saved and the review is refused.
  const neverRan = error === "Analysis not found" && Boolean(summary);

  async function onRunSaved() {
    try {
      setContinuing(true);
      setContinueError("");
      // It may have finished since this page loaded, and another run would be charged.
      const finished = await fetchProjectResult(projectId).catch((loadError) => {
        if (loadError instanceof Error && loadError.message === "Analysis not found") {
          return null;
        }
        throw loadError;
      });
      setResult(finished ?? (await analyzeProject(projectId)));
      setError(null);
      onRefresh();
    } catch (runError) {
      setContinueError(
        runError instanceof Error ? runError.message : "Failed to run this review.",
      );
    } finally {
      setContinuing(false);
    }
  }

  function downloadChecklist() {
    if (!result) {
      return;
    }
    downloadTextFile(
      "zoning-checklist.txt",
      buildChecklistDownload(
        recordIntake,
        result,
        summary?.projectDescription ?? "",
      ),
    );
  }

  async function onDelete() {
    const confirmed = window.confirm(
      "Delete this saved zoning review? This cannot be undone.",
    );
    if (!confirmed) {
      return;
    }
    try {
      setDeleting(true);
      await deleteProject(projectId);
      onDeleted();
    } catch (deleteError) {
      setError(
        deleteError instanceof Error
          ? deleteError.message
          : "Failed to delete this review.",
      );
    } finally {
      setDeleting(false);
    }
  }

  if (error) {
    return (
      <section className="enter enter-1 mx-auto max-w-[760px]">
        <div className="sheet p-6">
          <p className="text-sm leading-6 text-ink-soft">
            {neverRan
              ? "This project was saved, but it has no finished review. If you started one a few minutes ago, it may still be running."
              : error}
          </p>
          {neverRan && (
            <>
              <button
                type="button"
                onClick={() => {
                  void onRunSaved();
                }}
                disabled={continuing}
                className="btn-primary mr-2 mt-4 px-3 py-1.5 text-sm"
              >
                {continuing ? "Reviewing…" : "Run this review"}
              </button>
              {authMode === "supabase" && (
                <button
                  type="button"
                  onClick={() => {
                    void onDelete();
                  }}
                  disabled={deleting || continuing}
                  className="btn-danger mr-2 mt-4 px-3 py-1.5 text-sm"
                >
                  {deleting ? "Deleting review…" : "Delete review"}
                </button>
              )}
            </>
          )}
          {neverRan && continueError && (
            <p role="alert" className="mt-3 text-sm leading-6 text-verdict-stop">
              {continueError}
            </p>
          )}
          <button
            type="button"
            onClick={() => navigate("/reviews")}
            className="btn-quiet mt-4 px-3 py-1.5 text-sm"
          >
            Back to saved reviews
          </button>
        </div>
      </section>
    );
  }

  if (!summary || !result) {
    if (!projectsLoading && !loading && !summary) {
      return (
        <section className="enter enter-1 mx-auto max-w-[760px]">
          <div className="sheet p-6">
            <p className="text-sm leading-6 text-ink-soft">
              {projectsFailed
                ? "We could not load your saved reviews, so this one cannot be shown yet."
                : "This review was not found. It may have been deleted."}
            </p>
            {projectsFailed && (
              <button
                type="button"
                onClick={onRefresh}
                className="btn-primary mr-2 mt-4 px-3 py-1.5 text-sm"
              >
                Try again
              </button>
            )}
            <button
              type="button"
              onClick={() => navigate("/reviews")}
              className="btn-quiet mt-4 px-3 py-1.5 text-sm"
            >
              Back to saved reviews
            </button>
          </div>
        </section>
      );
    }
    return (
      <section className="enter enter-1 mx-auto max-w-[760px]">
        <p className="px-1 py-6 text-sm text-ink-soft">Loading review…</p>
      </section>
    );
  }

  const showHumanFallback =
    result.status === "low_confidence" ||
    result.feasibility.decision === "unknown";

  return (
    <div className="enter enter-1 mx-auto max-w-[860px] space-y-6">
      <header className="sheet p-6 md:p-8">
        <div className="flex flex-wrap items-start justify-between gap-x-6 gap-y-4">
          <div className="min-w-0">
            <p className="font-mono text-[11px] uppercase tracking-[0.14em] text-ink-faint">
              Saved review ·{" "}
              {new Date(summary.updatedAt).toLocaleDateString()}
            </p>
            <h1 className="mt-2 font-mono text-lg font-semibold tracking-tight text-ink">
              {summary.normalizedAddress}
            </h1>
            {summary.projectDescription && (
              <p className="mt-2 max-w-[560px] text-sm leading-6 text-ink-soft">
                {summary.projectDescription}
              </p>
            )}
            <div className="mt-3 flex flex-wrap items-center gap-x-3 gap-y-1.5 text-sm text-ink-soft">
              <span className="font-medium text-ink">
                {summary.jurisdictionName ??
                  summary.jurisdictionId ??
                  "Unknown jurisdiction"}
              </span>
              <span className="font-mono text-[13px] uppercase">
                {summary.district.replace(/-/g, " ")}
              </span>
              <span className="tag tag-neutral">
                {coverageLabel(jurisdictionCoverage?.coverageStatus)}
              </span>
              {jurisdictionCoverage?.planningContact.url && (
                <a
                  className="text-[13px] font-medium text-spruce-bright underline-offset-2 hover:underline"
                  href={jurisdictionCoverage.planningContact.url}
                  target="_blank"
                  rel="noreferrer"
                >
                  Planning office
                </a>
              )}
            </div>
          </div>
          <div className="flex shrink-0 flex-col gap-2">
            <button
              type="button"
              onClick={() =>
                navigate(
                  `/review?address=${encodeURIComponent(summary.normalizedAddress)}`,
                )
              }
              className="btn-outline px-3 py-1.5 text-sm"
            >
              Run a new review here
            </button>
            {authMode === "supabase" && (
              <button
                type="button"
                onClick={() => {
                  void onDelete();
                }}
                disabled={deleting}
                className="btn-danger px-3 py-1.5 text-sm"
              >
                {deleting ? "Deleting review…" : "Delete review"}
              </button>
            )}
          </div>
        </div>
      </header>

      {result.status === "needs_clarification" && result.followUpQuestions.length > 0 && (
        <ClarificationPanel
          key={result.traceId}
          questions={result.followUpQuestions}
          submitting={continuing}
          onSubmit={(answers) => {
            void onAnswer(answers);
          }}
        />
      )}
      {continueError && (
        <p role="alert" className="px-1 text-sm leading-6 text-verdict-stop">
          {continueError}
        </p>
      )}

      <ResultSection
        result={result}
        resultView={resultView}
        trace={trace}
        traceLoading={traceLoading}
        feedbackNote={feedbackNote}
        feedbackState={feedbackState}
        feedbackMessage={feedbackMessage}
        showHumanFallback={showHumanFallback}
        showTrace={isAdmin}
        showFeedback={Boolean(seededResult)}
        onResultViewChange={setResultView}
        onFeedbackNoteChange={setFeedbackNote}
        onSubmitFeedback={(helpful) => {
          void onSubmitFeedback(helpful);
        }}
        onDownloadChecklist={downloadChecklist}
      />
    </div>
  );
}
