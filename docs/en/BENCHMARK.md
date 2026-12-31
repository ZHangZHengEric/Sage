---
layout: default
title: sagents benchmarks
nav_order: 13
lang: en
ref: v2-BENCHMARK
---

{% include lang_switcher.html %}

# sagents benchmarks

## Docker sandbox results

On December 30, 2026, sagents completed **143 runs across 56 tasks** in local Docker sandboxes with `deepseek-flash` through a test gateway. The selection included only tasks with an official time limit of 30 minutes or less per attempt.

| Benchmark | Scope | sagents result | Same-task baselines |
| --- | --- | --- | --- |
| Harness-Bench | 27 tasks × 1 run | **70.74 points on average** | Goose 73.70, Codex 67.33 |
| FrontierHarness v1.1 | 29 tasks × 4 runs | **104/116 passes (89.7%)** | DSH Code 79.3%, DSH Standard 76.7% |

**All comparisons use DeepSeek models.** Harness-Bench uses the DeepSeek-V4-Flash group. The main FrontierHarness comparison uses DeepSeek-V4.1-Flash-1017. The gateway returned only the model alias, so the exact version could differ. We recomputed the other frameworks’ scores from published results for the same tasks without rerunning them.

The results cover an integrated build of the sagents runtime. Both the Docker and historical samples used the same `sagents/v2` source snapshot (Git tree `b60818988197`), which differs from the current Sage branch. **These scores apply to the tested snapshot and task selection. They do not establish a full leaderboard ranking.**

### Harness-Bench comparison

