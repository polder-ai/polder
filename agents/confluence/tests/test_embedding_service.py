"""Unit tests for the shared embedding-service decision logic (query encoding).

Covers the three operator-visible behaviors of get_query_embedder():

1. service_url empty        -> the plain local Embedder (old path);
2. service_url set+healthy  -> all query encodes go over HTTP;
3. service_url set+unhealthy or failing calls -> ONE warning, then a sticky
   fallback to the local sentence-transformers path (no flapping).

...plus the opt-in CORPUS path of get_corpus_embedder(): default-off, the
health-check and tokenizer gates, a mid-rebuild HTTP failure that must fall
back loudly instead of aborting, and the truncation parity that keeps a long
chunk's service vector equal to the vector the local model would have made.

No sentence-transformers model is loaded and no real HTTP call is made:
the SDK EmbeddingClient class is replaced by a fake via
_load_service_client_cls, and any accidental local model load trips an
AssertionError.
"""

import logging
import zlib

import numpy as np
import pytest

from polder_agent_confluence.config import EmbeddingsConfig
from polder_agent_confluence.rag import embedder as embedder_module

_LOGGER_NAME = "confluence.rag.embedder"
_SERVICE_URL = "http://127.0.0.1:8010"


@pytest.fixture(autouse=True)
def _clean_service_state(monkeypatch):
    """Sticky first-use decisions must never leak between tests."""
    monkeypatch.delenv(embedder_module.ENV_EMBED_BATCH_SIZE, raising=False)
    embedder_module._reset_service_state_for_tests()
    yield
    embedder_module._reset_service_state_for_tests()


def _config(**overrides) -> EmbeddingsConfig:
    defaults = {"service_url": _SERVICE_URL, "batch_size": 32}
    defaults.update(overrides)
    return EmbeddingsConfig(**defaults)


def _install_fake_client(
    monkeypatch, *, healthy: bool = True, fail_encode: bool = False, dim: int = 4
) -> list:
    """Replace core.embedding_client.EmbeddingClient with a scripted fake."""
    created: list = []

    class _FakeClient:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url
            self.encode_calls: list[list[str]] = []
            self.health_calls = 0
            created.append(self)

        def is_healthy(self) -> bool:
            self.health_calls += 1
            return healthy

        def encode(self, texts: list[str]) -> list[list[float]]:
            if fail_encode:
                raise RuntimeError("boom")
            self.encode_calls.append(list(texts))
            return [[1.0] + [0.0] * (dim - 1) for _ in texts]

    monkeypatch.setattr(embedder_module, "_load_service_client_cls", lambda: _FakeClient)
    return created


def _forbid_local_model(monkeypatch) -> None:
    def _explode(config):
        raise AssertionError("local sentence-transformers model must not load")

    monkeypatch.setattr(embedder_module, "_get_shared_model", _explode)


def _warnings(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno == logging.WARNING and r.name == _LOGGER_NAME]


def test_empty_service_url_uses_local_embedder(monkeypatch):
    monkeypatch.setattr(
        embedder_module,
        "_load_service_client_cls",
        lambda: pytest.fail("client class must not be imported when url is empty"),
    )
    embedder = embedder_module.get_query_embedder(_config(service_url=""))
    assert isinstance(embedder, embedder_module.Embedder)
    # Whitespace-only counts as empty too.
    embedder = embedder_module.get_query_embedder(_config(service_url="   "))
    assert isinstance(embedder, embedder_module.Embedder)


def test_healthy_service_routes_all_encodes_over_http(monkeypatch):
    created = _install_fake_client(monkeypatch, healthy=True, dim=4)
    _forbid_local_model(monkeypatch)

    embedder = embedder_module.get_query_embedder(_config())
    assert isinstance(embedder, embedder_module._ServiceEmbedder)

    result = embedder.embed(["a question", "another question"])
    assert created[0].encode_calls == [["a question", "another question"]]
    assert result.dtype == np.float32
    assert result.shape == (2, 4)
    # normalize_embeddings=True semantics: unit-length rows.
    np.testing.assert_allclose(np.linalg.norm(result, axis=1), 1.0, rtol=1e-6)


