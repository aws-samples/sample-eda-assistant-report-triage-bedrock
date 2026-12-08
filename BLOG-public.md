# Building a cited EDA assistant and report-triage pipeline with Amazon Bedrock

*By Sandeep Gupta, Senior Solutions Architect, AWS*

New engineers on a chip-design team often spend months before they can work independently. Much of that time goes to finding things: the right option in a long tool manual, the team's way of writing constraints, or what a design-rule-check (DRC) violation means and how to fix it. The knowledge exists, but it is spread across manuals, wikis, chat threads, old scripts and the experience of senior engineers.

This post shows how to build **ChipAssist**, a retrieval-augmented generation (RAG) assistant on Amazon Bedrock that answers electronic design automation (EDA) questions with citations to your own documents, and a serverless pipeline that classifies DRC and static timing analysis (STA) violations automatically when reports land in Amazon S3. You can reproduce everything with open-source tools and public data: the SkyWater SKY130 process design kit (PDK) and the OpenROAD flow.

The complete sample code is available in https://github.com/aws-samples/sample-eda-assistant-report-triage-bedrock.

## The problem: knowledge access, not training

Ramp-up time for a new EDA engineer is commonly measured in months. The stakes are high. International Business Strategies (IBS) has estimated the design cost of a complex 5 nm system-on-chip at more than $540 million, as reported by [EE Times](https://www.eetimes.com/the-golden-age-of-custom-silicon-draws-near-part-3/). NVIDIA researchers report that, in their internal studies, up to 60% of a typical chip designer's time is spent on debug or checklist-related tasks ([Liu et al., "ChipNeMo: Domain-Adapted LLMs for Chip Design"](https://arxiv.org/abs/2311.00176)). When that time is spent searching for answers or waiting for a senior engineer, every new hire is expensive.

Five causes come up repeatedly:

1. **Scattered knowledge** in places no single search reaches.
2. **Multi-vendor tools** from companies such as Synopsys, Cadence and Siemens, each with its own command syntax and report formats.
3. **Manual DRC and STA triage,** where hundreds of violations per run wait for an expert.
4. **Scripts rewritten on every project,** because no one can find the last version.
5. **Knowledge that leaves with people:** tool quirks, workarounds and waiver reasons.

There is a second gap on the compute side. Job schedulers such as IBM Spectrum LSF run verification jobs efficiently, but their reports often end up in scratch directories, unsearchable and unclassified.

## What ChipAssist does

| Capability | Example |
|---|---|
| Tool syntax and methodology questions | "What is the SDC command for a 500 MHz clock?" |
| Code generation | A Verilog 16-to-1 multiplexer, or a Tcl timing-analysis script |
| DRC classification | Category, severity, root cause and fix for each violation |
| Timing analysis | Setup, hold and transition violations ranked, with fix strategies |
| Debugging and compute-farm help | Grounded troubleshooting, and correct LSF `bsub` commands |

Every answer comes from your own documents and lists the sources it used. If the documents do not contain the answer, ChipAssist says so instead of guessing.

## Why retrieval-augmented generation

The key design decision is to **never let the model answer from memory** for tool commands, options or rule values. ChipAssist retrieves relevant passages first, then asks the model to answer only from them and cite them. This addresses the two biggest risks for an engineering assistant:

- **Hallucination:** an invented command or option is worse than no answer.
- **Knowledge cutoff:** a model cannot know your team's internal flows or last week's rule-deck update.

Amazon Bedrock Knowledge Bases handles parsing, chunking, embedding, indexing and retrieval, so there is no custom ingestion pipeline to build or operate.

## Architecture

![ChipAssist architecture: an interactive question path through Amazon Bedrock Knowledge Bases and Claude, and an event-driven report pipeline from S3 through AWS Lambda to Amazon DynamoDB](docs/images/chipassist-architecture-aws.png)

*ChipAssist architecture. Items marked \* are recommended for production.*

The design has two paths that meet in Amazon Bedrock.

### Question path

1. An engineer asks a question, requests code or uploads a report in a web app (a Streamlit app in the sample).
2. A lightweight **prompt router** picks one of three modes, EDA Q&A, code generation or compute-farm (LSF) help, each with its own system prompt and grounding rules.
3. The **Knowledge Bases `Retrieve` API** returns the top five passages, each with its S3 source location, which become the citations.
4. The passages, the system prompt and recent conversation turns go to **Anthropic Claude Sonnet on Amazon Bedrock** through the **`Converse` API** (or `ConverseStream`, so text appears as it is generated). Amazon Bedrock Guardrails can be enabled on this call.

Using `Retrieve` and `Converse` separately, instead of `RetrieveAndGenerate`, works with every Knowledge Base type, including managed knowledge bases, and gives you full control over the prompt and conversation history.

### Report-triage path

1. When DRC or STA jobs finish, their reports are copied to an S3 prefix.
2. An S3 event triggers an **AWS Lambda** function that:
   - **parses** DRC reports in the Siemens Calibre format and timing reports in the Synopsys PrimeTime or Cadence Tempus format (including compressed files) into one-line violation records;
   - **classifies** them with few-shot prompts in batches of 25 at temperature 0, validating the JSON against allowed categories;
   - **ranks** them: anything critical, or below 0.7 confidence, is flagged for human review;
   - **stores** the results in **Amazon DynamoDB** for a trends view.
3. Parsed report text is written back to indexed S3 folders, so yesterday's classified violations become searchable knowledge for tomorrow's questions.

For large, non-urgent reports such as overnight regression runs, the same Lambda function can submit the work to **Amazon Bedrock batch inference** instead, which is offered at a lower price than on-demand calls, and store the results when the batch output arrives.

## Grounding rules: the most important lines in the project

The system prompts enforce four rules:

- Answer **only** from the numbered search results.
- If the answer is not there, say exactly *"I couldn't find this in the knowledge base"* and suggest which kind of document would contain it.
- **Never invent** tool commands, options, rule names or file paths.
- **Cite** every factual statement.

For an engineer, a confident wrong command is worse than an honest "not found", and the "not found" answers also show you exactly which documents your knowledge base is missing.

## Making it faster and cheaper

The sample includes optional features, each controlled by an environment variable:

| Feature | What it does |
|---|---|
| Streaming answers | `ConverseStream` shows the first words quickly instead of waiting for the full answer |
| Prompt caching | Cache points after the static instructions, conversation history and few-shot examples reduce repeated input processing. Bedrock caches only prefixes above a minimum size (about 1,024 tokens for Claude Sonnet), so the benefit is largest in multi-turn chats and long classification prompts |
| Shared answer cache | Repeated first questions are answered from DynamoDB without a retrieval or model call. It never caches "not found" answers, and a cache failure never blocks an answer |
| Batch triage | Large or overnight reports go to Bedrock batch inference |
| Model routing (off by default) | Can send short lookups to a smaller, faster model |

Measure these features with your own documents and traffic before relying on them; the right settings depend on how your engineers use the assistant.

## Lessons learned

Testing the assistant end to end against a real knowledge base surfaced several issues worth knowing before you build your own:

1. **Check how much retrieved text actually reaches the model.** An early version cut every retrieved passage to its first 500 characters before sending it to the model. Managed knowledge bases often return a short document as a single passage, so anything after character 500 was invisible, and the assistant answered "not found" even when the right document was retrieved. After sending up to 6,000 characters per passage, 10 of the 11 questions in our test set were answered fully and the 11th partially (the knowledge base had little material on that topic), at the cost of about 1,000–3,000 more input tokens per question (measured).
2. **Smaller models can be stricter about grounding.** When short lookups were routed to a smaller model, two test questions came back as "not found" or with missing command options, while Claude Sonnet answered both correctly from the same retrieved passages (measured). Evaluate answer quality before routing by difficulty.
3. **Give code answers enough room.** A 2,048-token output limit cut off longer code answers. Raising it to 4,096 let them finish, at about 15–27 seconds for the longest answers (measured). Streaming keeps the wait short for the reader.
4. **Small, focused documents retrieve better.** A rule value buried in a 110 KB rules file was not retrieved for a direct question; adding the short, focused rule table that contains the same rule fixed it.
5. **"Not found" is a feature.** Every honest "not found" pointed to a specific gap in the knowledge base that was easy to fill.

## Reproducible examples with open-source data

To make the pattern easy to try without proprietary data, the sample uses public material that anyone can download and redistribute under its license:

- **SkyWater SKY130 PDK rules** (Apache-2.0), including the metal-layer rule tables. Asked for the minimum metal1 spacing, ChipAssist answers *rule m1.2, 0.140 µm*, with citations.
- **Reports from OpenROAD-flow-scripts runs** (BSD-3-Clause) of four sample designs on the SKY130 high-density library, which give the assistant real timing, area, power and routing reports to explain:

| Design | Clock | Setup worst slack | Total negative slack | Cell area | Routing DRC errors | Flow run time |
|---|---|---|---|---|---|---|
| gcd | 2.5 ns | −0.47 ns | −3.89 ns | 3,906 µm² | 0 | 1 min |
| ibex (RISC-V core) | 10 ns | −1.46 ns | −202 ns | 184,394 µm² | 0 | 56 min |
| aes | 4.5 ns | −0.20 ns | −0.90 ns | 118,057 µm² | 0 | 30 min |
| jpeg | 8 ns | +0.30 ns | 0 ns | 535,562 µm² | 0 | 33 min |

*Measured on a 12-core laptop under Windows Subsystem for Linux 2. All four designs pass the reference limits that OpenROAD-flow-scripts defines for them.*

Typical questions ChipAssist answers from these reports, with citations, include "Does the aes design meet timing, and what limit does it have to meet?" and "Why do routing violations jump back up partway through the ibex routing log?" (because each pass after antenna repair starts again from a few hundred or thousand violations).

## Results

On sample DRC reports in the Calibre format and timing reports in the PrimeTime format (measured):

- **6 DRC violations** classified in **8.0 seconds**, with 3 flagged for review.
- **5 timing violations** classified in **7.5 seconds**, with 2 flagged for review.

The root causes are the kind of explanation a new engineer needs: for example, a power-rail segment below minimum width flagged as an electromigration risk, and a deep arithmetic path that exceeds a 1.5 ns clock period. Most cited answers to questions took about 5–12 seconds; the longest code-generation answers took up to about 27 seconds (measured).

Classification accuracy against a labelled data set has not been measured yet, which is why the human-review flag matters.

## Estimating cost and value

Everything in the sample is serverless and pay-per-use. As a rough estimate at the time of writing, a question with about 3,000 input tokens and 1,000 output tokens on Claude Sonnet costs a few cents, or roughly $20–30 per 1,000 questions. Check current [Amazon Bedrock pricing](https://aws.amazon.com/bedrock/pricing/) for your model and Region. Storage, Lambda and DynamoDB costs are small by comparison. If you choose a vector store with a minimum capacity charge, such as Amazon OpenSearch Serverless, include that fixed cost.

To estimate value for your own team, multiply the hours your engineers spend searching documentation, writing first versions of scripts and waiting for triage by a realistic fraction that the assistant could save, and compare that with the running cost.

## Security considerations

Design data is among a semiconductor company's most sensitive information. The sample follows these practices, and you should add the production items before real use:

**In the sample:**

- Least-privilege IAM policies limited to the actions, models and tables each component needs.
- Encryption at rest for S3 and DynamoDB.
- Optional Amazon Bedrock Guardrails.
- A loop guard so the Lambda function's own output files don't re-trigger it.

**Recommended for production:**

- Run in private subnets with **AWS PrivateLink** endpoints for Amazon Bedrock, and gateway endpoints for S3 and DynamoDB, so traffic does not cross the public internet.
- **AWS KMS** customer managed keys, and bucket policies that allow access only through your VPC endpoints.
- Authentication and throttling in front of the app, for example **Amazon API Gateway** with your identity provider.
- **AWS CloudTrail**, model invocation logging and **AWS X-Ray** tracing.

Amazon Bedrock does not use your prompts or responses to train models.

## Where to go next

- **Evaluate:** measure retrieval quality (for example, Recall@5) and classification accuracy on a labelled set of your own reports.
- **Scale:** move conversation memory out of the app process so you can run several app instances behind a load balancer.
- **Act, not just answer:** extend the assistant with agents and tools that check job status, submit reruns through your scheduler, or query trend data, with a human approving any action that changes something.

## Conclusion

A grounded RAG assistant on Amazon Bedrock can give new engineers cited answers from their first day and take routine report triage off senior engineers' plates, while keeping design data in your own AWS account. The most important ingredients are not exotic: strict grounding rules, honest "not found" answers, a human-review flag for anything critical, and a knowledge base you keep filling as those "not found" answers show you what is missing.

To try it yourself, start with the sample in https://github.com/aws-samples/sample-eda-assistant-report-triage-bedrock and the public SKY130 and OpenROAD examples, then load your own documents.

---

### Trademarks

Synopsys and PrimeTime are trademarks or registered trademarks of Synopsys, Inc. Cadence and Tempus are trademarks or registered trademarks of Cadence Design Systems, Inc. Siemens is a trademark of Siemens AG, and Calibre is a trademark or registered trademark of Siemens Industry Software Inc. IBM and IBM Spectrum LSF are trademarks of International Business Machines Corporation. Anthropic and Claude are trademarks of Anthropic, PBC. All other trademarks are the property of their respective owners. References to third-party products describe report and command formats only and do not imply endorsement by, or a partnership with, those companies.

### About the author

**Sandeep Gupta** is a Senior Solutions Architect at AWS. [Add a short bio and photo following the blog guidelines.]
