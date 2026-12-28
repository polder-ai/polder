"""Run one calculation over a project's documents and stream its events.

The steps, all within ``projects.calculation.time_limit_s`` from the start:

1. turn the question into a request (:func:`model.parse_request`; the question only, checked
   against the number of documents for a question about some of the periods). When it selects
   some periods (#353), say per document whether it is in them, by the period key the gateway
   read from its name (:func:`periods.select`): a document outside them is ``not_selected``, one
   whose period cannot be told ``period_unknown``, and neither is read. A selection that leaves
   no document is refused (``period_no_match``); one that counts more periods than there are
   documents is ``period_unsupported``;
2. read each selected document, one at a time, with a ``progress`` event after each (no model):

   - only a ``ready`` document counts: one still in work is ``not_ready``, a failed one
     ``unreadable``;
   - an ``.xlsx`` is read from its stored file in a parse process (:mod:`.xlsx`), with the
     cells' columns and number formats;
   - a ``pdf``, ``docx``, ``txt`` or ``md`` is read from its extracted text (:mod:`.rows`);
   - any other type is ``unsupported_type`` in this version;

3. compute (:func:`compute.compute`; without a measure, documents with several values make
   ``measure_missing``);
4. explain (:func:`model.explain`; the figures only, with placeholders for documents).

Reading runs in one worker thread per calculation, which also owns the parse process (the
parse processes are used from one thread only). Between documents the run checks whether the
client went away and stops reading when it did.

When the agent's stop signal arrives, the server sets the service's ``stop_event``
(``cli/run_server.py``), and :meth:`CalculationService.stop` sets it again in the shutdown: a
read in progress ends its parse process at once (``processor/isolation.py``), a calculation
still streaming ends with an ``error`` event of code ``stopped``, and the shutdown waits (at
most ``STOP_WAIT_S``) until every calculation's parse process has ended. A parse process ended
by a ``SIGTERM`` to the server's process group ends its calculation the same way, since the
same stop sets the event.

At most ``max_concurrent`` calculations run at a time per agent: :meth:`reserve` takes a slot
before the response starts (none free: the route answers 429), and the slot is given back when
the response ends, however it ends.

Logs carry the project id, counts, operation names and codes; never the question, the item, a
value, or document text.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from decimal import Decimal
from functools import partial
from typing import Any, Final

import httpx

from polder_agent_filesystem.config import (
    PROJECT_MAX_FILE_SIZE_MB_CEILING,
    ParserExtensionConfig,
    Settings,
)
from polder_agent_filesystem.processor.isolation import (
    ParseLimits,
    ParseProcessError,
    ParseProcesses,
    ParseStopped,
    Stopped,
)
from polder_agent_filesystem.projects import PENDING_STATUSES, STATUS_READY
from polder_agent_filesystem.projects.calculation.compute import (
    Outcome,
    Row,
    common_decimals,
    compute,
)
from polder_agent_filesystem.projects.calculation.model import (
    REFUSAL_PERIOD_UNSUPPORTED,
    CalculationRequest,
    ModelUnavailable,
    explain,
    model_url,
    parse_request,
)
from polder_agent_filesystem.projects.calculation.numbers import display, exact
from polder_agent_filesystem.projects.calculation.periods import IN, OUT, PeriodKey, select
from polder_agent_filesystem.projects.calculation.rows import UNREADABLE, USED, RowMatcher
from polder_agent_filesystem.projects.calculation.xlsx import (
    TRUNCATED,
    XlsxOutcome,
    XlsxTask,
    read_xlsx_value,
)
from polder_agent_filesystem.projects.store import (
    InvalidIdError,
    ProjectPaths,
    exceeds_upload_cap,
    open_project_db,
)

logger = logging.getLogger("filesystem.projects.calculation")

#: Row statuses the service adds to the matcher's and compute's.
NOT_READY: Final = "not_ready"
UNSUPPORTED_TYPE: Final = "unsupported_type"
#: A selection of periods (#353): the document is outside it, or its period cannot be told.
NOT_SELECTED: Final = "not_selected"
PERIOD_UNKNOWN: Final = "period_unknown"

#: Types read from their extracted text; ``xlsx`` is read from its file.
TEXT_EXTENSIONS: Final = frozenset({"pdf", "docx", "txt", "md"})
XLSX: Final = "xlsx"

REFUSAL_TOO_MANY_DOCUMENTS: Final = "too_many_documents"
#: The question selects periods, and no document is in them (as far as their keys tell).
REFUSAL_PERIOD_NO_MATCH: Final = "period_no_match"
ERROR_TIME_LIMIT: Final = "time_limit"
ERROR_MODEL_UNAVAILABLE: Final = "model_unavailable"
ERROR_INTERNAL: Final = "internal"
#: The agent is shutting down (or the parse process was stopped from outside).
ERROR_STOPPED: Final = "stopped"

#: Seconds an agent shutdown waits for the calculations' parse processes to end.
STOP_WAIT_S = 10.0

#: Details of the answers before the stream: every slot taken (429), calculations off (409).
BUSY_DETAIL: Final = "calculation_busy"
UNAVAILABLE_DETAIL: Final = "calculation_unavailable"

Event = dict[str, Any]
Disconnected = Callable[[], Awaitable[bool]]


class _TimeLimit(Exception):
    """The calculation ran out of ``time_limit_s``."""


class _Stopped(Exception):
    """The service was stopped, or a parse process was stopped from outside."""


class Slot:
    """One reserved calculation slot; :meth:`release` gives it back (only the first call counts)."""

    def __init__(self, owner: CalculationService) -> None:
        self._owner = owner
        self._held = True

    def release(self) -> None:
        if self._held:
            self._held = False
            self._owner._running -= 1


class _Reader:
    """Reads documents' rows; every method runs in the calculation's one worker thread."""

    def __init__(
        self,
        service: CalculationService,
        paths: ProjectPaths,
        request: CalculationRequest,
    ) -> None:
        self._service = service
        self._paths = paths
        self._request = request
        config = service.config
        self._matcher = RowMatcher(
            request.item, request.measure, max_matches=config.max_matches_per_document
        )
        self._runner: ParseProcesses[XlsxTask, XlsxOutcome] | None = None

    def _xlsx_runner(self) -> ParseProcesses[XlsxTask, XlsxOutcome]:
        if self._runner is None:
            settings = self._service.settings
            base = settings.parsers.extensions.get(XLSX) or ParserExtensionConfig()
            # The ceiling scales the guard on the unpacked size only; _xlsx holds the stored
            # file to its own upload's cap (#403).
            cfg = replace(
                base,
                enabled=True,
                method="native",
                include_globs=[],
                max_bytes_mb=PROJECT_MAX_FILE_SIZE_MB_CEILING,
            )
            limits = ParseLimits(
                timeout_s=min(settings.parsers.file_timeout_s, self._service.config.time_limit_s),
                memory_mb=settings.parsers.file_memory_limit_mb,
                log_level=settings.logging.level,
            )
            worker = partial(
                read_xlsx_value,
                cfg=cfg,
                max_file_size_mb=PROJECT_MAX_FILE_SIZE_MB_CEILING,
                max_columns=self._service.config.max_columns_per_sheet,
            )
            self._runner = ParseProcesses(worker, limits, stop=self._service.stop_event)
        return self._runner

    def close(self) -> None:
        if self._runner is not None:
            self._runner.close()
            self._runner = None

    def _xlsx(self, document_id: str, document: Mapping[str, Any]) -> Row:
        try:
            path = self._paths.file_path(document_id, XLSX)
            if not path.is_file() or exceeds_upload_cap(path, document):
                return Row(document_id, UNREADABLE)
        except (InvalidIdError, OSError):
            return Row(document_id, UNREADABLE)
        request = self._request
        task: XlsxTask = (
            str(path),
            request.item,
            request.measure,
            self._service.config.max_matches_per_document,
        )
        try:
            outcome = self._xlsx_runner().run(task)
        except ParseStopped:
            raise _Stopped from None
        except ParseProcessError:
            logger.warning("Project %s: no parse process for a calculation", self._paths.project_id)
            return Row(document_id, UNREADABLE)
        if isinstance(outcome, Stopped):
            logger.info(
                "Project %s: document %s: calculation read stopped (%s)",
                self._paths.project_id,
                document_id,
                outcome.kind,
            )
            return Row(document_id, UNREADABLE)
        status, value, currency, unit, excerpt, unit_kind = outcome
        if status != USED or value is None:
            return Row(document_id, status)
        return Row(document_id, USED, Decimal(value), currency, unit, excerpt, unit_kind)

    def read(self, document_id: str) -> Row:
        """One document's row: its status, and the value found in it."""
        cap = self._service.config.max_text_chars_per_document
        try:
            with open_project_db(self._paths.db_path, create=False) as db:
                document = db.get_document(document_id)
                extension = str(document["extension"]) if document else ""
                # One character more than read: a longer text is not read in part.
                text = (
                    db.full_text(document_id, cap + 1)
                    if document
                    and document["status"] == STATUS_READY
                    and extension in TEXT_EXTENSIONS
                    else ""
                )
        except sqlite3.Error:
            return Row(document_id, UNREADABLE)
        if document is None:
            return Row(document_id, UNREADABLE)
        if document["status"] in PENDING_STATUSES:
            return Row(document_id, NOT_READY)
        if document["status"] != STATUS_READY:
            return Row(document_id, UNREADABLE)
        if extension == XLSX:
            return self._xlsx(document_id, document)
        if extension not in TEXT_EXTENSIONS:
            return Row(document_id, UNSUPPORTED_TYPE)
        if not text.strip():
            return Row(document_id, UNREADABLE)
        if len(text) > cap:
            return Row(document_id, TRUNCATED)
        found = self._matcher.extract_text(text)
        return Row(
            document_id,
            found.status,
            found.value,
            found.currency,
            found.unit,
            found.excerpt,
            found.unit_kind,
        )


