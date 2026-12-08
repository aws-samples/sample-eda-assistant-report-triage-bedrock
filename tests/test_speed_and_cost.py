"""
Offline tests for streaming, prompt caching, model routing, the answer cache
and batch triage. No AWS calls: Bedrock and DynamoDB are replaced by fakes,
and request shapes are validated against the installed botocore service models.

Run:  python -m unittest discover -s tests -v
"""

import io
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("CHIPASSIST_KB_ID", "KBTEST1234")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "testing")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "testing")

import botocore.session  # noqa: E402
from botocore.exceptions import ParamValidationError  # noqa: E402
from botocore.validate import validate_parameters  # noqa: E402

import answer_cache  # noqa: E402
import batch_triage  # noqa: E402
import bedrock_cache  # noqa: E402
import classifier  # noqa: E402
import prompts  # noqa: E402
import rag_pipeline  # noqa: E402

_SESSION = botocore.session.get_session()
RUNTIME = _SESSION.get_service_model("bedrock-runtime")
BEDROCK = _SESSION.get_service_model("bedrock")


def validate(model, op, params):
    validate_parameters(params, model.operation_model(op).input_shape)


# --------------------------------------------------------------------------- fakes
class FakeTable:
    def __init__(self):
        self.items, self.updates = {}, 0

    def get_item(self, Key):
        item = self.items.get(Key["pk"])
        return {"Item": item} if item else {}

    def put_item(self, Item):
        self.items[Item["pk"]] = dict(Item)

    def update_item(self, **_):
        self.updates += 1


class FakeKB:
    def __init__(self):
        self.calls = 0

    def retrieve(self, **kwargs):
        self.calls += 1
        return {"retrievalResults": [
            {"content": {"text": "create_clock -period 2.0 -name clk [get_ports clk]"},
             "location": {"s3Location": {"uri": "s3://amzn-s3-demo-bucket/eda-manuals/sdc.txt"}}, "score": 0.81}]}


class FakeLLM:
    def __init__(self, answer="Use `create_clock -period 2.0` [1]."):
        self.answer, self.requests, self.stream_requests = answer, [], []

    def converse(self, **req):
        validate(RUNTIME, "Converse", req)
        self.requests.append(req)
        return {"output": {"message": {"content": [{"text": self.answer}]}}, "stopReason": "end_turn",
                "usage": {"inputTokens": 900, "outputTokens": 40, "cacheReadInputTokens": 0,
                          "cacheWriteInputTokens": 0}}

    def converse_stream(self, **req):
        validate(RUNTIME, "ConverseStream", req)
        self.stream_requests.append(req)
        words = self.answer.split(" ")
        events = [{"messageStart": {"role": "assistant"}}]
        events += [{"contentBlockDelta": {"delta": {"text": w + (" " if i < len(words) - 1 else "")}}}
                   for i, w in enumerate(words)]
        events += [{"messageStop": {"stopReason": "end_turn"}},
                   {"metadata": {"usage": {"inputTokens": 1200, "outputTokens": 30,
                                           "cacheReadInputTokens": 1100}}}]
        return {"stream": iter(events)}


def make_rag(**cfg):
    cache = answer_cache.AnswerCache(table=FakeTable(), ttl_days=1, version="t")
    cfg.setdefault("model_routing", True)  # routing is off by default; tests exercise it explicitly
    rag = rag_pipeline.ChipAssistRAG(rag_pipeline.RAGConfig(**cfg), answer_cache=cache)
    rag.client, rag.llm = FakeKB(), FakeLLM()
    return rag


