# CorpusQA — Multi-Paper Library QA Benchmark Spec

*Status: requirements. Written 2026-08-19. Implementation details are intentionally left to the implementer; this document pins outcomes and constraints only.*

## 1. Goal

Build a repeatable benchmark that measures how well OpenPaper answers questions over a
**user's own paper library** — the multi-paper chat workflow that is OpenPaper's core product
surface. Two first-class properties:

1. **Behavioral fidelity.** The question set models how researchers *actually* use a
   reference library (see §3 for the mix and its rationale). This benchmark exists to tell
   us whether real users will get good answers, not to maximize coverage of question
   taxonomies.
2. **Scale sensitivity (designed-in, built incrementally).** Real libraries are ~100 papers,
   and architecture trade-offs shift with corpus size. **v1 builds 30 papers per persona** so
   we can evaluate the quality of the benchmark itself first; the data schema and harness
   must make growing to 60 and 120 papers per persona later an *additive data operation*,
   not a rework.

The primary consumer is us: comparing architecture decisions (retrieval strategy, chunking,
reranking, context budgeting, model choice, prompting) with a metric *sensitive* to those
changes, at the corpus scale users actually have.

Existing single-paper evals live in `server/evals/` (`run_benchmark.py` + `seed_data/`).
This benchmark is its multi-paper sibling and should follow the same conventions
(see `server/evals/README.md`, `AGENTS.md`). Single-paper deep-dive QA is **out of scope** —
the existing benchmark covers it.

## 2. Corpus

- **Three personas**, each one researcher's working library at **30 papers per persona**:
  two broad ones — **Biology** and **Psychology** — and one **focused** library, **RAG**,
  where every paper is on a single dissertation topic. The libraries share no papers and no
  subtopics, so a question's library is never in doubt. The focused library is the hard
  case real projects present: every paper looks relevant to every question, so answering
  takes reading rather than topic spotting.
- **Scale tiers designed-in from day one.** The manifest tags every paper with a tier
  (all v1 papers = tier 30). Schema, fetch mechanism, and harness must support adding
  tier-60 and tier-120 papers later as purely additive data (nested tiers 30 ⊂ 60 ⊂ 120),
  with no changes to dataset format or harness logic beyond more data.
- **Topical clusters by construction.** Each broad library contains **3 identifiable
  subtopic clusters** (~5–10 papers each at tier 30); the focused library's clusters are
  overlapping facets of its one topic. Cluster membership is recorded in the manifest at
  curation time and seeds question drafting; gold sets are adjudicated per question (§3).
- **Near-miss distractors.** Off-cluster papers are the adjacent work a researcher in the
  field actually saves (bulk RNA-seq beside single-cell, dense retrieval without
  generation beside RAG), never filler from another discipline. Every paper must be one
  the persona would plausibly keep.
- **Open-access PDFs only**, from stable redistributable sources (e.g. arXiv, bioRxiv/medRxiv,
  PsyArXiv, PLOS, eLife, PeerJ). Record source URL + license per paper in the manifest.
  Persona-appropriate venues: RAG ≈ arXiv, Bio ≈ bioRxiv/PLOS/eLife, Psych ≈ PsyArXiv/PLOS.
- Verify each PDF actually **parses to usable text** before inclusion (no broken/scanned
  papers). Keep the figures, plots, diagrams and tables papers naturally carry: questions
  about what they show are part of the set (§3).
- **PDFs are not committed to git.** Manifest + a fetch/rebuild mechanism must make the
  corpus reproducible from source URLs. (The existing `upload/download_evals_dataset.sh`
  S3 pattern may be extended for team caching, but source-URL fetch is the required baseline.)

## 3. Question set

**90 questions (30 per persona)**, versioned in git as data, phrased the way that
persona's researcher would naturally type into the chat — short, field jargon, varied
granularity, library-referring where appropriate, and never a restatement of a formal
membership criterion.

### Mix — tuned to expected researcher behavior