def _close(reader: _Reader, closed: Future[None]) -> None:
    """End ``reader``'s parse process, then mark ``closed`` (in the calculation's thread)."""
    try:
        reader.close()
    finally:
        closed.set_result(None)


def result_event(
    *,
    request: CalculationRequest | None,
    outcome: Outcome | None,
    total: int,
    refusal: str | None,
    explanation: str | None,
    language: str,
    display_decimals: int,
    selected: int | None = None,
) -> Event:
    """The ``result`` event (see the route's contract).

    ``selected``: how many documents a selection of periods kept (#353); None without one.
    """
    rows = outcome.rows if outcome is not None else []
    decimals = (
        outcome.decimals
        if outcome is not None and outcome.decimals
        else common_decimals([r.value for r in rows if r.value is not None], display_decimals)
    )
    return {
        "type": "result",
        "request": request.to_json() if request is not None else None,
        "rows": [
            {
                "documentId": row.document_id,
                "status": row.status,
                "value": exact(row.value) if row.value is not None else None,
                "display": display(row.value, decimals, language)
                if row.value is not None
                else None,
                "unit": row.unit,
                "unitKind": row.unit_kind,
                "currency": row.currency,
                "excerpt": row.excerpt if row.status == USED else None,
            }
            for row in rows
        ],
        "results": [
            {
                "operation": figure.operation,
                "value": exact(figure.value),
                "display": figure.display,
                "documentIds": list(figure.document_ids),
                "fromDocumentId": figure.from_document_id,
                "toDocumentId": figure.to_document_id,
                "percent": exact(figure.percent) if figure.percent is not None else None,
                "percentDisplay": figure.percent_display,
            }
            for figure in (outcome.results if outcome is not None else [])
        ],
        "currency": outcome.currency if outcome is not None else None,
        "unit": outcome.unit if outcome is not None else None,
        "unitKind": outcome.unit_kind if outcome is not None else None,
        "notes": list(outcome.notes) if outcome is not None else [],
        "documentsUsed": outcome.used if outcome is not None and refusal is None else 0,
        "documentsTotal": total,
        "documentsSelected": selected,
        "explanation": explanation,
        "refusal": refusal,
    }


