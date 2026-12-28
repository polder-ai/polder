# Evaluation

Polder has four evaluations. Each one measures a different part of the path from question to
answer, and all of them use synthetic data only.

| Evaluation | Measures | Needs | Where |
|---|---|---|---|
| Retrieval per agent | Recall@5, Recall@10, MRR and nDCG@10 of each agent's `/v1/search`, per question kind | The agents, with the evaluation corpus indexed | `tools/eval_retrieval.py`, `eval/retrieval/` |
| Citation check | Cited, uncited and abstained answers, expected sources, multi-source coherence | A running gateway with the sample corpus | `tools/eval_citations.py`, `eval/citations/` |
| Fusion | Abstention, citation correctness, hallucination, answer form on fixed snippets | The fusion service | `services/fusion/eval/`, described in `services/fusion/EVAL.md` |
| Media | Whether images harvested by the agents are found | The agents | `tools/eval-media.py`, described in `eval/README.md` |

This page covers the first two. Later retrieval changes, such as hybrid retrieval
([#296](https://github.com/polder-ai/polder/issues/296)), rewriting follow-up questions
([#433](https://github.com/polder-ai/polder/issues/433)), neighboring chunks
([#435](https://github.com/polder-ai/polder/issues/435)) and filters on a period or a file type
([#437](https://github.com/polder-ai/polder/issues/437)), are judged against the retrieval
evaluation: measure before and after on the same profile.

## Retrieval evaluation per agent

`tools/eval_retrieval.py` asks every question of a set to the live `POST /v1/search` of its agent.
That is retrieval only: no reranker and no language model. It turns the hits into a ranked list
of documents and scores the list against the graded judgments of the question.

### The sets and the corpus

There are two sets. The **small set** (`--set small`, the default) is the fast regression alarm
described here. The **large set** (`--set large`) is the measurement set for retrieval changes;
[The large set](#the-large-set) describes it.

Everything of the small set lives under `eval/retrieval/`. The corpus is fictional and belongs to
the same invented company as the sample corpus (Kestrelbrook Software, maker of Rotawick).

| Agent | Corpus | Documents | Questions |
|---|---|---|---|
| filesystem | `filesystem/corpus/`: Markdown, text, HTML, JSON and XML files | 20 | 19 |
| jira | `jira/issues.yaml`: issues with descriptions and comments | 11 | 10 |
| confluence | `confluence/pages.yaml`: pages in two spaces | 11 | 10 |

The Jira and Confluence agents index export ZIPs, not a live server. `tools/eval_build_exports.py`
writes a Jira system backup and one Confluence space export per space from the YAML files, with an
`entities.xml` that the agents' own parsers read. So all three agents index the corpus offline,
through their normal pipelines. The ZIPs hold no attachments, so the media path is not measured
here; `eval-media.py` covers it. The tool refuses a corpus whose space key is not a Confluence
key (`^[A-Z][A-Z0-9]{0,31}$`, since it becomes part of a file name), an entry that is not a
mapping, and a text with a control character that XML does not allow.

### Question format

Each `eval/retrieval/<agent>/questions.yaml` names its agent and lists questions:

```yaml
agent: filesystem
questions:
  - id: fs-followup-vpn-drops
    kinds: [follow-up]
    history:
      - How do I set up the VPN on my laptop?
    question: And what do I do when it keeps disconnecting?
    standalone: What should I do when the VPN connection keeps disconnecting?
    relevant:
      it/vpn-setup.md: 3
```

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique name of the question |
| `question` | yes | The question as a user types it |
| `relevant` | yes | Document id to grade: 3 holds the whole answer, 2 holds (part of) the answer, 1 is useful context. Other documents are not relevant. |
| `kinds` | no | One or more question kinds (below); default `general` |
| `history` | follow-up only | The earlier user turn or turns |
| `standalone` | follow-up only | The question rewritten so it stands on its own |
| `span` | multi-chunk only | Two or more phrases, each from a different chunk, that the answer needs |

A document id is the path below `corpus/` for the filesystem agent, the issue key for Jira, and
the page id for Confluence. `--check-only` checks every set against its corpus without asking an
agent.

### Question kinds

Each question carries one or more kinds, so the results can be read per kind:

| Kind | What the question does | Judges |
|---|---|---|
| `general` | Asks in plain words | The baseline |
| `exact-term` | Names a code, a name, or a number (`RW-4417`, `Sam Sample`, `EUR 21,000`) | Hybrid retrieval (#296) |
| `follow-up` | Only makes sense after an earlier turn ("And what do I do when it keeps disconnecting?") | Query rewriting (#433) |
| `multi-chunk` | Needs two chunks of one document | Neighboring chunks (#435) |
| `period` | Names a period ("the June 2026 planning meeting", "Q2 2026") | Period filters (#437) |
| `file-type` | Names a file type ("the JSON price list", "the XML invoice workflow") | File-type filters (#437) |

Every kind appears in the filesystem set; the Jira and Confluence sets cover every kind except
`file-type`, which only the filesystem agent can tell apart.

### Measures

Hits are chunks. A document counts once, at the rank of its best chunk. Per question:

| Measure | Definition |
|---|---|
| Recall@5, Recall@10 | Share of the relevant documents (grade 1 or more) among the first 5 or 10 documents |
| MRR | `1 / rank` of the first relevant document within the first 10, else 0; averaged over the questions |
| nDCG@10 | Discounted cumulative gain of the first 10 documents, with gain `2^grade - 1` and discount `log2(rank + 1)`, divided by the gain of the ideal order |
| Span@5 | Multi-chunk questions only: every `span` phrase appears in the text of the first 5 hits, the hits a model gets with `research.top_k: 5` |

The report gives the mean of each measure per agent, over all questions and per kind. The
functions are in `tools/eval_metrics.py`, with hand-computed examples in its tests.

A follow-up question is sent in one of four forms, set with `--follow-up-mode`:

- `as-asked` (default): the question as typed. This is what an agent gets today without rewriting.
- `concat`: the earlier turns and the question joined. A cheap form of context.
- `standalone`: the hand-written standalone form, the upper bound of what rewriting can reach.
- `rewritten`: as the local answer model rewrites it, through fusion's `/rewrite`. Needs a running
  fusion service (`--fusion-url`).

### Baselines per profile

The JSON report is also the baseline format. Each shipped profile has a file
`eval/retrieval/baselines/<profile>.json`. Until someone measures it, it holds a placeholder:

```json
{
  "format": 1,
  "profile": "apple-silicon-16gb",
  "status": "not measured yet",
  "measured_at": null,
  "settings": null,
  "agents": {}
}
```

A measured baseline has `"status": "measured"`, the settings of the run (`fetch_k`, the follow-up
mode, the cut-offs), the means per agent and kind under `agents`, and the result of every
question under `questions`: ids, ranks of the relevant documents, and the measures, never a
question text or a hit text. A document that the question does not judge is named by its rank
only (`other:3`), never by its path or title, and the baseline holds no endpoint. Every run prints the change against the baseline of its profile in
parentheses. `--max-drop 0.05` makes a run exit 1 when an agent's overall measure falls more than
0.05 below the baseline.

Measure a baseline on a quiet machine with the profile's default settings, then commit the file in
the pull request that records it. Measure again, and commit the new file, when a change is meant
to move retrieval.

### Compare two settings

To judge a setting, measure without it, store the report, and compare the second run with that
report instead of the baseline of the profile:

```bash
uv run python tools/eval_retrieval.py --set large --agent filesystem --profile <profile-id> \
  --endpoint filesystem=http://127.0.0.1:<port> --json context-off.json
# change the setting, rebuild the index if it needs that, restart the agent
uv run python tools/eval_retrieval.py --set large --agent filesystem --profile <profile-id> \
  --endpoint filesystem=http://127.0.0.1:<port> --baseline context-off.json --max-kind-drop 0.02
```

The run ends with one line per agent, `VERDICT <agent>: PASS` or `FAIL`, and exits 1 on a `FAIL`:

- `--max-kind-drop 0.02` fails when Recall@10 of any question kind fell more than 2 points.
  `--max-drop` looks at the mean of the agent only, where one kind can hide behind another.
- `--expect-gain exact-term` wants Recall@10 or MRR of that kind to rise and neither to fall. When
  the first run was perfect already, no gain can show, and the line says so. The line also names how
  many questions of that kind there are: with one question the verdict is `FAIL`, and with two or three
  a `PASS` is weak evidence.

Two runs with other settings (`--fetch-k`, `--follow-up-mode`), with other questions, or with questions
that were not scored, do not pass. In the small sets of Jira and Confluence one question moves a kind by far more than 2 points, so there the limit
means that no question may lose a document.

### Search times

Every report has the time of the searches per agent, on the clock of the tool: the first search of
the run, the median, the p95 and the slowest
([#537](https://github.com/polder-ai/polder/issues/537)). The first one says something about a cold
start only in a run right after the agent started. Measure three states, and name them with `--label`:

```bash
# cold: the first run after a start
uv run python tools/eval_retrieval.py <options as above> --label cold
# warm: the set five times
uv run python tools/eval_retrieval.py <options as above> --label warm --rounds 5
# while `polder-filesystem-rebuild-index --force-full` runs in another terminal
uv run python tools/eval_retrieval.py <options as above> --label index-run --rounds 3
```

`--rounds` adds searches for the times; the scores come from the first round. Jira and Confluence
have ten questions each, so without more rounds their p95 is the slowest search. With
`--max-search-seconds` the run also says per agent whether a search took longer than that, or failed.
An agent that does not answer at all gets a `FAIL` too.

### Run it on a Mac

The evaluation agents run next to a running Polder: they use its embedding server and its
inference server (the filesystem agent classifies documents with the model), but they keep their
own databases and indexes in a scratch folder and listen on ports of their own. Your own index is
not touched.

1. Start Polder if it is not running, and note the profile it runs with
   (`uv run polder doctor` names it):

    ```bash
    cd ~/polder            # your checkout
    uv run polder start
    ```

2. Prepare a scratch folder and the environment. The key and the Hugging Face cache are those of
   the running Polder; the data directory is the scratch folder.

    ```bash
    POLDER_HOME="$HOME/Library/Application Support/Polder"
    export EVAL_DIR="${TMPDIR:-/tmp}/polder-eval"
    mkdir -m 700 -p "$EVAL_DIR/data"
    export POLDER_PROFILE=apple-silicon-16gb       # the profile from step 1
    export HF_HOME="$POLDER_HOME/models/huggingface"
    export POLDER_LLAMA_API_KEY="$(POLDER_DATA_DIR="$POLDER_HOME" uv run python -c \
      'from polder_sdk.net import run_file_key; print(run_file_key())')"
    export POLDER_DATA_DIR="$EVAL_DIR/data"
    export POLDER_FILESYSTEM_CONFIG="$PWD/agents/filesystem/config.example.yaml"
    export POLDER_JIRA_CONFIG="$PWD/agents/jira/config.example.yaml"
    export POLDER_CONFLUENCE_CONFIG="$PWD/agents/confluence/config.example.yaml"
    export POLDER_FILESYSTEM_ROOT="$PWD/eval/retrieval/filesystem/corpus"
    ```

3. Index the corpus with each agent's pipeline:

    ```bash
    uv run python tools/eval_build_exports.py --out "$EVAL_DIR/exports"
    uv run polder-filesystem-pipeline
    uv run polder-jira-pipeline --exports-dir "$EVAL_DIR/exports/jira"
    uv run polder-confluence-pipeline --exports-dir "$EVAL_DIR/exports/confluence"
    ```

4. Start the three agents on free ports and wait until they answer:

    ```bash
    uv run polder-filesystem-server --port 17777 > "$EVAL_DIR/filesystem.log" 2>&1 &
    uv run polder-jira-server --port 17778 > "$EVAL_DIR/jira.log" 2>&1 &
    uv run polder-confluence-server --port 17779 > "$EVAL_DIR/confluence.log" 2>&1 &
    for url in http://127.0.0.1:17777/healthz http://127.0.0.1:17778/healthz \
               http://127.0.0.1:17779/healthz; do
      until curl -sf --noproxy '*' "$url" > /dev/null; do sleep 2; done
    done
    ```

5. Run the evaluation:

    ```bash
    uv run python tools/eval_retrieval.py --profile "$POLDER_PROFILE" \
      --endpoint filesystem=http://127.0.0.1:17777 \
      --endpoint jira=http://127.0.0.1:17778 \
      --endpoint confluence=http://127.0.0.1:17779 \
      --json "$EVAL_DIR/retrieval.json" --markdown "$EVAL_DIR/retrieval.md"
    ```

    Every evaluated agent needs its `--endpoint`: the tool does not fall back to an agent's
    configuration, which may point at the instance with your own documents. Leave an agent out
    with `--agent` (for example `--agent filesystem` with only the filesystem endpoint).

    To record the baseline of the profile, run it again with `--write-baseline`: it writes
    `eval/retrieval/baselines/$POLDER_PROFILE.json`, but only when every question was scored
    and every hit came from a document of the synthetic corpus. A hit from any other document
    means the agent indexed more than the corpus; the run is then refused as a baseline.
    Run it once more with `--follow-up-mode standalone` to see how much rewriting could gain.

6. Stop the agents and remove the scratch folder:

    ```bash
    kill %1 %2 %3
    rm -rf "$EVAL_DIR"
    ```

On Linux the data directory of a running Polder is `${XDG_DATA_HOME:-$HOME/.local/share}/polder`
instead of `~/Library/Application Support/Polder`; the other steps are the same.

The exit code is 0 when every question was scored, 1 when an agent was down or answered with an
error (or a measure dropped more than `--max-drop`), and 2 when a set or a setting is unusable.
The report names questions by id, judged documents by path, issue key, or page id in the
synthetic corpus, and every other document by its rank only (`other:3`); it never holds a
question or a hit text, nor an endpoint. Agents must be on a loopback host unless `--allow-remote`, and the
requests never go through a proxy.

### The large set

The small set is too easy to show whether a retrieval change helps: in the first measured
baseline, 14 of its 16 agent and kind cells already had Recall@10 = 1.0
([#470](https://github.com/polder-ai/polder/issues/470)). The large set is built to be hard. It
lives in `eval/retrieval/large/` and covers the filesystem agent:

| File | What it is |
|---|---|
| `generate_corpus.py` | The generator: seeded, standard library only, writes the corpus |
| `filesystem/manifest.json` | Id, type, language, date and SHA-256 checksum of every document |
| `filesystem/questions.yaml` | The judged questions, generated from the same model as the corpus |
| `baselines/<profile>.json` | One baseline per profile, separate from the small set's |

The corpus is not committed: 316 documents of Kestrelbrook and six invented customers from 2023
to 2026, in Markdown, text, Word (`.docx`), HTML, JSON and XML, in Dutch and English. Invoices,
payment reminders, purchase orders, contracts with their summaries, support tickets, account
reviews, quarterly service reports and price lists follow one template per type, so documents
look alike on purpose:

- invoice numbers one digit apart (`INV-10423` next to `INV-10424` and `INV-10433`), and the same
  for tickets (`SUP-2341`), contracts (`KB-C-2023-03` and `KB-C-2025-03`) and purchase orders;
- amounts a few euros apart, written as `EUR 1,234.50` in English and `EUR 1.234,50` in Dutch;
- the same customer in every quarter and year, so a period question needs the right year;
- the same content in two file types: a draft review in Markdown next to the final Word file, a
  price list in JSON and in Markdown, a service report in JSON and in HTML. In a `file-type`
  question only the named file type is relevant; the other one is a distractor. Four
  `file-type` questions ask for all documents of one type in a period (the JSON service reports
  of a year, the Word account reviews of June), so they have four to six relevant documents and
  Recall@10 shows when one of them drops in the ranking.

All names are invented placeholders and every address is under `*.example.test`. The file dates
of the generated files are the document dates, so date metadata agrees with the text.

The 148 questions cover every kind at least 20 times: 24 `general`, 28 `exact-term`, 24
`follow-up` (each with two or three earlier turns), 24 `multi-chunk`, 66 `period` and 28
`file-type`. A question can have more than one kind, which is why the counts add up to more than
148. Every multi-chunk anchor phrase occurs in one document only, and in a different chunk than
the other anchor under the chunk settings of `agents/filesystem/config.example.yaml`; a test
checks both.

The generator draws only through `random()`, writes UTF-8 with LF line endings, and stores
`.docx` files uncompressed with fixed timestamps, so the bytes are the same on macOS, Linux and
Windows. After it writes the corpus, it checks every file against the manifest.

What runs where:

- The unit tests (`tools/tests/test_eval_large_set.py`) and `--set large --check-only` run offline
  in CI: determinism, checksums against the manifest, every judged document in the manifest, at
  least 20 questions per kind, the anchor placement.
- The measurement itself needs a running Polder with its models and never runs in CI.

To change the set, edit `generate_corpus.py`, then run it with `--write-set` and commit the
regenerated `manifest.json` and `questions.yaml` with it. `--check` says whether they are current.

#### Run the large set

Follow steps 1 and 2 of [Run it on a Mac](#run-it-on-a-mac), then replace steps 3 to 5 with the
following. The large set gets its own data folder, so no document of the small corpus ends up in
its index.

```bash
python3 eval/retrieval/large/generate_corpus.py --out "$EVAL_DIR/large-corpus"
export POLDER_DATA_DIR="$EVAL_DIR/data-large"
mkdir -m 700 -p "$POLDER_DATA_DIR"
export POLDER_FILESYSTEM_ROOT="$EVAL_DIR/large-corpus"
uv run polder-filesystem-pipeline
uv run polder-filesystem-server --port 17777 > "$EVAL_DIR/filesystem-large.log" 2>&1 &
until curl -sf --noproxy '*' http://127.0.0.1:17777/healthz > /dev/null; do sleep 2; done
uv run python tools/eval_retrieval.py --set large --agent filesystem \
  --profile "$POLDER_PROFILE" --endpoint filesystem=http://127.0.0.1:17777 \
  --json "$EVAL_DIR/retrieval-large.json" --markdown "$EVAL_DIR/retrieval-large.md"
```

Without `--out`, the generator writes into `eval/retrieval/large/filesystem/corpus/`, which git
ignores. It refuses a folder that holds files outside the corpus, since the agent would index
them too. Indexing takes longer than for the small set: the pipeline classifies every one of the
316 documents with the model.

Run it again with `--write-baseline` to store `eval/retrieval/large/baselines/$POLDER_PROFILE.json`
(the same rules as for the small set apply), and once with `--follow-up-mode standalone` to see
what query rewriting could gain. Stop the server with `kill %1` and remove `$EVAL_DIR` afterwards.

#### Baselines of the large set

Recording a baseline needs the profile's hardware and models. A profile without a measurement
has a placeholder. These are to measure first:

| Profile | Status |
|---|---|
| `apple-silicon-32gb` | to measure |
| `cpu-16gb` | to measure |
| `cpu-32gb` | to measure |
| `cpu-48gb` | to measure |
| `apple-silicon-64gb` | measured 2026-12-26 (M5 Pro, hybrid search on, the default) |
| `amd-unified-64gb` | measured 2026-12-22 (Ryzen AI Max+ PRO 395, Windows 11, hybrid search on, the default) |

When a baseline is recorded, check that no question kind sits at 1.0 on Recall@10: a kind that
does cannot show a gain. Changes to retrieval such as #296, #433, #435, #437 and #449 are then
measured against this set, before and after, on the same profile.

#### Measure hybrid search

Hybrid search (#296) is on by default in the filesystem agent (`search.hybrid.enabled`). Its
effect is measured on the profile's hardware, with the same corpus and the same set, once with
`enabled: false` (the dense baseline) and once with `enabled: true`; the agent needs a restart
in between, no re-embedding. An index rebuild while hybrid search is off writes no keyword
index; after switching it on, run `polder index` once before measuring, or the first searches
are dense only while the keyword index builds in the background. The target from the issue: Recall@10 on `exact-term` questions up by
10 points or more, and down by at most 2 points on every other kind.

First result, `apple-silicon-64gb` on 2026-12-21 (Recall@10, dense only → hybrid):

| Kind | Dense | Hybrid | Change |
|---|---|---|---|
| all | 0.689 | 0.774 | +8.5 |
| general | 0.569 | 0.646 | +7.7 |
| exact-term | 0.536 | 0.964 | +42.8 |
| follow-up | 0.417 | 0.396 | −2.1 |
| multi-chunk | 0.688 | 0.688 | 0 |
| period | 0.903 | 0.887 | −1.6 |
| file-type | 1.000 | 1.000 | 0 |

The exact-term target is met by far. Follow-up misses the −2 limit by 0.1 point: five questions
moved, two up and three down, half a relevant document out of 24 questions in all. The typed
follow-ups are vague by design, and rewriting (#433) is what lifts them (below).

That run had 144 questions, and `file-type` sat at 1.0 because each of its questions had one
relevant document. With the four multi-document questions added (148 questions), `file-type` was
at 0.923 with hybrid search: the two questions about the JSON service reports scored 0, because
the question filter of #437 did not know JSON as a file type.

The baseline of 2026-12-22 was made after that filter learned JSON and XML (#485), on a new
index and with llama.cpp b13581 (148 questions, Recall@10, dense only → hybrid):

| Kind | Dense | Hybrid | Change |
|---|---|---|---|
| all | 0.693 | 0.794 | +10.2 |
| general | 0.569 | 0.698 | +12.8 |
| exact-term | 0.536 | 1.000 | +46.4 |
| follow-up | 0.417 | 0.396 | −2.1 |
| multi-chunk | 0.667 | 0.688 | +2.1 |
| period | 0.907 | 0.891 | −1.5 |
| file-type | 0.994 | 0.994 | 0 |

Both JSON questions now score 1, also on the index of the day before. Three other questions
(two `general`, one `exact-term`) improved only on the new index, so differences of this size
between two baselines can come from indexing again. `exact-term` is at 1.0 and can no longer show
a gain on this profile. With `--follow-up-mode standalone` the follow-ups score 0.979, as before.

The recorded baseline of `apple-silicon-64gb` is from 2026-12-26, on a new index. Hybrid search now
keeps a place for chunks with an exact code from the question and for the best dense hit
([#513](https://github.com/polder-ai/polder/issues/513)). Measured on one index, without those two
rules (`exact_code_places: 0`, `keep_first_dense: false`) → as shipped:

| Kind | Recall@5 | Recall@10 | MRR |
|---|---|---|---|
| all | 0.690 → 0.693 | 0.793 → 0.793 | 0.587 → 0.619 |
| exact-term | 0.946 → 0.964 | 1.000 → 1.000 | 0.742 → 0.908 |

The other kinds did not change on any measure, so the document with the code moves up and nothing
drops out. Against the baseline of 2026-12-22, `general` is 1 point lower on Recall@10 with and
without the two rules, so they do not cause it; the index is new and other code changed too.

Second result, `amd-unified-64gb` on 2026-12-22 (Windows 11, llama.cpp b13581, 148 questions), with
Qwen3.6-35B-A3B, the model that profile now shares with the Mac: Recall@10 is the same as in the
table above for every kind, dense only and hybrid. The recorded baseline is from this run.

With Qwen3.5-4B, the model this profile used before, hybrid search changed `follow-up` by +2.1,
`period` by −1.8 and `file-type` by −0.6 on the same day (Recall@10, 0.799 for all questions).
The model classifies the documents while indexing, so another model gives other domains, and with
them other searched shards. A first run on 2026-12-21, before the shard dates followed the local
clock and the question filter knew JSON and XML, still lost 4.1 points on `period` and 5.9 on
`file-type`.

```bash
uv run python tools/eval_retrieval.py --set large --agent filesystem   # run once per setting
```

Follow-up rewriting (#433) is switched on by default only after it is measured on hardware: the
`follow-up` questions of `tools/eval_retrieval.py --set large`, against the profile's baseline,
with the rewritten queries; the extra wait per follow-up on `cpu-16gb` with
`tools/bench-inference.py`; and the fusion evaluation, which must not get worse.

First result, `apple-silicon-64gb` on 2026-12-21, hybrid on: Recall@10 on the 24 follow-up
questions is 0.396 as typed, 0.771 with the model's rewrite (fusion `POST /rewrite`, the two
earlier questions as turns, their answers empty since the set has none), and 0.979 with the
hand-written standalone form (`--follow-up-mode standalone`, the upper bound). The rewrite took
0.43 s at the median, 0.60 s at p95 and 0.63 s at most, and the model gave a usable query for all
24. Not measured yet: the wait on `cpu-16gb`, and the fusion evaluation with rewriting on.
On `amd-unified-64gb` the follow-ups score 0.396 as typed and 0.979 in the standalone form;
the model's rewrite was not measured there.

## Citation check before a release

`tools/eval_citations.py` asks a running gateway the same questions several times and counts
cited, uncited and abstained answers. `services/fusion/EVAL.md` ("Live quickstart citation
check") describes the outcomes and the flags. Before a release, run it with the release set
against a gateway whose filesystem agent indexes the sample corpus, as a fresh checkout does:

```bash
uv run polder start
uv run python tools/eval_citations.py --questions eval/citations/release-questions.yaml \
  --runs 5 --delay 2 --markdown "${TMPDIR:-/tmp}/citations.md"
```

The release set holds the five demo questions of the sample corpus plus three questions that need
two documents each (`match: all`). For those, an expected-source hit needs a citation of every
expected document, and the report adds the **multi-source coherence** rate: the share of their
runs whose cited answer draws on every expected source. The beta.4 review measured 33% for this
on the 4B model (finding 27). Paste the Overall table and the coherence line into the release
pull request, and compare them with the previous release. The step is part of
[Cut a release](https://github.com/polder-ai/polder/blob/main/CONTRIBUTING.md#cut-a-release).

### Questions from your own users

The sets above ask about a fictional corpus. With [answer feedback](settings.md#answer-feedback) on,
an administrator can also test with questions that users asked and chose to share:

1. Under **Administration > Answer feedback**, choose the ratings to use.
2. Say for each what a good answer does: cite certain documents, or say that nothing was found. A
   helpful answer proposes the titles it cited. Check them: they are the user's opinion.
3. Choose **Export**. The browser saves `polder-feedback-<date>.json`.
4. Run the check against the same installation:

    ```bash
    uv run python tools/eval_citations.py --questions polder-feedback-2026-12-27.json --runs 5
    ```

The file and the report hold real questions, which can name people. Keep them on the machine, never
add them to a repository or an issue, and delete them when you are done. A few ratings are examples,
not a measurement: users rate what stood out, not a sample of what they asked.

## Compare two versions of the prompt

The prompt text (`locales/*/fusion.yaml` in the fusion service) is part of the code, so there is no
setting that switches it: compare two checkouts. `eval/citations/diagram-questions.yaml` asks for six
diagrams and six things the sample corpus does not hold, in English and Dutch. Its report adds how
often a diagram was drawn, how often with a source, and how often its only source stood inside the
code block ([#519](https://github.com/polder-ai/polder/issues/519)).

1. In a checkout with the current prompt, start Polder with the profile to test, a fixed seed, and
   the sample corpus indexed, and run the check. On macOS or Linux:

    ```bash
    export POLDER_FUSION_SEED=42
    uv run polder start
    uv run python tools/eval_citations.py --questions eval/citations/diagram-questions.yaml \
      --runs 10 --delay 2 --json "$HOME/prompt-current.json"
    uv run polder stop
    ```

    On Windows PowerShell:

    ```powershell
    $env:POLDER_FUSION_SEED = "42"
    uv run polder start
    uv run python tools/eval_citations.py --questions eval/citations/diagram-questions.yaml `
      --runs 10 --delay 2 --json "$HOME\prompt-current.json"
    uv run polder stop
    ```

2. In a second checkout of the same commit, change only the two `fusion.yaml` files, one sentence at
   a time. Repeat step 1 there with the same profile and seed, and write to another file.
3. Compare the two reports: the diagram line, *Abstain when expected*, and *Correct*.
4. Before you accept the new prompt, run the fusion evaluation in both prompt languages (once with
   the service started with `POLDER_FUSION_LANGUAGE=nl`), and the citation check with the release set.

Compare only runs of the same version of Polder. Versions up to 0.1.0 counted a citation inside a code
block, and counted a decline in the model's own words as uncited.

## Score cut after rerank

`rerank.maxScoreGap` and `rerank.minSnippetScore`
([#449](https://github.com/polder-ai/polder/issues/449)) let the gateway drop the snippets that
score far below the best one of a question before they reach fusion (see
[the rerank service](https://github.com/polder-ai/polder/blob/main/services/rerank/README.md#configuration)).
Both ship off. `polder.example.yaml` gets a value only after it is measured on
`apple-silicon-32gb` (the baseline of [#282](https://github.com/polder-ai/polder/issues/282)) and
`cpu-16gb`; no numbers are recorded yet.

None of the evaluations exercises the cut on its own, so measure it in three parts on the same
profile:

1. **What may not be lost.** `tools/eval_retrieval.py --set large` asks `/v1/search` without a
   reranker, so it cannot see the cut. Run it first: it says which relevant documents retrieval
   brings in at all. The cut can only lose those.
2. **Choosing a gap.** With the cut off, ask the questions of the large set and of the release
   set of the citation check through the gateway's `POST /api/ask`. Every snippet in the response
   carries its cross-encoder score in `metadata.rerankScore`; these are the snippets the cut
   would judge. Compare them with the judged documents of each question. A gap must stay above
   the distance between the best score and the score of the lowest relevant snippet of every
   question, with a margin. At `api.logLevel: debug` the gateway also logs
   `rerank scores of N snippets: ...` per question (numbers only, never text). Scores depend on
   the rerank model: choose again when `rerank.modelName` changes.
3. **The answers.** Run the [citation check](#citation-check-before-a-release) with the cut off
   (the baseline, see [#448](https://github.com/polder-ai/polder/issues/448)) and with the gap,
   on the same profile. Multi-source coherence and the abstain rate must not drop. With the cut
   on, the gateway logs `rerank score cut dropped N of M snippets (best ..., dropped ...)` at info
   level. The fusion evaluation (`services/fusion/eval/`) sends fixed snippets straight to fusion,
   past the gateway, so the cut does not change it.

## Repeated snippets

`rerank.dropRepeatedSnippets`
([#531](https://github.com/polder-ai/polder/issues/531)) lets the gateway drop a snippet that
repeats a better-ranked one, so the next best snippet takes its place. A snippet counts as a
repeat when its full text and its title without the file extension equal those of the other,
ignoring white space, the Unicode form, and the case of the title. Only the extensions of common
document types count, so `Report.v2` and `Report.v3` stay two titles. There is no comparison of
near-identical text. Both snippets stay when their modification or creation dates differ, when the
numbers in their folder paths differ (`2025` and `2026`), or when the lower-ranked one has an image
that the other lacks. A Word file and the PDF made from it at another time are therefore both kept. A
project's snippets, a chat's own files and incognito uploads are never dropped, and nothing is
dropped when rerank fell back to the fan-out order. The answer does not name the other places
where the text was found. It ships off; no numbers are recorded yet.

Measure how often it happens before you switch it on, with the setting off:

1. Ask the questions of the release set and of the large set through the gateway. The citation
   check reads both, and its report has a **Repeated snippets** line: the share of runs and of
   questions whose snippets held a repeat, and how many places those repeats took. Retrieval
   hardly changes between runs, so one run is enough for this count. The line after it is the
   verdict: `TRY` the setting when at least 5% of the questions had a repeat (`--repeat-threshold`),
   else `LEAVE` it off. The report also counts the snippets with the same text that the rule keeps
   apart, such as a Word file and its PDF with another date: many of those are a reason to look at
   the rule itself. Index the corpus of the set
   you ask: the sample corpus for the release set, [the large set](#the-large-set) for the other.

    ```bash
    uv run python tools/eval_citations.py --questions eval/citations/release-questions.yaml \
      --runs 1 --markdown "${TMPDIR:-/tmp}/repeats-release.md"
    uv run python tools/eval_citations.py --questions eval/retrieval/large/filesystem/questions.yaml \
      --runs 1 --markdown "${TMPDIR:-/tmp}/repeats-large.md"
    ```

2. Neither corpus holds real copies. For a corpus with copies, copy the sample corpus to a new
   folder outside the checkout, put a second copy of a few of its files in a subfolder there,
   index that folder, and run the release set again.
3. If the share matters, switch the setting on and compare on the same profile: the line reads 0%,
   and multi-source coherence, the expected-source rate and the abstain rate must not drop. The
   gateway logs `rerank dropped N repeated snippets of M` at info level, never their text.

The line counts the snippets the model read, so a repeat that fusion left out for its context
budget is not in it. `tools/eval_retrieval.py` asks `/search` without a reranker and cannot see
this setting.

## Known gaps

- **No context precision or recall yet.** The share of snippets that reach fusion and are relevant,
  and the relevant snippets the cut loses (#449), need a rerank step in the retrieval evaluation.
  Until it has one, `POST /api/ask` and the score log of step 2 above stand in for them.

- **Decline detection (finding 13).** The citation check counts an answer as abstained on
  `answerCode: no_results`, the exact abstain answer, or fusion's `declined`, which leaves out any
  answer that adds something and also misses some plain declines. The fusion evaluation uses
  plain-text decline patterns instead. An answer that declines and then states a figure anyway ("the
  sources hold no X; it is 2 euro") can count as a decline there. Telling these apart needs an answer-and-claim
  split or a model as judge; neither is built, so read the abstain rates together with the
  answers (`--show-answers` on a synthetic set).
- **Follow-up questions stop at the agent.** The retrieval evaluation sends to `/v1/search`, so the
  gateway's rewrite (`threads.followupRewrite`, #433, off by default) is not on its path. Until
  the tool can ask fusion's `/rewrite` for the query, the `standalone` mode stands in for it.
- **Span@5 reads hit text.** Every agent returns the whole chunk. A baseline measured before
  0.2.0 saw only the first `research.chunk_char_limit` characters of a Confluence chunk (400 in
  the example configuration), so compare its Confluence span@5 with care. A profile that
  changes chunk sizes can move the anchors into one chunk; a test checks the placement for the
  example configuration.
- **Periods are in names and text only.** File dates in a checkout are the checkout time, and
  the export ZIPs carry no page dates, so the `period` questions test what the text and the file
  names say, not date metadata.
- **Small sets.** 37 questions over 40 documents are a regression alarm, not a benchmark. Read a
  change of one question (0.05 to 0.1 on a kind with few questions) as noise until it repeats.
  Measure retrieval changes on the [large set](#the-large-set) instead.
- **The large set covers one agent.** It measures the filesystem agent only; the Jira and
  Confluence agents have only their small sets.
- **One run, one machine.** Retrieval is close to deterministic, so one run per profile is enough;
  measuring other hardware for the same profile can still differ slightly.
