import { useLayoutEffect, useRef, useState } from "react";
import type { FollowUpQuestion } from "@zoning-agent/shared-schema";

// Shown for as long as a review waits for answers, so closing the window never loses the run.
export function ClarificationPanel({
  questions,
  initiallyOpen = false,
  submitting,
  onSubmit,
}: {
  questions: FollowUpQuestion[];
  initiallyOpen?: boolean;
  submitting: boolean;
  onSubmit: (answers: Record<string, string>) => void;
}) {
  const [open, setOpen] = useState(initiallyOpen);
  const [answers, setAnswers] = useState<Record<string, string>>({});
  const [error, setError] = useState("");

  function submit() {
    if (questions.some((item) => !answers[item.question]?.trim())) {
      setError("Please answer every question so we can continue the review.");
      return;
    }
    setError("");
    setOpen(false);
    onSubmit(
      Object.fromEntries(questions.map((item) => [item.question, answers[item.question]])),
    );
  }

  return (
    <div>
      <div className="sheet flex flex-wrap items-center justify-between gap-4 p-5">
        <p className="min-w-0 flex-1 text-sm leading-6 text-ink-soft">
          <strong className="text-ink">This review is not finished.</strong> The
          details below are a first look and can change with your answers.
        </p>
        <button
          type="button"
          onClick={() => setOpen(true)}
          disabled={submitting}
          className="btn-primary"
        >
          {submitting ? "Continuing…" : "Answer questions"}
        </button>
      </div>
      {open && (
        <ClarificationModal
          questions={questions}
          answers={answers}
          error={error}
          onAnswerChange={(question, value) =>
            setAnswers((current) => ({ ...current, [question]: value }))
          }
          onSubmit={submit}
          onClose={() => setOpen(false)}
        />
      )}
    </div>
  );
}

function ClarificationModal({
  questions,
  answers,
  error,
  onAnswerChange,
  onSubmit,
  onClose,
}: {
  questions: FollowUpQuestion[];
  answers: Record<string, string>;
  error: string;
  onAnswerChange: (question: string, value: string) => void;
  onSubmit: () => void;
  onClose: () => void;
}) {
  // The browser keeps focus inside, closes on Escape, and gives focus back afterwards.
  const dialog = useRef<HTMLDialogElement>(null);
  useLayoutEffect(() => {
    const element = dialog.current;
    element?.showModal();
    return () => element?.close();
  }, []);

  return (
    <dialog
      ref={dialog}
      onCancel={(event) => {
        event.preventDefault();
        onClose();
      }}
      aria-labelledby="clarification-title"
      className="m-auto w-full max-w-2xl bg-transparent p-4 backdrop:bg-ink/40 backdrop:backdrop-blur-sm"
    >
      <div className="sheet rise max-h-[90dvh] w-full max-w-2xl overflow-auto shadow-raised">
        <div className="border-b border-rule bg-well/70 px-6 py-2.5 md:px-8">
          <p className="font-mono text-[11px] uppercase tracking-[0.14em] text-ink-faint">
            Clarification needed
          </p>
        </div>
        <div className="p-6 md:p-8">
          <h2 id="clarification-title" className="text-xl font-bold tracking-tight text-ink">
            A few details before the determination can be finished
          </h2>
          <div className="mt-5 space-y-4">
            {questions.map((question) => (
              <label key={question.id} className="field-label">
                {question.question}
                <textarea
                  className="field min-h-[90px]"
                  maxLength={2000}
                  value={answers[question.question] ?? ""}
                  onChange={(event) => onAnswerChange(question.question, event.target.value)}
                />
                <span className="mt-1.5 block text-xs font-normal leading-5 text-ink-faint">
                  {question.reason}
                </span>
              </label>
            ))}
          </div>
          {error && (
            <p role="alert" className="mt-4 text-sm leading-6 text-verdict-stop">
              {error}
            </p>
          )}
          <div className="mt-6 flex flex-col gap-2.5 sm:flex-row">
            <button
              type="button"
              onClick={onSubmit}
              className="btn-primary flex-1"
            >
              Continue review
            </button>
            <button type="button" onClick={onClose} className="btn-outline">
              Close
            </button>
          </div>
        </div>
      </div>
    </dialog>
  );
}
