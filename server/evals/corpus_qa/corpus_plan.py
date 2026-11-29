"""Curation plan for the CorpusQA persona libraries.

Each persona is one researcher's working library. Two are broad: a few
subtopic clusters the researcher works in, plus near-miss papers from the same
field. One is focused: a single dissertation topic whose clusters are
overlapping facets of it, which is the hard case for retrieval because every
paper in the library looks relevant to every question.

Distractors are near misses, not filler from another field. They are the
adjacent work a researcher in this area actually saves (bulk RNA-seq beside
single-cell, dense retrieval without generation beside RAG), so that answering
"which of my papers do X" takes reading, not topic spotting.

``criterion`` is the cluster's defining property in prose. It is what question
drafting is anchored to and what the per-paper verification pass tests every
paper in the persona against — including distractors, so a distractor that
turns out to satisfy the criterion joins the gold set instead of silently
becoming a false negative.

Growing to tier 60/120 means adding entries to ``target_by_tier`` (and, if a new
subtopic is wanted, a new cluster); nothing else in the pipeline changes.
"""

from __future__ import annotations

from typing import Any

# Minimum acceptable extracted-text length and page count. Filters out
# front-matter-only PDFs, scanned images, and three-page registered reports.
MIN_TEXT_CHARS = 18000
MIN_PAGES = 7
MAX_PAGES = 80


