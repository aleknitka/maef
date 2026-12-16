# A dspy harness

Status: design (S1.5, maef#597). A DSPy arm is a compiled program, so it becomes a *harness* (the H.2 seam in
[HARNESSES.md](HARNESSES.md)): it runs in a container, talks to MAEF's model proxy, and writes
`/workspace/out/output.md` like the others. The base for stage 2 is DSPy as the proposer (maef#459) and the
settling experiment.

## What DSPy gives (dspy 3.5.0)

- A `dspy.Module` saves its compiled state with `program.save(path)` - a JSON file with the signature
  instructions, demos and traces - and restores it into an existing program with `program.load(path)`
  (`dspy/utils/saving.py`). `load` refuses `.pkl` by default (`allow_pickle=False`) and strips LM endpoint state
  (`api_base`, `base_url`, `model_list`) unless `allow_unsafe_lm_state=True`.
- `dspy.load(path)` loads a whole program, but only the `save_program=True` output: a directory with
  `metadata.json` and `program.pkl`, read with cloudpickle - and it refuses without `allow_pickle=True`.
  That is the format the task says to refuse, because cloudpickle runs arbitrary code.
- `dspy.LM(model="openai/maef", api_base=..., api_key=...)` and `dspy.configure(lm=...)` point every call at
  MAEF's proxy (an OpenAI-compatible endpoint).
- `dspy.ReAct(signature, tools=[...])`, and `dspy.Tool.from_mcp_tool` wraps an MCP tool.

## The shape of an arm

The state JSON does not describe the program's structure - it is only the compiled state - so the arm carries
both the program code and its state, in the agent folder (mounted read-only at `/maef`):

```text
agents/dspy-qa/
  agent.yaml      runtime: {harness: dspy, harness_options: {program: program.py, state: program.json}}
  program.py      def build() -> dspy.Module: ...
  program.json    the compiled state (program.save())
```

`program.py` is the agent's own code: importing it is the point (like a skill's script), and it runs inside the
harness container, not on the host.

## Loading rules (the safety part)

- `build()` from `/maef/program.py`, then `program.load("/maef/<state>")` with the defaults: a `.pkl` state is
  refused by DSPy itself, and LM endpoints in the state are stripped (`allow_unsafe_lm_state=False`), so the
  state cannot redirect model calls away from the proxy. Stripped keys are listed in the run log.
- Never `dspy.load` or `save_program`: a state that is a directory with `metadata.json` and `program.pkl` is
  refused, saying cloudpickle can run arbitrary code.
- `build()` must return a `dspy.Module`; anything else is refused.
- The dspy version is pinned in `harnesses/dspy/requirements.txt` and in the harness entry (`framework=dspy`,
  `framework_version`), so the manifest records it. The program and state are files of the agent folder, so
  their digests are inside the agent definition digest the manifest already records.

## Model calls and tools

- `OPENAI_BASE_URL` / `OPENAI_API_KEY` (the run's proxy URL and key) become the `dspy.LM`; `dspy.configure(lm=lm)`.
- MCP: `MAEF_MCP_SERVERS` (the run's endpoints, as for strands) is in the environment; the entry offers
  `maef_tools()` which wraps them with `dspy.Tool.from_mcp_tool`, and the program may use it in `dspy.ReAct`.
- After the run, `out/output.md` is the program's result: a `result` field when the prediction has one, else the
  prediction as text.

## Refusals

- A `.pkl` state, or a `save_program` directory (cloudpickle).
- A missing program or state, or a path outside `/maef`.
- `build()` not returning a `dspy.Module`.
- (Not refused, but listed: LM endpoint keys stripped from the state.)

## Tests

- Unit, in the image-free way the other harnesses are tested: a tiny program, a state JSON, a `.pkl` refused,
  an `api_base` in the state stripped, a non-module refused, a missing file refused.
- OCI, like strands: the image built locally, a run on the fake model through the proxy, every call counted,
  the manifest records `dspy` and its version.

## Build plan

1. `harnesses/dspy/`: the locked `requirements.txt`, the `Containerfile`, `entry.py` behind `maef-harness-run`.
2. `HarnessEntry` and `DspyOptions` (`program`, `state`) in `harnesses.py`; the HARNESSES.md section.
3. Tests (unit and OCI), the CHANGELOG entry.

## Open questions

1. Where do `program.py` and the state live: the agent folder (recommended - part of the definition digest) or a
   component (so a compiled program can be shared)? Recommended: agent folder first, a component later.
2. Should the entry wrap the run's MCP servers into tools automatically, or expose `maef_tools()` and let the
   program decide? Recommended: the helper, so a program that does not need tools is not slowed by connecting.
3. Pin dspy 3.5.0 (current) or the version the settling experiment uses? Recommended: 3.5.0, and re-pin when the
   experiment is designed.