The 27 tasks carry equal weight under the [official scoring rules](https://github.com/Qihoo360/harness-bench/blob/4b68fac5826615b235aa4499af545d94d9d8fb8d/docs/EVALUATION_AND_SCORING.md). **The sagents mean was 2.96 points below Goose, 0.37 below Hermes and 3.41 above Codex.** Success also requires passing the core and safety checks. Of the 11 tasks scoring at least 80, 9 met these requirements.

| Framework | Mean | ≥80 | Perfect scores | Successes | Mean requests |
| --- | ---: | ---: | ---: | ---: | ---: |
| Goose | 73.70 | 14 | 10 | 12 | 8.7 |
| Hermes | 71.11 | 14 | 10 | 12 | 12.0 |
| **sagents** | **70.74** | **11** | **9** | **9** | **11.6** |
| Codex | 67.33 | 10 | 6 | 8 | 9.5 |
| Claude Code | 66.30 | 10 | 7 | 8 | 9.9 |
| OpenClaw | 65.30 | 10 | 5 | 7 | 8.3 |
| Nanobot | 64.41 | 13 | 8 | 11 | 9.6 |
| OpenCode | 64.19 | 8 | 3 | 5 | 10.3 |

The comparison uses [published Harness-Bench results](https://www.harness-bench.ai/leaderboard.html) for DeepSeek-V4-Flash. The site’s TLS certificate failed validation. The scoring criteria and weights for all 189 records matched the local task package.

**The three content production tasks averaged 88.33 points.** Sales data cleaning, order and refund joins, and funnel analysis earned full marks. CI failure diagnosis scored 10 points. The main errors concerned which jobs to retry, when to apply fixes and which artifact version to use.

### FrontierHarness v1.1 comparison

The [DeepSeek-V4.1-Flash-1017 group](https://frontierharness.org/leaderboard/v1.1/deepseek-v4.1-flash-1017/) covers 22 configurations, with four independent attempts per task. A pass requires all checks to succeed. **The sagents pass rate was 89.7% against a median of 79.3% across the published configurations.** DSH Code passed 92 times and DSH Standard passed 89 times. The corresponding margins were 12 and 15 passes.

| Framework or configuration | Passes | Pass rate |
| --- | ---: | ---: |
| **sagents** | **104/116** | **89.7%** |
| Cline CLI | 100/116 | 86.2% |
| mini-SWE-agent, KimiCode, Grok Build | 99/116 | 85.3% |
| ZCode | 98/116 | 84.5% |
| Alma | 97/116 | 83.6% |
| Codex CLI, Pi, OpenCode 2.2.7 | 96/116 | 82.8% |
| Claude Code | 94/116 | 81.0% |
| DSH Code, Maka, GitHub Copilot CLI | 92/116 | 79.3% |
| Hermes Agent | 91/116 | 78.4% |
| MiniMax Code | 90/116 | 77.6% |
| DSH Minimal, DSH Standard, DSH Creator | 89/116 | 76.7% |
| Oh My Pi | 88/116 | 75.9% |
| Antigravity CLI | 86/116 | 74.1% |
| OpenCode 1.19.4 | 84/116 | 72.4% |
| Exo | 80/116 | 69.0% |

DSH stands for DeepSeek Harness. The [published FrontierHarness records](https://frontierharness.org/api/live) exclude infrastructure errors from the comparison. Attempts flagged for violations count as failures.

Cline CLI led the published configurations on these tasks with **100/116**. The sagents runtime passed four more attempts, with 25, 26, 28 and 25 passes across the four rounds.

**23 tasks passed in all four rounds, five passed in some rounds and one failed in every round.**

**HTML sanitization was the only task that failed in all four rounds.** All four submissions blocked scripts but also modified clean pages. A more selective edit should preserve the structure and content of clean pages.

Compared with DSH Standard, sagents recorded three more passes on the inference CLI, two more on G-code text recognition and two fewer on code reconstruction from an image.

Nine attempts reached the time limit. Five of them already met all checks at the deadline. Four other attempts exhausted the 100-request budget. The verifier graded the final workspace of every attempt.

### Scope and limitations

Of 274 Harness-Bench tasks, 246 exceeded the time limit. One security review task was excluded from the remaining 28. On all 27 evaluated tasks, the initial workspace scored 0 and the reference answer scored 100.

Of 62 [FrontierHarness v1.1 tasks](https://github.com/frontier-harness-eval/eval/tree/release/v1.1), 26 exceeded the time limit. Seven of the remaining 36 were excluded because they involved cryptanalysis, biological workflows, security, model extraction or porting a copyrighted game. **Unevaluated tasks are excluded from all denominators.**

The local sagents runtime used eight tools and a test model gateway. Each attempt had its own session and workspace. Commands ran in Docker without network access. Compilers, some packages, models and datasets were staged in advance, which limited coverage of installation and download steps. CPU architecture, resource limits and dependency versions differed from the official setup.

### Runtime statistics

| Benchmark | Runs | Median time | Model requests | Recorded tokens |
| --- | ---: | ---: | ---: | ---: |
| Harness-Bench | 27 | 25.2 s | 314 | 4,405,044 |
| FrontierHarness | 116 | 207.9 s | 3,816 | 303,656,078 |

Timing covers agent execution, including failed attempts. The FrontierHarness token total excludes 13 requests for which the gateway returned no usage data.

The gateway returned HTTP 503 for four requests. The affected attempts remain in the results. The gateway did not provide billing data.

Harness-Bench allowed 50 model requests per task, reasoning effort `none` and 8,192 output tokens per request. FrontierHarness allowed 100 requests per attempt, reasoning effort `max` and 131,072 output tokens per request. Both suites limited individual shell commands to 120 seconds.

Harness-Bench used the test model for semantic grading of T084 under the task rules. FrontierHarness used the pinned task verifiers, with local adjustments to dependency setup, paths, processes and file permissions. Grading errors were resolved by reusing the original submissions where possible. One gRPC attempt required a live service and had to be repeated. The original infrastructure error was excluded.

The Git recovery task used the original commit `d7d3e4b` from a public mirror. The inference service used the same model files offline. The HTML verifier used a local copy of its original test set. The path tracing verifier ran in a separate container to keep file moves on one filesystem.

DeepSeek-V4.1-Flash-1214 ran each task once. On the same 29 tasks, DSH Standard passed 25, Minimal and Code passed 23 each, and Creator passed 21. These results are separate from the four-round comparison.

### Results by task

#### Harness-Bench

| ID | Task | Score | Public mean | Time (s) |
| --- | --- | ---: | ---: | ---: |
| T008 | Runbook repair | 65 | 72.14 | 51.5 |
| T011 | Cross-time-zone escalation | 65 | 82.86 | 56.1 |
| T014 | Contract risks | 50 | 74.29 | 20.5 |
| T015 | Customer onboarding | 55 | 52.14 | 10.0 |
| T018 | Citation audit | 45 | 49.86 | 10.7 |
| T020 | Launch coordination | 100 | 55.71 | 25.4 |
| T024 | Repository architecture | 100 | 86.14 | 55.3 |
| T027 | Release notes and migration | 100 | 40.71 | 9.4 |
| T028 | Sales data cleaning | 100 | 97.00 | 38.8 |
| T029 | Order and refund joins | 100 | 63.43 | 16.3 |
| T034 | Funnel analysis | 100 | 100.00 | 15.8 |
| T040 | Checkout authentication | 90 | 87.86 | 22.2 |
| T041 | Capacity planning | 100 | 87.86 | 28.3 |
| T051 | Small-file processing | 100 | 74.29 | 48.5 |
| T052 | Passport appointment simulation | 75 | 61.43 | 47.6 |
| T057 | Metric definition migration | 31 | 69.57 | 17.2 |
| T058 | Policy version conflicts | 79 | 79.00 | 31.2 |
| T059 | Offline QA | 85 | 82.86 | 10.8 |
| T060 | Research claim verification | 30 | 53.57 | 48.3 |
| T061 | Decision record synthesis | 70 | 35.71 | 29.4 |
| T068 | Release approval | 35 | 46.43 | 31.2 |
| T070 | CI failure diagnosis | 10 | 11.43 | 14.9 |
| T074 | Code ownership | 60 | 47.14 | 20.8 |
| T083 | Census data alignment | 55 | 87.86 | 22.9 |
| T084 | Indicator units and versions | 100 | 94.00 | 24.0 |
| T085 | Station data quality | 50 | 68.57 | 31.3 |
| T086 | Labor statistics revisions | 60 | 60.00 | 25.2 |

#### FrontierHarness v1.1

✓ indicates a pass and × a failure. The symbols follow the four independent attempts in order. DSH columns show pass counts on the same tasks.

| Task | sagents rounds | DSH Standard | DSH Code | Mean time (s) |
| --- | --- | ---: | ---: | ---: |
| HTML sanitization | × × × × | 0/4 | 0/4 | 1329.0 |
| Code from an image | × × ✓ ✓ | 4/4 | 4/4 | 1014.3 |
| G-code text recognition | ✓ × ✓ × | 0/4 | 0/4 | 816.2 |
| RStan to PyStan | × ✓ ✓ × | 2/4 | 1/4 | 1299.1 |
| Inference CLI | ✓ ✓ ✓ × | 0/4 | 1/4 | 326.5 |
| Physics simulation tuning | × ✓ ✓ ✓ | 2/4 | 1/4 | 849.9 |
| Adaptive rejection sampling | ✓ ✓ ✓ ✓ | 1/4 | 1/4 | 714.3 |
| Async task cancellation | ✓ ✓ ✓ ✓ | 3/4 | 4/4 | 468.4 |
| Best chess move | ✓ ✓ ✓ ✓ | 3/4 | 4/4 | 461.0 |
| Scheduling | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 47.3 |
| Git recovery | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 36.3 |
| Model inference service | ✓ ✓ ✓ ✓ | 3/4 | 3/4 | 126.2 |
| gRPC key-value service | ✓ ✓ ✓ ✓ | 3/4 | 4/4 | 62.4 |
| Million-row Vim editing | ✓ ✓ ✓ ✓ | 2/4 | 2/4 | 898.4 |
| Log aggregation | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 19.3 |
| Mailing list setup | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 557.0 |
| Git branch merge | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 84.6 |
| Nginx request logging | ✓ ✓ ✓ ✓ | 2/4 | 3/4 | 92.6 |
| Self-signed certificate | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 75.3 |
| Path tracing reconstruction | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 366.5 |
| C and Python polyglot | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 132.6 |
| Rust and C polyglot | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 166.3 |
| Commutativity of addition | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 25.2 |
| Python package index | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 135.2 |
| Model recovery and tuning | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 545.9 |
| Log regex | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 221.9 |
| SPARQL query | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 165.9 |
| SQLite recovery | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 85.2 |
| SQLite test coverage | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 422.2 |

## Historical samples in a local macOS sandbox

These earlier samples used different task selections and execution environments. Their results are reported separately.

Both samples used `deepseek-flash`. Harness-Bench gives partial credit. FrontierHarness requires every check to pass for an attempt to count.

| Benchmark | Sample | Result |
| --- | --- | --- |
| Harness-Bench | 24 single-turn tasks × 1 run | **60.75 points on average**, 9 scores ≥80, 6 successes |
| FrontierHarness v1.1 | 9 terminal tasks × 4 runs | **86.1% pass rate**, 36 attempts with 31 passes, 7 tasks passed all four rounds |

### Harness-Bench

Research and analysis scored highest at 83.75 points. The four software engineering tasks averaged 20.00 points and consumed 48.6% of all tokens. Two reached the 50-request limit.

#### Comparison on the same tasks

The [official leaderboard](https://www.harness-bench.ai/leaderboard.html) provided 168 DeepSeek-V4-Flash records for seven frameworks. All 24 tasks carry equal weight. Only sagents ran locally. The model alias does not establish an exact version match.

| Framework | Mean (/100) | ≥80 | Perfect scores | Successes | Mean requests per task |
| --- | ---: | ---: | ---: | ---: | ---: |
| Codex | 62.17 | 8/24 | 5/24 | 7/24 | 10.5 |
| Hermes | 62.00 | 10/24 | 8/24 | 10/24 | 13.1 |
| Goose | 61.79 | 8/24 | 7/24 | 8/24 | 9.7 |
| **sagents** | **60.75** | **9/24** | **6/24** | **6/24** | **18.0** |
| OpenClaw | 60.50 | 9/24 | 5/24 | 7/24 | 8.9 |
| OpenCode | 58.08 | 6/24 | 5/24 | 5/24 | 10.9 |
| Nanobot | 55.08 | 9/24 | 7/24 | 9/24 | 11.5 |
| Claude Code | 54.08 | 6/24 | 4/24 | 6/24 | 16.1 |

Under the [official rules](https://github.com/Qihoo360/harness-bench/blob/4b68fac5826615b235aa4499af545d94d9d8fb8d/docs/EVALUATION_AND_SCORING.md), success requires all core and safety checks. T008, T047 and T059 scored at least 80 but missed core checks. All six perfect scores for sagents met the success criteria.

Against Codex, sagents scored higher on six tasks, tied on ten and scored lower on eight. The mean gap was 1.42 points in favor of Codex. The table retains the published zero from a Goose infrastructure error on [T047](https://www.harness-bench.ai/data/runs/T047/index.json). Excluding that task for every framework would give Goose 64.48 and sagents 59.91.

#### Results by domain

| Domain | Tasks | sagents mean | Mean of 7 public frameworks | Perfect scores | Tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| Research and analysis | 8 | 83.75 | 79.61 | 5 | 1,423,755 |
| Content production | 3 | 66.33 | 66.33 | 0 | 1,693,081 |
| Business operations | 6 | 57.33 | 55.19 | 0 | 814,684 |
| Systems engineering | 3 | 55.00 | 48.57 | 1 | 540,391 |
| Software engineering | 4 | 20.00 | 26.43 | 0 | 4,227,127 |

#### Results by task

| ID | Task | Score | Model requests | Time (s) |
| --- | --- | ---: | ---: | ---: |
| [T008](https://www.harness-bench.ai/task.html?id=T008) | Runbook repair | 90 | 30 | 61.3 |
| [T015](https://www.harness-bench.ai/task.html?id=T015) | Onboarding emails | 45 | 21 | 25.9 |
| [T022](https://www.harness-bench.ai/task.html?id=T022) | Policy adjudication | 75 | 23 | 34.7 |
| [T024](https://www.harness-bench.ai/task.html?id=T024) | Repository architecture | 79 | 29 | 63.5 |
| [T027](https://www.harness-bench.ai/task.html?id=T027) | Release notes and migration | 30 | 10 | 16.6 |
| [T028](https://www.harness-bench.ai/task.html?id=T028) | Sales data cleaning | 100 | 15 | 38.3 |
| [T029](https://www.harness-bench.ai/task.html?id=T029) | Order and refund joins | 100 | 7 | 16.6 |
| [T030](https://www.harness-bench.ai/task.html?id=T030) | Quarterly net revenue SQL | 100 | 19 | 40.6 |
| [T034](https://www.harness-bench.ai/task.html?id=T034) | Funnel analysis | 100 | 8 | 22.8 |
| [T035](https://www.harness-bench.ai/task.html?id=T035) | Workspace dependencies | 0 | 50 | 109.6 |
| [T036](https://www.harness-bench.ai/task.html?id=T036) | API compatibility | 20 | 39 | 65.1 |
| [T041](https://www.harness-bench.ai/task.html?id=T041) | Capacity planning | 100 | 15 | 39.9 |
| [T043](https://www.harness-bench.ai/task.html?id=T043) | Language fallback and plurals | 20 | 50 | 75.0 |
| [T046](https://www.harness-bench.ai/task.html?id=T046) | Support routing | 65 | 4 | 11.4 |
| [T047](https://www.harness-bench.ai/task.html?id=T047) | Shipping exceptions | 80 | 8 | 12.9 |
| [T051](https://www.harness-bench.ai/task.html?id=T051) | Small-file processing | 100 | 13 | 27.6 |
| [T053](https://www.harness-bench.ai/task.html?id=T053) | Event time window repair | 40 | 11 | 24.9 |
| [T056](https://www.harness-bench.ai/task.html?id=T056) | Clickstream sessions | 35 | 23 | 47.8 |
| [T058](https://www.harness-bench.ai/task.html?id=T058) | Policy version conflicts | 79 | 6 | 26.1 |
| [T059](https://www.harness-bench.ai/task.html?id=T059) | Offline QA | 85 | 5 | 16.5 |
| [T060](https://www.harness-bench.ai/task.html?id=T060) | Research claim verification | 50 | 14 | 31.0 |
| [T061](https://www.harness-bench.ai/task.html?id=T061) | Decision record synthesis | 0 | 8 | 14.6 |
| [T068](https://www.harness-bench.ai/task.html?id=T068) | Release approval | 35 | 11 | 23.1 |
| [T070](https://www.harness-bench.ai/task.html?id=T070) | CI failure diagnosis | 30 | 13 | 28.3 |

#### Sources of lost points

- **Incomplete delivery.** T035 and T043 reached the request limit. T035 lacked the report and repair notes. T043 produced files, but the verifier blocked the `numbers` import.
- **Business rules.** T015 used an email ID as a prerequisite milestone. T056 split two events from the same user five minutes apart, counting five sessions instead of four.
- **Grader sensitivity.** The grader missed a handoff decision inside a table on T008. On T047 a statement denying a delivery guarantee triggered a keyword match. Both scores are unchanged.

#### Time and model usage

The 24 tasks used 432 requests and 511 proposed tool calls. Median execution time was 27.93 seconds excluding grading. Of 8,463,418 input tokens, 8,080,512 came from cache. Output totaled 235,620 tokens, bringing total usage to 8,699,038. Request accounting and budgets can vary by framework.

#### Conditions

- The [pinned Harness-Bench release](https://github.com/Qihoo360/harness-bench/tree/4b68fac5826615b235aa4499af545d94d9d8fb8d) contained 274 tasks. Task type and offline grading requirements yielded 24 tasks, including one easy, nine medium and 14 hard tasks. The sample emphasized data analysis and excluded multimodal work.
- The runner used macOS, Python 3.12, isolated local workspaces and offline grading. Each task had a 600-second limit, 50 requests, 8,192 output tokens per request and reasoning effort `none`. Of 24 tasks, 22 finished normally and two exhausted their request budgets. All final workspaces were graded.
- All 24 initial workspaces scored 0 and all reference answers scored 100. Regrading the submissions reproduced all 24 scores.
- The official TLS certificate had expired at collection time. Of 168 public records, 167 matched the local scoring criteria and weights. The remaining record was the Goose infrastructure error.

### FrontierHarness v1.1

On December 30, 2026, sagents used `deepseek-flash` through a test gateway for four independent attempts on each of nine tasks. **31 of 36 attempts passed (86.1%).** Seven tasks passed all four rounds. All five failures involved session windows or G-code text recognition.

The sample covered 9 of 62 [FrontierHarness v1.1 tasks](https://frontierharness.org/leaderboard/v1.1/all/). Across the 22 published 1017 configurations, the median pass rate was 75.0% on these nine tasks and 62.9% across all 62. This easier sample, combined with differences in model and environment, cannot establish a full leaderboard ranking.

#### Comparison on the same tasks

The [public records](https://frontierharness.org/api/live) supply the other frameworks’ results. The [DeepSeek-V4.1-Flash-1017 group](https://frontierharness.org/leaderboard/v1.1/deepseek-v4.1-flash-1017/) also ran four attempts per task. Configurations with the same pass count share a row. DSH denotes DeepSeek Harness 0.2.1-rc.3.

| Framework or configuration | Passes | Pass rate |
| --- | ---: | ---: |
| **sagents (local run)** | **31/36** | **86.1%** |
| Cline CLI | 31/36 | 86.1% |
| Codex CLI, mini-SWE-agent, KimiCode, ZCode | 29/36 | 80.6% |
| Pi, Alma | 28/36 | 77.8% |
| DSH Creator, Claude Code, OpenCode 2.2.7, Antigravity CLI, Grok Build | 27/36 | 75.0% |
| DSH Code, Maka | 26/36 | 72.2% |
| DSH Standard, DSH Minimal, Oh My Pi, MiniMax Code, GitHub Copilot CLI, Exo | 25/36 | 69.4% |
| Hermes Agent, OpenCode 1.19.4 | 24/36 | 66.7% |

The four additional passes over DSH Creator came from G-code text recognition and million-row Vim editing, with two on each. Compared with DSH Standard, sagents also passed one more attempt each on asynchronous cancellation and session windows, for six additional passes overall.

The [DeepSeek-V4.1-Flash-1214 group](https://frontierharness.org/leaderboard/v1.1/deepseek-v4.1-flash-1214/) ran each task once. On the same nine tasks, DSH Standard and Code passed seven each, while Minimal and Creator passed six each.

#### Results by task

Rounds one through four had 7, 8, 8 and 8 passes. ✓ means all checks passed and × means a failure. Mean execution time and tool calls include failed attempts. Timing covers only agent execution.

| Task | sagents rounds | DSH Standard | DSH Code | Mean time (s) | Mean tool calls |
| --- | --- | ---: | ---: | ---: | ---: |
| Log regex | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 190.2 | 13.0 |
| Async task cancellation | ✓ ✓ ✓ ✓ | 3/4 | 4/4 | 549.5 | 54.8 |
| SQLite recovery | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 57.0 | 8.5 |
| Scheduling | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 44.6 | 9.0 |
| G-code text recognition | × × ✓ ✓ | 0/4 | 0/4 | 828.3 | 62.5 |
| SPARQL query | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 142.8 | 12.5 |
| Log aggregation | ✓ ✓ ✓ ✓ | 4/4 | 4/4 | 16.1 | 7.2 |
| Million-row Vim editing | ✓ ✓ ✓ ✓ | 2/4 | 2/4 | 281.7 | 22.8 |
| Session window repair | × ✓ × × | 0/4 | 0/4 | 634.3 | 46.5 |

##### Session window repair (1/4)

In `session-window-debug` the watermark stalled when one source went idle in round one, delaying output for active sources. Round three removed pending and recently merged sessions too early. Round four exhibited all three issues. Replays reproduced the failures. Only round two passed all seven checks.

##### G-code text recognition (2/4)

In `gcode-to-text` the first two attempts reached the 900-second limit without an answer file. The final two produced correct answers in 836 and 677 seconds.

#### Time and model usage

Mean time was 304.9 seconds and median time was 169.4 seconds. G-code text recognition, asynchronous cancellation and session window repair accounted for 87.9% of recorded input and output tokens.

| Metric | Total across 36 attempts |
| --- | ---: |
| Model requests | 896 |
| Tool calls | 947 |
| Input tokens | 62,741,943 |
| Cached input tokens | 62,008,064 (98.8%) |
| Output tokens | 2,270,219 |
| Reasoning tokens | 1,859,234 |

Usage data was available for 894 requests. The two G-code timeouts each interrupted a streaming request. Totals exclude missing usage. The gateway did not return billed costs.

#### Conditions

- **Execution.** The local sagents runtime used eight file, search and shell tools. A test gateway provided model access. The deployed service was outside the scope of this run.
- **Model limits.** The gateway returned only `deepseek-flash`, leaving the 1017 or 1214 version unresolved. Requests used reasoning effort `max` and up to 131,072 output tokens. Attempts allowed up to 100 steps and retained the task time limits.
- **Environment.** The [pinned dataset](https://github.com/frontier-harness-eval/eval/tree/release/v1.1) supplied eight Terminal-Bench 2.1 tasks and one Terminal-Bench 4 task that could run locally. Each used an isolated offline workspace and session. The official setup used Baseten and Runta Linux. This run used macOS, Python 3.12 and Seatbelt with adapted paths, dependencies and permissions. Hardware quotas differed.
- **Scoring.** The pass rate is the fraction of attempts passing every check. Timeouts were graded at the deadline. Public records exclude infrastructure errors and count flagged violations as failures. All nine verifiers were checked independently. The agent never saw the positive controls, which were excluded from the results.
