"""
ChipAssist - RAG pipeline (Retrieve + Converse) with streaming, prompt
caching, model routing and a shared answer cache.

NOTE: Managed knowledge bases do NOT support RetrieveAndGenerate
("This operation is not supported for managed knowledge bases").
This module therefore does two steps that work on ALL KB types:
    1. bedrock-agent-runtime Retrieve  -> top-k chunks + citations
    2. bedrock-runtime Converse / ConverseStream (Claude) -> grounded answer

Features
  - Config from env vars / .env (region, KB ID, model IDs, top-k)
  - Retries with adaptive backoff for throttling
  - Multi-turn conversations (client-side memory, last 6 turns)
  - Prompt routing via prompts.py (EDA Q&A / code generation / LSF)
  - Streaming answers (ask_stream): first words appear as soon as the model
    produces them, instead of after the whole answer
  - Prompt caching: cache points after the static system prompt and after the
    conversation history, so follow-up turns reuse the cached prefix
  - Model routing by difficulty: short single-turn syntax lookups go to a fast
    model (Haiku); code, debugging, methodology and follow-ups go to Sonnet
  - Shared answer cache in DynamoDB (answer_cache.py) for repeated
    first-turn questions: instant reply, no Retrieve or model call
  - Optional metadata filter, Guardrails, structured citations
  - Latency and time-to-first-token measurement (success criterion: < 10 s)
  - retrieve_only() for Recall@5 evaluation

Usage
    from rag_pipeline import ChipAssistRAG
    rag = ChipAssistRAG()
    result = rag.ask("What is the SDC command to define a 500MHz clock?")

    stream = rag.ask_stream("How do I debug a PEND job?")
    for chunk in stream:          # text chunks as they arrive
        print(chunk, end="")
    result = stream.result        # RAGResult once the stream is done

CLI smoke test
    python rag_pipeline.py "How do I submit a job to the verif queue with 16 cores?"
"""

from __future__ import annotations

import logging
import os
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Iterator, Optional

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import bedrock_cache

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

logger = logging.getLogger("chipassist.rag")

# --------------------------------------------------------------------------
# Default system prompt. $search_results$ marks where the numbered retrieved
# chunks go. The text before it is static and cacheable; the search results
# are sent in the user's message so the cached prefix stays identical.
# --------------------------------------------------------------------------
DEFAULT_PROMPT_TEMPLATE = """You are ChipAssist, a senior EDA (Electronic Design Automation) engineer \
mentoring new engineers. You are an expert in Synopsys, Cadence, and Siemens tools, SDC/Tcl, \
Verilog/SystemVerilog, DRC/LVS, static timing analysis, and IBM Spectrum LSF.

Rules:
- Answer ONLY from the search results below. If they do not contain the answer, say \
"I couldn't find this in the ChipAssist knowledge base" and suggest where to look.
- Give exact command syntax in code blocks and explain each parameter/flag.
- Be concise and practical; a new engineer should be able to act on your answer immediately.
- Never invent tool commands, options, or rule names.
- Cite sources inline as [1], [2] matching the numbered search results.

Search results:
$search_results$
"""

PLACEHOLDER = "$search_results$"
RESULTS_NOTE = ("\n\nThe numbered search results for each question are given at the start of the "
                "user's latest message, under \"Search results:\". They are the only results to use.")
HISTORY_TURNS = 6


def _env_on(name: str, default: str = "on") -> bool:
    return os.getenv(name, default).lower() not in ("off", "false", "0", "no")


# --------------------------------------------------------------------------
# Data models
# --------------------------------------------------------------------------
@dataclass
class Source:
    uri: str
    snippet: str                      # short excerpt for the Sources list in the UI
    score: Optional[float] = None
    metadata: dict = field(default_factory=dict)
    text: str = ""                    # chunk text given to the model (capped by chunk_chars)

    @property
    def filename(self) -> str:
        return self.uri.rsplit("/", 1)[-1] if self.uri else "unknown"


@dataclass
class RAGResult:
    answer: str
    sources: list[Source]
    session_id: Optional[str]
    latency_s: float
    guardrail_action: Optional[str] = None
    mode: str = "eda"                   # eda | code | lsf | custom
    tier: str = "standard"              # fast | standard | cache
    model_id: Optional[str] = None
    from_answer_cache: bool = False
    ttft_s: Optional[float] = None      # time to first token (streaming)
    usage: dict = field(default_factory=dict)

    @property
    def within_sla(self) -> bool:
        """Success criterion 9.3: RAG answers in < 10 seconds."""
        return self.latency_s < 10.0


