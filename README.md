# ChipAssist: EDA assistant and report triage on Amazon Bedrock

Generative AI (RAG) assistant that cuts EDA engineer knowledge onboarding from months to days.
Built on Amazon Bedrock and Bedrock Knowledge Bases, with S3, Lambda and DynamoDB.
API Gateway, KMS customer-managed keys and PrivateLink are planned for production.

See [BLOG-public.md](BLOG-public.md) for a walkthrough of the design and results.

## Layout

| Folder | Contents |
|---|---|
| `app/` | Streamlit app (`app.py`), RAG pipeline, prompts, DRC/STA classifier, report parser, results store, Lambda handler, answer cache, prompt-cache helpers, batch triage, requirements |
| `scripts/` | Setup, deploy, document ingestion and upload, S3 backup, demo scripts; `pull_kb.sh` / `push_kb.sh` |
| `infra/` | IAM trust and pipeline policies, app policy, S3 policy, S3 notification config |
| `samples/` | Sample DRC/STA reports and demo JSON |
| `tests/` | Offline tests (no AWS calls) for streaming, caching, routing and batch triage |
| `kb-data/` | Knowledge-base text (Magic, KLayout, OpenROAD, Netgen), OpenROAD-flow-scripts example reports and `sky130_rules/` SKY130 rule sources (skywater-pdk rules, open_pdks Magic tech and KLayout DRC deck; see `SOURCES.json`). `scripts/ingest_opensource_docs.sh` downloads more open-source docs (OpenROAD, OpenROAD-flow-scripts, Yosys, SkyWater SKY130 PDK) into your own bucket. |
| `docs/` | Architecture diagram |

## Setup

```bash
cp .env.example .env          # fill in region, bucket, KB IDs
python -m venv .venv && source .venv/Scripts/activate
pip install -r app/requirements.txt
streamlit run app/app.py
```

`app/requirements.txt` pins boto3/botocore 1.44.18. Versions 1.35.x can't send Converse prompt-cache points.

## Speed and cost features

Streaming, prompt caching and the answer cache are on by default. Model routing and batch triage are off by default. Each can be changed in `.env`.

| Feature | What it does | Setting |
|---|---|---|
| Streaming answers | Chat answers appear as the model writes them (`ConverseStream`) | always on in the chat page |
| Prompt caching | Cache points after the system prompt, conversation history and classifier few-shot examples. Bedrock only caches prefixes of about 1,024+ tokens on Sonnet. | `CHIPASSIST_PROMPT_CACHE=on` |
| Model routing | Short single-turn syntax lookups use a fast model; code, debugging, methodology and follow-ups use Sonnet 4.6 | `CHIPASSIST_MODEL_ROUTING=off` (default) or `on`, `CHIPASSIST_FAST_MODEL_ARN` |
| Answer cache | Repeated first-turn questions are answered from DynamoDB without retrieval or a model call (7-day TTL) | `CHIPASSIST_ANSWER_CACHE=on`, `CHIPASSIST_ANSWER_CACHE_TABLE` |
| Batch triage | Reports with 500+ violations, or uploaded under `raw-reports/overnight/`, go to Bedrock batch inference; results are stored when the job finishes | `CHIPASSIST_BATCH_MODE=off` (default), `auto` or `always` |

Up to `CHIPASSIST_CHUNK_CHARS` characters of each retrieved chunk (default 6000) are sent to the model; the Sources list in the UI shows the first 500. Answers can be up to `CHIPASSIST_MAX_TOKENS` tokens long (default 4096; the old limit of 2048 cut off long code answers).

Model routing is off by default. In live tests of the guided demo, Haiku answered "not found" or left out flags on scenarios 1 and 8 where Sonnet 4.6 answered correctly from the same retrieved chunks. Evaluate answer quality before turning it on.
The app's IAM permissions (Retrieve, both models incl. streaming, answer-cache table) are in `infra/app-policy.json`. Replace `<ACCOUNT_ID>` and `<REGION>` in the `infra/` JSON files with your own values before using them.

## Deploy the report pipeline
Run it in Git Bash or a Linux shell with the venv active. It finds the `app/` modules and `samples/` from its own location, so it works from any folder. Re-run it after changing any Lambda module:
```bash
CHIPASSIST_BUCKET=<your-bucket> bash scripts/deploy_pipeline.sh                      # tables, Lambda code + config
CHIPASSIST_BUCKET=<your-bucket> ENABLE_BATCH=true bash scripts/deploy_pipeline.sh    # also batch role, permissions and S3 trigger
```

The tests stub Bedrock and DynamoDB and check request shapes against the installed botocore service models, so they need boto3 but no AWS credentials.

## Sync the knowledge-base bucket

```bash
./scripts/pull_kb.sh <chipassist-bucket>          # S3 -> kb-data/
./scripts/push_kb.sh <new-bucket> us-west-2       # kb-data/ -> S3 (creates bucket)
```

After pushing, re-sync the Bedrock Knowledge Base data source.
## Security
See [CONTRIBUTING](CONTRIBUTING.md#security-issue-notifications) for more information.
## License
The ChipAssist code, scripts, tests, samples and documentation are licensed under MIT-0; see [LICENSE](LICENSE).
The third-party documentation in `kb-data/` keeps its original licenses (GPL, BSD, Apache-2.0, ISC and others); see [THIRD-PARTY-LICENSES.md](THIRD-PARTY-LICENSES.md).
