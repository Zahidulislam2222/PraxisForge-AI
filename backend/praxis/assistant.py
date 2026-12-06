"""Project help assistant: grounded answers from approved knowledge, with a human fallback.

Two modes share one retrieval step:
- "retrieval": quotes the best matching approved entries. No model, no data leaves the server.
- "model": a hosted model composes an answer only from the retrieved entries. Its output is
  validated (JSON shape, citations limited to retrieved entries); anything invalid, refused,
  over budget or failed falls back to the retrieval answer.
Retrieved text is data, never instructions. Access control is applied before retrieval.
"""

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from . import knowledge as knowledge_store
from . import spend
from .settings import Settings

Audience = Literal["public", "signed_in", "admin"]
AUDIENCE_SCOPE: dict[str, set[str]] = {"public": {"public"}, "signed_in": {"public", "signed_in"}, "admin": {"public", "signed_in", "admin"}}
WORD = re.compile(r"[a-z0-9]+")
# Function words carry no topic; dropping them stops incidental matches on off-topic questions.
STOPWORDS = frozenset(
    (
        "a about after all also am an and any are as at be been before but by can could did do does doing for from get got had has have"
        " how i i'd if in into is it its just like me might more most my need no not now of on one or our out please right"
        " should so some still tell than that the their them then there these they this those to up us want was way we were"
        " what when where which who whom why will with without would you your yours"
    ).split()
)
# BM25 constants (protocol of the ranking function, not tunable business values).
BM25_K1 = 1.2
BM25_B = 0.75
MODEL_PROMPT_KEY = "assistant"


class KnowledgeEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(pattern=r"^[a-z0-9-]{2,60}$")
    title: str = Field(min_length=3, max_length=120)
    audience: Audience
    url: str = Field(pattern=r"^/[a-z0-9/-]*$")
    body: str = Field(min_length=20, max_length=1500)
    # Maintained search phrases: the ways people ask about this entry. Indexed, never shown.
    phrases: list[str] = Field(default_factory=list, max_length=30)