| Type | Per persona | Share | Why this weight |
|---|---|---|---|
| **Exhaustive search** ("which of my papers discuss X / use method Y / report Z") | 6 | 20% | The defining library behavior: lit review, related-work writing, "what do I have on X". The failure users hate most is a *missed paper*. Include **one absence probe per persona** (gold = empty set; a near miss, to test whether the system hallucinates coverage) and span gold-set sizes small to large |
| **Synthesis** ("what does my library say about…", "how do my papers handle…") | 5 | 17% | The core AI-native behavior OpenPaper is built for; ScholarQA-style organized, cited long-form answers |
| **Needle-in-haystack** (fact found in exactly one paper) | 4 | 13% | Frequent daily lookup ("what sample size did X use?"). Half name the paper by author/year or short title, as people do when they remember where they read it; half make the system find it. The answer must **not** be derivable from titles/abstracts; ≥2 per persona from tables/figures/methods |
| **Multi-hop** (integrating ≥2 specific papers — comparisons, contradictions, chains) | 4 | 13% | High-value and strongly architecture-discriminating. Phrased about the connection, never naming the papers, so the system has to find them |
| **Scoped** (@-mentioned papers) | 3 | 10% | Users select papers and ask about them. Tests that the scope is honoured — including a "which of these…" whose property also holds for papers outside the selection |
| **Visual** (what a figure or table shows) | 4 | 13% | Researchers read figures as much as text, and ask about them the way they remember them: half recall a chart, plot, gel or diagram without a figure number, often without naming the paper ("the one with the rarefaction curves split by sex"); half name the paper and ask what a figure shows, how conditions compare, or where a trend peaks. The answer must need the figure — not derivable from the caption or any text of the paper |
| **Conversation** (a thread of 3 to 12 turns) | 4 | 13% | Project chats are conversations, and they run long: an opener, narrowing, a drill-in, a comparison, a wander to a neighbouring topic, and a callback to an early turn across it. Later turns lean on what earlier ones established instead of restating it, so history has to carry. Every turn is graded, which also shows how answers hold up as context grows |

The benchmark measures what researchers ask, not what the product can answer today: a
slice the current system fails is how a future improvement shows up in the score.

### Ground truth requirements

- Every gold answer is **verified against the actual PDFs**, with supporting evidence
  passage(s) quoted into the dataset (auditable without re-reading the paper). Verification
  is a **separate pass** from drafting: draft, then re-verify each question against fresh
  PDF evidence; drop or fix any that don't hold up. Raw unverified synthetic output is
  not acceptable.
