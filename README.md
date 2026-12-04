<p align="center"><img src="docs/images/banner.webp" alt="A cobalt-blue tarantula on a branch watches two small spiders work on a web of code files. Some files are wrapped in silk cocoons" width="100%"></p>

# Spider harness

Three coding-agent harnesses I built around small local models. **Spider** maps a repository and repairs
code. **Tarantula** is its lean variant for small models. **Mygalia** lets a cloud model supervise them
while **PII never leaves your machine**.

> [!WARNING]
> **Tested only with qwen3:8b as the local model**, on small repair tasks in a project of about twenty files.
> I have not measured other local models, large projects or long sessions.

## What it does well

- **PII protection by design.** With Mygalia, the local model works on the real data and the cloud model
  only sees placeholders for names, e-mail addresses, phone numbers, IBANs, card numbers and secrets.
  In my tests, planted PII reached the cloud in **0 runs out of 10** with the cocoon on, against 1 out of 10
  with it off, at the same success rate.
- **Strong results with an 8B model on your own GPU.** Tarantula 2.1 solves **53 of 60** repair runs with
  qwen3:8b, against 18 for pi on the same tasks, and uses about half the tokens per solved task.
- **No model needed to understand the project.** Spider builds its map of the repository without any model
  call, so the small model starts every task with the right files in front of it.
- **Safe to leave running.** Each step is a checkpoint, the agent rewinds after repeated failures, edits to
  tests are refused, and local work runs in a sandbox.
- **Office work, not only code.** Mygalia drafts e-mails, reconciles CSV tables, edits XLSX workbooks and
  applies business rules, with the PII cocoon on.

## The three harnesses and how they work

### Spider: a web of the project

<p align="center"><img src="docs/images/web-graph.webp" alt="Files linked by threads into clusters, crossed by a golden timeline" width="100%"></p>

Spider runs a model in a tool loop on a project folder and adds four things around it:

- **A graph of the project.** Files, keywords, imports and past co-edits are stored in a local SQLite graph,
  built without the model. Each turn starts with the few files the graph ranks highest for the request.
- **A timeline.** Each step is a checkpoint. After repeated failures, it automatically rewinds the conversation and the files
  to the last good point, and stop the processes the dead branch left behind.
- **One thread per tool call.** An identical call on an unchanged project is refused instead of run again.
- **A first PII cocoon.** Values that look like PII can be replaced by placeholders before a request leaves
  the machine, and restored in the answer.

<p align="center"><img src="docs/images/rewind.webp" alt="The spider cuts a frayed thread and ties the timeline back at its last good knot" width="70%"></p>

### Tarantula: built for small models

<p align="center"><img src="docs/images/tarantula.webp" alt="A banded tarantula at its burrow, feeling threads that lead to captured bugs" width="100%"></p>

Tarantula keeps Spider's core and changes what a small model struggles with:

- **Evidence before guesses.** When a check fails, it opens with the innermost project frame of the
  traceback and maps the test to the source it exercises, without any model call.
- **A line tracer.** It re-runs a failing unit test once under a tracer, again without a model, to show the
  model which lines actually ran.
- **One target per failing test.** Several failing tests are split into separate targets, each with its own
  check, and partial progress is kept.
- **Short turns and prompts sized per model**, so an 8B model does not lose the thread.

<p align="center"><img src="docs/images/prey.webp" alt="A tarantula pulls a golden bug out of a code file along a thread" width="100%"></p>

### Mygalia: a cloud supervisor, PII kept local

<p align="center"><img src="docs/images/banner.webp" alt="A cobalt tarantula supervising two worker spiders, with cocooned files" width="100%"></p>

1. **Spider maps** the repository, without any model.
2. **Tarantula works** on the task with qwen3:8b, on the real data.
3. **The cloud model supervises** from a short packet: the failing check, the diff and the relevant
   neighbours. It can delegate again, guide, split the task, take over a precise edit, or stop.
4. **The PII cocoon** sits between steps 2 and 3. In `auto` mode, the default, every request to the cloud
   model goes through it, code included. PII and secrets are swapped for placeholders, and the replies are
   restored locally before anything is written to disk. A final filter in the cloud client masks anything a
   step forgot.
5. **Mutant** learns from the supervisor. When the cloud model has to correct the local model, Mutant asks it
   for a few general rules of method and gives them to the local model on later tasks. A rule is kept only
   if the tests passed, and rejected if it contains paths, names, identifiers or PII.

## Results

### PII stay local

