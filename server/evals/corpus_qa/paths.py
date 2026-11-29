"""Canonical file locations for the CorpusQA benchmark."""

import os

PACKAGE_DIR = os.path.dirname(os.path.abspath(__file__))
EVALS_DIR = os.path.dirname(PACKAGE_DIR)
SERVER_DIR = os.path.dirname(EVALS_DIR)
ENV_PATH = os.path.join(SERVER_DIR, ".env")

MANIFEST_PATH = os.path.join(PACKAGE_DIR, "corpus_manifest.json")
DATASET_PATH = os.path.join(PACKAGE_DIR, "corpus_qa_dataset.json")

# Committed: the drafted candidate pools verification reads, one file per
# persona, and the hand-review decisions it applies on top. Together they make
# the dataset reproducible from the repository.
DRAFTS_DIR = os.path.join(PACKAGE_DIR, "drafts")
REVIEW_PATH = os.path.join(PACKAGE_DIR, "review.json")


def draft_path(persona: str) -> str:
    return os.path.join(DRAFTS_DIR, f"{persona}.json")


# Gitignored: PDFs, extracted text, build-time LLM cache, ingest bookkeeping.
CACHE_DIR = os.path.join(PACKAGE_DIR, "cache")
INGEST_STATE_PATH = os.path.join(CACHE_DIR, "ingest_state.json")

RESULTS_DIR = os.path.join(EVALS_DIR, "results", "corpus_qa")