# --------------------------------------------------------------------------- routing
class ModelRoutingTests(unittest.TestCase):
    def tier(self, q, history=False):
        return prompts.select_model_tier(q, has_history=history)

    def test_short_syntax_lookups_go_fast(self):
        for q in ["What is the SDC command for a 500MHz clock?",
                  "Which bsub option sets the memory limit?",
                  "What is the minimum met1 spacing in SKY130?",
                  "How do I define a generated clock in SDC?"]:
            self.assertEqual(self.tier(q), "fast", q)

    def test_code_debug_methodology_and_followups_stay_on_sonnet(self):
        for q in ["Write a 4-bit synchronous counter in SystemVerilog",
                  "My LSF job is stuck in PEND - how do I find out why?",
                  "How do I fix a Metal1 spacing violation?",
                  "Explain the ICC2 timing closure flow",
                  "Tell me about OpenROAD",
                  "What is the difference between setup and hold?"]:
            self.assertEqual(self.tier(q), "standard", q)
        self.assertEqual(self.tier("What is the SDC command for a clock?", history=True), "standard")

    def test_max_tokens_default_and_override(self):
        os.environ.pop("CHIPASSIST_MAX_TOKENS", None)
        self.assertEqual(rag_pipeline.RAGConfig().max_tokens, 4096)
        os.environ["CHIPASSIST_MAX_TOKENS"] = "3000"
        try:
            self.assertEqual(rag_pipeline.RAGConfig().max_tokens, 3000)
            req = make_rag().build_request("q", prompts.EDA_SYSTEM_PROMPT, [], [], "SONNET")
            self.assertEqual(req["inferenceConfig"]["maxTokens"], 3000)
        finally:
            os.environ.pop("CHIPASSIST_MAX_TOKENS", None)

    def test_routing_is_off_by_default(self):
        os.environ.pop("CHIPASSIST_MODEL_ROUTING", None)
        self.assertFalse(rag_pipeline.RAGConfig().model_routing)

    def test_routing_picks_configured_models(self):
        rag = make_rag(model_arn="SONNET", fast_model_arn="HAIKU")
        self.assertEqual(rag._model_for("What is the bsub flag for queue?", "lsf", False), ("fast", "HAIKU"))
        rag.config.model_routing = False
        self.assertEqual(rag._model_for("What is the bsub flag for queue?", "lsf", False),
                         ("standard", "SONNET"))


# --------------------------------------------------------------------------- answer cache
class AnswerCacheTests(unittest.TestCase):
    def test_normalization_merges_trivial_variations(self):
        n = answer_cache.normalize_question
        self.assertEqual(n("What is the SDC command for a 500 MHz clock?"),
                         n("what is sdc command for 500mhz clock"))
        self.assertEqual(n("  Please, what's the  bsub flag for memory?? "), n("what's the bsub flag for memory"))

    def test_normalization_keeps_meaningful_differences(self):
        n = answer_cache.normalize_question
        self.assertNotEqual(n("500 MHz clock"), n("250 MHz clock"))
        self.assertNotEqual(n("met1 spacing 0.14um"), n("met1 spacing 0.17um"))
        self.assertIn("0.065um", n("Metal1 spacing < 0.065 um?"))

    def test_not_found_answers_are_not_cached(self):
        c = answer_cache.AnswerCache(table=FakeTable(), ttl_days=1, version="t")
        self.assertFalse(c.put("q", "eda", "kb", "I couldn't find this in the ChipAssist knowledge base.", [], "m"))
        self.assertTrue(c.put("q", "eda", "kb", "Use create_clock [1].", [], "m"))
        self.assertIsNotNone(c.get("Q?", "eda", "kb"))
        self.assertIsNone(c.get("q", "code", "kb"))           # mode is part of the key
        self.assertIsNone(c.get("q", "eda", "other-kb"))      # KB is part of the key

    def test_cache_errors_never_raise(self):
        class Broken:
            def get_item(self, **_): raise RuntimeError("dynamo down")
            def put_item(self, **_): raise RuntimeError("dynamo down")
        c = answer_cache.AnswerCache(table=Broken(), ttl_days=1, version="t")
        self.assertIsNone(c.get("q", "eda", "kb"))
        self.assertFalse(c.put("q", "eda", "kb", "answer", [], "m"))