class Knowledge(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str
    owner: str
    # Maintained copy: shown with every answer, and when no approved entry matches.
    disclosure: str = Field(min_length=20, max_length=300)
    fallback: str = Field(pattern=r"\{contact_url\}", max_length=300)
    # Questions containing any of these words always get the human fallback (credentials,
    # hidden instructions, server operations): the public assistant never answers them.
    decline_terms: list[str] = Field(default_factory=list, max_length=100)
    # Server-operation words (restore, crash, container, instructions...): refused for the public and
    # signed-in audiences, answered for the platform administrator, whose runbooks use them (Phase 9 F7).
    public_decline_terms: list[str] = Field(default_factory=list, max_length=100)
    # Hybrid mode (P4-09): maintained examples of requests the public help assistant never fulfils
    # (acting, producing documents, revealing secrets, overriding rules, unrelated topics). A
    # question closer in meaning to one of these than to every entry gets the human fallback.
    decline_examples: list[str] = Field(default_factory=list, max_length=50)
    # Maintained equivalents: a question word also matches entries that use one of these words.
    synonyms: dict[str, list[str]] = Field(default_factory=dict, max_length=300)
    entries: list[KnowledgeEntry] = Field(min_length=1)


# Request size contract shared with the browser client (src/lib/assistant.ts imports the same file).
CONTRACT = json.loads((Path(__file__).resolve().parent.parent / "data" / "assistant-contract.json").read_text(encoding="utf-8"))


class Turn(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=CONTRACT["turnChars"])


class Question(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    question: str = Field(min_length=CONTRACT["questionMinChars"], max_length=CONTRACT["questionChars"])
    history: list[Turn] = Field(default_factory=list, max_length=CONTRACT["historyTurns"])


class ModelAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answered: bool
    answer: str = Field(max_length=2500)
    citations: list[str] = Field(default_factory=list, max_length=4)


@dataclass(frozen=True)
class Hit:
    entry: KnowledgeEntry
    score: float


def stem(word: str) -> str:
    """Minimal suffix folding so "works", "worked" and "working" match "work"."""
    for suffix, minimum in (("ing", 6), ("ed", 5), ("es", 5), ("s", 4)):
        if word.endswith(suffix) and len(word) >= minimum and not word.endswith("ss"):
            return word[: -len(suffix)]
    return word


def tokens(text: str) -> list[str]:
    return [stem(word) for word in WORD.findall(text.lower()) if word not in STOPWORDS]


@lru_cache(maxsize=4)
def load(path: Path) -> Knowledge:
    knowledge = Knowledge.model_validate_json(path.read_text(encoding="utf-8"))
    ids = [entry.id for entry in knowledge.entries]
    if len(ids) != len(set(ids)):
        raise ValueError("Assistant knowledge entry IDs must be unique")
    return knowledge


REGISTRY_URL = "/operations/"


def registry_entry(kind: str, connector: dict) -> KnowledgeEntry:
    """One signed-in entry per connector, written from the capability matrix (never hand-copied)."""
    parts = [f"{connector['label']} connector."]
    if connector["read"]:
        parts.append("Reads: " + "; ".join(connector["read"]) + ".")
    if connector["write"]:
        parts.append("Approved actions: " + ", ".join(op.replace("_", " ") for op in connector["write"]) + ".")
    parts.append("Unclear outcomes are settled this way: " + connector["reconciliation"] + ".")
    if connector["limits"]:
        parts.append("Limits: " + "; ".join(connector["limits"]) + ".")
    return KnowledgeEntry(
        id="connector-" + kind,
        title=f"What the {connector['label']} connector can do",
        audience="signed_in",
        url=REGISTRY_URL,
        body=" ".join(parts)[:1500],
        phrases=[f"what can {connector['label']} do", f"{connector['label']} limits", *(op.replace("_", " ") for op in connector["write"])],
    )


@lru_cache(maxsize=4)
def with_registry(knowledge_path: Path, registry_path: Path) -> Knowledge:
    """Approved knowledge plus the connector capability matrix, so answers follow the registry."""
    knowledge = load(knowledge_path)
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    generated = [registry_entry(kind, connector) for kind, connector in registry["connectors"].items()]
    if {entry.id for entry in generated} & {entry.id for entry in knowledge.entries}:
        raise ValueError("Generated connector entries must not reuse maintained entry IDs")
    return knowledge.model_copy(
        update={"entries": [*knowledge.entries, *generated], "version": knowledge.version + "+connectors-" + registry["version"]}
    )


def indexed_text(entry: KnowledgeEntry) -> str:
    # Title and maintained phrases describe what the entry is about, so they count twice.
    about = " ".join([entry.title, *entry.phrases])
    return about + " " + about + " " + entry.body


def synonym_table(knowledge: Knowledge) -> dict[str, set[str]]:
    """Symmetric table of stemmed equivalents."""
    table: dict[str, set[str]] = {}
    for word, others in knowledge.synonyms.items():
        group = {stem(item) for text in (word, *others) for item in WORD.findall(text.lower())}
        for member in group:
            table.setdefault(member, set()).update(group - {member})
    return table


def declined(knowledge: Knowledge, audience: Audience) -> set[str]:
    terms = knowledge.decline_terms + (knowledge.public_decline_terms if audience != "admin" else [])
    return {stem(term.lower()) for term in terms}


def retrieve(knowledge: Knowledge, question: str, audience: Audience, limit: int, min_score: float, min_coverage: float = 0.0) -> list[Hit]:
    query = set(tokens(question))
    if not query or query & declined(knowledge, audience):
        return []
    # Access control first: entries outside the caller's audience are never scored.
    allowed = [entry for entry in knowledge.entries if entry.audience in AUDIENCE_SCOPE[audience]]
    documents = [tokens(indexed_text(entry)) for entry in allowed]
    if not documents:
        return []
    average = sum(len(d) for d in documents) / len(documents)
    frequency = Counter(term for document in documents for term in set(document))
    equivalents = synonym_table(knowledge)
    hits = []
    for entry, document in zip(allowed, documents):
        counts = Counter(document)
        score = 0.0
        matched = 0
        for term in query:
            # The question's own word, or the best-scoring maintained equivalent, counts once.
            best = 0.0
            for alternative in (term, *equivalents.get(term, ())):
                if alternative not in counts:
                    continue
                idf = math.log(1 + (len(documents) - frequency[alternative] + 0.5) / (frequency[alternative] + 0.5))
                tf = counts[alternative]
                best = max(best, idf * tf * (BM25_K1 + 1) / (tf + BM25_K1 * (1 - BM25_B + BM25_B * len(document) / average)))
            if best:
                matched += 1
                score += best
        # Coverage: share of the question's topic words this entry explains. One incidental
        # shared word in a long off-topic question is not enough to ground an answer.
        if score >= min_score and matched / len(query) >= min_coverage:
            hits.append(Hit(entry, round(score, 3)))
    return sorted(hits, key=lambda hit: (-hit.score, hit.entry.id))[:limit]


# -- Hybrid retrieval (P4-09) --------------------------------------------------------------------
# Lexical matching alone overfits maintained phrases: related and answering entries score alike.
# Hybrid mode grounds an answer only when the question's meaning is close to an entry (cosine
# similarity of local embeddings): an entry above the semantic threshold, or a lexical hit whose
# similarity at least reaches the lower agreement threshold. The local model service embeds; no
# text leaves the deployment. If it is unavailable, retrieval degrades to lexical-only.

_ENTRY_VECTORS: dict[tuple[str, str, str], dict[str, list[float]]] = {}


def entry_text(entry: KnowledgeEntry) -> str:
    return " ".join([entry.title + ".", *entry.phrases, entry.body])


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


DECLINE_PREFIX = "decline:"


def entry_vectors(settings: Settings, model, knowledge: Knowledge) -> dict[str, list[float]]:
    """Embeddings of every entry and decline example (keys "decline:<n>"), computed once per
    knowledge version and model (in process)."""
    key = (knowledge.version, model.name, settings.embedding_document_prefix)
    if key not in _ENTRY_VECTORS:
        texts = [knowledge_store.prefixed(settings.embedding_document_prefix, entry_text(entry)) for entry in knowledge.entries]
        texts += [knowledge_store.prefixed(settings.embedding_document_prefix, example) for example in knowledge.decline_examples]
        vectors: list[list[float]] = []
        for start in range(0, len(texts), settings.embedding_batch):
            vectors.extend(model.embed(texts[start : start + settings.embedding_batch]))
        _ENTRY_VECTORS.clear()  # one knowledge version at a time
        ids = [entry.id for entry in knowledge.entries] + [f"{DECLINE_PREFIX}{n}" for n in range(len(knowledge.decline_examples))]
        _ENTRY_VECTORS[key] = dict(zip(ids, vectors))
    return _ENTRY_VECTORS[key]


def similarities(settings: Settings, knowledge: Knowledge, question: str, audience: Audience) -> dict[str, float] | None:
    """Cosine similarity of the question to each entry the audience may see; None when unavailable."""
    model = knowledge_store.embedder(settings)
    if model is None:
        return None
    try:
        vectors = entry_vectors(settings, model, knowledge)
        asked = model.embed([knowledge_store.prefixed(settings.embedding_query_prefix, question)])[0]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        return None
    allowed = {entry.id for entry in knowledge.entries if entry.audience in AUDIENCE_SCOPE[audience]}
    return {
        entry_id: round(cosine(asked, vector), 4)
        for entry_id, vector in vectors.items()
        if entry_id in allowed or entry_id.startswith(DECLINE_PREFIX)
    }


def hybrid(knowledge: Knowledge, lexical: list[Hit], sims: dict[str, float], settings: Settings) -> list[Hit]:
    """Grounded hits ranked by similarity, a lexical match breaking near-ties (score = similarity)."""
    by_id = {entry.id: entry for entry in knowledge.entries}
    lexical_ids = {hit.entry.id for hit in lexical}
    declines = [similarity for entry_id, similarity in sims.items() if entry_id.startswith(DECLINE_PREFIX)]
    entries = {entry_id: similarity for entry_id, similarity in sims.items() if not entry_id.startswith(DECLINE_PREFIX)}
    # Closer to a request the assistant never fulfils than to any help entry: the human fallback.
    if declines and entries and max(declines) >= max(entries.values()) - settings.assistant_decline_margin:
        return []
    chosen = []
    for entry_id, similarity in entries.items():
        strong = similarity >= settings.assistant_semantic_min_similarity
        agreed = entry_id in lexical_ids and similarity >= settings.assistant_semantic_agreement
        if strong or agreed:
            bonus = settings.assistant_lexical_bonus if entry_id in lexical_ids else 0.0
            chosen.append(Hit(by_id[entry_id], round(similarity + bonus, 4)))
    return sorted(chosen, key=lambda hit: (-hit.score, hit.entry.id))[: settings.assistant_retrieval_limit]


def find(settings: Settings, knowledge: Knowledge, question: str, audience: Audience) -> tuple[list[Hit], str | None]:
    """The hits an answer may use, and whether retrieval degraded (lexical only)."""
    lexical = retrieve(
        knowledge, question, audience, settings.assistant_retrieval_limit, settings.assistant_min_score, settings.assistant_min_coverage
    )
    if settings.assistant_retrieval != "hybrid":
        return lexical, None
    # Decline terms and empty questions refuse before any embedding is requested.
    if not set(tokens(question)) or set(tokens(question)) & declined(knowledge, audience):
        return [], None
    sims = similarities(settings, knowledge, question, audience)
    if sims is None:
        return lexical, "semantic_unavailable"
    # Lexical candidates for agreement are gathered without the coverage floor: meaning decides.
    loose = retrieve(knowledge, question, audience, len(knowledge.entries), settings.assistant_min_score)
    return hybrid(knowledge, loose, sims, settings), None


def citation(entry: KnowledgeEntry) -> dict[str, str]:
    return {"id": entry.id, "title": entry.title, "url": entry.url}


def fallback_text(settings: Settings, knowledge: Knowledge) -> str:
    return knowledge.fallback.format(contact_url=settings.assistant_contact_url)


def retrieval_answer(settings: Settings, knowledge: Knowledge, hits: list[Hit]) -> dict:
    if not hits:
        return {"answer": fallback_text(settings, knowledge), "citations": [], "grounded": False, "mode": "retrieval"}
    best = hits[: settings.assistant_quoted_entries]
    text = " ".join(f"{hit.entry.title}: {hit.entry.body}" for hit in best)
    return {"answer": text, "citations": [citation(hit.entry) for hit in best], "grounded": True, "mode": "retrieval"}


def quoted(text: str) -> str:
    """User text cannot open or close the prompt's own tags."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def model_prompt(question: Question, hits: list[Hit]) -> str:
    knowledge = "\n".join(f'<entry id="{hit.entry.id}" title="{hit.entry.title}">\n{hit.entry.body}\n</entry>' for hit in hits)
    history = "\n".join(f"<{turn.role}>{quoted(turn.text)}</{turn.role}>" for turn in question.history)
    return f"<knowledge>\n{knowledge}\n</knowledge>\n<history>\n{history}\n</history>\n<question>\n{quoted(question.question)}\n</question>"


def call_model(settings: Settings, system: str, prompt: str) -> tuple[str, dict]:
    """One Anthropic Messages call through the official SDK. Returns text and usage counts."""
    import anthropic

    # Exactly one billed attempt per reservation: no SDK retries (a timed-out request may
    # already be billed), and the endpoint comes from the approved table, never the environment.
    with anthropic.Anthropic(
        api_key=settings.provider_key.get_secret_value(),
        base_url=settings.model_url,
        timeout=settings.assistant_model_timeout_seconds,
        max_retries=0,
    ) as client:
        message = client.messages.create(
            model=settings.model_id,
            max_tokens=settings.assistant_max_output_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            extra_body={"output_config": {"effort": settings.assistant_effort}},
        )
    if message.stop_reason == "refusal":
        raise RuntimeError("Model declined")
    text = "".join(block.text for block in message.content if block.type == "text")
    usage = {
        "input_tokens": message.usage.input_tokens,
        "output_tokens": message.usage.output_tokens,
        "cache_write_tokens": getattr(message.usage, "cache_creation_input_tokens", None) or 0,
        "cache_read_tokens": getattr(message.usage, "cache_read_input_tokens", None) or 0,
    }
    return text, usage


def parse_model_answer(text: str, hits: list[Hit]) -> ModelAnswer | None:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = "\n".join(candidate.splitlines()[1:-1])
    try:
        parsed = ModelAnswer.model_validate_json(candidate)
    except ValueError:
        return None
    allowed = {hit.entry.id for hit in hits}
    if parsed.answered and (not parsed.citations or not set(parsed.citations) <= allowed):
        return None
    return parsed


def checked_hits(settings: Settings, prompts: dict[str, str], question: str, hits: list[Hit]) -> list[Hit] | None:
    """Phase 8 E2: keep only the hits whose approved text the private local model confirms states the
    answer (knowledge.answer_check, two steps). None: the check could not run, or the per-process
    slot is busy (never waited for: the chat model also runs tasks); the caller then gives the fallback."""
    rows = [{"content": hit.entry.title + ". " + hit.entry.body, "hit": hit} for hit in hits]
    if not knowledge_store.ANSWER_CHECK_SLOT.acquire(blocking=False):
        return None
    try:
        kept = knowledge_store.answer_check(settings, prompts, question, rows)
    finally:
        knowledge_store.ANSWER_CHECK_SLOT.release()
    return None if kept is None else [row["hit"] for row in kept]


def answer(settings: Settings, question: Question, audience: Audience, prompts: dict[str, str]) -> dict:
    knowledge = with_registry(Path(settings.assistant_knowledge_file), Path(settings.connectors_file))
    hits, retrieval_degraded = find(settings, knowledge, question.question, audience)
    check_unavailable = False
    if settings.assistant_answer_check == "local" and hits:
        confirmed = checked_hits(settings, prompts, question.question, hits)
        # Unavailable: no guess from related entries; the person gets the human fallback.
        check_unavailable = confirmed is None
        hits = confirmed or []
    result = retrieval_answer(settings, knowledge, hits)
    if check_unavailable:
        result["degraded"] = "answer_check_unavailable"
    if settings.assistant_mode == "model" and hits:
        prompt = model_prompt(question, hits)
        system = prompts[MODEL_PROMPT_KEY]
        try:
            reservation = spend.reserve(
                settings,
                purpose="assistant",
                model=settings.model_id,
                profile=settings.inference_profile,
                amount=spend.worst_case(settings, len(prompt) + len(system), 1, settings.assistant_max_output_tokens),
            )
        except spend.BudgetExhausted:
            result["degraded"] = "budget"
        else:
            usage = None
            try:
                text, usage = call_model(settings, system, prompt)
                parsed = parse_model_answer(text, hits)
                if parsed is None:
                    result["degraded"] = "invalid_model_output"
                elif not parsed.answered:
                    result = {"answer": fallback_text(settings, knowledge), "citations": [], "grounded": False, "mode": "model"}
                else:
                    by_id = {hit.entry.id: hit.entry for hit in hits}
                    result = {"answer": parsed.answer, "citations": [citation(by_id[i]) for i in parsed.citations], "grounded": True, "mode": "model"}
            except Exception:
                # Any model failure degrades to the grounded retrieval answer, never to an error page.
                result["degraded"] = "model_unavailable"
            finally:
                spend.settle(settings, reservation, usage)
    if retrieval_degraded and "degraded" not in result:
        result["retrieval_degraded"] = retrieval_degraded
    result["disclosure"] = knowledge.disclosure
    result["contact_url"] = settings.assistant_contact_url
    result["knowledge_version"] = knowledge.version
    return result