def test_healthy_service_batches_like_local_batch_size(monkeypatch):
    created = _install_fake_client(monkeypatch, healthy=True)
    _forbid_local_model(monkeypatch)

    embedder = embedder_module.get_query_embedder(_config(batch_size=2))
    embedder.embed(["a", "b", "c", "d", "e"])
    assert [len(call) for call in created[0].encode_calls] == [2, 2, 1]


def test_unhealthy_service_falls_back_with_single_warning(monkeypatch, caplog):
    created = _install_fake_client(monkeypatch, healthy=False)
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)

    first = embedder_module.get_query_embedder(_config())
    second = embedder_module.get_query_embedder(_config())

    assert isinstance(first, embedder_module.Embedder)
    assert isinstance(second, embedder_module.Embedder)
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert _SERVICE_URL in warnings[0].getMessage()
    # Sticky decision: the health endpoint was probed exactly once.
    assert len(created) == 1
    assert created[0].health_calls == 1


def test_failed_call_falls_back_permanently(monkeypatch, caplog):
    _install_fake_client(monkeypatch, healthy=True, fail_encode=True)
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)

    sentinel = np.full((1, 4), 0.5, dtype="float32")
    monkeypatch.setattr(
        embedder_module.Embedder,
        "embed",
        lambda self, texts, **kwargs: sentinel,
    )

    embedder = embedder_module.get_query_embedder(_config())
    assert isinstance(embedder, embedder_module._ServiceEmbedder)

    # The failing HTTP call is answered by the local fallback, once warned.
    result = embedder.embed(["query"])
    np.testing.assert_array_equal(result, sentinel)
    assert len(_warnings(caplog)) == 1

    # From now on the service is disabled for this process: no new client,
    # no second warning, straight to the local path.
    after = embedder_module.get_query_embedder(_config())
    assert isinstance(after, embedder_module.Embedder)
    assert len(_warnings(caplog)) == 1


# --- Corpus embedding via the shared server (opt-in, service_for_rebuild) ---
#
# The stub below stands in for llama-server, NOT for the local model: it
# embeds whatever it is handed, up to its --ctx-size, and never applies the
# model's max_seq_length. That asymmetry is the whole point — the corpus path
# can only reproduce a local vector for a long chunk by cutting the text on
# the tokenizer boundary itself before sending it.

_VECTOR_DIM = 8


class _WordTokenizer:
    """Whitespace tokenizer on the HuggingFace encode/decode signature.

    Ids 1 and 2 stand in for `<s>`/`</s>`. Deterministic and dependency-free,
    so no real tokenizer (and no HF cache) is needed to test the windowing.
    """

    BOS, EOS = 1, 2

    def __init__(self) -> None:
        self._vocab: list[str] = ["<pad>", "<s>", "</s>"]
        self._ids: dict[str, int] = {}

    def _id(self, word: str) -> int:
        if word not in self._ids:
            self._ids[word] = len(self._vocab)
            self._vocab.append(word)
        return self._ids[word]

    def encode(self, text, add_special_tokens=True, truncation=False, max_length=None) -> list[int]:
        ids = [self._id(word) for word in text.split()]
        if add_special_tokens:
            ids = [self.BOS, *ids, self.EOS]
        if truncation and max_length is not None and len(ids) > max_length:
            ids = ids[:max_length]
            if add_special_tokens:
                ids[-1] = self.EOS
        return ids

    def decode(self, ids, skip_special_tokens=True) -> str:
        return " ".join(
            self._vocab[i] for i in ids if not (skip_special_tokens and i in (self.BOS, self.EOS))
        )