# --------------------------------------------------------------------------- prompt + caching
class PromptCachingTests(unittest.TestCase):
    def test_split_template_moves_results_out_of_system_prompt(self):
        for t in (prompts.EDA_SYSTEM_PROMPT, prompts.CODE_GEN_PROMPT, prompts.LSF_SYSTEM_PROMPT,
                  rag_pipeline.DEFAULT_PROMPT_TEMPLATE):
            static, header = rag_pipeline.split_template(t)
            self.assertNotIn("$search_results$", static)
            self.assertFalse(static.rstrip().endswith("Search results:"))
            self.assertEqual(header, "Search results:")
            self.assertIn("GROUND" if t is prompts.EDA_SYSTEM_PROMPT else "", static)

    def test_request_has_cache_points_and_valid_shape(self):
        rag = make_rag()
        history = [{"role": "user", "content": [{"text": "q1"}]},
                   {"role": "assistant", "content": [{"text": "a1"}]}]
        src = [rag_pipeline.Source(uri="s3://amzn-s3-demo-bucket/y.txt", snippet="chunk")]
        req = rag.build_request("q2", prompts.EDA_SYSTEM_PROMPT, src, history, "SONNET")
        validate(RUNTIME, "Converse", req)
        validate(RUNTIME, "ConverseStream", req)
        self.assertEqual(req["system"][-1], bedrock_cache.CACHE_POINT)
        self.assertEqual(req["messages"][1]["content"][-1], bedrock_cache.CACHE_POINT)  # after history
        self.assertNotIn("cachePoint", json.dumps(history))                              # not mutated
        self.assertIn("Search results:\n[1] (source: s3://amzn-s3-demo-bucket/y.txt)", req["messages"][-1]["content"][0]["text"])
        self.assertTrue(req["messages"][-1]["content"][0]["text"].endswith("Question: q2"))

    def test_model_gets_full_chunk_not_500_char_snippet(self):
        rag = make_rag(chunk_chars=6000)
        body = "intro " * 120 + "SECRET_ANSWER eqy fix" + " tail" * 200   # answer after char 700
        src = rag._to_source({"content": {"text": body},
                              "location": {"s3Location": {"uri": "s3://amzn-s3-demo-bucket/faqs/x.md"}}})
        self.assertEqual(len(src.snippet), 500)                 # UI excerpt stays short
        self.assertNotIn("SECRET_ANSWER", src.snippet)
        self.assertIn("SECRET_ANSWER", src.text)
        req = rag.build_request("q", prompts.EDA_SYSTEM_PROMPT, [src], [], "SONNET")
        self.assertIn("SECRET_ANSWER", req["messages"][-1]["content"][0]["text"])
        capped = make_rag(chunk_chars=1000)._to_source({"content": {"text": body}, "location": {}})
        self.assertEqual(len(capped.text), 1000)

    def test_prompt_cache_off_sends_no_cache_points(self):
        rag = make_rag(prompt_cache=False)
        req = rag.build_request("q", prompts.EDA_SYSTEM_PROMPT, [], [], "SONNET")
        self.assertFalse(bedrock_cache.has_cache_points(req))

    def test_rejected_cache_point_retries_without_it(self):
        class OldSDK:
            def __init__(self): self.calls = []
            def converse(self, **req):
                self.calls.append(req)
                if bedrock_cache.has_cache_points(req):
                    raise ParamValidationError(report='Unknown parameter in system[1]: "cachePoint"')
                return {"ok": True}
        client = OldSDK()
        req = {"modelId": "OLD-MODEL", "system": [{"text": "s"}, dict(bedrock_cache.CACHE_POINT)],
               "messages": [{"role": "user", "content": [{"text": "q"}]}]}
        self.assertEqual(bedrock_cache.converse_with_cache_fallback(client, req), {"ok": True})
        self.assertEqual(len(client.calls), 2)
        self.assertFalse(bedrock_cache.prompt_cache_enabled("OLD-MODEL"))

    def test_classifier_request_caches_system_and_few_shot(self):
        clf = classifier.ViolationClassifier(model_id="SONNET")
        for kind in ("drc", "timing"):
            req = clf.build_request(kind, ["id=1 rule=m1.2 'spacing' at (1,2)"])
            validate(RUNTIME, "Converse", req)
            self.assertEqual(req["system"][-1], bedrock_cache.CACHE_POINT)
            self.assertEqual(req["messages"][-2]["content"][-1], bedrock_cache.CACHE_POINT)
            self.assertNotIn("cachePoint", json.dumps(req["messages"][-1]))
        # shared few-shot examples are not mutated between calls
        self.assertNotIn("cachePoint", json.dumps(prompts.build_few_shot_messages(prompts.DRC_FEW_SHOT)))


