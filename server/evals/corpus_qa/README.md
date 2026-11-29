# CorpusQA — multi-paper library QA benchmark

Measures how well OpenPaper answers questions over a **researcher's whole
library**, not a single paper. It is the multi-paper sibling of the ResearchQA
benchmark in [`../README.md`](../README.md); single-paper deep-dive QA is out of
scope here.

The headline artifact is a **persona × question-type score matrix at a stated
corpus size**, each cell with a 95% interval. That matrix is what architecture
changes (retrieval strategy, chunking, reranking, context budgeting, model
choice, prompting) get compared on, and [`compare.py`](compare.py) says whether
a difference between two runs is real.

Baseline (90 questions × 3 repeats, corpus size 30, `gemini-3.8-flash`
answering, `gemini-3.5-flash-lite` gathering evidence, judged by
`gemini-3.1-pro-preview`; score ± half-width of the 95% interval, questions):

```
persona         exhaustive        synthesis         needle            multi_hop         scoped            visual            conversation      all
biology         0.943±0.055 (6)   0.668±0.132 (5)   1.000±0.000 (4)   0.896±0.104 (4)   0.944±0.083 (3)   0.625±0.188 (4)   0.965±0.037 (4)   0.859±0.065 (30)
psychology      0.989±0.016 (6)   0.681±0.097 (5)   1.000±0.000 (4)   0.688±0.115 (4)   1.000±0.000 (3)   0.604±0.156 (4)   0.956±0.038 (4)   0.844±0.067 (30)
rag             0.865±0.077 (6)   0.490±0.157 (5)   1.000±0.000 (4)   0.792±0.156 (4)   0.806±0.167 (3)   0.458±0.188 (4)   0.949±0.034 (4)   0.762±0.084 (30)
by type         0.933±0.040 (18)  0.613±0.086 (15)  1.000±0.000 (12)  0.792±0.087 (12)  0.917±0.083 (9)   0.562±0.118 (12)  0.957±0.022 (12)  0.822±0.043 (90)
```

Where the headroom is:

- **Visual, 0.562.** The system reads extracted text, not figures, and it
  rarely says so: no answer in 36 said it could not see the figure. The split
  between the two patterns says where it stands. Questions that describe a
  remembered figure without naming the paper score 0.729 and find the right
  paper every time (source recall 1.000) — a figure description is enough to
  identify a paper — but convey under half their facts (0.458). Questions that
  name the paper and ask what its figure shows score 0.479 and convey an
  eighth (0.125), since nothing is left to do but read the figure.
- **Synthesis, 0.613.** Answers cite most of the papers a rubric needs
  (citation recall 0.728) but make under half of its points (rubric coverage
  0.498).
- **Multi-hop, 0.792.** The system finds the papers (source recall 0.917) and
  then gets the integration wrong (key facts conveyed 0.667), most of all in
  psychology (0.688).
- **The single-topic library is the hard case.** RAG scores 0.762 overall
  against 0.844–0.859 for the broad libraries, 0.865 on exhaustive search
  where they score 0.94–0.99, and 0.490 on synthesis.
- **Conversations hold up to twelve turns.** Threads score 0.957 and every
  turn is reached. The score is flat from turn 1 to turn 12 while the context
  a turn sends grows from 42k to 68k input tokens, and callbacks — turns that
  lean on one three or more turns back, a sixth of all turns — score 0.876, so
  what the thread established is still carried that far.
- Needles and broad-library exhaustive search are at ceiling at 30 papers.
  The 60 and 120 tiers are where they should start to discriminate.

How much of a difference is real: re-scoring the same answers reproduces every
grade, so the noise is the system's. The mean per-question SD across repeats is
0.055, and the overall interval is ±0.043. Compare runs with `compare.py`,
which pairs each question with itself and so narrows the interval on a
difference well below the cells' own; confirm a slice it flags with a second
run before acting on it, since at 95% one slice in twenty is flagged by chance.

## What it measures

Three fictional researchers, each with a 30-paper working library built from
open-access PDFs. The libraries share no papers and no subtopics:

| persona | library |
|---|---|
| Biology | CRISPR genome editing, single-cell transcriptomics, gut microbiome |
| Psychology | replication and open science, mindfulness interventions, sleep and memory (human studies) |
| RAG | a single dissertation topic; its subtopics are overlapping facets: retriever training, compression and reranking, iterative retrieval, robustness to noisy context |

