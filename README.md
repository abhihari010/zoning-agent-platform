# Zoning Review Platform

Ask in plain English whether a project is likely allowed at a property, and get an answer backed by the local zoning ordinance.

**Try it: [zoning-agent-platform.vercel.app](https://zoning-agent-platform.vercel.app)**

## What it does

Enter an address and describe the project ("open a dental office in an existing building"). The app:

1. finds the jurisdiction and, where the map data allows, the property's zoning district;
2. pulls the ordinance sections that apply to that district and use;
3. says whether the project is likely allowed, conditional or restricted, or that it can't tell;
4. lists the warnings, permits and next steps, with links to the ordinance sections behind them.

```mermaid
flowchart TD
    A["You enter an address and a project"] --> B["Google Maps<br/>checks the address"]
    B --> C{"Place covered?"}
    C -- No --> X["Say so, with no verdict"]
    C -- Yes --> D["Zoning map<br/>finds the property's district"]
    D --> E["Search the ordinance<br/>Qdrant and Postgres"]
    E --> F{"Sources found?"}
    F -- No --> U["Answer: unknown<br/>Contact the planning office"]
    F -- Yes --> G["AI model compares<br/>the project with the sources"]
    G --> H["Check the citations"]
    H --> I["Verdict, warnings<br/>and permit checklist"]
```

If the AI model is unavailable, backup models are tried, then a rule-based check that adds a warning.

The free tier shows the verdict and warnings. Pro adds the citations, detailed findings and permit checklist.

## Coverage

51 jurisdictions in two states:

- **Virginia (39):** Albemarle County, Alexandria, Arlington County, Blacksburg, Charlottesville, Chesapeake, Christiansburg, Culpeper County, Danville, Fairfax County, Falls Church, Fredericksburg, Hampton, Hanover County, Harrisonburg, Henrico County, Loudoun County, Lynchburg, Manassas, Montgomery County, Newport News, Norfolk, Portsmouth, Prince George County, Prince William County, Richmond, Roanoke, Roanoke County, Rockingham County, Salem, Spotsylvania County, Stafford County, Staunton, Suffolk, Virginia Beach, Waynesboro, Williamsburg, Winchester, York County
- **Tennessee (12):** Brentwood, Chattanooga, Clarksville, Franklin, Germantown, Johnson City, Kingsport, Knoxville, Mt. Juliet, Nashville-Davidson County (Metro), Nolensville, Springfield

## Why you can check the answers

- **No sources, no verdict.** If no ordinance text is found, the answer is "unknown" and points to the planning office.
- **Citations are verified.** A citation the model invents is removed, and confidence drops when none survives.
- **Changes are tested.** Every jurisdiction above has a set of test questions, and a change that drops source retrieval below a set floor fails CI.

This is a research aid, not legal advice or a permit decision. Confirm with the local planning office before spending money on a project.

## How it's built

A React frontend talks to a FastAPI backend, which runs each question through fixed stages: understand the project, resolve the property, retrieve sources, analyze, and build the checklist. Ordinance text lives in Postgres with a Qdrant vector index. The AI provider is a setting, not a code dependency.

| Path | Contents |
|---|---|
| `apps/web` | React, TypeScript and Vite frontend |
| `apps/api` | FastAPI backend, ordinance data and tests |
| `packages/shared-schema` | TypeScript types shared with the web app |
| `services/ingestion` | Ordinance scrapers |

For maintainers: [development](docs/development.md), [architecture](docs/single-orchestrator-architecture.md), [deployment](docs/deployment.md), [operations runbook](docs/production-readiness/runbook.md).
