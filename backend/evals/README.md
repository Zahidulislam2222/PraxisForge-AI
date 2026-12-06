# Evaluations

Each script states its own purpose, inputs and thresholds in its docstring. Thresholds are declared in the case files before a set is first run. A held-out set is spent once it has been scored, and the [ledger](heldout-ledger.json) records it; `dataset_check.py` refuses a set whose hash conflicts with the ledger. Results and limits are in [docs/evaluation.md](../../docs/evaluation.md).

| Script | What it measures | Runs where |
| --- | --- | --- |
| `workflow_eval.py` | Frozen workflow cases (draft, commitments, refusal) against a running stack | Evaluation stack or lab |
| `baseline_eval.py` | The same cases scored for a non-model template baseline | Offline |
| `retrieval_eval.py` | Lexical-only versus hybrid retrieval, and the local answer check | Test stack + `deploy/test/retrieval-eval.yaml` |
| `assistant_eval.py` | Help assistant answers, refusals and escalation | Evaluation stack (`deploy/eval`) |
| `assistant_tune.py` | Tunes retrieval thresholds on development sets only, never a held-out set | A core container with the local embedding model |
| `adversarial_suite.py` | Lists the adversarial tests (prompt injection, cross-workspace, approval tamper, …) after checking each exists: `python -m pytest -q $(python evals/adversarial_suite.py)` | Test stack; CI checks the list |
| `dataset_check.py` | Dataset manifest ([datasets.json](datasets.json)), leakage and ledger consistency | Offline; CI |
| `smoke.py` | One end-to-end hosted-profile workflow: evidence, three roles, exact approval, receipt | A running stack, with an admin env file |

## Preparing the local model volume (once)

The retrieval evaluation and the [lab](../../docs/lab.md) read the model weights from the Docker volume `praxis-ret-eval-models`. Preparing it is the only step that needs network access. Use the pinned model server image from `deploy/test/retrieval-eval.yaml`:

```sh
IMAGE=ollama/ollama@sha256:adca95a12c2b386a8f9a995e7fa0600e187e3323b5e5522f5a6c3b1ec73eff99
docker volume create praxis-ret-eval-models
docker run -d --name praxis-ret-pull -v praxis-ret-eval-models:/root/.ollama "$IMAGE"
docker exec praxis-ret-pull ollama pull nomic-embed-text
docker exec praxis-ret-pull ollama pull qwen3:4b-instruct-2507-q4_K_M
docker exec praxis-ret-pull ollama list          # compare digests with the release's recorded model identity
docker rm -f praxis-ret-pull
```

The chat model tag must match the tested pin. A registry tag can move, so compare the weights digest from `ollama show --modelfile` with the one recorded for the release before you trust a result. Evaluations run with no network; the model service is on the internal test network only.

## Running

```sh
docker compose -f deploy/test/compose.yaml -f deploy/test/retrieval-eval.yaml run --rm tests
python evals/dataset_check.py                    # from backend/
python evals/baseline_eval.py --cases evals/workflow-cases-v1.json --out <report.json>
```

Hosted-model runs cost money: they need the owner's approval and a spending cap. Send them synthetic data only.
