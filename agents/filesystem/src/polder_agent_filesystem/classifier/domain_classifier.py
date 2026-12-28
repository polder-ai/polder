"""Domain classifier: cheap keyword pre-pass, LLM fallback, potential-domain log.

Flow per file:
1. Keyword pre-pass (free): match domain keywords/path_hints against the file
   path, name and content excerpt. One unambiguous winner -> done.
2. LLM fallback (Ollama, or an OpenAI-compatible server with
   ``classifier.backend: openai``): strict-JSON classification with an
   input-hash cache (SHA-256 of system prompt + user message + model) so
   unchanged files never pay for a second LLM call.
3. Low confidence -> the configured fallback domain. An error is not a classification:
   the result says so (``method="fallback"``, ``unreachable`` for a server that cannot be
   reached, ``busy`` for one that stayed busy), and the pipeline keeps such a file to classify
   again on its next run.

The prompts come from the message catalog of ``settings.language``.

Whenever the LLM suggests a domain outside the configured taxonomy, a JSONL
line is appended to potential-domains.log AND a row is stored in the
potential_domains table, so the taxonomy can grow data-driven. A deduplicated
review CSV (one row per unique suggested domain, first occurrence only) is
kept for quick inspection after a run.

LLM-emitted keys are canonicalized before any of that: models regularly
mangle existing keys ("FACI LITIES" or "FACILITES" for FACILITIES), which
would otherwise send real documents to the fallback domain AND fill the
potential-domains backlog with keys that already exist.
"""

import csv
import difflib
import hashlib
import json
import logging
import math
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from polder_agent_filesystem.classifier.busy import MAX_BUSY_ATTEMPTS, busy_wait_s, is_busy
from polder_agent_filesystem.classifier.ollama_backend import OllamaBackend
from polder_agent_filesystem.classifier.openai_backend import OpenAIBackend
from polder_agent_filesystem.classifier.prompts import build_system_prompt, build_user_message
from polder_agent_filesystem.config import Settings, message_catalog
from polder_agent_filesystem.pipeline.versioning import CLASSIFICATION_VERSION
from polder_agent_filesystem.storage.database import Database
from polder_agent_filesystem.storage.models import ClassificationResult
from polder_sdk.locale import Catalog

logger = logging.getLogger("filesystem.classifier")

#: Errors that mean the classifier server could not be reached at all, as opposed to a server
#: that answered badly. The inference-server client lets httpx's own errors through. The
#: Ollama client turns httpx.ConnectError into a bare built-in ConnectionError (exactly that
#: class; see is_unreachable).
UNREACHABLE_ERRORS: tuple[type[BaseException], ...] = (
    ConnectionRefusedError,
    httpx.ConnectError,
    httpx.ConnectTimeout,
)


def is_unreachable(error: BaseException) -> bool:
    """True when ``error`` says the server could not be reached, so later calls would fail too.

    Deliberately narrow: a connection reset or broken pipe in the middle of a request
    (ConnectionResetError, httpx.ReadError, ...) is a failure on this file, as the server may
    have dropped just this request. The next file shows whether the server is down. Only the
    bare ConnectionError counts of that family, because the Ollama client raises exactly that
    for a refused connection; its subclasses (reset, aborted, broken pipe) do not.
    """
    return isinstance(error, UNREACHABLE_ERRORS) or type(error) is ConnectionError


def create_backend(settings: Settings, catalog: Catalog | None = None) -> Any:
    """Backend factory: the seam for swapping LLM backends."""
    # The taxonomy goes in so the backend can pin `domain` to an enum when
    # classifier.structured_output is on; ignored otherwise.
    if settings.classifier.backend == "ollama":
        return OllamaBackend(settings.classifier, settings.domains.keys(), catalog)
    if settings.classifier.backend == "openai":
        return OpenAIBackend(settings.classifier, settings.domains.keys(), catalog)
    raise ValueError(f"Unsupported classifier backend: {settings.classifier.backend}")