- Set gold (exhaustive, "which of these" scoped questions, and a thread's set turns) = every
  library paper judged against the question as asked, by the strongest available model,
  with its reasoning recorded: **core** papers (the asker clearly expects them) form the
  gold set; **borderline** papers (reasonable researchers would disagree) are acceptable
  either way and neither rewarded nor penalised. Core needs a quote found in the paper.
  The per-paper verdicts are kept for hand review.
- Multi-hop gold = answer + 2–4 key facts, each confirmed by quote in the paper it is
  attributed to + the *minimal* required paper set (removing any one paper makes the
  question unanswerable from the corpus).
- Needle gold = answer + source paper ID + verbatim evidence quote + location in paper;
  every number in the answer must occur in its quote.
- Synthesis gold = rubric of 5–8 required content points (ScholarQA-CS style) + citation
  requirements.
- Visual gold = answer + key facts + source paper + page, verified against the **rendered
  page**, not text: an independent second read of the page, given only the question, must
  reach the same facts, and the question must not be answerable from the paper's text
  (caption included). Values read off an axis carry a tolerance. Every page is read by eye
  before its question ships.
- Conversation gold = per-turn gold of the turn's own kind (set or facts), verified with the
  earlier turns as context. A facts turn must point at exactly the papers its facts come
  from, judged from the user's turns alone. A turn that leans on earlier ones must also
  fail to resolve without them: read alone, as the first message of a new chat, it must
  not pin down what it asks. Most later turns must do so, and a thread of five or more
  turns needs a callback: a turn that leans on one three or more turns before it.
- **Tier awareness:** the dataset schema carries per-question tier validity / tier-relative
  gold so that adding 60/120-paper tiers later does not invalidate v1 questions. (At v1 only
  tier 30 exists; design so gold stays correct relative to whatever corpus subset is active.)

## 4. Harness

- **Runs the real product path, not a mock.** Papers ingested as PDFs through the same
  processing users get; questions asked through the same multi-paper chat path the
  production client exercises. (Determine that path by reading the code —
  `app/llm/multi_paper_operations.py`, the projects conversation APIs — and reuse
  scaffolding patterns from `run_benchmark.py`.)
- **One command end-to-end** from `server/`: ingest corpora (idempotent + resumable),
  run questions, grade, report.
- **`--corpus-size`** selects the library tier per persona (only `30` has data in v1).
  Switching tiers must never require re-ingesting PDFs — ingest once, scope runs to subsets.
- Flags for: per-persona / per-type filtering, question limit, judge model, and a
  **smoke mode** (a handful of questions, completes in minutes, cheap).
- Eval isolation: dedicated eval user + project(s), with a reset/cleanup option so reruns
  start clean without hand-deleting rows.
- **Grading, per type:**
  - Set questions — set precision/recall/F1 over the papers the answer offers as
    answering (the judge records which; naming a paper to set it aside is not returning
    it). Absence probes graded on correct abstention.
  - Multi-hop, needle and other fact questions — share of key facts conveyed + recall of
    the required papers among citations.
  - Scoped — additionally whether every citation stays inside the selection.
  - Synthesis — LLM judge against the question's rubric + citation quality.
  - Visual — graded as facts.
  - Conversation — every turn graded by its kind with the earlier turns as context; the
    thread scores their mean, a turn never reached scores zero, and callbacks are reported
    on their own, as is score by turn next to the context each turn sent.
  - LLM judging is temperature-0, structured-output, judge prompts committed, raw judge
    responses persisted. Prefer deterministic checks over LLM judgment wherever a
    deterministic check exists.
- **Outputs:** timestamped results directory (gitignored) with per-question records
  (question, gold, full response, citations, grades, latency, token usage) and an aggregate
  report (JSON + human-readable) whose headline artifact is a
  **persona × question-type score matrix**, reported per corpus size — that matrix is what
  we compare architectures on.
- **Repeatability:** dataset versioned; each run records git SHA, corpus size, model names,
  and judge model so runs are comparable across time.
- **Noise is measured, not assumed away.** Each question is asked several times in fresh
  threads (default 3); cells report a 95% bootstrap interval over questions, and the run
  reports the mean per-question SD across repeats. Two runs are compared question by
  question (paired), with an interval on the difference. Finished runs can be re-scored
  against corrected gold or a different judge without asking anything again.

## 5. Constraints

- Work on a new branch `eval/corpus-qa-benchmark`; commit in logical chunks; **do not push**.
  The spec file itself (`server/evals/corpus_qa_spec.md`) is committed on the branch.
- Do **not** modify `app/` or `jobs/` code under test. If that seems genuinely necessary,
  stop and surface it instead of working around it.
- Follow `AGENTS.md` and existing `server/evals/` conventions (uv, module invocation,
  unittest). If any shared file is touched, `uv run python -m unittest discover -s tests`
  must pass.
- Respect source rate limits when fetching PDFs. Gold is only as good as the model that
  labels it, so build-time passes use the strongest pinned model; the smoke run must stay
  cheap.
- No PDFs, results, or secrets committed. `.gitignore` updated accordingly.

## 6. Acceptance criteria

1. `cd server && uv run python -m evals.<corpus_qa_entry> --smoke` runs end-to-end against
   the local dev stack and produces a report.
2. Corpus manifest (30 papers × 3 personas, tier + cluster tags, source URLs) and
   96-question dataset present, meeting the per-type counts, **every gold backed by quoted
   evidence that actually appears in the referenced PDF**, or for visual gold by the
   rendered page (spot-checkable).
3. Report includes the persona × type matrix; raw responses and judge outputs persisted
   alongside.
4. Docs (new or updated README under `server/evals/`) sufficient for a new person to set up,
   run, interpret, add questions — **and to scale the corpus to the 60/120 tiers** (the
   scale-up path is documented, not just implied by the schema).
5. Existing server test suite still passes.