# --------------------------------------------------------------------------- ask / stream
class AskAndStreamTests(unittest.TestCase):
    def test_first_turn_is_cached_then_served_instantly(self):
        rag = make_rag()
        q = "What is the SDC command for a 500MHz clock?"
        r1 = rag.ask(q)
        self.assertFalse(r1.from_answer_cache)
        self.assertEqual(r1.tier, "fast")
        self.assertEqual(rag.client.calls, 1)

        r2 = rag.ask("what is the sdc command for a 500 MHz clock")   # new user, same question
        self.assertTrue(r2.from_answer_cache)
        self.assertEqual(r2.tier, "cache")
        self.assertEqual(r2.answer, r1.answer)
        self.assertEqual([s.uri for s in r2.sources], [s.uri for s in r1.sources])
        self.assertEqual(rag.client.calls, 1)        # no second Retrieve
        self.assertEqual(len(rag.llm.requests), 1)   # no second model call

        # A follow-up in the cached session goes to the model with history
        r3 = rag.ask("And for 250MHz?", session_id=r2.session_id)
        self.assertFalse(r3.from_answer_cache)
        self.assertEqual(r3.tier, "standard")
        self.assertEqual(len(rag.llm.requests[-1]["messages"]), 3)

    def test_follow_up_answers_are_not_cached(self):
        rag = make_rag()
        r1 = rag.ask("Tell me about OpenROAD placement")
        rag.ask("What is the command for it?", session_id=r1.session_id)
        self.assertEqual(len(rag.answer_cache.table.items), 1)

    def test_stream_yields_chunks_and_result(self):
        rag = make_rag()
        s = rag.ask_stream("Explain the ICC2 timing closure flow")
        chunks = list(s)
        self.assertGreater(len(chunks), 1)
        self.assertEqual("".join(chunks), rag.llm.answer)
        r = s.result
        self.assertEqual(r.answer, rag.llm.answer)
        self.assertIsNotNone(r.ttft_s)
        self.assertEqual(r.tier, "standard")
        self.assertEqual(r.usage["cache_read_tokens"], 1100)
        self.assertEqual(len(rag.llm.stream_requests), 1)

        s2 = rag.ask_stream("explain the ICC2 timing closure flow!")  # cache hit, one chunk
        self.assertEqual(list(s2), [rag.llm.answer])
        self.assertTrue(s2.result.from_answer_cache)

    def test_metadata_filter_skips_answer_cache(self):
        rag = make_rag()
        f = {"equals": {"key": "category", "value": "lsf"}}
        rag.ask("What is the bsub flag for queue?", metadata_filter=f)
        r = rag.ask("What is the bsub flag for queue?", metadata_filter=f)
        self.assertFalse(r.from_answer_cache)


# --------------------------------------------------------------------------- batch
VIOLATIONS = [f"rule=m1.2 'Spacing of met1 < 0.14um' layer=M1 at ({i}.0, 1.0) count=1" for i in range(500)]


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, Bucket, Key, Body, **_):
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.encode()

    def get_object(self, Bucket, Key):
        return {"Body": io.BytesIO(self.objects[Key])}


class FakeBedrock:
    def __init__(self):
        self.jobs = []

    def create_model_invocation_job(self, **params):
        validate(BEDROCK, "CreateModelInvocationJob", params)
        self.jobs.append(params)
        return {"jobArn": "arn:aws:bedrock:us-west-2:111122223333:model-invocation-job/abc123"}


class FakeStore:
    def __init__(self):
        self.saved = []

    def save_run(self, kind, rows, records=None, run_id=None):
        self.saved.append((kind, rows, run_id))
        return run_id