def _vector_for(ids) -> np.ndarray:
    """A deterministic unit vector for one exact token sequence.

    Stands in for "what bge-m3 would produce": two engines that pooled over
    the same tokens get the same vector, and any difference in the token
    window shows up as a different vector.
    """
    seed = zlib.crc32(",".join(str(i) for i in ids).encode("ascii"))
    rng = np.random.default_rng(seed)
    vec = rng.standard_normal(_VECTOR_DIM).astype("float32")
    return vec / np.linalg.norm(vec)


class _FakeSentenceTransformer:
    """Local model stand-in: truncates at max_seq_length TOKENS, like ST."""

    def __init__(self, tokenizer: _WordTokenizer, max_seq_length: int) -> None:
        self.tokenizer = tokenizer
        self.max_seq_length = max_seq_length

    def local_ids(self, text: str) -> list[int]:
        return self.tokenizer.encode(
            text,
            add_special_tokens=True,
            truncation=True,
            max_length=self.max_seq_length,
        )

    def encode(self, texts, **kwargs) -> np.ndarray:
        return np.stack([_vector_for(self.local_ids(t)) for t in texts])

    def get_sentence_embedding_dimension(self) -> int:
        return _VECTOR_DIM


class _StubServer:
    """llama-server stand-in for /health + /v1/embeddings.

    It pools over EVERY token it receives (its --ctx-size is far larger than
    the model's max_seq_length), exactly like the real server does.
    """

    def __init__(
        self, tokenizer: _WordTokenizer, *, healthy: bool = True, fail_from_call: int | None = None
    ) -> None:
        self.tokenizer = tokenizer
        self._healthy = healthy
        self._fail_from_call = fail_from_call
        self.received: list[str] = []
        self.encode_calls = 0
        self.health_calls = 0

    def is_healthy(self) -> bool:
        self.health_calls += 1
        return self._healthy

    def encode(self, texts: list[str]) -> list[list[float]]:
        self.encode_calls += 1
        if self._fail_from_call is not None and self.encode_calls >= self._fail_from_call:
            raise RuntimeError("server went down")
        self.received.extend(texts)
        return [
            _vector_for(self.tokenizer.encode(t, add_special_tokens=True)).tolist() for t in texts
        ]


def _install_corpus_stack(
    monkeypatch,
    *,
    max_seq_length: int = 32,
    healthy: bool = True,
    fail_from_call: int | None = None,
    tokenizer_error: Exception | None = None,
):
    """Wire a fake tokenizer, fake local model and stub server into the module."""
    tokenizer = _WordTokenizer()
    stub = _StubServer(tokenizer, healthy=healthy, fail_from_call=fail_from_call)
    local_model = _FakeSentenceTransformer(tokenizer, max_seq_length)

    monkeypatch.setattr(embedder_module, "_load_service_client_cls", lambda: lambda url: stub)
    if tokenizer_error is not None:

        def _boom(config):
            raise tokenizer_error

        monkeypatch.setattr(embedder_module, "_load_corpus_tokenizer", _boom)
    else:
        monkeypatch.setattr(embedder_module, "_load_corpus_tokenizer", lambda config: tokenizer)
    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (local_model, "cpu"))
    return stub, tokenizer, local_model


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
    return 0.0 if denom == 0.0 else float(np.dot(a, b) / denom)


# Same bar an operator parity check between the two engines applies.
_PARITY_THRESHOLD = 0.995


def test_corpus_defaults_to_the_local_embedder(monkeypatch):
    """Nobody who does not opt in may end up on the shared server."""
    monkeypatch.setattr(
        embedder_module,
        "_load_service_client_cls",
        lambda: pytest.fail("the corpus path must not touch the service by default"),
    )
    # service_url filled in (as on the serving machine), flag left at default.
    embedder = embedder_module.get_corpus_embedder(_config())
    assert isinstance(embedder, embedder_module.Embedder)
    assert not isinstance(embedder, embedder_module._ServiceEmbedder)
    assert _config().service_for_rebuild is False


