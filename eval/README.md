# Media evaluation

`tools/eval-media.py` measures whether the images that agents harvest and OCR can actually be
found: does a question return the right document, and does that hit carry the right image? It
runs against live agents on loopback, so it checks the whole path (ingest, OCR text in the page
text, retrieval, image attachment), not a single component.

## What it measures

Each question is asked to the agent of its source (`confluence`, `jira`, or `filesystem`), and the
top-k hits are scored:

| Score | Question | Passes when |
|---|---|---|
| **R1** findability | Is the expected document in the top-k? | The hit matches `expected.doc`; the rank is reported |
| **R2** image | Does that hit carry the expected image? | The hit has a non-empty `images[]` and every `expected.image` fragment appears in a file name. Without `expected.image`, any image passes. R2 needs R1: no document, no image. |
| **R3** boilerplate | How many images come along in total? | Informational. More than 10 images across the top-k is flagged as a suspected house-style (logo, letterhead) leak. |

The exit code is 0 when every filled-in question passes R1, 1 otherwise, and 2 for an unusable
dataset. A source whose agent is not running counts as a miss with the reason "agent not
reachable", and the summary names the endpoint to start.

The tool reads no databases or exports. It sends the questions to the agents over HTTP and prints
identifiers and file names only, never document content.

## Dataset format

The dataset is a YAML file with a `questions:` list. Start from the synthetic example:

```bash
cp eval/media-questions.example.yaml eval/media-questions.yaml
```

`eval/media-questions.yaml` is your own set and should not be committed: it contains questions
about your corpus. The example is safe to publish because everything in it is made up.

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique name of the entry |
| `source` | yes | `confluence`, `jira`, or `filesystem` |
| `question` | yes, unless `template` | The question exactly as a user would ask it |
| `expected.doc` | yes, unless `template` | The document that must appear in the top-k (see below) |
| `expected.image` | no | A file-name fragment, or a list of fragments, that must appear among the hit's images (case-insensitive substring) |
| `note` | no | Free text for humans; ignored by the tool |
| `template` | no | `true` marks a placeholder. It is skipped and never validated beyond `id` and `source`. |

How `expected.doc` is matched, per source:

| Source | `expected.doc` | Matching |
|---|---|---|
| `confluence` | Page id or title fragment | Exact page id, or case-insensitive title substring |
| `jira` | Issue key | Exact, case-insensitive (`PROJ-12` does not match `PROJ-123`) |
| `filesystem` | Path fragment | Case-insensitive substring of the path; `/` and `\` are equivalent |

A good question has an answer that is only visible in an image (a screenshot, a diagram, a scanned
page), so a pass shows that OCR text and image attachment work. Keep the set small and stable;
it is a regression check, not a benchmark.

## Running it

Start the agents you want to test, then:

```bash
uv run python tools/eval-media.py                              # whole set, all sources
uv run python tools/eval-media.py --source confluence --top-k 10
uv run python tools/eval-media.py --json eval-run.json         # machine-readable, for trends
uv run python tools/eval-media.py --dataset path/to/other.yaml
uv run python tools/eval-media.py --endpoint-jira http://127.0.0.1:9998
```

Without `--endpoint-<source>`, the tool reads `server.host` and `server.port` from the agent's
configuration (the normal load order applies). See
[maintenance](../docs/operations/maintenance.md) for where this fits among the other tools.

## Other sets in this folder

- `retrieval/`: a synthetic corpus and judged questions per agent for `tools/eval_retrieval.py`
  (Recall@5, Recall@10, MRR and nDCG@10 per question kind), with a baseline per profile in
  `retrieval/baselines/`.
- `retrieval/large/`: the larger, harder measurement set for retrieval changes
  (`tools/eval_retrieval.py --set large`). Its generator writes a corpus of a few hundred
  look-alike documents; only the generator, the manifest and the questions are committed.
- `citations/release-questions.yaml`: the set that `tools/eval_citations.py` runs before a
  release, including questions that need two sources.
- `citations/diagram-questions.yaml`: questions that ask for a diagram and questions without an
  answer, in English and Dutch, for comparing two versions of the fusion prompt.

All are described in [docs/operations/evaluation.md](../docs/operations/evaluation.md).