class DomainClassifier:
    """Classifies files into the configured domain taxonomy."""

    def __init__(
        self, settings: Settings, db: Database, backend: Any = None, catalog: Catalog | None = None
    ):
        self.settings = settings
        self.db = db
        self.domains = settings.domains
        self.catalog = catalog if catalog is not None else message_catalog(settings.language)
        self.backend = backend if backend is not None else create_backend(settings, self.catalog)
        self._system_prompt = build_system_prompt(self.domains, self.catalog)
        self._known_keys = set(self.domains.keys())
        self._canonical = {self._normalize_key(k): k for k in self._known_keys}
        # Every keyword and path hint of the taxonomy, to recognize when a
        # "new domain" is in fact already covered. Models keep proposing terms
        # that are already a keyword of an existing domain (the prompt names
        # the keywords, but a model does not reliably map a term back to its
        # domain); this catches those before they reach the backlog.
        self._covered: dict[str, str] = {}
        for d in self.domains.known:
            for term in list(d.keywords or []) + list(d.path_hints or []):
                self._covered.setdefault(term.strip().strip("\\").lower(), d.key)
        # classify_file runs on multiple threads (orchestrator ThreadPoolExecutor),
        # so read-then-append on the summary CSV must be serialized.
        self._summary_lock = threading.Lock()
        # How often _resolve_key has to REPAIR an LLM-emitted key. This is a
        # quality signal that needs no gold labels: a model that emits valid
        # taxonomy keys needs no repair, one that mangles them does. Counting it
        # is the only way to tell whether a model swap or a constrained decoder
        # is worth its re-classification cost. Same lock rationale as above.
        self._resolve_stats: dict[str, int] = {}
        self._resolve_lock = threading.Lock()
        #: Ends a wait for a busy server when set. The pipeline puts an event of its own here and
        #: sets it when classifying ends for any reason (a stop, Ctrl-C, a failure), so that a run
        #: that ends does not sit out waits of minutes.
        self.stop = threading.Event()

    # --- Keyword pre-pass ----------------------------------------------------

    def _keyword_match(self, relpath: str, filename: str, excerpt: str) -> tuple[str, int] | None:
        """Return (domain_key, match_count) when exactly one domain wins."""
        # Leading "\\" so folder-anchored hints like "\legal\"/"\hr\" also match
        # when that folder is the FIRST path segment (a root-level "Legal\..."),
        # not only when nested under another folder.
        haystack_path = f"\\{relpath}\\{filename}".lower().replace("/", "\\")
        haystack_content = excerpt.lower()
        scores: dict[str, tuple[int, int]] = {}  # key -> (path_score, content_score)
        for d in self.domains.known:
            if d.key == self.domains.fallback_domain:
                continue
            path_score = 0
            content_score = 0
            for hint in d.path_hints:
                if hint.lower() in haystack_path:
                    path_score += 1
            for kw in d.keywords:
                k = kw.lower()
                if k in haystack_path:
                    path_score += 1
                elif k in haystack_content:
                    content_score += 1
            if path_score or content_score:
                scores[d.key] = (path_score, content_score)
        if not scores:
            return None
        ranked = sorted(scores.items(), key=lambda kv: (kv[1][0], kv[1][1]), reverse=True)
        top_key, (top_path, top_content) = ranked[0]
        runner_total = sum(ranked[1][1]) if len(ranked) > 1 else 0
        total = top_path + top_content
        # Path evidence is strong (folder structure encodes the domain); content
        # keywords alone only win when NO competing domain matched at all.
        if top_path > 0 and total >= runner_total * 2:
            return top_key, total
        if top_path == 0 and runner_total == 0 and top_content >= 2:
            return top_key, total
        return None

    # --- LLM classification -----------------------------------------------------

    @staticmethod
    def _normalize_key(key: str) -> str:
        return re.sub(r"[^A-Z0-9]", "", key.upper())

    def _record_resolve(self, field: str, outcome: str) -> None:
        """Tally one _resolve_key outcome. Pure bookkeeping: never affects output."""
        with self._resolve_lock:
            k = f"{field}.{outcome}"
            self._resolve_stats[k] = self._resolve_stats.get(k, 0) + 1

    def _resolve_key(self, key: str, field: str = "domain") -> str:
        """Map an LLM-emitted key onto the taxonomy, tolerating mangling.

        Exact match first, then punctuation/space-insensitive ("FACI LITIES",
        "IT INFRASTRUCTURE"), then a conservative fuzzy match for longer keys
        only ("FACILITES" -> FACILITIES; >= 6 chars and ratio >= 0.9, so short
        keys such as HR or HRM can never collide). Returns the input unchanged
        when nothing matches.

        Every outcome is tallied under ``field`` so a run can report how much
        repairing it needed; ``field`` never changes what is returned.
        """
        if not key:
            self._record_resolve(field, "empty")
            return key
        if key in self._known_keys:
            self._record_resolve(field, "exact")
            return key
        norm = self._normalize_key(key)
        if norm in self._canonical:
            self._record_resolve(field, "normalized")
            return self._canonical[norm]
        if len(norm) >= 6:
            close = difflib.get_close_matches(norm, list(self._canonical), n=1, cutoff=0.9)
            if close:
                self._record_resolve(field, "fuzzy")
                return self._canonical[close[0]]
        self._record_resolve(field, "unresolved")
        return key

    def log_resolve_stats(self) -> dict[str, int]:
        """Log and return the key-resolution tally for this run.

        Read the ``domain`` line: ``exact`` is what a well-behaved model does,
        ``normalized``/``fuzzy`` are repairs that _resolve_key had to make, and
        ``unresolved`` is a key that stayed outside the taxonomy: those land on
        the fallback domain or in the potential-domains backlog.

        A high repair rate is the case for constraining the decoder to the
        taxonomy (classifier.structured_output) or for a stronger model; a rate
        near zero means neither would buy anything and a re-classification of
        the whole corpus would be spent for nothing.
        """
        with self._resolve_lock:
            stats = dict(self._resolve_stats)
        if not stats:
            return stats
        for field in ("domain", "suggested_new_domain"):
            counts = {k.split(".", 1)[1]: v for k, v in stats.items() if k.startswith(f"{field}.")}
            total = sum(counts.values())
            if not total:
                continue
            repaired = counts.get("normalized", 0) + counts.get("fuzzy", 0)
            logger.info(
                "Key resolution [%s]: %d calls | exact %d (%.1f%%) | "
                "repaired %d (%.1f%%) | unresolved %d (%.1f%%) | detail %s",
                field,
                total,
                counts.get("exact", 0),
                100.0 * counts.get("exact", 0) / total,
                repaired,
                100.0 * repaired / total,
                counts.get("unresolved", 0),
                100.0 * counts.get("unresolved", 0) / total,
                counts,
            )

        # Confidence has its own shape: not keys, but usable or not.
        conf = {k.split(".", 1)[1]: v for k, v in stats.items() if k.startswith("confidence.")}
        total = sum(conf.values())
        if total:
            unusable = conf.get("unusable", 0)
            logger.info(
                "Key resolution [confidence]: %d calls | usable %d (%.1f%%) | "
                "unusable %d (%.1f%%); unusable ones keep their domain instead of "
                "falling back at the threshold",
                total,
                conf.get("usable", 0),
                100.0 * conf.get("usable", 0) / total,
                unusable,
                100.0 * unusable / total,
            )
        return stats

    # Values that can never be a domain suggestion. `suggested_new_domain`
    # deliberately stays outside the enum (otherwise the taxonomy could never
    # grow), so it also catches echoes of the prompt's placeholders. A sizable
    # share of raw suggestions is of this kind. The field names and placeholder
    # words cover the prompts of every shipped catalog (English and Dutch).
    _JSON_NOISE = re.compile(r'[<>:,{}"\[\]]')
    _FIELD_NAMES = frozenset(
        {
            "DOMAIN",
            "SUGGESTED_NEW_DOMAIN",
            "CONFIDENCE",
            "RATIONALE",
            "NULL",
            "NONE",
            "STRING",
            "KEY",
            "DOMAIN_KEY",
            "DOMEIN",
            "DOMEIN_KEY",
        }
    )
    _PROMPT_ECHO = re.compile(
        r"UPPERCASE|HOOFDLETTERS|\bE\.G\.?|BIJV\.?|\bSTRING OR NULL\b|\bSTRING OF NULL\b",
        re.I,
    )
    _FILE_EXT = re.compile(r"\.(DOC|DOCX|XLS|XLSX|PDF|TXT|CSV|PPT|PPTX)$", re.I)

    @classmethod
    def _is_plausible_domain_key(cls, key: str) -> bool:
        """Whether an LLM-proposed key can be a domain at all.

        Purely a backlog filter: it decides what reaches potential-domains, never
        what a file is classified as. Rejecting too eagerly costs a suggestion,
        so the rules stay blunt and each one is answerable from the data.
        """
        if not key or len(key) < 2 or len(key) > 40:
            return False
        if key.upper() in cls._FIELD_NAMES:
            return False
        if cls._JSON_NOISE.search(key) or cls._PROMPT_ECHO.search(key):
            return False
        if cls._FILE_EXT.search(key):
            return False
        # At least one letter: "400", ". 0  |", and "-" are not domain names.
        return any(ch.isalpha() for ch in key)

    @staticmethod
    def _parse_confidence(value: Any) -> float | None:
        """Return a usable confidence in (0, 1], or None.

        The JSON schema declares ``minimum: 0, maximum: 1``, but Ollama only
        enforces the TYPE of a field under structured output, never a numeric
        range. In practice a noticeable share of answers lands outside [0, 1]
        (up to ``inf``) or is exactly 0. An out-of-range value sails straight
        through the confidence gate, which is the opposite of what a gate is
        for.

        Exactly 0 counts as unusable, not as certainty of the negative: the
        model picked this domain, so "0% sure it is this domain" is incoherent.
        It is what a required numeric field gets filled with when the model has
        no judgment to offer, indistinguishable from unset, so it is treated as
        unset.
        """
        try:
            confidence = float(value)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(confidence):
            return None
        if not 0 < confidence <= 1:
            return None
        return confidence

    def _compute_input_hash(self, user_message: str) -> str:
        """Cache key for "this exact question to this exact model".

        `structured_output` belongs in here even though it touches neither the
        prompt nor the model: it constrains the DECODER, so the same question
        can yield a different answer with it on.

        CLASSIFICATION_VERSION belongs in here for a structural reason. A bump
        means "whatever came out before is no longer valid", but not every bump
        changes the prompt, the model, or the format: one can change only how
        the ANSWER is interpreted. The hash would then stay identical, the
        cache would hit, and the old results would be written back under the
        new version number: rows that look reprocessed but are not. Putting the
        version in the key makes every bump invalidate the cache automatically,
        instead of someone having to remember it per bump.

        A backend other than Ollama is in here too: the same model name on
        another inference engine is another quantization and another decoder,
        and an answer cached from one must not pass for the other. Ollama adds
        nothing, so the keys of existing Ollama installs stay valid.

        For such a backend the model is the one the server reports serving
        (``OpenAIBackend.model_name``), not ``classifier.model``: llama-server
        ignores the name in the request, so only the served name changes when
        someone starts it on another model, and that must re-classify. A served
        id that is a path counts by its file name only (``model_label``), so
        moving the models folder keeps the key. A backend without the attribute
        (a test stub) falls back to ``classifier.model``.

        This does not change classification OUTPUT: the same question to the
        same model with the same decoder gives the same answer. It only changes
        when the LLM is asked again. The keyword pre-pass is unaffected.
        """
        cfg = self.settings.classifier
        structured = "structured" if getattr(cfg, "structured_output", False) else "free"
        backend = getattr(cfg, "backend", "ollama")
        if backend == "ollama":
            model, engine = cfg.model, ""
        else:
            model = getattr(self.backend, "model_name", None) or cfg.model
            engine = f"\nbackend={backend}"
        blob = (
            f"{self._system_prompt}\n{user_message}\n{model}"
            f"\nformat={structured}\nv{CLASSIFICATION_VERSION}{engine}"
        )
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _classify_locally(
        self, file_id: int, relpath: str, filename: str, full_text: str
    ) -> tuple[ClassificationResult | None, str, str]:
        """The keyword pre-pass and the cache: everything that needs no backend.

        Returns (result or None, user_message, input_hash); None when only the backend can
        answer.
        """
        cfg = self.settings.classifier
        excerpt = full_text[: cfg.excerpt_chars]

        if cfg.keyword_pre_pass:
            hit = self._keyword_match(relpath, filename, excerpt)
            if hit is not None:
                return (
                    ClassificationResult(
                        domain=hit[0],
                        confidence=0.9,
                        method="keyword",
                        rationale=f"keyword pre-pass ({hit[1]} matches)",
                    ),
                    "",
                    "",
                )

        user_message = build_user_message(relpath, filename, excerpt, self.catalog)
        input_hash = self._compute_input_hash(user_message)

        cached_hash, cached_domain, cached_conf = self.db.get_classification_cache(file_id)
        if cached_hash == input_hash and cached_domain:
            return (
                ClassificationResult(
                    # No `or 0.0`: that would turn a NULL from the database back
                    # into a hard 0, exactly the lie _parse_confidence removes.
                    domain=cached_domain,
                    confidence=cached_conf,
                    method="llm",
                    cached=True,
                    input_hash=input_hash,
                ),
                user_message,
                input_hash,
            )
        return None, user_message, input_hash

    def classify_without_backend(
        self, file_id: int, relpath: str, filename: str, full_text: str
    ) -> ClassificationResult | None:
        """Classify one file by the keyword pre-pass or the cache only; None otherwise.

        What the pipeline uses for the rest of a run once the backend turned out to be
        unreachable or to stay busy: a file the keywords settle still gets its domain, and that
        server is not asked again for every remaining file. Never raises, never calls the backend.
        """
        return self._classify_locally(file_id, relpath, filename, full_text)[0]

    def classify_file(
        self, file_id: int, relpath: str, filename: str, full_text: str
    ) -> ClassificationResult:
        """Classify one file. Never raises.

        A backend error gives the fallback domain with ``method="fallback"``: no
        classification took place, so the result carries no ``input_hash`` (it must never
        become a cache entry) and the pipeline does not store it as final. ``unreachable`` is
        set when the server could not be reached at all, ``busy`` when it was still busy after
        the waits of :meth:`_ask_backend`.
        """
        local, user_message, input_hash = self._classify_locally(
            file_id, relpath, filename, full_text
        )
        if local is not None:
            return local

        try:
            raw = self._ask_backend(user_message)
            if self.stop.is_set():  # the run ended meanwhile: nobody uses this answer
                return ClassificationResult(
                    domain=self.domains.fallback_domain, confidence=None, method="fallback"
                )
            result = self._postprocess(file_id, relpath, raw, input_hash)
        except Exception as e:
            # The message can quote model output, and model output can quote the document: it
            # goes to the debug log only, never into the rationale (stored with the result).
            logger.error("Classification failed for %s: %s", relpath, type(e).__name__)
            logger.debug("Classification failure for %s: %s", relpath, e)
            result = ClassificationResult(
                domain=self.domains.fallback_domain,
                confidence=0.0,
                method="fallback",
                rationale=f"error: {type(e).__name__}",
                input_hash=None,
                unreachable=is_unreachable(e),
                busy=is_busy(e),
            )
        return result

    def _ask_backend(self, user_message: str) -> dict[str, Any]:
        """The backend's answer; a busy server is asked at most ``MAX_BUSY_ATTEMPTS`` times.

        Between two attempts it waits as long as the server asks (:func:`busy_wait_s`), or until
        :attr:`stop` is set. Raises what the backend raised last.
        """
        attempt = 1
        while True:
            try:
                return self.backend.classify(self._system_prompt, user_message)
            except Exception as e:
                if not is_busy(e) or attempt >= MAX_BUSY_ATTEMPTS:
                    raise
                wait_s = busy_wait_s(e, attempt)
                logger.info(
                    "Classifier server busy (attempt %d of %d): trying again in %.0f s",
                    attempt,
                    MAX_BUSY_ATTEMPTS,
                    wait_s,
                )
                if self.stop.wait(wait_s):
                    raise
            attempt += 1

    def _postprocess(
        self, file_id: int, relpath: str, raw: dict[str, Any], input_hash: str
    ) -> ClassificationResult:
        domain = self._resolve_key(str(raw.get("domain", "")).strip().upper())
        confidence = self._parse_confidence(raw.get("confidence"))
        if confidence is None:
            self._record_resolve("confidence", "unusable")
        else:
            self._record_resolve("confidence", "usable")
        suggested = raw.get("suggested_new_domain")
        suggested = str(suggested).strip().upper() if suggested else None
        rationale = str(raw.get("rationale", ""))[:300]

        if suggested:
            resolved = self._resolve_key(suggested, field="suggested_new_domain")
            if resolved in self._known_keys:
                # The "new domain" is an existing (possibly mangled) key, not
                # a suggestion at all. Adopt it when the domain field itself
                # is unusable or the fallback, and keep it out of the backlog.
                if domain not in self._known_keys or domain == self.domains.fallback_domain:
                    domain = resolved
                suggested = None
            elif covered := self._covered.get(suggested.strip().lower()):
                # Not a new domain but a routing miss: the term is already a
                # keyword of `covered`. The pre-pass let the file through
                # because more than one domain matched, after which the model
                # proposed the term as "new". Adopt the domain when the field
                # itself was unusable, and keep it out of the backlog.
                if domain not in self._known_keys or domain == self.domains.fallback_domain:
                    domain = covered
                self._record_resolve("suggested_new_domain", "already-covered")
                suggested = None
            elif self._is_plausible_domain_key(suggested):
                self._log_potential_domain(file_id, relpath, suggested, confidence, rationale)
            else:
                self._record_resolve("suggested_new_domain", "implausible")
                suggested = None

        if domain not in self._known_keys:
            # The LLM invented a key outside the taxonomy: treat it as a suggestion.
            if self._is_plausible_domain_key(domain):
                self._log_potential_domain(file_id, relpath, domain, confidence, rationale)
            domain = self.domains.fallback_domain
            confidence = min(confidence, 0.3) if confidence is not None else None

        # Only gate on a confidence the model actually filled in. When it is
        # missing, the domain stands: with classifier.structured_output the
        # schema already guarantees a taxonomy key, so the failure this gate
        # protected against (an invented key silently becoming a real domain)
        # can no longer occur. Falling back on an unreadable number would throw
        # away valid classifications.
        if confidence is not None and confidence < self.settings.classifier.confidence_threshold:
            domain = self.domains.fallback_domain

        return ClassificationResult(
            domain=domain,
            confidence=confidence,
            method="llm",
            suggested_new_domain=suggested,
            rationale=rationale,
            input_hash=input_hash,
        )

    # --- Potential-domain logging -------------------------------------------------

    def _log_potential_domain(
        self, file_id: int, relpath: str, suggested: str, confidence: float | None, rationale: str
    ) -> None:
        if not self.settings.potential_domains.enabled:
            return
        self.db.add_potential_domain(file_id, suggested, confidence, rationale)
        log_path = Path(self.settings.potential_domains.log_file)
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            entry = {
                "ts": datetime.now(UTC).isoformat(),
                "file": relpath,
                "suggested_domain": suggested,
                "confidence": confidence,
                "rationale": rationale,
            }
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except OSError as e:
            logger.warning("Cannot write potential-domains log: %s", e)
        self._append_summary(relpath, suggested, confidence, rationale)
        logger.info("Potential new domain '%s' suggested for %s", suggested, relpath)

    def _append_summary(
        self, relpath: str, suggested: str, confidence: float | None, rationale: str
    ) -> None:
        """Add one CSV row per unique suggested domain (review file, dedup).

        Best-effort only: this is a human review file, so NOTHING here may ever
        alter a classification result. The CSV is re-read on every append (it
        holds at most a handful of rows) so dedup survives restarts, manual
        edits, and pipeline runs from another process (CLI vs. server).

        load_config() anchors a relative ``summary_file`` to the configuration
        file's directory, because the server and the CLI may run from different
        working directories.
        """
        summary_file = self.settings.potential_domains.summary_file
        if not summary_file:
            return
        path = Path(summary_file)
        try:
            with self._summary_lock:
                if suggested in self._load_summary_domains(path):
                    return
                path.parent.mkdir(parents=True, exist_ok=True)
                # Also (re)write the header when the file exists but is empty:
                # an operator who clears the review file leaves a 0-byte file
                # behind, and a headerless CSV silently breaks DictReader-based
                # dedup (the first data row gets consumed as the header).
                write_header = not path.exists() or path.stat().st_size == 0
                with open(path, "a", encoding="utf-8", newline="") as f:
                    writer = csv.writer(f)
                    if write_header:
                        writer.writerow(
                            ["domain", "first_seen_utc", "first_file", "confidence", "rationale"]
                        )
                    writer.writerow(
                        [
                            suggested,
                            datetime.now(UTC).isoformat(timespec="seconds"),
                            relpath,
                            "" if confidence is None else f"{confidence:.2f}",
                            rationale,
                        ]
                    )
        except Exception as e:
            logger.warning("Cannot write potential-domains summary: %s", e)

    @staticmethod
    def _load_summary_domains(path: Path) -> set[str]:
        """Domains already present in the summary CSV.

        Tolerates whatever a human or spreadsheet round-trip leaves behind (BOM
        via utf-8-sig, non-UTF-8 bytes via errors="replace"; domain keys are
        ASCII, so dedup still works). Any other problem degrades to an empty
        set (worst case: a duplicate row), never to an exception.
        """
        if not path.exists():
            return set()
        try:
            with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
                return {
                    row["domain"].strip().upper() for row in csv.DictReader(f) if row.get("domain")
                }
        except Exception as e:
            logger.warning("Cannot read potential-domains summary: %s", e)
            return set()
