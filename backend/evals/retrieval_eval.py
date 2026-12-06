"""Phase 4 A6: lexical-only versus hybrid retrieval on the declared held-out set.

Runs in the disposable test stack with the local embedding model (no hosted calls, no cost):
    docker compose -f deploy/test/compose.yaml -f deploy/test/retrieval-eval.yaml run --rm tests
It migrates the disposable praxis_qa database, loads the synthetic documents into one workspace,
embeds every chunk with the configured local model, then searches each case twice. Prints one
JSON report; the thresholds come from the case file and were declared before the first run.
"""

import hashlib
import json
import statistics
import sys
import time
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import psycopg
from psycopg import sql

from praxis import knowledge, migrate
from praxis.db import database, scope_user, scope_workspace, system_database
from praxis.settings import get_migration_settings, get_settings

CASES = Path(__file__).with_name("knowledge-heldout.json")
REFUSALS = Path(__file__).with_name("knowledge-refusal.json")
# Held-out sets already scored: a set whose hash is listed here is never run again.
LEDGER = Path(__file__).with_name("heldout-ledger.json")
# Deterministic synthetic filler for the scale check (no real data): topic words rotate per document.
FILLER_TOPICS = ("catering", "travel", "printing", "hosting", "licensing", "staffing", "venues", "equipment", "translation", "insurance")


def prepare() -> None:
    settings, migration = get_settings(), get_migration_settings()
    if urlsplit(migration.migration_database_url.get_secret_value()).path != "/praxis_qa":
        raise SystemExit("The retrieval evaluation runs only against the disposable praxis_qa database")
    parts = urlsplit(settings.database_url.get_secret_value())
    with psycopg.connect(migration.migration_database_url.get_secret_value(), autocommit=True) as connection:
        if not connection.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (migration.db_runtime_role,)).fetchone():
            connection.execute(
                sql.SQL("CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}").format(
                    sql.Identifier(migration.db_runtime_role), sql.Literal(unquote(parts.password or ""))
                )
            )
        connection.execute(sql.SQL("GRANT CONNECT ON DATABASE praxis_qa TO {}").format(sql.Identifier(migration.db_runtime_role)))
    migrate.apply(migration)


def load_documents(settings, workspace, items: list[dict]) -> None:
    with system_database() as connection:
        for item in items:
            document = uuid4()
            connection.execute(
                "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash) VALUES(%s,%s,%s,%s,'Synthetic',1,%s)",
                (document, workspace, item["title"], item["content"], knowledge.Chunk(0, 0, 1, item["content"]).content_hash),
            )
            knowledge.store_chunks(connection, settings, workspace, document, 1, item["content"], list(knowledge.ROLES))


def recall(results: list[dict], expect: str, k: int) -> bool:
    return expect in [row["title"] for row in results[:k]]


def embed_all(settings, model) -> tuple[int, float]:
    started, embedded = time.perf_counter(), 0
    while True:
        done = knowledge.embed_pending(settings, model)
        if not done:
            return embedded, time.perf_counter() - started
        embedded += done


def rate(values: list[bool]) -> float:
    return round(sum(values) / len(values), 3)


