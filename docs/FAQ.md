# FAQ

Short answers, each from the page it links to.

## What does it cost?

Local models (Ollama, LM Studio) cost nothing but your hardware; `maef demo` uses a built-in fake model and needs no key
([QUICKSTART](QUICKSTART.md)). Hosted models are billed by their provider; OpenRouter has free models that are
rate-limited ([RUNNING](RUNNING.md)). Before an experiment, `maef experiment estimate SPEC` says what it should cost, and
the number of runs is `arms x seeds x noise levels x repeats` (`maef experiment plan SPEC` lists them). A spec can carry
a `ceiling_usd` and budgets stop a run at its token ceiling ([BUDGETS_OBSERVABILITY](BUDGETS_OBSERVABILITY.md)). `cost_usd`
is what the provider reported; the ledger does not use it for admission.

## What leaves my machine?

It depends on the model backend ([RUNNING](RUNNING.md)):

- **`maef demo`:** nothing. It uses a fake model, never reads your keys, and listens on 127.0.0.1 only.
- **Ollama or LM Studio on your machine:** nothing; the profile uses `none:local`.
- **OpenRouter (or any hosted endpoint):** prompts and tool results go to that service. Free models (`:free`) may be
  logged by their providers: use them for tests and non-sensitive work.
- **A key** is read from an environment variable on the worker (`env:NAME`) and is never stored in a profile, a run
  or an export; exports refuse to contain a known secret unless you ask for `--redact` ([SECURITY](SECURITY.md)).

## Can I use it offline?

Yes. `maef demo` needs no network at all. With a local model server and a local model already pulled, so do your own
experiments; the API and the worker run on your machine. Containers (for agents that use MCP servers) are driven through
podman or docker, also locally ([RUNNING](RUNNING.md)).

## Can I use my own tasks?

Yes. A task suite is a folder in `tasks/` with a `task.yaml` and a `cases.jsonl`, and `maef task import` builds one from a CSV/JSONL table or from an existing Inspect AI task (`--inspect`). Graders can be built-in (`exact`, `contains`, `regex`, `number`, `choice`, `json_fields`), code (`python`, `command`) or a model judge ([TASKS](TASKS.md)).

## Can I run an agent built with another framework?

Yes: Deep Agents, AWS Strands, Claude Code and the Codex CLI run as harness arms inside MAEF's sandbox, budget and ledger, with every model call through MAEF's proxy ([HARNESSES](HARNESSES.md)).

## Does it run on Windows?

Use WSL2. The code runs on Linux, WSL2 and macOS ([ARCHITECTURE](ARCHITECTURE.md)). If Ollama or LM Studio runs on Windows
and MAEF in WSL2, `localhost` does not reach it: use the Windows IP in the profile's `base_url` and set
`allow_private_network: true` ([RUNNING](RUNNING.md)).

## Why do I need repeats?

An agent run is not deterministic: the same task can give two different results ([STATISTICS](STATISTICS.md)). Repeats are
the same instance run again; MAEF averages them first and then compares arms, so they shrink the noise in each
instance's number. They do not add instances. A directional verdict needs at least 6 instances (seeds times noise
levels), however many repeats you run; `maef experiment power` estimates how many seeds and repeats you need from a pilot.

## Why is my verdict `within_noise`?

`within_noise` means the data do not separate the arms at this confidence. It does not show they are equal
([STATISTICS](STATISTICS.md)). The usual causes: the bootstrap interval of the difference contains zero; the interval
excludes zero but the permutation p-value is above alpha; the Holm correction over many comparisons pushed p above
alpha; or there are too few instances (under 6, no comparison can reach `better` or `worse`). More seeds help most.
`maef demo` prints a hint when it happens.

## How do I get the numbers into pandas?

`maef experiment results ID`, then [Analyse results in Python](ANALYSIS.md).