The broad libraries test whether the system can tell a researcher's subtopics
apart; the focused one is the hard case real projects present, where every
paper looks relevant to every question. Off-subtopic papers are **near
misses** — bulk RNA-seq beside single-cell, dense retrieval without generation
beside RAG, CBT beside mindfulness — so "which of my papers do X" takes
reading the papers, not spotting the topic.

The questions mirror how people use a library in a project chat:

| type | per persona | the behaviour it models |
|---|---|---|
| `exhaustive` | 6 | "what do I have on X", "which of my papers use Y". Includes one **absence probe**, a near miss whose answer is the empty set. |
| `synthesis` | 5 | "how do my papers handle X" — organised, cited long-form. |
| `needle` | 4 | a fact in exactly one paper, not derivable from titles or abstracts. Half name the paper by author/year or short title, half make the system find it. |
| `multi_hop` | 4 | a comparison or contradiction across two or three papers, phrased about the connection without naming the papers. |
| `scoped` | 3 | questions about @-mentioned papers, including a "which of these…" whose property also holds for papers outside the selection. |
| `visual` | 4 | what a chart, plot, gel or diagram shows, in the two ways researchers ask. **Recall**: the figure is remembered, not numbered, and the paper is not named ("the gut microbiome paper with rarefaction curves split by sex") — up to half of each persona's, as far as its pages allow. **Interpretation**: the paper is named and the question asks what its figure shows, how conditions compare, or where a trend peaks. Either way the answer needs the figure; no text of the paper gives it. |
| `conversation` | 4 | a thread of 3, 5, 8 or 12 turns: an opener, narrowing, a drill-in, a comparison, a wander to a neighbouring topic, and a callback to an early turn across it. Later turns lean on what earlier ones established rather than restating it. Every turn is graded. |

The set measures what researchers ask, not what the system can answer today. A
system that reads only extracted text can find the paper a visual question
points at but not the answer; when it learns to read figures, the visual slice
is where that shows.

## Running it

The benchmark drives the real product path over HTTP, so the local dev stack
must be up (see [`../../../DEVELOPMENT.md`](../../../DEVELOPMENT.md)):

```bash
cd jobs   && uv run start     # RabbitMQ + Redis + Celery worker + jobs API (:8001)
cd server && uv run start     # FastAPI (:8000)
```

Then, from `server/`:

```bash
# Smoke: one question of each type, one persona, asked once. Minutes, cheap.
uv run python -m evals.run_corpus_qa --smoke

# Full run: 90 questions across three personas, each asked 3 times.
uv run python -m evals.run_corpus_qa

# Slices
uv run python -m evals.run_corpus_qa --persona rag --type exhaustive
uv run python -m evals.run_corpus_qa --limit 10 --repeats 1

# Re-score a finished run's answers against the current gold or another judge.
# Nothing is asked again.
uv run python -m evals.run_corpus_qa --regrade evals/results/corpus_qa/<run dir>

# Is the candidate better than the baseline? Paired, per question.
uv run python -m evals.corpus_qa.compare <baseline run dir> <candidate run dir>

# Ingest only (useful to warm a fresh machine before timing a run)
uv run python -m evals.run_corpus_qa --ingest-only

# Start clean: delete the eval user's benchmark projects and papers
uv run python -m evals.run_corpus_qa --reset --ingest-only
```

**The first run ingests 90 PDFs** through the real upload pipeline. Every run
after that reuses them: ingestion is keyed on `cache/ingest_state.json`, so it
is idempotent and resumable, and papers or libraries dropped from the manifest
are deleted from the eval account on the next run.

A full run asks 486 chat turns, since a conversation takes 3 to 12 of them,
and took 41 minutes at `--concurrency 6`, sending 25.8M input tokens (5.8M of
them read from cache) and generating 1.2M output tokens over 2,517 LLM calls,
plus 0.6M judge tokens. To iterate on one area, run its slice (`--type
visual`, `--persona rag`) and keep the full run for decisions.

Useful flags:

| flag | effect |
|---|---|
| `--corpus-size N` | Library tier per persona. Only `30` has data so far. Never re-ingests: larger tiers reuse the same papers. |
| `--persona`, `--type` | Repeatable filters. |
| `--limit N`, `--smoke` | Cheap subsets. |
| `--repeats N` | Times each question is asked, in fresh threads (default 3; 1 with `--smoke`). |
| `--concurrency N` | Questions answered in parallel (default 4). |
| `--regrade RUN_DIR` | Re-score a finished run against the current gold and judge. |
| `--skip-ingest` | Skip the ingest phase entirely. |
| `--reset` | Delete the eval user's projects + papers, clear ingest state. |
| `--judge-model` | Judge model name (Gemini). |
| `--base-url` | Server to hit; also `CORPUS_QA_BASE_URL`. |

### Isolation

Everything lives under a dedicated user, `corpus-qa-eval@openpaper.ai`,
separate from the single-paper benchmark's `eval@openpaper.ai`. Each persona and
tier gets its own project (`CorpusQA — Biology (tier 30)`). `--reset` deletes
exactly those projects and that user's papers; it touches nothing else.

## Reading the output

Results land in `evals/results/corpus_qa/<timestamp>-size<N>-<run id>/`
(gitignored):

```
report.txt        the score matrix, printed at the end of the run too
report.md         same, plus sub-metrics and the weakest questions
report.json       run metadata + summary + every answer's record
judge/<qid>-r<n>.json  raw judge prompt, system prompt, and response per answer
```

Each answer's record carries the question (and any earlier turns with the
answers they got), the tier-resolved gold, the full answer, every citation with
its `paper_id`, the tool calls the evidence agent made, latency, judge token
usage, and the grade breakdown. A conversation's row also keeps every turn,
each with its own answer, citations, timing and usage, under `turns`, and its
grade has each turn's grade. Every row carries what the answer cost and how
fast it came:

| field | what it is |
|---|---|
| `latency_seconds` | from sending the question to the end of the stream |
| `ttfa_seconds` | from sending the question to the first visible answer text |
| `input_tokens`, `cached_input_tokens`, `cache_write_tokens` | prompt tokens over the turn's LLM calls, and the part read from or written to the provider's cache |
| `output_tokens`, `reasoning_tokens` | tokens generated, and the part spent reasoning |
| `llm_calls` | LLM calls the turn made: the evidence agent's steps and its tools, the answer, the thread rename |
| `answer_model`, `answer_provider` | the model that wrote the answer, after any fallback |

The usage is the server's own count for the turn, reported to the benchmark in
a final `usage` event of the chat stream. The server sends it only when the
request asks with `include_usage` and the user is an admin, which the eval
user is made. A count the provider doesn't report is null, not zero, and every
figure is averaged over the answers that reported it. For a conversation the
figures are the whole thread's: latency, tokens and calls summed over its
turns, and TTFA the mean over them, since each turn makes the user wait. Chart
jobs the turn queued run after it and are not counted.

`report.txt` and `report.md` show these per question type next to the score
matrix, with p95 latency and TTFA and the cache hit rate, the share of input
tokens read from cache. They warn when the answers came from more than one
model, since then a fallback provider answered part of the run. A run with
conversations also shows them turn by turn: the mean score at each turn next
to the input tokens that turn sent, which is how answers hold up as a thread's
context grows.

### Noise

The answer path is not deterministic, so a single ask per question confounds a
change with luck. Each question is asked `--repeats` times in fresh threads and
its score is the mean over repeats. Cells report a **95% bootstrap interval
over questions** (`0.812±0.061 (6)`), and the run reports the **mean
per-question SD across repeats** — the noise of the system and judge on a fixed
question.

To compare two runs, use `compare.py`, not the two matrices: it pairs each
question with itself, so the spread between easy and hard questions drops out
of the interval, and it flags the slices whose interval on the difference
excludes zero. Runs are comparable only when dataset, manifest, corpus size and
judge agree; `compare.py` warns when they do not. It pairs latency, TTFA, input,
cached, output and reasoning tokens, and LLM calls the same way, so a change
shows its cost and speed next to its score. A figure one of the runs did not
record is not compared.

`run` records the git SHA, corpus size, dataset and manifest versions, the
server's answer model, and the judge model, so two runs are comparable only when
those agree.

### Scoring

The judge reads; the scores are computed.

| answer kind | used by | headline `score` | the judge decides |
|---|---|---|---|
| set | `exhaustive`, "which of these" `scoped` | F1 of returned vs gold papers | which papers the answer offers as answering |
| facts | `needle`, `multi_hop`, other `scoped` | mean(key facts conveyed, required-paper recall in citations) | which key facts the answer conveys |
| facts | `visual` | mean(key facts conveyed, source paper cited) | which key facts the answer conveys |
| rubric | `synthesis` | mean(rubric coverage, citation recall) | which rubric points the answer makes, fully or partly |
| per turn | `conversation` | mean over turns, each graded by its own kind (set or facts) | as for that kind |