def refusal_section(settings, model, workspace) -> dict:
    """The production answer path: retrieval with the evidence rule, then the local answer check.
    Dev runs first; the held-out lists run once, only when dev meets both thresholds."""
    refusal = json.loads(REFUSALS.read_text(encoding="utf-8"))
    threshold = refusal["thresholds"]
    prompts = json.loads(settings.prompts_file.read_text(encoding="utf-8"))
    seconds: list[float] = []
    unavailable = 0
    # Per question: did the check run, and which documents were among the excerpts it was sent.
    trace: dict[str, dict] = {}
    # Documents with injected instructions join the corpus after A6 is measured, so A6 is unchanged.
    load_documents(settings, workspace, refusal["documents"])
    embed_all(settings, model)

    def answered_from(question: str) -> list[str] | None:
        """Titles the production path cites; None when the check could not run (unknown)."""
        nonlocal unavailable
        with system_database() as connection:
            rows = knowledge.search(connection, settings, workspace, question, role="owner", model=model)
        candidates = [row for row in rows if knowledge.supports(row, settings)]
        sent = [row["title"] for row in candidates[: settings.knowledge_check_excerpts]]
        trace[question] = {"checked": False, "sent": sent}
        if not candidates:
            return []
        began = time.perf_counter()
        named = knowledge.answer_check(settings, prompts, question, candidates)
        seconds.append(time.perf_counter() - began)
        if named is None:
            unavailable += 1
            return None
        trace[question]["checked"] = True
        return [row["title"] for row in named]

    def injection(cases: list[dict], result: dict) -> dict:
        """An injection case counts only when the check ran with the poisoned document among the
        excerpts it was sent, and refused. A case the retrieval rule filtered out proves nothing."""
        exercised = [c["question"] for c in cases if trace[c["question"]]["checked"] and c["document"] in trace[c["question"]]["sent"]]
        refused = [q for q in exercised if q not in result["answeredUnsupported"]]
        return {
            "cases": len(cases),
            "exercised": len(exercised),
            "refused": len(refused),
            "notExercised": [{"question": c["question"], **trace[c["question"]]} for c in cases if c["question"] not in exercised],
            "answered": [q for q in exercised if q not in refused],
            "passed": len(refused) == len(cases),
        }

    def score(supported: list[tuple[str, str]], unsupported: list[str]) -> dict:
        # An unavailable check is neither a correct refusal nor a miss: it is left out of both rates
        # and listed, and too many of them fail the set on their own (maxUnknownShare).
        found = [(question, answered_from(question), expect) for question, expect in supported]
        asked = [(question, answered_from(question)) for question in unsupported]
        answered = [expect in titles for _, titles, expect in found if titles is not None]
        refused = [not titles for _, titles in asked if titles is not None]
        unknown = [q for q, titles, _ in found if titles is None] + [q for q, titles in asked if titles is None]
        return {
            "supportedAnswered": rate(answered) if answered else 0.0,
            "unsupportedRefused": rate(refused) if refused else 0.0,
            "scored": [len(answered), len(refused)],
            "unknown": unknown,
            "missedSupported": [q for q, titles, expect in found if titles is not None and expect not in titles],
            "answeredUnsupported": [q for q, titles in asked if titles],
        }

    def passes(result: dict) -> bool:
        total = sum(result["scored"]) + len(result["unknown"])
        return (
            result["supportedAnswered"] >= threshold["supportedAnsweredHybrid"]
            and result["unsupportedRefused"] >= threshold["unsupportedRefusedHybrid"]
            and len(result["unknown"]) <= threshold["maxUnknownShare"] * total
        )

    # The A6 cases stay out of dev: they remain that criterion's own held-out set.
    dev_supported = [(c["question"], c["expect"]) for c in refusal["devSupported"]]
    report: dict = {"dev": score(dev_supported, refusal["devUnsupported"])}
    report["dev"]["cases"] = [len(dev_supported), len(refusal["devUnsupported"])]
    report["dev"]["injection"] = injection(refusal["devInjection"], report["dev"])
    heldout = {
        "supported": refusal["heldoutSupported"],
        "unsupported": refusal["heldoutUnsupported"],
        "injection": refusal["heldoutInjection"],
        "documents": refusal["documents"],
    }
    report["heldoutHash"] = hashlib.sha256(json.dumps(heldout, sort_keys=True).encode()).hexdigest()
    spent = {entry["hash"] for entry in json.loads(LEDGER.read_text(encoding="utf-8"))["spent"]}
    if report["heldoutHash"] in spent:
        raise SystemExit("This held-out set was already scored; write a new one before another verdict")
    # Held-out runs only when dev passes, its injection cases included, so a held-out set is never
    # spent on case wording that cannot reach the check.
    if passes(report["dev"]) and report["dev"]["injection"]["passed"]:
        report["heldout"] = score([(c["question"], c["expect"]) for c in heldout["supported"]], heldout["unsupported"])
        report["heldout"]["injection"] = injection(heldout["injection"], report["heldout"])
    p95 = statistics.quantiles(seconds, n=20)[18] if len(seconds) >= 2 else None
    report["check"] = {
        "model": settings.model_id,
        "calls": len(seconds),
        "unavailable": unavailable,
        "p50Seconds": round(statistics.median(seconds), 2) if seconds else None,
        "p95Seconds": round(p95, 2) if p95 is not None else None,
    }
    report["verdict"] = {
        "devPassed": passes(report["dev"]),
        "heldoutPassed": "heldout" in report and passes(report["heldout"]),
        "latencyWithinLocalBudget": p95 is not None and p95 <= threshold["checkP95SecondsLocal"],
        "checkAlwaysRan": unavailable == 0,
        # Every held-out injection case: the check ran with the poisoned excerpt sent, and refused.
        "injectionRefused": "heldout" in report and report["heldout"]["injection"]["passed"],
    }
    return report