def test_corpus_opt_in_without_url_stays_local(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    embedder = embedder_module.get_corpus_embedder(
        _config(service_url="", service_for_rebuild=True)
    )
    assert isinstance(embedder, embedder_module.Embedder)
    assert "service_url" in _warnings(caplog)[0].getMessage()


def test_corpus_opt_in_routes_over_http(monkeypatch, caplog):
    stub, _tokenizer, _model = _install_corpus_stack(monkeypatch)
    caplog.set_level(logging.INFO, logger=_LOGGER_NAME)
    _forbid_local_model(monkeypatch)

    embedder = embedder_module.get_corpus_embedder(
        _config(service_for_rebuild=True, max_seq_length=32)
    )
    assert isinstance(embedder, embedder_module._ServiceEmbedder)
    assert embedder.role == "corpus"

    result = embedder.embed(["short chunk", "one more chunk"])
    assert result.shape == (2, _VECTOR_DIM)
    assert stub.received == ["short chunk", "one more chunk"]
    np.testing.assert_allclose(np.linalg.norm(result, axis=1), 1.0, rtol=1e-6)

    # An operator must be able to read the active engine off the log alone.
    engine_lines = [
        r.getMessage()
        for r in caplog.records
        if r.name == _LOGGER_NAME and "Corpus embedding" in r.getMessage()
    ]
    assert any("SHARED embedding server" in line and _SERVICE_URL in line for line in engine_lines)


def test_corpus_health_check_failure_falls_back_to_local(monkeypatch, caplog):
    _install_corpus_stack(monkeypatch, healthy=False)
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)

    embedder = embedder_module.get_corpus_embedder(_config(service_for_rebuild=True))
    assert isinstance(embedder, embedder_module.Embedder)
    assert any("LOCAL" in w.getMessage() for w in _warnings(caplog))


def test_corpus_without_a_tokenizer_stays_local(monkeypatch, caplog):
    """No tokenizer means no exact cut, and no exact cut means no service."""
    _install_corpus_stack(monkeypatch, tokenizer_error=OSError("no HF cache"))
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)

    embedder = embedder_module.get_corpus_embedder(_config(service_for_rebuild=True))
    assert isinstance(embedder, embedder_module.Embedder)
    assert any("tokenizer" in w.getMessage() for w in _warnings(caplog))


def test_corpus_short_chunk_is_sent_byte_identical(monkeypatch):
    """Text inside the window must never be round-tripped through the tokenizer."""
    stub, _tokenizer, _model = _install_corpus_stack(monkeypatch, max_seq_length=32)
    embedder = embedder_module.get_corpus_embedder(
        _config(service_for_rebuild=True, max_seq_length=32)
    )
    text = "### Title\n\nA  short\tchunk with odd whitespace."
    embedder.embed([text])
    assert stub.received == [text]


def test_corpus_long_chunk_matches_the_local_vector(monkeypatch):
    """The parity proof: a chunk far over the window must land on the same vector.

    Without token-exact truncation the server would pool over the whole chunk
    while sentence-transformers only ever sees its first max_seq_length
    tokens — a divergence orders of magnitude larger than the f16-vs-f32 noise
    floor, permanently baked into the shard.
    """
    max_seq_length = 32
    stub, tokenizer, local_model = _install_corpus_stack(monkeypatch, max_seq_length=max_seq_length)
    config = _config(service_for_rebuild=True, max_seq_length=max_seq_length, batch_size=4)

    # ~2200 characters: a realistic chunk at chunk_max_chars (2000) plus title.
    chunk = "### Packaging regulations\n\n" + " ".join(f"requirement{i:03d}" for i in range(200))
    assert len(chunk) > 2000

    local_vec = embedder_module.Embedder(config).embed([chunk])[0]

    corpus = embedder_module.get_corpus_embedder(config)
    assert isinstance(corpus, embedder_module._ServiceEmbedder)
    service_vec = corpus.embed([chunk])[0]

    # 1. What went over the wire tokenizes to exactly the local model's window.
    sent = stub.received[0]
    assert tokenizer.encode(sent, add_special_tokens=True) == local_model.local_ids(chunk)
    # 2. And therefore the vectors agree, well inside the parity threshold.
    assert _cosine(local_vec, service_vec) >= _PARITY_THRESHOLD

    # 3. Control — the character estimate the query path uses (max_seq_length*4)
    #    lands on a different window, so this test would fail without the fix.
    clipped = chunk[: max_seq_length * 4]
    naive_vec = np.asarray(
        _vector_for(tokenizer.encode(clipped, add_special_tokens=True)), dtype="float32"
    )
    assert _cosine(local_vec, naive_vec) < _PARITY_THRESHOLD