@dataclass
class RAGConfig:
    region: str = field(default_factory=lambda: os.getenv("AWS_REGION", "us-east-1"))
    kb_id: str = field(default_factory=lambda: os.getenv("CHIPASSIST_KB_ID", ""))
    model_arn: str = field(
        default_factory=lambda: os.getenv(
            "CHIPASSIST_MODEL_ARN",
            # Claude 3.5 Sonnet is end-of-life on Bedrock. Use the active
            # Claude Sonnet 4.6 US cross-region inference profile.
            "us.anthropic.claude-sonnet-4-6",
        )
    )
    # Fast model for short syntax lookups (model routing by difficulty).
    fast_model_arn: str = field(
        default_factory=lambda: os.getenv("CHIPASSIST_FAST_MODEL_ARN",
                                          "us.anthropic.claude-haiku-4-5-20251001-v1:0")
    )
    # Off by default: in live testing Haiku refused or missed answers that Sonnet
    # gave from the same retrieved chunks. Turn on only after evaluating quality.
    model_routing: bool = field(default_factory=lambda: _env_on("CHIPASSIST_MODEL_ROUTING", "off"))
    prompt_cache: bool = field(default_factory=lambda: _env_on("CHIPASSIST_PROMPT_CACHE"))
    answer_cache: bool = field(default_factory=lambda: _env_on("CHIPASSIST_ANSWER_CACHE"))
    top_k: int = field(default_factory=lambda: int(os.getenv("CHIPASSIST_TOP_K", "5")))
    # Characters of each retrieved chunk sent to the model. Managed KBs often return a
    # whole short document as one chunk; the old fixed 500-character cut hid most of it.
    chunk_chars: int = field(default_factory=lambda: int(os.getenv("CHIPASSIST_CHUNK_CHARS", "6000")))
    kb_type: str = field(default_factory=lambda: os.getenv("CHIPASSIST_KB_TYPE", "managed").lower())
    # 2048 cut off long code answers (guided demo scenarios 2 and 5); 4096 lets them finish.
    max_tokens: int = field(default_factory=lambda: int(os.getenv("CHIPASSIST_MAX_TOKENS", "4096")))
    temperature: float = 0.1  # low = factual, deterministic answers
    guardrail_id: Optional[str] = field(default_factory=lambda: os.getenv("CHIPASSIST_GUARDRAIL_ID"))
    guardrail_version: str = field(default_factory=lambda: os.getenv("CHIPASSIST_GUARDRAIL_VERSION", "DRAFT"))
    prompt_template: str = DEFAULT_PROMPT_TEMPLATE

    def validate(self) -> None:
        if not self.kb_id:
            raise ValueError("CHIPASSIST_KB_ID is not set (Bedrock Knowledge Base ID from Phase 2).")
        if PLACEHOLDER not in self.prompt_template:
            raise ValueError("Prompt template must contain the $search_results$ placeholder.")


class ChipAssistRAGError(RuntimeError):
    """Friendly error raised to the UI layer."""


@dataclass
class _Turn:
    """Everything prepared for one question, shared by ask() and ask_stream()."""
    question: str
    session_id: str
    history: list
    mode: str
    start: float
    tier: str = "standard"
    model_id: str = ""
    sources: list = field(default_factory=list)
    request: dict = field(default_factory=dict)
    cached: Optional[dict] = None


class StreamingAnswer:
    """Iterate to receive text chunks; .result holds the RAGResult afterwards."""

    def __init__(self, chunks: Iterator[str]):
        self._chunks = chunks
        self.result: Optional[RAGResult] = None

    def __iter__(self) -> Iterator[str]:
        yield from self._chunks


def split_template(template: str) -> tuple[str, str]:
    """Split a $search_results$ template into (static system prompt, results header).

    "...rules...\\n\\nSearch results:\\n$search_results$" ->
        ("...rules..." + note, "Search results:")
    """
    before, _, after = template.partition(PLACEHOLDER)
    lines = before.rstrip().splitlines()
    header = ""
    if lines and lines[-1].strip().lower().rstrip(":") in ("search results", "results", "context"):
        header = lines.pop().strip()
    static = "\n".join(lines).rstrip() + RESULTS_NOTE
    if after.strip():
        static += "\n\n" + after.strip()
    return static, header or "Search results:"