class CalculationService:
    """Calculations of one agent: the configuration, the slots, and the run itself."""

    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self.config = settings.projects.calculation
        self._client = client  # tests inject one; None builds a client per model call
        self._running = 0
        #: Set by stop(); the parse processes of every calculation look at it.
        self.stop_event = threading.Event()
        # One per running calculation, done once its parse process has ended. Worker threads
        # remove theirs, so every access holds the lock.
        self._closing: set[Future[None]] = set()
        self._closing_lock = threading.Lock()

    @property
    def available(self) -> bool:
        """True when calculations are on and the model URL is a loopback http(s) URL."""
        return self.config.enabled and model_url(self.settings.research) is not None

    async def stop(self, timeout_s: float = STOP_WAIT_S) -> bool:
        """Stop every calculation and wait until their parse processes have ended.

        False when one did not end within ``timeout_s``.
        """
        self.stop_event.set()
        with self._closing_lock:
            pending = tuple(self._closing)
        closing = [asyncio.wrap_future(future) for future in pending]
        if not closing:
            return True
        _done, still = await asyncio.wait(closing, timeout=timeout_s)
        if still:
            logger.warning(
                "%d calculation(s) did not end their parse process within %.0f s",
                len(still),
                timeout_s,
            )
        return not still

    def _forget(self, closed: Future[None]) -> None:
        """Done callback of a calculation's ``closed`` future (in its worker thread)."""
        with self._closing_lock:
            self._closing.discard(closed)

    def reserve(self) -> Slot | None:
        """Take a slot; None when ``max_concurrent`` calculations already run."""
        if self._running >= self.config.max_concurrent:
            return None
        self._running += 1
        return Slot(self)

    def too_many(self, document_ids: Sequence[str]) -> Event | None:
        """The immediate refusal for more than ``max_documents`` documents; None otherwise."""
        if len(document_ids) <= self.config.max_documents:
            return None
        return result_event(
            request=None,
            outcome=None,
            total=len(document_ids),
            refusal=REFUSAL_TOO_MANY_DOCUMENTS,
            explanation=None,
            language="en",
            display_decimals=self.config.display_decimals,
        )

    async def run(
        self,
        paths: ProjectPaths,
        question: str,
        language: str,
        document_ids: Sequence[str],
        is_disconnected: Disconnected,
        *,
        ordered: bool = False,
        periods: Sequence[PeriodKey | None] | None = None,
    ) -> AsyncIterator[Event]:
        """The events of one calculation (see the module docstring).

        ``ordered`` says the documents come in the order of their periods, so ``change`` can
        go from the first to the last. ``periods``: per document, the period or date the
        gateway read from its name, or None (all None when not given).
        """
        started = time.monotonic()
        deadline = started + self.config.time_limit_s
        project_id = paths.project_id
        total = len(document_ids)

        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise _TimeLimit
            return left

        executor: ThreadPoolExecutor | None = None
        reader: _Reader | None = None
        closed: Future[None] | None = None  # done once the reader's parse process has ended
        try:
            try:
                async with asyncio.timeout(remaining()):
                    parsed = await parse_request(
                        question,
                        self.settings.research,
                        self.config,
                        documents=total,
                        client=self._client,
                    )
            except TimeoutError:
                raise _TimeLimit from None
            except ModelUnavailable as exc:
                logger.warning("Project %s: calculation: model unavailable (%s)", project_id, exc)
                yield {"type": "error", "code": ERROR_MODEL_UNAVAILABLE}
                return
            if isinstance(parsed, str):
                logger.info("Project %s: calculation refused: %s", project_id, parsed)
                yield result_event(
                    request=None,
                    outcome=None,
                    total=total,
                    refusal=parsed,
                    explanation=None,
                    language=language,
                    display_decimals=self.config.display_decimals,
                )
                return
            request = parsed
            # Which documents the question's periods select (#353); every one without.
            preset: dict[str, Row] = {}
            selected: int | None = None
            if request.selection is not None:
                keys = list(periods) if periods is not None else [None] * total
                statuses = select(request.selection, keys, ordered=ordered)
                if statuses is None:
                    logger.info("Project %s: calculation refused: period_unsupported", project_id)
                    yield result_event(
                        request=None,
                        outcome=None,
                        total=total,
                        refusal=REFUSAL_PERIOD_UNSUPPORTED,
                        explanation=None,
                        language=language,
                        display_decimals=self.config.display_decimals,
                    )
                    return
                for document_id, status in zip(document_ids, statuses, strict=True):
                    if status != IN:
                        status = NOT_SELECTED if status == OUT else PERIOD_UNKNOWN
                        preset[document_id] = Row(document_id, status)
                selected = total - len(preset)
                if selected == 0:
                    logger.info(
                        "Project %s: calculation refused: period_no_match (%d unknown)",
                        project_id,
                        sum(1 for row in preset.values() if row.status == PERIOD_UNKNOWN),
                    )
                    yield result_event(
                        request=request,
                        outcome=Outcome([preset[d] for d in document_ids]),
                        total=total,
                        refusal=REFUSAL_PERIOD_NO_MATCH,
                        explanation=None,
                        language=language,
                        display_decimals=self.config.display_decimals,
                        selected=0,
                    )
                    return
            to_read = [d for d in document_ids if d not in preset]
            logger.info(
                "Project %s: calculation of %s over %d of %d document(s)",
                project_id,
                ", ".join(request.operations),
                len(to_read),
                total,
            )
            yield {"type": "request", "request": request.to_json()}

            loop = asyncio.get_running_loop()
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="polder-calculation")
            reader = _Reader(self, paths, request)
            closed = Future()
            with self._closing_lock:
                self._closing.add(closed)
            closed.add_done_callback(self._forget)
            read: dict[str, Row] = {}
            reading = len(to_read)
            for done, document_id in enumerate(to_read, start=1):
                if self.stop_event.is_set():
                    raise _Stopped
                if await is_disconnected():
                    logger.info(
                        "Project %s: calculation stopped: client gone after %d of %d document(s)",
                        project_id,
                        done - 1,
                        reading,
                    )
                    return
                try:
                    async with asyncio.timeout(remaining()):
                        row = await loop.run_in_executor(executor, reader.read, document_id)
                except TimeoutError:
                    raise _TimeLimit from None
                read[document_id] = row
                yield {"type": "progress", "done": done, "total": reading}
            remaining()
            rows = [preset.get(d) or read[d] for d in document_ids]
            # The documents the figures stand for: the selected ones, and those whose period
            # could not be told (they may belong to it, so the result is incomplete without).
            considered = sum(1 for row in rows if row.status != NOT_SELECTED)

            outcome = compute(
                rows,
                request.operations,
                ordered=ordered,
                display_decimals=self.config.display_decimals,
                percent_decimals=self.config.percent_decimals,
                language=language,
                measure_named=request.measure is not None,
            )
            explanation: str | None = None
            if outcome.refusal is None:
                try:
                    async with asyncio.timeout(remaining()):
                        explanation = await explain(
                            request,
                            outcome,
                            considered,
                            language,
                            self.settings.research,
                            self.config,
                            client=self._client,
                        )
                except (TimeoutError, _TimeLimit):
                    explanation = None
            counts: dict[str, int] = {}
            for row in outcome.rows:
                counts[row.status] = counts.get(row.status, 0) + 1
            logger.info(
                "Project %s: calculation done in %.1f s: %d of %d document(s) used, rows %s, "
                "refusal %s, explanation %s",
                project_id,
                time.monotonic() - started,
                outcome.used if outcome.refusal is None else 0,
                total,
                counts,
                outcome.refusal,
                "model" if explanation is not None else "none",
            )
            yield result_event(
                request=request,
                outcome=outcome,
                total=total,
                refusal=outcome.refusal,
                explanation=explanation,
                language=language,
                display_decimals=self.config.display_decimals,
                selected=selected,
            )
        except _TimeLimit:
            logger.warning(
                "Project %s: calculation over its time limit (%.0f s)",
                project_id,
                self.config.time_limit_s,
            )
            yield {"type": "error", "code": ERROR_TIME_LIMIT}
        except _Stopped:
            logger.info("Project %s: calculation stopped: the agent is stopping", project_id)
            yield {"type": "error", "code": ERROR_STOPPED}
        except Exception as exc:
            logger.error("Project %s: calculation failed (%s)", project_id, type(exc).__name__)
            yield {"type": "error", "code": ERROR_INTERNAL}
        finally:
            if executor is not None:
                if reader is not None and closed is not None:
                    # In the worker thread, after a read still running (its parse process
                    # has its own time limit, and stop() ends it); the thread ends after that.
                    executor.submit(_close, reader, closed)
                executor.shutdown(wait=False)