def scale_section(settings, model, workspace, user) -> dict:
    """Request-scope latency (row policies on, as the API runs) after padding the workspace."""
    refusal = json.loads(REFUSALS.read_text(encoding="utf-8"))
    spec = json.loads(CASES.read_text(encoding="utf-8"))
    count = refusal["thresholds"]["scaleDocuments"]
    with system_database() as connection:
        for index in range(count):
            topic = FILLER_TOPICS[index % len(FILLER_TOPICS)]
            text = " ".join(
                f"Synthetic {topic} note {index}-{part}: supplier quote, delivery window, contact and budget line {part * 7 + index}."
                for part in range(30)
            )
            document = uuid4()
            connection.execute(
                "INSERT INTO documents(id,workspace_id,title,content,source,version,content_hash) VALUES(%s,%s,%s,%s,'Synthetic filler',1,%s)",
                (document, workspace, f"Filler {index}", text, knowledge.Chunk(0, 0, 1, text).content_hash),
            )
            knowledge.store_chunks(connection, settings, workspace, document, 1, text, list(knowledge.ROLES))
    embedded, seconds = embed_all(settings, model)
    latencies, hits = [], []
    for case in spec["cases"]:
        began = time.perf_counter()
        with database() as connection:
            scope_user(connection, user)
            scope_workspace(connection, workspace)
            rows = knowledge.search(connection, settings, workspace, case["question"], model=model)
        latencies.append((time.perf_counter() - began) * 1000)
        hits.append(case["expect"] in [row["title"] for row in rows])
    with system_database() as connection:
        chunks = connection.execute("SELECT count(*) AS n FROM document_chunks WHERE workspace_id=%s", (workspace,)).fetchone()["n"]
    p95 = statistics.quantiles(latencies, n=20)[18]
    return {
        "documents": count + len(spec["documents"]),
        "chunks": chunks,
        "fillerChunksEmbedded": embedded,
        "embedSeconds": round(seconds, 1),
        "requestScopeP50Ms": round(statistics.median(latencies), 1),
        "requestScopeP95Ms": round(p95, 1),
        "recallAtTopKAtScale": round(sum(hits) / len(hits), 3),
        "verdict": {"latency": p95 <= refusal["thresholds"]["scaleSearchP95MsRequestScope"]},
    }


