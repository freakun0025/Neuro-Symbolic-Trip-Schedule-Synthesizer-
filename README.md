# Neuro-Symbolic Trip & Schedule Synthesizer

AID 851 (Introduction to Machine Reasoning), IIIT Bangalore. You describe a trip in Singapore (one day or up to 7)
in plain English; you get either a timetable that is **guaranteed to satisfy every extracted constraint**, or the
**minimal set of requirements that conflict** plus the **smallest change** that would fix it.

Team: Aaryan Rajesh Antala, Kunal Mittal, Parsania Ramya Parulbhai, Prakrititz Borah.
Slides: [docs/slides.pdf](docs/slides.pdf) · Proposal: [docs/AID851_Project_Proposal.pdf](docs/AID851_Project_Proposal.pdf)

```
request ─► LLM fills a typed form (Pydantic IR, place = enum of KB ids, retried on invalid output)
        ─► deterministic grounding with the knowledge base (all integers; defaults logged)
        ─► compiler: QF-LIA + Boolean constraints, one named assumption literal per requirement
        ─► Z3 (CDCL(T), the modern form of DPLL(T))
              SAT   ─► Optimize: most optional places, lowest cost, then earliest starts ─► plan
                      ─► independent checker (no Z3, no shared code) must accept it
              UNSAT ─► unsat core ─► deletion-minimised (minimal) core
                      ─► Z3 Optimize: smallest change per core member, on the full problem
        ─► template explanation (an LLM may only rephrase it, under a numbers/names guard)
```

The LLM never plans, never decides feasibility and never proposes fixes. The only place an LLM writes Z3 code
is `nstrip/ablation/codegen.py`, an evaluation-only comparison with Hao et al. (NAACL 2025).

## Quickstart

```bash
uv sync --extra dev            # Python 3.11+, or: pip install -e ".[dev]"
uv run pytest -q               # 596 tests, offline, about 2 minutes
uv run nstrip-app              # UI at http://127.0.0.1:7860 (examples work offline via "Re-solve")
```

To use a live LLM, copy `.env.example` to `.env` and set `OPENAI_BASE_URL`, `OPENAI_API_KEY` and
`NSTRIP_MODEL`. Any OpenAI-compatible provider works (OpenAI, Gemini, Groq, OpenRouter, local Ollama).
Every LLM call is cached in `data/cache/llm/`, so committed runs replay offline with `NSTRIP_MODE=cache`.

## Evaluation

```bash
uv run nstrip-gen --seed 851                                  # 50 + 5 two-conflict instances, labels from construction
uv run nstrip-paraphrase --fraction 0.5 --model <other model>  # then review every paraphrase by hand
uv run nstrip-run --method oracle          --set generated    # gold IR -> Z3, no LLM
uv run nstrip-run --method pipeline        --set generated    # LLM extraction -> Z3
uv run nstrip-run --method pipeline_verify --set generated    # + one solver -> LLM verification round on UNSAT
uv run nstrip-run --method baseline        --set generated    # pure LLM planner (NSTRIP_BASELINE_* in .env)
uv run nstrip-run --method baseline        --set generated --role extract   # same, with the extraction model
uv run nstrip-run --method codegen         --set generated    # Hao-style: the LLM writes the Z3 program
uv run nstrip-eval --compare generated                        # results/comparison_generated.md
uv run nstrip-stress                                          # solver scaling, n = 3..30
```

Each run writes `results/<run_id>/records.jsonl`, `summary.csv` and `tables.md`.

Models: extraction `gemini-3.5-flash-lite` (Gemini's OpenAI-compatible endpoint); pure-LLM baseline
`openai/gpt-oss-120b` (Groq) and, for a same-model comparison, the extraction model; codegen the extraction model;
paraphrases `gemini-3.1-flash-lite`. The proposal named gpt-4o-mini / GPT-4o; these were the strongest free-tier
models available.

## Results (55 generated instances)

| Method | Model | Correct (of 55) | Claimed plans violating gold |
|---|---|---|---|
| Oracle (gold IR → Z3) | none | 55 | 0/30 |
| **Pipeline** (LLM → IR → Z3) | gemini-3.5-flash-lite | **55** | **0/30** |
| Pure-LLM planner | openai/gpt-oss-120b | 50 | 3/30 |
| LLM writes the Z3 program (Hao-style) | gemini-3.5-flash-lite | 38 (8 programs crashed) | 3/22 |
| Pure-LLM planner | gemini-3.5-flash-lite | 29 | 1/5 |

Extraction: 53/55 requests extracted exactly (micro F1 1.00 over 1,450 constraint tuples). Every core equals the
seeded conflict (20/20) or one of the two seeded conflicts (5/5); UNSAT precision and recall are 25/25.
The pipeline was re-run on 2026-11-29 with the final code; the other rows are from 2026-11-25, as is the
verification round, which changed 0 of 25 UNSAT answers. All methods with Wilson 95% intervals:
[results/comparison_generated.md](results/comparison_generated.md); solver scaling: [results/stress.md](results/stress.md).

## Layout

```
data/kb/                 Singapore knowledge base: locations.csv (39 places, SGD, showtimes, source URLs, checked flag)
data/benchmark/          generated instances + manifest; heldout/ holds the template for a hand-written set (not yet written)
data/examples/           demo requests with hand-written IRs (used by the UI and tests)
data/cache/llm/          every LLM response, so runs replay offline
src/nstrip/models/       Pydantic models: IR, grounded problem, plans, diagnoses, benchmark records
src/nstrip/kb/           KB loader, travel times (metric by construction, asserted on load)
src/nstrip/extract/      OpenAI-compatible client + disk cache, prompts, extractor with retries
src/nstrip/ground.py     IR + KB -> ProblemInstance
src/nstrip/encode/       the compiler (tracked constraints, readable forms)
src/nstrip/solve/        feasibility, two-stage optimisation, core minimisation, relaxations
src/nstrip/checker/      independent plan checker (never imports z3 / encode / solve)
src/nstrip/explain/      templates + guarded rephrase
src/nstrip/pipeline.py   the whole pipeline, errors as statuses
src/nstrip/baseline/     pure-LLM planner;  src/nstrip/ablation/  codegen (evaluation only)
src/nstrip/bench/        generator, paraphrase, runner, metrics, stress, brute-force reference solver
src/nstrip/app/          Gradio UI
results/                 one folder per run, plus the comparison and scaling tables
docs/                    slides (PDF + LaTeX source) and the proposal
```

## Limits

- The guarantee is about the **extracted** constraints; extraction accuracy is measured, not assumed.
- Single city, one opening window per place, approximate KB values (18 of 39 rows checked against official pages;
  see the `checked` column). Trips of up to 7 days with the same hours and base every day.
- The 55 benchmark instances are generated and all single-day; multi-day is covered by unit tests and by 12
  extraction cases replayed from the cache, not by benchmark numbers. A longer trip than the planner handles, or a
  place pinned past the end of the trip, is reported to the user, never quietly adjusted.
- Cores are **minimal** (irreducible), not minimum. Single fixes are per member, each re-solved on the full problem;
  with several conflicts, combined repairs are the exact Pareto front (at most 5 shown).
- Beyond ~12 places the optional-subset optimisation is often not proven optimal within its 3 s budget; the plan
  is then a valid greedy one, labelled as such.