CORPUS_PLAN: dict[str, dict[str, Any]] = {
    "biology": {
        "display_name": "Biology",
        "description": (
            "A molecular biologist working on CRISPR genome editing, single-cell "
            "transcriptomics, and the gut microbiome. Reads PLOS and eLife."
        ),
        "clusters": {
            "crispr_genome_editing": {
                "label": "CRISPR genome editing",
                "criterion": (
                    "The paper uses or engineers CRISPR/Cas-based genome editing or "
                    "CRISPR interference/activation as a core experimental tool or "
                    "object of study."
                ),
                "target_by_tier": {30: 7},
                "queries": [
                    ("plos", "CRISPR", {}),
                    ("elife", "CRISPR Cas9 genome editing", {}),
                    ("plos", "Cas9", {}),
                ],
            },
            "single_cell_transcriptomics": {
                "label": "Single-cell transcriptomics",
                "criterion": (
                    "The paper generates or analyses single-cell (or single-nucleus) "
                    "RNA sequencing data, or proposes a computational method for it."
                ),
                "target_by_tier": {30: 7},
                "queries": [
                    ("elife", "single-cell RNA sequencing", {}),
                    ("plos", "single-cell RNA-seq", {}),
                    ("plos", "single cell transcriptomics", {}),
                ],
            },
            "gut_microbiome": {
                "label": "Gut microbiome",
                "criterion": (
                    "The paper characterises the composition or function of a gut "
                    "microbial community, or its interaction with host physiology."
                ),
                "target_by_tier": {30: 6},
                "queries": [
                    ("plos", "gut microbiome", {}),
                    ("plos", "gut microbiota", {}),
                    ("elife", "gut microbiome composition", {}),
                ],
            },
        },
        "distractors": {
            "target_by_tier": {30: 10},
            "queries": [
                ("plos", "RNA interference knockdown", {}),
                ("plos", "RNA-seq differential expression", {}),
                ("elife", "ATAC-seq chromatin accessibility", {}),
                ("plos", "oral microbiome", {}),
                ("plos", "soil microbial community", {}),
                ("elife", "flow cytometry", {}),
                ("plos", "morpholino", {}),
                ("plos", "bacteriophage", {}),
                ("plos", "skin microbiome", {}),
                ("elife", "transposon mutagenesis", {}),
            ],
        },
    },
    "psychology": {
        "display_name": "Psychology",
        "description": (
            "A cognitive/clinical psychologist working on replication and open "
            "science, mindfulness interventions, and sleep and memory. Reads "
            "PsyArXiv preprints and PLOS."
        ),
        "clusters": {
            "replication_and_open_science": {
                "label": "Replication and open science",
                "criterion": (
                    "The paper's own contribution is about the reliability of "
                    "psychological research itself: it reports a direct or conceptual "
                    "replication of a specific prior finding, or it is a "
                    "meta-scientific study of replicability, publication bias, "
                    "p-hacking, questionable research practices, or open-science "
                    "reforms. A paper that merely preregistered its own study, "
                    "reports a meta-analysis of a substantive effect, or mentions the "
                    "replication crisis in its introduction does NOT satisfy this."
                ),
                "target_by_tier": {30: 7},
                "queries": [
                    ("psyarxiv", "replication", {}),
                    ("psyarxiv", "reproducibility", {}),
                    ("psyarxiv", "questionable research practices", {}),
                ],
            },
            "mindfulness_interventions": {
                "label": "Mindfulness interventions",
                "criterion": (
                    "The paper evaluates a mindfulness or meditation-based "
                    "intervention, or measures trait/state mindfulness in relation to "
                    "a psychological outcome."
                ),
                "target_by_tier": {30: 7},
                "queries": [
                    ("plos", "mindfulness intervention", {}),
                    ("psyarxiv", "mindfulness", {}),
                    ("plos", "meditation training", {}),
                ],
            },
            "sleep_and_memory": {
                "label": "Sleep and memory consolidation",
                "criterion": (
                    "The paper studies, in human participants, how sleep (or "
                    "sleep loss) affects memory, learning, or cognitive "
                    "performance."
                ),
                "target_by_tier": {30: 6},
                "queries": [
                    (
                        "plos",
                        'abstract:"sleep" AND abstract:"memory" AND abstract:"participants"',
                        {"raw": True},
                    ),
                    (
                        "plos",
                        'abstract:"sleep deprivation" AND abstract:"cognitive performance"',
                        {"raw": True},
                    ),
                    (
                        "plos",
                        'abstract:"nap" AND abstract:"memory"',
                        {"raw": True},
                    ),
                ],
            },
        },
        "distractors": {
            "target_by_tier": {30: 8},
            "queries": [
                ("plos", "meta-analysis anxiety", {}),
                ("plos", "cognitive behavioral therapy", {}),
                ("plos", "acceptance and commitment therapy", {}),
                ("plos", "sleep quality", {}),
                ("plos", "insomnia", {}),
                ("psyarxiv", "preregistered", {}),
                ("plos", "mind wandering", {}),
                ("plos", "memory reconsolidation", {}),
            ],
        },
    },
    "rag": {
        "display_name": "RAG (single-topic library)",
        "description": (
            "A PhD student whose whole library is their dissertation topic: "
            "retrieval-augmented generation for question answering. Reads arXiv."
        ),
        "clusters": {
            "retriever_training": {
                "label": "Retriever training",
                "criterion": (
                    "The paper trains, fine-tunes, or adapts the retriever of a "
                    "retrieval-augmented generation system, either jointly with "
                    "the generator or from the generator's feedback."
                ),
                "target_by_tier": {30: 5},
                "queries": [
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"retriever" AND abs:"jointly"',
                        {"categories": "cs.CL,cs.IR", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"retriever" AND abs:"feedback"',
                        {"categories": "cs.CL,cs.IR", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"train the retriever"',
                        {"categories": "cs.CL,cs.IR", "raw": True},
                    ),
                ],
            },
            "context_compression_reranking": {
                "label": "Context compression and reranking",
                "criterion": (
                    "The paper compresses, filters, or reranks retrieved "
                    "passages before they reach the generator of a "
                    "retrieval-augmented system."
                ),
                "target_by_tier": {30: 5},
                "queries": [
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"compression"',
                        {"categories": "cs.CL,cs.IR", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"reranker"',
                        {"categories": "cs.CL,cs.IR", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"filter"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                ],
            },
            "iterative_retrieval": {
                "label": "Iterative and adaptive retrieval",
                "criterion": (
                    "The paper retrieves more than once per question, or decides "
                    "when to retrieve: iterative, adaptive, or multi-hop "
                    "retrieval interleaved with generation or reasoning."
                ),
                "target_by_tier": {30: 5},
                "queries": [
                    (
                        "arxiv",
                        'abs:"adaptive retrieval"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"iterative retrieval"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"multi-hop"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                ],
            },
            "noisy_context_robustness": {
                "label": "Robustness to noisy context",
                "criterion": (
                    "The paper measures or improves how a retrieval-augmented "
                    "generator copes with irrelevant, noisy, or conflicting "
                    "retrieved passages."
                ),
                "target_by_tier": {30: 5},
                "queries": [
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"irrelevant"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"knowledge conflict"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                    (
                        "arxiv",
                        'abs:"retrieval-augmented" AND abs:"noisy"',
                        {"categories": "cs.CL", "raw": True},
                    ),
                ],
            },
        },
        "distractors": {
            "target_by_tier": {30: 10},
            "queries": [
                ("arxiv", "dense retrieval", {"categories": "cs.IR"}),
                ("arxiv", "long-context language models", {"categories": "cs.CL"}),
                ("arxiv", "closed-book question answering", {"categories": "cs.CL"}),
                ("arxiv", "knowledge editing", {"categories": "cs.CL"}),
                ("arxiv", "query expansion", {"categories": "cs.IR"}),
                (
                    "arxiv",
                    'abs:"hallucination" AND abs:"large language models"',
                    {"categories": "cs.CL", "raw": True},
                ),
                ("arxiv", "learned sparse retrieval", {"categories": "cs.IR"}),
                ("arxiv", "conversational search", {"categories": "cs.IR"}),
            ],
        },
    },
}


def persona_metadata() -> dict[str, dict[str, Any]]:
    """Persona + cluster descriptors for the manifest header."""
    return {
        persona: {
            "display_name": plan["display_name"],
            "description": plan["description"],
            "clusters": {
                key: {"label": c["label"], "criterion": c["criterion"]}
                for key, c in plan["clusters"].items()
            },
        }
        for persona, plan in CORPUS_PLAN.items()
    }


def cluster_target(persona: str, cluster: str, tier: int) -> int:
    return CORPUS_PLAN[persona]["clusters"][cluster]["target_by_tier"].get(tier, 0)


def distractor_target(persona: str, tier: int) -> int:
    return CORPUS_PLAN[persona]["distractors"]["target_by_tier"].get(tier, 0)