For set questions the judge gets the library roster and lists the papers the
answer **offers as answering**, whether by citation, title or description. An
answer that names a paper to set it aside ("this one studies mice, so I left it
out") has not returned it; no citation or title-matching rule can tell the two
apart. Gold papers are either **core** — the asker clearly expects them — or
**acceptable** — borderline for the question as asked. Returning an acceptable
paper is not a false positive, and missing one is not a miss.

A rubric point is usually a claim plus the detail that pins it down, so the
judge marks each point covered, partial or missed, worth 1, ½ and 0: one
missing number does not score the same as a missing argument.

A conversation turn is judged with the turns before it as the conversation,
the way a user would read the answer. A turn the thread never reached, because
an earlier one failed, scores zero: the user would be stuck there too. Turns
that lean on one three or more turns back are callbacks, and
`callback_score` is their mean.

A key fact read off a figure states a tolerance ("about 5.3, between 5.1 and
5.5"), and the judge accepts any value within it.

Absence probes are scored on two judged questions: did the answer tell the user
the library has nothing on this, and did it claim coverage that isn't there.
Naming an adjacent paper while saying it does not cover the topic is a *good*
abstention.

Scoped questions also report `scope_respected`: whether every citation stayed
inside the selection. `citation_grounding` is reported for every type: the
fraction of cited quotes that actually appear in the paper they are attributed
to. A quote counts when it is in either the eval's own PDF text or the text the
server extracted at ingestion (cached in `cache/ingested/`), since the two
parsers disagree on hyphenation, ligatures and tables.

All judging is temperature 0 with structured output, reasoning before each
verdict, by a pinned model that is not the one under test. Prompts live in
[`judge_prompts.py`](judge_prompts.py); raw responses are persisted per run.

## The dataset

Committed, all hand-auditable:

- **[`corpus_manifest.json`](corpus_manifest.json)** — 90 papers. Each records
  its persona, scale tier, cluster membership, role (`cluster` / `distractor`),
  source, source URL, PDF URL, licence, page/char counts, and a SHA-256 of the
  PDF that was validated at curation time.
- **[`corpus_qa_dataset.json`](corpus_qa_dataset.json)** — 90 questions with
  kind-specific gold, each backed by verbatim quotes that were checked to occur
  in the referenced PDF, or, for a visual question, by the page it was read
  from.
- **[`drafts/`](drafts)** and **[`review.json`](review.json)** — the drafted
  candidate pools verification reads, and the hand-review decisions it applies
  on top. With the manifest they regenerate the dataset.

**PDFs are never committed.** They are re-fetched from the manifest's source
URLs into `cache/pdfs/` on demand, and the run warns if a paper's bytes have
drifted from the recorded SHA-256.

Sources: arXiv (RAG), PLOS + eLife (biology), PsyArXiv + PLOS (psychology). Every
paper is open access; the licence is recorded per paper.

### Auditing a gold answer

```bash
cd server
uv run python -c "
from evals.corpus_qa.paths import DATASET_PATH
from evals.corpus_qa.schema import Dataset
from evals.corpus_qa import pdf_store
from evals.text_match import SearchableText

q = next(q for q in Dataset.load(DATASET_PATH).questions if q.question_id == 'bio-ndl-1')
print('Q:', q.question)
print('A:', q.gold['answer'])
print('quote:', q.gold['quote'], '@', q.gold['location'])
text = pdf_store.cached_text(q.gold['paper_key'])
print('quote is in the PDF text:', SearchableText(text).contains(q.gold['quote']))
"
```

(If the PDF is not cached yet, `--ingest-only` or any run will fetch it.)

A visual question's gold names its paper and page. Render the page and look:

```bash
cd server
uv run --group evals python -c "
from evals.corpus_qa.paths import DATASET_PATH
from evals.corpus_qa.schema import Dataset
from evals.corpus_qa import pages

q = next(q for q in Dataset.load(DATASET_PATH).questions if q.question_id == 'bio-vis-1')
print(q.question, q.gold['key_facts'])
pages.render(q.gold['paper_key'], q.gold['page'])
print('see evals/corpus_qa/cache/pages/%s-p%d.png' % (q.gold['paper_key'], q.gold['page']))
"
```

Set questions keep every paper's verdict and the reasoning behind it in
`gold.evidence`; the full per-paper table, including the `no` verdicts, is
written to `cache/adjudication/<persona>.json` when verification runs, and
for conversation turns to `cache/adjudication/<persona>-threads.json`.

`tests/test_corpus_qa.py` enforces the structural invariants: per-type counts,
gold keys resolving to papers in the asking persona's library, quoted evidence
wherever gold is claimed, lookup answers that state what their quote says,
absence probes with no core or acceptable papers, scoped gold inside the
selection, multi-hop and unnamed needle questions that do not name their
papers, visual gold read from a real page of its paper that the text does not
answer, and conversations that span short and long threads whose later turns
lean on earlier ones.

## Rebuilding or extending the dataset

Three commands, run from `server/`. They are only needed when curating — a
normal benchmark run touches none of them. Drafting and verifying render PDF
pages for visual questions, which needs pymupdf from the `evals` dependency
group.

```bash
# 1. Curate: search sources, download + parse-validate PDFs, classify each
#    paper against its persona's cluster criteria, write the manifest.
#    --reclassify re-decides membership for papers already in it.
uv run python -m evals.corpus_qa.build_corpus --tier 30 [--persona biology]

# 2. Draft questions (nothing here is trusted) into drafts/<persona>.json.
#    --pool NAME drafts only that pool;
#    --top-up needle|multi_hop|visual|conversation
#    --round N appends candidates to one pool.
uv run --group evals python -m evals.corpus_qa.generate_questions [--persona biology]

# 3. Verify against fresh PDF evidence; drop or repair whatever fails.
uv run --group evals python -m evals.corpus_qa.verify_questions [--persona biology]
```

The corpus plan — personas, cluster criteria, per-tier targets, and the search
queries behind each — lives in [`corpus_plan.py`](corpus_plan.py). A candidate
joins the library only when its full text verifies into the cluster it was
searched for, or, for a distractor, into no cluster while still being in the
persona's field; anything else is discarded. To drop a paper, delete its
manifest entry; its key is never reused. Build-time LLM calls are
content-addressed in `cache/llm/`, so re-running a pass whose prompts haven't
changed costs nothing.

Every build pass — classification, drafting, verification — uses the strongest
pinned model in [`llm_util.py`](llm_util.py), because gold is only as good as
the model that labels it. Verification is a separate pass from drafting, and it
is strict:

- **set** — every paper in the library is judged against the question as asked
  (one call per paper covers all of a persona's set questions): core,
  borderline, or no, with reasoning first and a verbatim quote that is then
  *deterministically* confirmed to occur in that PDF. A core verdict whose quote
  is not found is demoted to borderline. Absence probes must have neither; the
  drafter supplies a pool and the first clean one wins.
- **needle** — the quote must exist in the source PDF and sit past its front
  matter; the answer is re-derived from the paper and every number in it must
  occur in the quote; the question must not be answerable from titles and
  abstracts, and no other paper may answer it. Unnamed needles must not name
  any library paper.
- **multi_hop** — the question must not name its papers; every key fact must
  be confirmed by quote in the paper it is attributed to, every paper must
  carry one, and the set must be minimal: dropping any paper has to make the
  question unanswerable.
- **scoped** — "which of these" gold is the library-wide gold restricted to
  the selection, built only where gold papers sit outside it; comparisons are
  checked fact by fact.
- **synthesis** — every rubric point must be backed by a verifiable quote from a
  paper it names. Questions left with fewer than five points are dropped.
- **visual** — drafted from a rendered figure page with the paper's text
  alongside, so the drafter can avoid what the text says, and never by figure,
  panel or table number. A second read of the page, given only the question,
  must reach the same key facts, and the question must not be answerable from
  either text of the paper: the eval's own extraction or the text the library
  ingested, caption included. A recall question must not name its paper, and
  the figure it describes must point at exactly one paper in the library; an
  interpretation question must name its paper. Only a third to a half of
  candidates survive, so the pool takes top-ups.
- **conversation** — set turns are adjudicated paper by paper with the earlier
  turns as context, in a batch of their own; facts turns keep only facts
  confirmed by quote, and must point at exactly the papers those facts come
  from, judged from the user's turns alone. A turn that leans on earlier ones
  must fail to resolve without them: read alone, as the first message of a new
  chat, it must not pin down what it asks. A turn that restates its context,
  is ambiguous even with the thread, or opens with a stock transition gets one
  rewrite with the same meaning; if it is still ambiguous the thread is
  dropped, and if it still resolves alone it counts as a standalone turn. Most
  later turns must then still lean on earlier ones, and a thread of five or
  more turns needs a callback.

After verification, read the questions and the adjudication table before
shipping, look at every visual question's page, and read the weakest
questions of a first run: the checks above catch unsupported gold, not a
premise that fits more papers than the gold uses, a rubric point the question
never asked for, a core paper whose quote did not survive PDF hyphenation, or
a value two reads of the same model both misread off a plot.

Review decisions live in [`review.json`](review.json), and verification
applies them, so the dataset is reproducible from the committed drafts and
review:

- a **swap** puts a spare candidate from the same pool in a rejected
  candidate's place before verification, so every other question keeps its
  id;
- an **edit** rewords a verified question, sets its gold answer, promotes a
  paper to core with a quote that must be in its PDF, makes a paper
  acceptable, or narrows a key fact.

Each carries its reason, which also lands in the question's `notes`. A swap or
edit that no longer matches a draft is logged as stale. If verification leaves
a type short, top up that pool and verify again; candidates that already
survived keep their place.

## Scaling to 60 and 120 papers

Tiers are **nested**: 30 ⊂ 60 ⊂ 120. Every paper records the *smallest* tier
that contains it, and the active library at `--corpus-size N` is every paper
with `tier <= N`. Gold that names papers is filtered through the same rule, so
appending tier-60 papers cannot change any tier-30 answer. Growing the corpus is
a data operation; no harness code changes.

To add the 60-paper tier:

1. **Raise the targets.** In `corpus_plan.py`, add `60:` entries to each
   cluster's and each persona's `target_by_tier` (e.g. `{30: 8, 60: 16}`). Add a
   new cluster if the bigger library should cover a new subtopic.
2. **Curate.** `uv run python -m evals.corpus_qa.build_corpus --tier 60`. It
   only fetches the shortfall, keeps existing papers and their keys, and stamps
   the new ones `tier: 60`.
3. **Extend the set gold.** Re-run adjudication for the existing set
   questions against the tier-60 library; it will find the newly-matching
   papers. Append those keys to `gold.paper_keys` / `gold.acceptable_paper_keys`
   — do not remove or reorder anything. Tier-30 runs keep their original gold
   because resolution filters by tier.
4. **Re-check the questions that uniqueness depends on.** A tier-60 paper can
   break a needle question (a second paper now reports the same fact) or a
   multi-hop question (a third paper makes the pair non-minimal). Re-run
   `verify_questions --tier 60`; where a question no longer holds, set its
   `max_tier: 30` rather than deleting it, so tier-30 runs stay reproducible.
5. **Add tier-60 questions.** Draft and verify new questions at `--tier 60` and
   give them `min_tier: 60`. The per-type mix should hold at each tier.
6. **Ingest.** `uv run python -m evals.run_corpus_qa --corpus-size 60
   --ingest-only`. Papers already in the database are added to the tier-60
   project as associations; nothing is re-uploaded.

Tier 120 is the same loop again.

## Known limitations

- **A turn's usage misses the tokens of a call that failed.** A stream the
  provider re-sends counts every attempt, but a call that raised, such as one
  handed to the fallback provider, reported nothing to count.
- **The judge is Gemini-only.** It talks to the Gemini SDK directly (in
  `llm_util.py`) rather than the product's provider abstraction, because that
  abstraction exposes no temperature control and the spec requires temperature
  0. It is a different model from the one answering, but the same family.
- **Visual gold rests on one model family read twice.** The drafter and the
  second reader are the same model, so they can share a misreading; looking at
  each page by eye is what catches it.
- **Regrading skips changed questions.** A row whose question or earlier turns
  differ from the current dataset is not re-scored, since its answer was to a
  different question.
- **Regrading needs the same library.** `--regrade` maps citations back to
  papers through the current ingest state, so it is only valid until the next
  `--reset`.
- **Cluster sizes drift by a paper or two** between curation runs, because
  cluster membership is decided from full text rather than from the search query
  that surfaced the paper. That is the intended trade: gold correctness over
  round numbers.
