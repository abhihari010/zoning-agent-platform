import type { LegalPage } from "../types/app";

export const DISCLAIMER =
  "Educational guidance only. Zoning rules, permit triggers, and code interpretations must be verified with the official planning department before you rely on this result.";

const CONTACT_EMAIL = "abhihari010@gmail.com";
const LAST_UPDATED = "January 1, 2027";

export function legalCopy(page: Exclude<LegalPage, null>): { title: string; paragraphs: string[] } {
  if (page === "privacy") {
    return {
      title: "Privacy Policy",
      paragraphs: [
        `Zoning Review answers zoning questions about addresses you enter. This page says what we keep, who else sees it, and how to remove it. Questions or requests: ${CONTACT_EMAIL}.`,
        "What we keep: your account email and ID, the addresses and project descriptions you enter, the answers you get, feedback, requests for new places, and how many reviews you run. Server logs hold the time, page and IP address of requests. We use it to show you your work, run the service, enforce usage limits, and improve answers and coverage. We do not sell it or use it for advertising.",
        "Who else processes it: addresses go to Google Maps to find the location, and the location goes to the city or county map service that holds its zoning. Your project description and zoning district go to AI providers (Groq, with Cerebras and OpenRouter as backups, and Google Gemini for search) to find the rules and write the answer. Supabase handles sign-in, Render and Vercel host the service, and Sentry receives error reports, which are set up to leave out addresses and descriptions.",
        "Payments: Stripe takes Pro payments. We never see or store your card number. We keep only your plan and the Stripe customer ID that links it to your account. Stripe keeps its own payment records.",
        "Your browser stores your sign-in and the date you accepted the disclaimer. We do not use advertising or tracking cookies.",
        `Deleting: you can delete a project in the app, or choose "Delete my data" in the account menu to remove your projects, answers, feedback and email from our database and end a Pro subscription. Your account ID, Stripe customer ID and today's usage count stay, without your email, so that the account stays closed and limits still work, and backups and the providers above may keep copies for a limited time. To have your sign-in record removed too, or to ask for a copy of your data, write to ${CONTACT_EMAIL}.`,
        "Please do not enter confidential legal, financial, medical or other sensitive personal information. The service is not meant for children under 13. If this policy changes, we will update the date below.",
        `Last updated: ${LAST_UPDATED}.`,
      ],
    };
  }
  if (page === "terms") {
    return {
      title: "Terms of Use",
      paragraphs: [
        "Zoning Review gives educational guidance about zoning rules. It is not a law firm, a government office or a permit issuer, and it does not replace professional advice. Using it does not create a client relationship.",
        "Answers are written with AI from published ordinances and maps. They can be wrong, incomplete or out of date. Before you buy, lease, build, open or spend money, confirm the zoning, permits and cited rules with the official planning, building, health or fire authority.",
        "Coverage changes as local codes and maps change. The service may decline to answer, and it may be unavailable at times.",
        "Pro costs $8 per month and renews each month until you cancel. Cancel at any time under \"Manage or cancel Pro\" in the account menu, and Pro lasts until the end of the month you paid for. If you delete your data instead, Pro ends right away. Payments are not refunded except where the law requires it. If you were charged by mistake, write to us and we will put it right. We will give notice before a price change.",
        "Use the service lawfully. Do not share an account, resell answers in bulk, copy the service with automated tools, get around usage limits, or try to break or overload it. We may suspend an account that does.",
        "The service is provided \"as is\", without warranties. As far as the law allows, we are not liable for losses from relying on an answer, and our total liability is limited to what you paid us in the 12 months before the claim.",
        `Contact: ${CONTACT_EMAIL}. Last updated: ${LAST_UPDATED}.`,
      ],
    };
  }
  return {
    title: "Disclaimer",
    paragraphs: [
      "Zoning Review Platform is not legal advice and is not official municipal approval.",
      "A result means the app found a source-backed educational interpretation. It does not grant permits, approvals, variances, inspections, licenses, or occupancy rights.",
      "Always verify parcel zoning, overlays, permitted-use tables, recent amendments, and procedural requirements with the official planning office.",
    ],
  };
}