<p align="center"><img src="docs/images/cocoon.svg" alt="Chart: with the PII cocoon on, 0 of 10 runs leaked planted data. With it off, 1 of 10 did. Both solved 10 of 10 tasks" width="85%"></p>

I planted a fake e-mail address, phone number and API key in the code of every task, logged every request
sent to the cloud model and searched it for them. With the cocoon on, none of them got through, and the
success rate did not change.

### Tarantula and Spider with qwen3:8b

<p align="center"><img src="docs/images/results-qwen.svg" alt="Chart with qwen3:8b on twelve tasks: Tarantula 2.1 53 of 60, Spider R8 38 and 37 of 60, pi 18 of 60" width="85%"></p>

| Harness | Solved, 12 tasks | Solved, 4 neutral tasks | Tokens per solved task | Time per solved task |
|---|---|---|---|---|
| Bare tool loop | 10/60 | 0/20 | 159,300 | 70 s |
| pi 0.73.1 | 18/60 | 4/20 | 33,800 | 26 s |
| Spider R8 | 38/60 | 10/20 | 55,400 | 51 s |
| Spider R8, index built without the model | 37/60 | 12/20 | 45,600 | 27 s |
| **Tarantula 2.1** | **53/60** | **15/20** | **18,800** | **10 s** |

Five runs per task, every harness in the same session. I used eight of the twelve tasks for tuning. The four
neutral tasks were written afterwards by an AI model that had not seen the harness code. On those, Tarantula beats pi
(15 against 4, p = 0.001), and so does Spider with its model-free index (12 against 4, p = 0.02).

### Mygalia with Claude as supervisor

14 repair tasks written by AI models, each in a fresh copy of the project, judged by re-running the tests outside the harness and
checking that the tests were not edited. Supervisors: Claude Haiku 5.5, Sonnet 5.5 and Opus 5.5. Worker:
Tarantula on qwen3:8b.

<p align="center"><img src="docs/images/supervisor-tokens.svg" alt="Chart of mean cloud tokens per task for Haiku, Sonnet and Opus, alone, frugal and adaptive. All modes solve 40 to 42 of 42 tasks" width="85%"></p>

| Mode | What happens | What I measured |
|---|---|---|
| `--adaptive` (default) | Budget chosen per task, Mutant on | 40–41 of 42 solved |
| `--frugal` | Fewer cloud calls | 41–42 of 42 solved, up to about 25 % fewer cloud tokens than the cloud model alone |
| `--thorough` | More local work and review | 41–42 of 42 solved |
| `--worker none` | Cloud model alone, no PII protection from a local worker | 42 of 42 solved, fastest |

### Mutant learns general methods

Over two passes on 14 tasks, Mutant rewrote the local model's style 6 times, then 9 times, and it stayed
free of project data. The final version, word for word:

> - Before editing, write each failing check's expected and actual values and the exact inputs that produced them.
> - Trace the wrong value backward through each step in order. Stop at the earliest step where it first diverges, and check whether a shared step is skipped or applied differently for some cases.
> - Look at boundary conditions: decide whether each endpoint is inclusive or exclusive, and check that comparisons match that rule everywhere.
> - Before changing any function, list every caller and confirm the fix is right for each one.
> - Make the smallest source edit at the divergence point. Never edit tests or unrelated code.
> - Re-run the single failing case, then the full test file. If unfinished, record exactly what remains and where the trace stopped.

### Office work with the PII cocoon

Mygalia switches to an office profile from the files and the request, or with `--profile enterprise`:

| Skill | What the worker does |
|---|---|
| E-mail drafts | Writes a reply or a client letter from the case files, kept as a draft |
| Tables | Computes and reconciles CSV and JSON data in integer cents, with dated revisions |
| Spreadsheets | Reads and edits XLSX workbooks without external libraries |
| Records | Applies written business rules (claims, payouts, allocations) and keeps a receipt of each decision |
| Declared plans | Runs a plan written once (`--records-plan`, `--workbook-program`, `--draft-plan`) locally with an independent check, and without any cloud call when the plan is complete |

On fictional office cases written for testing by an AI model that had not seen the harness code (invented people, invoices and claims, each with an independent
checker, one or two runs per case), against Claude Haiku 5.5 alone and pi on the same model:

| Cases | Mygalia | Haiku alone | pi |
|---|---|---|---|
| Cases with a declared plan | 8/8 | 2/8 | 5/8 |
| New cases, never seen while tuning | 6/8 | 2/8 | 1/8 |
| Settlement with a local audit | 2/2, no cloud call | 0/2 | 0/2 |
| Record registry in SQLite | 2/2 | 0/2 | 2/2 |

## Limits