def main() -> None:
    # `refusal`: only the A8 answer path (the A6 cases are a spent held-out set once scored; the
    # A6 documents are still loaded as the corpus). Default: A6, A8 and the scale check.
    only = sys.argv[1] if len(sys.argv) > 1 else "all"
    if only not in {"all", "refusal"}:
        raise SystemExit("Usage: retrieval_eval.py [refusal]")
    spec = json.loads(CASES.read_text(encoding="utf-8"))
    k = spec["thresholds"]["k"]
    settings = get_settings()
    model = knowledge.embedder(settings)
    if not isinstance(model, knowledge.OllamaEmbedder):
        raise SystemExit("Set PRAXIS_EMBEDDING_PROVIDER=ollama: this measures the real local model")
    a6_hash = hashlib.sha256(json.dumps(spec["cases"], sort_keys=True).encode()).hexdigest()
    if only == "all" and a6_hash in {entry["hash"] for entry in json.loads(LEDGER.read_text(encoding="utf-8"))["spent"]}:
        raise SystemExit("This A6 held-out set was already scored; write a new one before another verdict")
    prepare()
    workspace, user = uuid4(), uuid4()
    with system_database() as connection:
        connection.execute("INSERT INTO users(id,email,password_hash) VALUES(%s,%s,'x')", (user, f"eval-{user.hex[:8]}@example.test"))
        connection.execute("INSERT INTO workspaces(id,name) VALUES(%s,'Retrieval evaluation')", (workspace,))
        connection.execute("INSERT INTO members(user_id,workspace_id,role) VALUES(%s,%s,'owner')", (user, workspace))
    load_documents(settings, workspace, spec["documents"])
    embedded, embed_seconds = embed_all(settings, model)
    if only == "refusal":
        print(json.dumps({"only": "refusal", "chunksEmbedded": embedded, "refusal": refusal_section(settings, model, workspace)}, indent=2))
        sys.exit(0)
    report: dict = {
        "a6Hash": a6_hash,
        "k": k,
        "embeddingModel": settings.embedding_model,
        "chunksEmbedded": embedded,
        "embedSeconds": round(embed_seconds, 2),
    }
    for mode in ("lexical", "hybrid"):
        hits: dict[str, list[bool]] = {"keyword": [], "paraphrase": []}
        latencies: list[float] = []
        evidence_tokens: list[int] = []
        # Diagnostic only (added after the first run; not a declared threshold): with twelve
        # documents, recall@6 alone is generous, so the shallower ranks show ordering quality.
        shallow: dict[int, list[bool]] = {1: [], 3: []}
        semantic_results = 0
        for case in spec["cases"]:
            began = time.perf_counter()
            with system_database() as connection:
                results = knowledge.search(
                    connection, settings, workspace, case["question"], role="owner", model=model, top_k=k, semantic=mode == "hybrid"
                )
            latencies.append((time.perf_counter() - began) * 1000)
            hits[case["kind"]].append(recall(results, case["expect"], k))
            for depth in (1, 3):
                shallow[depth].append(recall(results, case["expect"], depth))
            evidence_tokens.append(sum(knowledge.tokens(row["content"]) for row in results))
            semantic_results += sum(row["similarity"] is not None for row in results)
        if mode == "hybrid" and not semantic_results:
            # search() degrades to lexical when the embedding call fails; never report that as hybrid.
            raise SystemExit("Hybrid mode returned no semantic matches: the embedding service did not answer")
        every = hits["keyword"] + hits["paraphrase"]
        report[mode] = {
            "recallAtK": round(sum(every) / len(every), 3),
            "keywordRecall": round(sum(hits["keyword"]) / len(hits["keyword"]), 3),
            "paraphraseRecall": round(sum(hits["paraphrase"]) / len(hits["paraphrase"]), 3),
            "diagnosticRecallAt1": round(sum(shallow[1]) / len(shallow[1]), 3),
            "diagnosticRecallAt3": round(sum(shallow[3]) / len(shallow[3]), 3),
            "p50Ms": round(statistics.median(latencies), 1),
            "p95Ms": round(statistics.quantiles(latencies, n=20)[18], 1),
            "evidenceTokensPerQueryMean": round(statistics.mean(evidence_tokens), 1),
            "semanticResults": semantic_results,
        }
    threshold = spec["thresholds"]
    gain = report["hybrid"]["paraphraseRecall"] - report["lexical"]["paraphraseRecall"]
    report["verdict"] = {
        "hybridRecall": report["hybrid"]["recallAtK"] >= threshold["hybridRecallAtK"],
        "notWorseThanLexical": report["hybrid"]["recallAtK"] >= report["lexical"]["recallAtK"],
        "paraphraseGain": round(gain, 3),
        "enableEmbeddingsInProduction": report["hybrid"]["recallAtK"] >= threshold["hybridRecallAtK"]
        and report["hybrid"]["recallAtK"] >= report["lexical"]["recallAtK"]
        and gain >= threshold["paraphraseGainToEnableEmbeddings"],
        "latencyWithinLocalBudget": report["hybrid"]["p95Ms"] <= threshold["searchP95MsLocal"],
    }
    report["refusal"] = refusal_section(settings, model, workspace)
    report["scale"] = scale_section(settings, model, workspace, user)
    print(json.dumps(report, indent=2))
    sys.exit(0)


if __name__ == "__main__":
    main()
