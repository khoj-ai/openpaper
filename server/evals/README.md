# OpenPaper Eval Suite

Measures how well the OpenPaper chat-with-paper pipeline answers questions about research papers, compared against a baseline of sending the raw PDF directly to an LLM.

Two benchmarks live here:

| benchmark | scope | entry point |
|---|---|---|
| **ResearchQA** (this document) | single-paper QA: factual accuracy, groundedness, citation precision/recall | `evals.run_benchmark` |
| **[CorpusQA](corpus_qa/README.md)** | multi-paper QA over a researcher's whole library: exhaustive search, synthesis, needle-in-haystack, multi-hop, questions about figures, long threads, @-mention scoping | `evals.run_corpus_qa` |

For the full write-up of the benchmark design, methods, and results, see the **ResearchQA paper** on [arXiv (2607.11074)](https://arxiv.org/abs/2607.11074) or the [blog version](https://openpaper.ai/blog/benchmark) (also kept locally as [`paper.md`](paper.md)). The dataset is published on HuggingFace at [`khoj-ai/ResearchQA`](https://huggingface.co/datasets/khoj-ai/ResearchQA).

## Why

We need to know whether the retrieval, citation, and prompting harness actually improves answer quality over a naive "throw the PDF at the model" approach. This suite gives us repeatable numbers on factual accuracy, completeness, groundedness, citation precision/recall, and latency across providers and domains.

## Pipeline

```
collect_papers.py -> generate_dataset.py -> run_benchmark.py
```

### 1. `collect_papers.py` -- Build the paper corpus

Queries OpenAlex for open-access papers across domains (biology, ML, psychology, etc.), downloads PDFs, validates them, and uploads to S3. Outputs `benchmark_manifest.json`.

```bash
cd server
uv run python -m evals.collect_papers [OPTIONS]
```

### 2. `generate_dataset.py` -- Generate eval questions

Reads the manifest, sends each paper's PDF to an LLM, and generates question/answer/citation triples. Outputs `eval_dataset.json` with question types (factual, comparative, methodological, etc.) and expected references.

```bash
cd server
uv run python -m evals.generate_dataset [OPTIONS]
```

### 3. `run_benchmark.py` -- Run and grade

Runs each question through either the full OpenPaper harness or a baseline (raw PDF + LLM), then grades with citation metrics and an LLM-as-judge. To run it on the published dataset, fetch it first with `bash evals/download_evals_dataset.sh`. The harness syncs the dataset's papers for an eval user and reads their PDFs from the public benchmark bucket, so a local server's own bucket needs none of them; `benchmark_manifest.json`, which only adds paper titles, abstracts and authors, is optional. The judge stays on `gemini-3.8-flash` whichever models are under test, so runs score alike.

```bash
cd server

# Default: 100 evenly-sampled questions, answered by the server's configured models
uv run python -m evals.run_benchmark

# Full dataset
uv run python -m evals.run_benchmark --full

# Baseline mode (raw PDF, no harness)
uv run python -m evals.run_benchmark --baseline

# Answer on the fast role's model
uv run python -m evals.run_benchmark --fast

# Another model or reasoning effort: set single-paper chat's models for the run
LLM_PAPER_MODELS=openai:gpt-6.1-terra@high uv run python -m evals.run_benchmark

# Compare the configured model's harness vs baseline
uv run python -m evals.run_benchmark --compare

# Compare every model with results on disk
uv run python -m evals.run_benchmark --compare-all
```

Key flags:
- `--full` -- Run entire dataset (default samples 100 evenly-spaced rows)
- `--limit N` -- Sample N evenly-spaced rows
- `--baseline` -- Skip the harness, send PDF directly to the LLM
- `--batch-size N` -- Parallel questions per batch (default 5)
- `--fast` -- Answer on the fast role's model
- `--compare` -- Print the configured model's harness vs baseline table and exit
- `--compare-all` -- Print the table for every model with results on disk and exit
- `--skip-setup` -- Skip user/paper scaffolding on re-runs
- `--skip-grading` -- Skip LLM-as-judge, only compute citation metrics

## Results

Results are saved to `evals/results/` as `eval_{model}.json` and `eval_{model}_baseline.json`. Runs are resumable -- re-running the same command picks up where it left off.

## Metrics

| Metric | Source | Description |
|---|---|---|
| Factual accuracy | LLM judge (1-5) | Are the facts correct? |
| Completeness | LLM judge (1-5) | Does the answer cover all key points? |
| Groundedness | LLM judge (1-5) | Is the answer grounded in paper content? |
| Citation precision | Automated | Fraction of returned citations that match an expected passage: one quotes the other, or the two are similar overall |
| Citation recall | Automated | Fraction of the expected sections cited, by the same match |
| Citation accuracy | Automated | Do cited passages actually exist in the paper? Every question type, adversarial included |
| Premise rejection | LLM judge (0/1) | Adversarial questions only: does the answer reject the false premise rather than answer the question as posed? |
| Latency | Automated | Average and p95 seconds per question |
| TTFA | Automated | Seconds to the first visible answer token, average and p95. Harness only, as the baseline doesn't stream |
| Tokens | Provider usage | Average input, cache write, output and reasoning tokens per question, and the cache hit rate: the share of input tokens read from the provider's cache |

Each row also records the model and provider that answered it, and the summary counts answers per model under `answer_models`. More than one model there means the fallback provider answered some questions, so the run doesn't measure a single model.

## Citation

If you use ResearchQA, the evaluation harness, or the dataset, please cite:

```bibtex
@misc{imran2026researchqa,
  title         = {ResearchQA: Benchmarking Citation-Grounded Question-Answering on Scientific Papers},
  author        = {Imran, Saba and Solanky, Debanjum Singh},
  year          = {2026},
  eprint        = {2607.11074},
  archivePrefix = {arXiv},
  primaryClass  = {cs.CL},
  url           = {https://arxiv.org/abs/2607.11074}
}
```