class BatchTriageTests(unittest.TestCase):
    def setUp(self):
        self._env = dict(os.environ)
        os.environ["CHIPASSIST_BATCH_ROLE_ARN"] = "arn:aws:iam::111122223333:role/chipassist-batch-role"

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)

    def test_should_batch_rules(self):
        os.environ["CHIPASSIST_BATCH_MODE"] = "off"
        self.assertFalse(batch_triage.should_batch(5000, "raw-reports/x.rpt"))
        os.environ["CHIPASSIST_BATCH_MODE"] = "auto"
        self.assertTrue(batch_triage.should_batch(500, "raw-reports/x.rpt"))
        self.assertFalse(batch_triage.should_batch(499, "raw-reports/x.rpt"))
        self.assertTrue(batch_triage.should_batch(150, "raw-reports/overnight/x.rpt"))
        self.assertFalse(batch_triage.should_batch(99, "raw-reports/overnight/x.rpt"))  # below job minimum
        os.environ["CHIPASSIST_BATCH_MODE"] = "always"
        self.assertTrue(batch_triage.should_batch(100, "raw-reports/x.rpt"))
        del os.environ["CHIPASSIST_BATCH_ROLE_ARN"]
        self.assertFalse(batch_triage.should_batch(5000, "raw-reports/x.rpt"))

    def test_records_meet_job_minimum_and_keep_numbering(self):
        self.assertEqual(batch_triage.chunk_size(500), 5)
        self.assertEqual(batch_triage.chunk_size(10_000), 25)
        self.assertEqual(batch_triage.chunk_size(150), 1)
        recs = batch_triage.build_records("drc", VIOLATIONS)
        self.assertEqual(len(recs), 100)
        last_user = recs[-1]["modelInput"]["messages"][-1]["content"][0]["text"]
        self.assertIn("id=500 ", last_user)
        body = recs[0]["modelInput"]
        self.assertEqual(body["anthropic_version"], "bedrock-2023-05-31")
        self.assertEqual(body["temperature"], 0.0)
        roles = [m["role"] for m in body["messages"]]
        self.assertEqual(roles[-1], "user")
        self.assertTrue(all(a != b for a, b in zip(roles, roles[1:])))  # alternating turns

    def test_submit_writes_input_meta_and_starts_valid_job(self):
        s3, bedrock = FakeS3(), FakeBedrock()
        out = batch_triage.submit("drc", VIOLATIONS, "s3://amzn-s3-demo-bucket/drc-rules/parsed/big.txt", "amzn-s3-demo-bucket",
                                  s3=s3, bedrock=bedrock)
        self.assertEqual(out["records"], 100)
        run_id = out["run_id"]
        self.assertIn(f"batch-jobs/input/{run_id}.jsonl", s3.objects)
        self.assertIn(f"batch-jobs/meta/{run_id}.json", s3.objects)
        job = bedrock.jobs[0]
        self.assertEqual(job["jobName"], run_id)
        self.assertTrue(job["outputDataConfig"]["s3OutputDataConfig"]["s3Uri"].endswith("batch-jobs/output/"))
        lines = s3.objects[f"batch-jobs/input/{run_id}.jsonl"].decode().splitlines()
        self.assertEqual(len(lines), 100)

    def test_collect_validates_rows_and_stores_run(self):
        s3, bedrock, store = FakeS3(), FakeBedrock(), FakeStore()
        out = batch_triage.submit("drc", VIOLATIONS, "s3://amzn-s3-demo-bucket/drc-rules/parsed/big.txt", "amzn-s3-demo-bucket",
                                  s3=s3, bedrock=bedrock)
        run_id = out["run_id"]
        lines = []
        for k, rec in enumerate(json.loads(l) for l in s3.objects[f"batch-jobs/input/{run_id}.jsonl"].decode().splitlines()):
            if k == 0:
                lines.append(json.dumps({"recordId": rec["recordId"], "error": {"errorMessage": "throttled"}}))
                continue
            ids = [int(t.split(" ")[0][3:]) for t in rec["modelInput"]["messages"][-1]["content"][0]["text"].splitlines()[1:]]
            rows = [{"id": i, "category": "spacing", "severity": "critical" if i == 10 else "minor",
                     "root_cause": "met1 too close", "fix": "spread wires", "confidence": 0.9} for i in ids]
            rows[0]["category"] = "not-a-category"
            lines.append(json.dumps({"recordId": rec["recordId"], "modelOutput": {
                "content": [{"type": "text", "text": json.dumps(rows)}]}}))
        key = f"batch-jobs/output/abc123/{run_id}.jsonl.out"
        s3.objects[key] = "\n".join(lines).encode()
        self.assertTrue(batch_triage.is_batch_output(key))
        self.assertFalse(batch_triage.is_batch_output("batch-jobs/output/abc123/manifest.json.out"))

        res = batch_triage.collect("lake", key, s3=s3, store=store)
        kind, rows, saved_run = store.saved[0]
        self.assertEqual((kind, saved_run), ("drc", run_id))
        self.assertEqual(res["classified"], 495)            # first record (5 violations) failed
        self.assertEqual(len(res["record_errors"]), 1)
        by_id = {r["id"]: r for r in rows}
        self.assertTrue(by_id[10]["needs_review"])           # critical -> human review
        self.assertEqual(by_id[6]["category"], "other")      # invalid category normalized
        self.assertEqual(by_id[6]["record"], VIOLATIONS[5])
        self.assertEqual(by_id[6]["source"], "s3://amzn-s3-demo-bucket/drc-rules/parsed/big.txt")


class LambdaRoutingTests(unittest.TestCase):
    def test_handler_routes_batch_output_and_ignores_other_prefixes(self):
        import lambda_function as lf

        calls = []
        orig_collect, orig_process = lf._collect_batch, lf._process
        lf._collect_batch = lambda b, k: calls.append(("collect", k)) or {"ok": 1}
        lf._process = lambda b, k: calls.append(("process", k)) or {"ok": 1}
        try:
            ev = {"Records": [{"s3": {"bucket": {"name": "amzn-s3-demo-bucket"}, "object": {"key": k}}} for k in (
                "batch-jobs/output/j1/run.jsonl.out", "batch-jobs/output/j1/manifest.json.out",
                "batch-jobs/input/run.jsonl", "raw-reports/parsed-json/x.json", "raw-reports/x.rpt",
                "raw-reports/overnight/big.rpt")]}
            out = lf.lambda_handler(ev, None)
        finally:
            lf._collect_batch, lf._process = orig_collect, orig_process
        self.assertEqual(calls, [("collect", "batch-jobs/output/j1/run.jsonl.out"),
                                 ("process", "raw-reports/x.rpt"),
                                 ("process", "raw-reports/overnight/big.rpt")])
        self.assertEqual(out["processed"], 3)


if __name__ == "__main__":
    unittest.main()