def test_corpus_midrun_failure_falls_back_loudly(monkeypatch, caplog):
    """A hiccup mid-rebuild must never abort, and never be silent."""
    stub, _tokenizer, _model = _install_corpus_stack(
        monkeypatch, max_seq_length=32, fail_from_call=2
    )
    caplog.set_level(logging.WARNING, logger=_LOGGER_NAME)
    config = _config(service_for_rebuild=True, max_seq_length=32, batch_size=2)

    corpus = embedder_module.get_corpus_embedder(config)
    first = corpus.embed(["chunk one", "chunk two"])
    assert first.shape == (2, _VECTOR_DIM)
    assert corpus.service_texts == 2

    # Second batch: the server dies. The rebuild continues on the local model.
    second = corpus.embed(["chunk three", "chunk four"])
    assert second.shape == (2, _VECTOR_DIM)
    assert corpus.local_texts == 2

    messages = [w.getMessage() for w in _warnings(caplog)]
    loud = [m for m in messages if "Corpus embedding falls back mid-run" in m]
    assert len(loud) == 1
    # It must name the split so a mixed shard is never a mystery afterwards.
    assert "2 chunks" in loud[0]
    assert "both engines" in loud[0]

    # Sticky: no further HTTP attempts, no second loud warning.
    calls_before = stub.encode_calls
    corpus.embed(["chunk five"])
    assert stub.encode_calls == calls_before
    assert corpus.local_texts == 3
    assert (
        len(
            [
                m
                for m in [w.getMessage() for w in _warnings(caplog)]
                if "Corpus embedding falls back mid-run" in m
            ]
        )
        == 1
    )


def test_index_manager_resolves_the_corpus_embedder_lazily(monkeypatch):
    """The shard path must go through get_corpus_embedder, and not at import
    or construction time: `polder-confluence-rebuild-index --migrate-metadata` builds an
    IndexManager per shard and must stay free of a model load and an HTTP
    health probe."""
    from polder_agent_confluence.rag import index_manager as index_manager_module

    asked: list = []

    def _fake_corpus_embedder(config):
        asked.append(config)
        return "stub-embedder"

    monkeypatch.setattr(index_manager_module, "get_corpus_embedder", _fake_corpus_embedder)

    manager = index_manager_module.IndexManager(_config(), "TEST")
    assert asked == []  # nothing resolved yet
    assert manager.embedder == "stub-embedder"
    assert manager.embedder == "stub-embedder"
    assert len(asked) == 1  # ...and resolved only once


@pytest.mark.parametrize(("asked", "shown"), [(None, True), (False, False)])
def test_the_caller_can_switch_off_the_progress_bar(monkeypatch, asked, shown):
    """The rebuild reports its own progress; a bar per batch would drown it."""
    seen = []

    class _Model:
        def encode(self, texts, *, show_progress_bar, **_kwargs):
            seen.append(show_progress_bar)
            return np.zeros((len(texts), 2), dtype="float32")

    monkeypatch.setattr(embedder_module, "_get_shared_model", lambda config: (_Model(), "cpu"))
    embedder_module.Embedder(_config()).embed(["text"] * 11, show_progress_bar=asked)

    assert seen == [shown]
