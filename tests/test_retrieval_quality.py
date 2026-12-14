"""Retrieval quality gate: a paraphrase must find its document, exactly.

This is the gate the pipeline was missing. `test_search.py` proves that search
returns *something* and that isolation holds; it says nothing about whether a
question phrased differently from the stored text finds the stored text. Every
defect behind #63/#64 passed the entire suite.

The embedder is a controlled one: four concepts, one axis each, so the test
measures the fusion pipeline (keyword filtering, the similarity floor, ranking,
truncation) and not a model's behaviour. Model quality is measured by the eval
axes, not here -- deliberately, so this gate is deterministic and offline.
"""

from __future__ import annotations

import os
import tempfile

CONCEPTS: dict[str, tuple[str, ...]] = {
    "pet": ("cat", "tabby", "miso", "pet", "animal"),
    "car": ("volvo", "car", "drive", "clutch", "estate"),
    "drink": ("coffee", "flat", "drink", "morning", "sugar"),
    "wedding": ("sister", "married", "lisbon", "wedding", "celebration"),
}

DOCS = {
    "pet": (
        "We adopted a grey tabby cat called Miso in December 2023. "
        "Miso is allergic to chicken and sleeps on the windowsill."
    ),
    "car": (
        "The car is a 2012 Volvo estate with 180000 kilometres on it, "
        "and the clutch needs replacing."
    ),
    "drink": "The usual order is a flat white with no sugar, taken at the desk around nine.",
    "wedding": (
        "My sister married Tomas in Lisbon in June 2025, and the reception "
        "was held in a tiled courtyard near the river."
    ),
}

# Deliberately none of the target document's content words.
QUERIES = {
    "what animal do they keep at home": "pet",
    "what do they drive": "car",
    "what is their morning drink": "drink",
    "where did the family celebration happen": "wedding",
}


class ConceptEmbedder:
    """One axis per concept; cosine 1.0 for the right concept, 0.0 otherwise."""

    dims = len(CONCEPTS)

    def embed(self, texts: list[str]) -> list[list[float]]:
        out = []
        for text in texts:
            lowered = text.lower()
            vec = [
                1.0 if any(word in lowered for word in words) else 0.0
                for words in CONCEPTS.values()
            ]
            norm = sum(value * value for value in vec) ** 0.5 or 1.0
            out.append([value / norm for value in vec])
        return out


def _corpus():
    from memoratum import db
    from memoratum.ingest import process_all

    conn = db.connect(os.path.join(tempfile.mkdtemp(), "quality.db"))
    for key, content in DOCS.items():
        db.create_document(conn, container_tag="u1", content=content, custom_id=key)
    process_all(conn, ConceptEmbedder())
    return conn


def test_paraphrase_returns_exactly_its_document() -> None:
    """Rank 1 is not enough: a stopword match used to drag in every document.

    Before the stopword fix, fts_query() OR-ed "what"/"is"/"the", so a query
    with no content overlap still returned the whole corpus. `min_similarity`
    then drops the vector noise, leaving exactly one correct hit.
    """
    from memoratum.search import search

    conn = _corpus()
    miss = 0
    for query, want in QUERIES.items():
        hits = search(
            conn, ConceptEmbedder(), query, container_tag="u1", limit=10, min_similarity=0.5
        )
        assert len(hits) == 1, f"{query!r} returned {len(hits)} documents, want 1"
        assert hits[0]["chunk"] == DOCS[want], f"{query!r} did not return the {want} document"
        miss += 1
    assert miss == len(QUERIES) == 4
    conn.close()


def test_unrelated_question_returns_nothing() -> None:
    """An agent memory layer must be able to say "I have nothing"."""
    from memoratum.search import search

    conn = _corpus()
    hits = search(
        conn,
        ConceptEmbedder(),
        "how do I renew a passport",
        container_tag="u1",
        limit=10,
        min_similarity=0.5,
    )
    assert hits == []
    conn.close()


def test_the_offline_default_cannot_answer_a_paraphrase() -> None:
    """The gate must measure something the shipped default cannot do.

    If HashEmbedder ever started answering paraphrases, this test would fail
    and the README claim that it is a stub would need revisiting -- which is
    the point: the documentation and the behaviour stay tied together.
    """
    from memoratum.embeddings import HashEmbedder
    from memoratum.search import search

    conn = _corpus()
    hits = search(
        conn,
        HashEmbedder(dims=64),
        "what do they drive",
        container_tag="u1",
        limit=10,
        min_similarity=0.5,
    )
    assert hits == [], "the hash embedder must not produce a semantic match"
    conn.close()