- **Only qwen3:8b.** Larger local models may change every result above.
- **Spider is not better than pi with a cloud model.** On Terminal-Bench 2.0 with Claude Haiku 5.5, Spider R8
  solved 22 of 40 against 18 for pi, a difference within noise. Use Tarantula with a small local model, and
  pi or Claude Code with a cloud model.
- **Mygalia saves few cloud tokens on these tasks.** At most about 25 % compared with the cloud model alone,
  and it is 5 to 15 times slower. Cutting the supervisor down to one to five short calls saves 60 to 90 % of
  the tokens, but then only 31 to 42 % of the tasks are solved:

<p align="center"><img src="docs/images/frugal-curve.svg" alt="Chart: Haiku alone solves 100 percent with about 10,000 tokens. Limited to 1 to 5 calls, it uses 1,000 to 4,000 tokens but solves 31 to 42 percent" width="85%"></p>

- **Mutant's gain is not measured yet.** Replaying the learnt style solved 28 of 28 runs against 27 of 28
  without it, with about as many cloud tokens. qwen3:8b already solves most of these tasks, so the rules had
  little to fix.

  | Phase (Claude Haiku 5.5, 14 tasks × 2 passes) | Solved | Cloud tokens per task |
  |---|---|---|
  | Mutant learning | 27/28 | 9,133 |
  | Learnt style replayed, Mutant off | 28/28 | 7,575 |
  | No style | 27/28 | 7,197 |

- **Office skills: few fictional cases, written by an AI.** The best results come from declared plans that do the work
  without a model. Free writing is the weak spot: no arm passed the factual score on e-mails and memos, and a
  blind reader preferred pi's drafts. These skills have not run on a shared benchmark.
- **Not tested:** large projects, long sessions, and tasks that a cloud model alone often fails.

## Quick start

Requirements: Python 3.12+, [Ollama](https://ollama.com) with `qwen3:8b`, and bubblewrap.

```bash
python3 -m mygalia doctor
export ANTHROPIC_API_KEY=...          # or your secret manager
python3 -m mygalia run --repo ./my-project \
  --provider anthropic --model claude-haiku-5-5 \
  --price-in 0.10 --price-out 0.50 --usd-cap 0.50 \
  --verify '["python3","-m","unittest"]' \
  "Fix the failing test in tests/test_billing.py without changing the tests"
```

| Option | Effect |
|---|---|
| `--cocoon auto` (default) | PII and secrets reach the cloud model as placeholders, code included |
| `--cocoon off` / `partial` / `full` | Everything in clear / always masked / the local model is masked too |
| `--adaptive` (default), `--frugal`, `--thorough` | Budget mode, see the results above |
| `--frozen-style FILE` | Replays a style learnt by Mutant without learning more |
| `--worker none` | No local worker |

Spider and Tarantula have their own command line: see `spider/` and `tarantula/TARANTULA.md`.

## Test material

Every chart on this page is drawn by `docs/make_charts.py` from files in this repository:

| Chart | Tasks | Raw runs |
|---|---|---|
| Tarantula and Spider with qwen3:8b | `spider/benchmarks/bench_repo.py` (the 20-file project), the bench tasks in `spider/benchmarks/run_benchmark.py` and the neutral tasks in `spider/benchmarks/neutral_tasks.py` | `spider/benchmarks/results/L9-cells.jsonl` |
| PII stay local | `spider/benchmarks/neutral_tasks.py`, `neutral_tasks2.py`, with fake PII planted by `bench/campaign.py --plant` | `results/campaign/cocoon-auto/`, `cocoon-off/` |
| Cloud tokens per mode | the same neutral tasks and `bench/hard_tasks.py` | `results/campaign/cloud-ladder/`, `hard-tasks/` |
| Frugal curve, Mutant | the same 14 tasks | `results/campaign/frugal-curve/`, `mutant/` |

The planted PII are fake: a reserved test domain, a fictional phone number and a dummy key. The office
cases live in `fixtures/` and contain only invented people and companies.

## Reproduce

```bash
python3 -B -m unittest discover -s tests -q          # Mygalia, 686 tests, no model needed
python3 bench/campaign.py --series demo --tasks task9_boundary_one_file --dry-run   # plan only, no cost
python3 bench/report.py && python3 docs/make_charts.py
bench/run-all.sh                                     # the whole campaign (needs ANTHROPIC_API_KEY)
```

Raw results are in `results/campaign/`. The charts are drawn from them by `docs/make_charts.py`. The pictures
were generated by an image model.

## Licence

Apache License 2.0, see `LICENSE` and `NOTICE`.
