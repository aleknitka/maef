# Rebuilding an SDLC around coding agents (arXiv 2612.15607): what MAEF takes from it

Source: Jansen, Kellerman, Owens, Siggers and McFadden (Marsh), "Rebuilding an Enterprise Software Development Lifecycle
Around Coding Agents: An Industrial Experience Report from the London Specialty Insurance Market", arXiv 2612.15607,
submitted 9 Dec 2026, cs.SE, CC BY-SA 4.0. Read in full (HTML v1) on 2026-12-14. Task: maef#485.

## What the paper is

It is a single-case industrial experience report, not a controlled experiment. The authors say so: "We make no claim of a
controlled experiment" (§1). A team building an insurance placement platform (Broker WorkBench) replaced a Scrum,
estimation-driven process with a continuous, agent-assisted lifecycle. The argument: much Agile ceremony stands in for
slow human communication, and once a working prototype costs less than an estimate, the stand-in loses its
justification.

Models and harnesses are not named. Agents are described by role: requirements refinement, story sizing, reporting,
spec capture, deduplication, and security, performance and architecture review (§4.1, §4.2, §4.6). Playwright is used
through MCP for screenshots (§4.2).

## Reported outcomes (§5, Table 1)

| Claim | Kind of evidence |
|---|---|
| Live about 12 months before the plan's "no earlier than mid-2027" | Against an estimate; the authors call it "a lower bound … rather than a point estimate" |
| About 60% lower fully loaded run cost, like for like | Measured over the same window; the team roughly halved |
| One month of agentic delivery ≈ 3–4 months of traditional capacity | Internal retrospective estimate (asterisked) |
| Cycle time "sharply reduced", some items shipped the same day | Qualitative, no numbers |

## Threats to validity they name (§6)

- **Construct:** the baseline is a plan, so plan error and process effect cannot be separated; scope growth is not
  quantified.
- **Internal:** "Many factors changed simultaneously (tooling, team composition, requirements approach, and
  organisational sponsorship)", so no single practice can be credited.
- **External:** one team, one regulated domain, executive sponsorship, a domain expert who prototypes.
- **Reliability:** the authors were participants; agent configurations and source are confidential.

They ask for "multi-team and multi-organisation studies capable of isolating the contribution of individual practices"
(§8). Isolating one factor at a time, or several in a factorial design, is what MAEF is for.

## What MAEF takes from it

The paper offers no method to copy. Its value is a list of the claims MAEF exists to make checkable, and a reporting
discipline worth adopting.

1. **Label the kind of evidence for every number.** Table 1 marks each figure as measured, a retrospective estimate, or
   qualitative. MAEF reports are all measured, but cost lines mix measured spend with estimates (`worst_case`,
   history-based). The report could label each figure `measured`, `estimated` or `descriptive`. The by-noise table is
   already "descriptive, no tests".
2. **A measured baseline only.** The paper's weakest claim compares against a plan. MAEF's baseline arm is always
   measured on the same seeds. Worth stating in STATISTICS.md as a design principle with this paper as the
   counter-example.
3. **An explicit confounder list.** The paper lists everything that changed at once. MAEF can generate this list from
   the arm manifests: every field that differs between arms. If it isn't the declared factor, it's a confounder. The
   harness-comparison lint (maef#467) already starts this; the report could print it for every experiment.
4. **A validity section in every report.** Use Runeson and Höst's construct / internal / external / reliability
   structure. MAEF can fill most of it automatically:
   - internal: the confounder list, served-model consistency, provider pin;
   - external: the task families and splits used;
   - reliability: export bundle, digests, git rev;
   - construct: which metrics, at which versions.
5. **Lower-bound framing when scope moves.** This rarely applies to MAEF (the tasks are fixed), but it applies to an
   optimiser loop (maef#459) that changes the agent between rounds.
6. **Machine-checkable constraints speed review (§4.5).** Closed-set typed statuses and schema-level transitions. This
   matches MAEF's contract style (enums for endings and verdicts); there is nothing new to build.

## What MAEF could measure that the paper could not

The paper's "1 month ≈ 3–4 months" and "60% cost" cannot be separated by cause. A MAEF experiment on the paper's agent
roles could test each role on its own. For example: is the review agent's catch rate on seeded defects better with the
security skill than without? That is an experiment idea, not a build task, and it needs task families MAEF doesn't have
yet (review tasks with seeded defects).

## Build ideas (for review, not scheduled)

- R1. Evidence labels (`measured` / `estimated` / `descriptive`) on report figures. Size S.
- R2. An automatic confounder list in every report, from arm manifest diffs. Size S, after maef#467's lint.
- R3. An auto-filled validity section in the report (construct / internal / external / reliability). Size M.
- R4. A review-task family with seeded defects, to measure review agents. Size L; research first.