# --------------------------------------------------------------------------
# Pipeline
# --------------------------------------------------------------------------
class ChipAssistRAG:
    def __init__(self, config: Optional[RAGConfig] = None, answer_cache=None):
        self.config = config or RAGConfig()
        self.config.validate()
        boto_cfg = Config(
            region_name=self.config.region,
            retries={"max_attempts": 5, "mode": "adaptive"},
            read_timeout=60,
        )
        self.client = boto3.client("bedrock-agent-runtime", config=boto_cfg)
        self.llm = boto3.client("bedrock-runtime", config=boto_cfg)
        # Client-side conversation memory: session_id -> list of Converse messages
        self._sessions: dict[str, list[dict]] = {}
        if answer_cache is None and self.config.answer_cache:
            import answer_cache as _ac

            answer_cache = _ac.AnswerCache.from_env(self.config.region)
        self.answer_cache = answer_cache

    # ---- routing ---------------------------------------------------------
    def _custom_template(self) -> bool:
        return self.config.prompt_template != DEFAULT_PROMPT_TEMPLATE

    def _mode_for(self, question: str) -> str:
        if self._custom_template():
            return "custom"
        try:
            import prompts

            return prompts.mode_for(question)
        except ImportError:
            return "eda"

    def _template_for(self, question: str) -> str:
        """Pick the prompt: custom template if set, else route via prompts.py
        (LSF / code-generation / general EDA)."""
        if self._custom_template():
            return self.config.prompt_template
        try:
            import prompts

            return prompts.select_template_full(question)
        except ImportError:
            return self.config.prompt_template

    def _model_for(self, question: str, mode: str, has_history: bool) -> tuple[str, str]:
        """Return (tier, model_id). Routing off -> always the standard model."""
        if not self.config.model_routing or not self.config.fast_model_arn:
            return "standard", self.config.model_arn
        try:
            import prompts

            tier = prompts.select_model_tier(question, None if mode == "custom" else mode, has_history)
        except ImportError:
            tier = "standard"
        return (tier, self.config.fast_model_arn) if tier == "fast" else ("standard", self.config.model_arn)

    def _vector_config(self, metadata_filter: Optional[dict]) -> dict:
        """Managed KBs need managedSearchConfiguration; classic KBs need
        vectorSearchConfiguration. Choose via CHIPASSIST_KB_TYPE (managed|vector)."""
        cfg: dict[str, Any] = {"numberOfResults": self.config.top_k}
        if metadata_filter:
            cfg["filter"] = metadata_filter
        key = "vectorSearchConfiguration" if self.config.kb_type == "vector" else "managedSearchConfiguration"
        return {key: cfg}

    # ---- request building --------------------------------------------------
    def build_request(self, question: str, template: str, sources: list[Source],
                      history: list[dict], model_id: str) -> dict:
        """Converse request with cache points:
             system  = [static instructions, cachePoint]
             messages= [...history..., cachePoint on last history msg, user(results + question)]
        """
        static, header = split_template(template)
        context = "\n\n".join(
            f"[{i}] (source: {s.uri})\n{s.text or s.snippet}" for i, s in enumerate(sources, 1)
        ) or "(no results)"
        use_cache = self.config.prompt_cache and bedrock_cache.prompt_cache_enabled(model_id)

        system: list[dict] = [{"text": static}]
        if use_cache:
            system.append(dict(bedrock_cache.CACHE_POINT))
        messages = [{"role": m["role"], "content": list(m["content"])} for m in history]
        if use_cache and messages:
            messages[-1]["content"].append(dict(bedrock_cache.CACHE_POINT))
        messages.append({"role": "user", "content": [
            {"text": f"{header}\n{context}\n\nQuestion: {question}"}]})

        req: dict[str, Any] = {
            "modelId": model_id,
            "system": system,
            "messages": messages,
            "inferenceConfig": {
                "maxTokens": self.config.max_tokens,
                "temperature": self.config.temperature,
            },
        }
        if self.config.guardrail_id:
            req["guardrailConfig"] = {
                "guardrailIdentifier": self.config.guardrail_id,
                "guardrailVersion": self.config.guardrail_version,
            }
        return req

    def _prepare(self, question: str, session_id: Optional[str],
                 metadata_filter: Optional[dict]) -> _Turn:
        question = (question or "").strip()
        if not question:
            raise ChipAssistRAGError("Question is empty.")
        start = time.perf_counter()
        session_id = session_id or str(uuid.uuid4())
        history = self._sessions.setdefault(session_id, [])
        turn = _Turn(question=question, session_id=session_id, history=history,
                     mode=self._mode_for(question), start=start)

        # 0) Shared answer cache: first-turn questions only, no metadata filter
        if self.answer_cache and not history and not metadata_filter:
            hit = self.answer_cache.get(question, turn.mode, self.config.kb_id)
            if hit:
                turn.cached, turn.tier, turn.model_id = hit, "cache", hit.get("model_id") or ""
                return turn

        # 1) Retrieve chunks from the knowledge base
        turn.sources = self.retrieve_only(question, metadata_filter)
        # 2) Route to a model and build the Converse request
        turn.tier, turn.model_id = self._model_for(question, turn.mode, bool(history))
        turn.request = self.build_request(question, self._template_for(question),
                                          turn.sources, history, turn.model_id)
        return turn

    def _finish(self, turn: _Turn, answer: str, stop_reason: Optional[str],
                usage: dict, ttft: Optional[float]) -> RAGResult:
        latency = time.perf_counter() - turn.start
        # Keep the plain question (not the search results) in memory, last 6 turns
        turn.history.extend([{"role": "user", "content": [{"text": turn.question}]},
                             {"role": "assistant", "content": [{"text": answer}]}])
        del turn.history[:-2 * HISTORY_TURNS]

        result = RAGResult(
            answer=answer, sources=turn.sources, session_id=turn.session_id,
            latency_s=round(latency, 2), guardrail_action=stop_reason, mode=turn.mode,
            tier=turn.tier, model_id=turn.model_id, from_answer_cache=turn.cached is not None,
            ttft_s=round(ttft, 2) if ttft is not None else None, usage=usage,
        )
        is_first_turn = len(turn.history) <= 2
        if (self.answer_cache and turn.cached is None and is_first_turn
                and stop_reason in (None, "end_turn")):
            self.answer_cache.put(turn.question, turn.mode, self.config.kb_id, answer,
                                  [{"uri": s.uri, "snippet": s.snippet, "score": s.score}
                                   for s in turn.sources], turn.model_id)
        logger.info("RAG answered in %.2fs (%s, %s) with %d sources, usage=%s", result.latency_s,
                    result.tier, result.model_id, len(result.sources), usage)
        return result

    def _from_cache(self, turn: _Turn) -> RAGResult:
        hit = turn.cached or {}
        turn.sources = [Source(uri=s.get("uri", ""), snippet=s.get("snippet", ""), score=s.get("score"))
                        for s in hit.get("sources", [])]
        return self._finish(turn, hit.get("answer", ""), None, {}, 0.0)

    # ---- public API ------------------------------------------------------
    def ask(
        self,
        question: str,
        session_id: Optional[str] = None,
        metadata_filter: Optional[dict] = None,
    ) -> RAGResult:
        """Retrieve (KB) + generate (Converse) a grounded, cited answer.

        Pass the returned session_id back in to keep multi-turn context.
        metadata_filter example (requires KB metadata files):
            {"equals": {"key": "category", "value": "lsf"}}
        """
        turn = self._prepare(question, session_id, metadata_filter)
        if turn.cached is not None:
            return self._from_cache(turn)
        try:
            resp = bedrock_cache.converse_with_cache_fallback(self.llm, turn.request)
        except ClientError as exc:
            raise self._translate_error(exc, turn.session_id) from exc
        answer = "".join(
            b.get("text", "") for b in resp.get("output", {}).get("message", {}).get("content", [])
        )
        return self._finish(turn, answer, resp.get("stopReason"),
                            bedrock_cache.usage_summary(resp.get("usage")), None)

    def ask_stream(
        self,
        question: str,
        session_id: Optional[str] = None,
        metadata_filter: Optional[dict] = None,
    ) -> StreamingAnswer:
        """Like ask(), but yields text chunks as the model writes them.

        Retrieval runs on the first iteration. After the loop ends,
        `.result` is the full RAGResult (with ttft_s = time to first token).
        """
        holder: dict[str, StreamingAnswer] = {}

        def chunks() -> Iterator[str]:
            turn = self._prepare(question, session_id, metadata_filter)
            if turn.cached is not None:
                result = self._from_cache(turn)
                holder["s"].result = result
                yield result.answer
                return
            try:
                resp = bedrock_cache.converse_with_cache_fallback(self.llm, turn.request, stream=True)
                parts: list[str] = []
                ttft: Optional[float] = None
                stop_reason, usage = None, {}
                for event in resp["stream"]:
                    if "contentBlockDelta" in event:
                        text = event["contentBlockDelta"].get("delta", {}).get("text", "")
                        if text:
                            if ttft is None:
                                ttft = time.perf_counter() - turn.start
                            parts.append(text)
                            yield text
                    elif "messageStop" in event:
                        stop_reason = event["messageStop"].get("stopReason")
                    elif "metadata" in event:
                        usage = bedrock_cache.usage_summary(event["metadata"].get("usage"))
            except ClientError as exc:
                raise self._translate_error(exc, turn.session_id) from exc
            holder["s"].result = self._finish(turn, "".join(parts), stop_reason, usage, ttft)

        stream = StreamingAnswer(chunks())
        holder["s"] = stream
        return stream

    def retrieve_only(self, query: str, metadata_filter: Optional[dict] = None) -> list[Source]:
        """Retrieval without generation - use for Recall@5 evaluation (Phase 4)."""
        try:
            resp = self.client.retrieve(
                knowledgeBaseId=self.config.kb_id,
                retrievalQuery={"text": query},
                retrievalConfiguration=self._vector_config(metadata_filter),
            )
        except ClientError as exc:
            raise self._translate_error(exc, None) from exc
        return [self._to_source(r) for r in resp.get("retrievalResults", [])]

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def _uri_of(ref: dict) -> str:
        loc = ref.get("location", {})
        return (
            loc.get("s3Location", {}).get("uri")
            or loc.get("webLocation", {}).get("url")
            or loc.get("confluenceLocation", {}).get("url")
            or ""
        )

    def _to_source(self, ref: dict) -> Source:
        full = ref.get("content", {}).get("text", "") or ""
        return Source(
            uri=self._uri_of(ref),
            snippet=full[:500],
            score=ref.get("score"),
            metadata=ref.get("metadata", {}),
            text=full[: self.config.chunk_chars] if self.config.chunk_chars > 0 else full,
        )

    def _parse_citations(self, citations: list[dict]) -> list[Source]:
        seen: dict[str, Source] = {}
        for c in citations:
            for ref in c.get("retrievedReferences", []):
                src = self._to_source(ref)
                key = src.uri or src.snippet[:80]
                if key not in seen:
                    seen[key] = src
        return list(seen.values())

    @staticmethod
    def _translate_error(exc: ClientError, session_id: Optional[str]) -> ChipAssistRAGError:
        code = exc.response.get("Error", {}).get("Code", "Unknown")
        msg = exc.response.get("Error", {}).get("Message", str(exc))
        hints = {
            "AccessDeniedException": "Check IAM permissions (bedrock:Retrieve, bedrock:InvokeModel, "
            "bedrock:InvokeModelWithResponseStream for streaming) and that model access is enabled "
            "for both the standard and fast models.",
            "ResourceNotFoundException": "Knowledge Base ID or model ID not found in this region.",
            "ThrottlingException": "Bedrock is throttling requests - retry shortly or request a quota increase.",
            "ValidationException": "Request rejected - check prompt template or model ID, "
            + ("or start a new chat." if session_id else "or request parameters."),
        }
        return ChipAssistRAGError(f"{code}: {msg}\nHint: {hints.get(code, 'See CloudWatch logs.')}")


# --------------------------------------------------------------------------
# CLI smoke test (streams the answer)
# --------------------------------------------------------------------------
if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    q = " ".join(sys.argv[1:]) or "What is the SDC command to define a 500MHz clock with 50% duty cycle?"
    try:
        rag = ChipAssistRAG()
        print(f"\nQ: {q}\n\nA: ", end="", flush=True)
        s = rag.ask_stream(q)
        for chunk in s:
            print(chunk, end="", flush=True)
        r = s.result
    except (ValueError, ChipAssistRAGError) as e:
        print(f"ERROR: {e}")
        sys.exit(1)
    print(f"\n\nLatency: {r.latency_s}s ({'OK' if r.within_sla else 'OVER 10s SLA'}), "
          f"first token {r.ttft_s}s, tier={r.tier}, model={r.model_id}, cache hit={r.from_answer_cache}")
    print(f"Usage: {r.usage}")
    print(f"Sources ({len(r.sources)}):")
    for s in r.sources:
        print(f"  - {s.uri}  score={s.score}")
