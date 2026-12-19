---
layout: default
title: Agent Package Optimization (RSI)
parent: Applications
nav_order: 4
lang: en
ref: v2-applications-RSI
---

{% include lang_switcher.html %}

# Agent Package Optimization (RSI)

Server also exposes `POST /api/agents/{agent_id}/rsi/runs` for `instructions` and package-owned `skills`, with history/results, cancellation, checkpoint resume and explicit application guarded by the original package reference. Experiments reuse the managed package inventory and continue after HTTP disconnection. Candidates never activate automatically. The initial host uses isolated local workspaces, without MCP/A2A, teams or process execution. See [Server RSI](../../../app/v2/server/README.md#server-rsi) for requests, storage and recovery constraints.

RSI evaluates and improves a supplied Agent package over a configured number of rounds, using an existing model and host-bound capabilities. It does not train model weights or automatically replace the original Agent. Use the independent Python API or launch a background job from Desktop Agent settings.

Server Web exposes RSI from an Agent card or its saved configuration. It supports experiment setup and dataset import, history, stop/resume, scores and case results, version diffs, result downloads, and manual application. Candidates from an older experiment cannot overwrite a changed Agent configuration.

## The loop

1. Supply a package, authorized goal, editable scope, and suites. A test-design Agent can generate missing suites. Single-turn tasks and bounded multi-turn conversations are supported.
2. Independently generate and fix validation questions (24 by default, configurable); generate training questions separately. The next round adds configured cases only when no shared case regressed or every training case passes; otherwise the current suite stays and regressions are repaired first. Fixed rules validate the case protocol, required fields, IDs, splits, and execution bindings; no dataset preflight Agent runs by default. Invalid generated cases go back to the generator for bounded repairs; failed drafts never enter the formal suite, and original responses are retained.
3. Run the baseline in fresh target Sessions. Independent evaluation Sessions judge each case against its rubric and actual execution evidence.
4. The tuner uses training feedback to propose in-scope changes; validation measurements are host-only. Fixed rules validate the candidate before execution; no candidate semantic-review Agent runs by default. The baseline snapshot remains unchanged; a candidate can rewrite the complete package system-prompt file, reorganize it, remove duplicates, and resolve conflicts. Appending `Optimization guidance:` is no longer mandatory. Fixed rules check authorized scope, file and configuration structure, capability bindings, Skill metadata, and resource limits; concrete errors go back to the tuner for at most `max_edit_repairs` repairs in the same round, after which the candidate is recorded and rejected. Preserving business rules, responsibilities, and permissions is a tuning principle and evaluation criterion; passing fixed validation does not prove semantic correctness.
5. Every candidate runs all accumulated training cases and fixed validation cases. New cases are not backtested on historical versions. Acceptance uses only the fixed validation mean (the validation objective when built-in resource scoring is enabled), with the existing `min_improvement` threshold. Training scores remain diagnostic feedback and do not contribute to acceptance. New training cases retain their execution and diagnosis without changing the selection denominator. Sufficient validation improvement permits acceptance despite individual regressions. Training regressions remain repair targets; validation measurements, regressions and selection scores remain host-only.
6. Confirm target success with a fresh full evaluation, or stop for stagnation, round limits, or deadlines. Retain the stronger package and complete history even without verified stable success, but do not recommend or automatically apply it. Human-only test observations are independent and do not gate convergence.

Desktop defaults to 12 human-only test cases, configurable from 0 to 100. They run on the baseline and each retained version, with train/dev/test curves and per-question matrices. Test Sessions and storage are separate: no test material enters tuning requests, acceptance, selection, or stopping. Test failures appear as measurement errors.

Every internal Agent invocation uses a fresh Session. Tuning receives training evidence, retention status and parent identity, never validation aggregates, pass counts, anonymous per-question scores, score history or mixed selection scores. Validation questions, original IDs, answers and diagnoses also stay hidden. The external RSI MCP is a user-delegated review interface, separate from internal tuning inputs. Compact, detailed, history and version reads expose train/dev grades, per-case diagnoses, executions, regressions and mixed selection metrics; `rsi_questions` exposes train/dev questions. Compact summaries explicitly name `baseline_training`, `selected_training`, `baseline_validation` and `selected_validation`; detailed reads retain per-case evidence. Test data, reference-answer fields, credentials and raw internal calls that cannot be classified by split remain excluded. Review results are not automatically fed into the internal tuner. If an external Agent uses dev feedback to guide further optimization, that dev set participates in development rather than independent final evaluation. The host still uses validation for selection, growth scheduling and convergence; retention and scheduling outcomes remain indirect feedback. Repeated selection on validation scores does not establish unseen-task quality; freeze candidates before an external measurement, as described in the [τ-bench experiment protocol](TAU_BENCH.md). Explicit `validation_case_count=None` preserves the historical fixed-suite and optional final-evaluation path for legacy SDK clients. This feedback boundary changes the recovery engine fingerprint; old runs require their original engine or a new experiment, rather than replaying old dev-bearing requests into the new protocol.

Custom scorer `details` are stored alongside the fixed grade for independent diagnosis. File mode puts scoring components and assertion rationales in `scorer.json`, referenced by `context.json`. Evaluation must distinguish actual failure criteria from advisory checks using the scorer's declared basis; it cannot invent grading conditions. These details are not sent to the target or simulated user, and dev/test visibility remains unchanged. The Python scorer v1 subprocess protocol retains its existing `details` field rather than adding host-internal fields inside `grade`.

If restricted file evaluation stops at an explicit `loop.repeated_pattern` user-input pause, a trusted host can authorize up to two analysis repairs with `restart_file_evaluator=True`. Repair explains the loop, rereads evidence, and writes an assessment without rerunning completed target execution or scoring. Human-only test uses the same local evaluation authorization. Approval pauses, permission pauses, and unknown side effects are outside this repair scope. File reads use approximately 8 KiB pages and still require complete coverage.

## Checkpoint recovery

The progress area's **Token usage** shows cumulative reported consumption for the whole experiment, grouped by execution, evaluation, question generation, tuning, review, and user simulation. Expanding a group shows input, cache hits, output, total, and cache rate. Input includes cache hits and total is input plus output; the cache rate divides cumulative cache hits by cumulative input instead of averaging per-call rates. Scorer model calls and internal diagnosis count as evaluation; independent test calls count toward the total without exposing questions to tuning. Every actual call that reports usage, including retries, is counted; responses reused by recovery are not counted twice. Old experiments are backfilled from available logs and marked incomplete; unreported usage is never assumed to be zero. New Desktop experiments do not call candidate or dataset review Agents, and fixed-rule validation consumes no model tokens; review usage already recorded in old experiments is preserved.

Launch parameters persist with the experiment record, so failures or interruptions do not clear the configuration. Reopening the evolution page restores the previous experiment's goal, case counts, rounds, limits, scope, models, scorer, and imported dataset version; background polling never overwrites a configuration being edited. **Start evolution** after changes creates a new experiment, and the original experiment's frozen configuration stays unchanged.

Experiment history supports right-click **Delete**, which removes the entry after confirmation. Queued or running experiments must be stopped first; the backend checks both status and active jobs. Deletion is a marker recording the operator and time; original configuration, run logs, Agent versions, and datasets are retained, and old scores or case counts do not change. Deleted entries cannot be resumed.

Desktop offers **Resume evolution**. The backend endpoint is `POST /api/v2/agents/{agent_id}/rsi/runs/{run_id}/resume`; stdio MCP exposes `rsi_resume`. Recovery retains the same run ID and version history. External benchmark mirrors must resume through their original host, not a Desktop service without the business-tool bindings.

SDK recovery uses `resume_from=old_journal_path` and a new `journal_path`. Initial and resumed calls must share a `recovery_binding_id` derived by the trusted host from model routing, sampling, permissions, and test bindings. The original package, goal, question configuration, editable scope, and stopping rules must match.

Recovery preserves version identifiers and original grades for completed cases without reexecution or regrading. Completed internal model responses are reused. A single-turn case with completed target execution resumes only its interrupted evaluation. Multi-turn execution records `dialogue_execution_completed` and persisted target-call references; `dialogue_execution_scored` separately checkpoints its score. Interrupted diagnosis reruns diagnosis only; interrupted scoring completes only missing scores. Rejected assessment JSON is recorded as `evaluation_response_rejected` and is never reused as a valid decision.

Incomplete conversations or unknown tool outcomes raise `OptimizationRecoveryRequired` by default. Only a trusted host proving that the environment is disposable and real external side effects cannot be duplicated may set `restart_incomplete=True`; the tuner cannot authorize it. An incomplete conversation then starts in a fresh Session, without replaying old simulator decisions or intermediate assessments, and follows the target's new responses. Completed cases, executions, and grades still reuse their checkpoints.

Interrupted internal Agents with tools also require reconciliation by default. A frozen host binding restricting a role to read-only operations can explicitly authorize `restart_readonly_roles=("tuning",)` with a `recovery_binding_id`. This neither adds tools nor relabels unknown writes as reads. The current Desktop tuner edits files using `file_read`, `file_write`, and `file_update`, so it is not read-only. `restart_package_editor=True` declares a private round directory, read-only assessment inputs, and no process permission: unfinished edits are rebuilt from the retained version, and completed edits restore the actual journaled package snapshot. The target receives no additional tools.

`restart_file_evaluator=True` similarly declares private directories, read-only inputs, and no process permission for each evaluation call. Only unfinished local assessment output is recreated; completed target execution is not repeated.

Retryable native-model transport errors, including `model.provider_transient` and `model.stream_incomplete`, are not zero-score training samples. An `invalid_provider_response` interruption after a successful connection, and the same structured error carrying the exact message `response stream could not be completed` before the first content, are treated as transport errors too; explicit HTTP 400/401/403, unknown error messages, and authentication errors do not become automatically retryable. Desktop checkpoints the journal and resumes after backoff, for at most 12 consecutive recoveries, with waits from 2 to 60 seconds. Permanent configuration errors retain a failure record. Existing evidence remains readable during waits, and manual interruption preserves the resume entry.

## Independent diagnosis and repeated-case comparison

Evaluation, tuning, and review receive the host's execution semantics. In the default deterministic runner, a text-only response without tool calls normally ends the current Run; tool-call and model-response steps are not two user turns. Rewritten procedures must preserve policy ordering, cannot schedule required actions after the final reply, and cannot assume the user will send an extra “continue.” Missing information or authorization still requires clarification.

Assessment files and native Run status are validated separately. For explicitly authorized local file evaluation, a known repeated-response pause may retain a valid output only with complete actual-read receipts and valid structure and references; the native paused status remains recorded. Missing evidence or invalid output still requires correction.

When human-only test uses an external scorer, a later diagnosis failure preserves the fixed grade and execution and records the diagnosis error. A complete mean requires valid scores for all questions and planned repetitions. Missing grades are not zero-filled, and failed diagnosis is not marked complete. Scored execution is not rerun or resampled, and test material remains outside tuning. When Desktop resumes a cancelled or interrupted test checkpoint, it reuses completed records (including zero scores) by original round, version, case, and repetition, and runs only missing executions. After optimization completes, **Continue testing** in Desktop or `POST /api/v2/agents/{agent_id}/rsi/runs/{run_id}/resume-tests` completes the originally declared independent tests. This entry verifies the owner, original configuration, and model bindings; it never starts tuning or changes version selection or the optimization report, and cannot add test sets afterwards.

Without an external scorer, eval grades and diagnoses the evidence. With one, a trusted host can supply synchronous or asynchronous `authoritative_grader(case, observation)` returning `OptimizationGrade` to `optimize()`. Eval independently analyzes execution but cannot change the host's grade.

Diagnosis includes causes, evidence indices, actionable instruction/Skill/tool/procedure suggestions, established facts versus hypotheses, and evidence coverage. Long records are analyzed in contiguous segments and synthesized without treating truncation as complete evidence. Full diagnosis remains in reports and journals.

Desktop uses a separate file workflow: actual conversation and tool records are read-only `inputs/conversation.json`; version instructions and grading context are in `inputs/context.json`; enabled Skill and generated-tool resources are `inputs/configuration-NNN.md`. Context records source paths and the executed package hash. The initial user message contains only entry paths, input hashes, and the output protocol. Eval reads all input with `file_read` and writes `assessment.json` with `file_write`. The framework checks coverage, JSON structure, field constraints, and evidence references and writes `validation.json`. Large reads return complete-line structured previews with the actual `end_line` and next start, counting only delivered lines. A chat reply cannot replace the output file. Invalid output allows at most two repairs with the original evidence and rejection reason, without rerunning the target. Train/dev assessments and human-only test remain separate; tuning can read only categorized training analysis.

File mode uses one assessment input per complete conversation rather than separate framework-created diagnosis segments. Eval may page through the file. Conversations are simple message arrays with `role`/`content`, tool names/arguments/results, and optional timestamps. Each repetition is stored separately, without nested trials, runtime metadata, or duplicate scores. Runtime state, retries, and audit events stay in the framework audit records. Legacy score-completion mode still grades each turn; `dialogue_completion=user` grades once after full execution and diagnoses once using that version's actual instructions. Unscored intermediate turns have `grade=null`, not an invented zero. SDK callers without file tools retain the inline protocol.

**Open optimization folder** opens the experiment root with a navigation `README.md`. Private assessment files are under `evaluations/round-NNN/<case-key>/trial-NNN/<input-hash>/`; categorized training evidence and packages are under `workspace/iterations/`; human-only test stays in `human-test/`, outside tuner access.

When repeated training executions disagree, eval compares complete records to identify successful steps, the earliest failure branch, and reusable interventions. It checks policy and actual tool outcomes rather than making every action in one success mandatory. Before each tuning round, eval synthesizes evidence-backed training priorities for the tuner.

With journaling enabled, `iterations/round-000/`, `round-001/`, and later round directories preserve independent snapshots. `input/training-evidence/` holds the parent evidence used for tuning; `evaluation/training-evidence/` holds actual candidate results; `proposal.json` and `decision.json` hold changes and acceptance. Unexecuted candidates have no fabricated results, and reused evaluations are identified. Host-only validation numbers remain in `validation-scores.json`; they are never copied into the tuner editor evidence. Test material is excluded, original journals remain authoritative, and upgrades do not delete old directories.

Training evidence has an entry index and `mixed/`, `failed/`, and `passed/` groups. Per-case `index.json` links `case.json`, individual `execution-NNN.json` records, `assessment-NNN.json`, and available `comparison.json`. `case.json` retains input, rubric, mode, and optional user context so greeting-only starts have a complete scenario, but excludes reference answers and environment grants. Undisclosed facts and future intent do not imply target knowledge or user authorization and must not become concrete production answers. Cases are stored once, not repeated inside every execution. Read unstable and failing cases first, using successes to preserve working behavior. Validation, test, and direct reference-answer fields stay outside training folders. In file-edit mode the entry is `evidence/training-evidence/index.json`, with paths relative to `evidence/`.

Evaluation separates original responsibilities from candidate instructions. Individual diagnosis, repeated-execution comparison, default model scoring, and training-priority synthesis receive an independent `original_policy`. Candidate restrictions do not automatically become immutable business policy. Compliant but unsuccessful runs may support explicitly labeled hypotheses with conditions and counterevidence, without inventing errors, authorization, or revised scores.

Suite review asks whether a dialogue has a legal path through information gathering, clarification, confirmation, and execution. Initial questions need not contain later confirmations or facts obtainable by authorized tools. Policy scope is interpreted using complete paragraphs, operation sections, parameters, and state transitions. Text-supported consistent interpretations preserving every explicit obligation may leave ambiguity as an advisory note. Irreconcilable goal/policy conflicts, unavailable required facts, and explicit general restrictions still block execution. High model scores, reference actions, and tools accepting a request cannot override prohibitions.

The training entry includes an `experience` path to `experience.md`. Tuning reads cumulative experience before current evidence and returns reusable lessons, conditions, evidence, and hypotheses in `experience_notes`. The host builds the document from actual acceptance and training outcomes, excluding validation/test questions, reference-answer fields, and private rejection reasons. Experience is not part of the production package. Rejected and unevaluated attempts are labeled rather than treated as retained capabilities. Each round preserves its input experience snapshot, a read-only editor copy, and its final cumulative snapshot. Recovery rebuilds experience from journaled round records, not mutable files, without limiting it to the last four rounds.

New Desktop experiments register `runtime/rsi/<run-id>/workspace/` as a project workspace. Run records return `workspace_id` and `workspace_path` for existing workspace APIs. Each round contains:

```text
workspace/iterations/round-001/
  input/training-evidence/          # 调优时的父版本执行评估
  editor/
    package/
      manifest.json                # Agent 配置
      dependencies.json
      files/prompts/rsi-system.md  # 初始为 inline 时生成；已有路径保持
      files/skills/<name>/SKILL.md
      files/tools/rsi/<name>.json
    evidence/training-evidence/    # 编辑器可读，不可写
  version/package/                 # 校验后封存的完整候选包
  version/package-hash.txt
  evaluation/training-evidence/   # 该封存版本的实际执行评估
  proposal.json                    # 框架从文件导出的差异，非第二个编辑入口
  decision.json
  experience.md                    # 本轮结束后的累计调优经验
```

Tuner file tools are bound only to that round's `editor/`, with no process permission. They cannot modify other rounds, sealed versions, original journals, or hidden evaluation material. Package files are authoritative; the final response supplies rationale and separate experience notes. The framework checks configuration and resource changes, seals the candidate after fixed-rule validation, and executes the same bundle in an isolated directory. The next round starts from the retained version. Rejected versions remain recorded but do not become parents. The original listed Agent changes only after explicit application.

New τ-bench hosts use the same directories and protocol. Ordinary resources such as MCP source can enter authorized package paths, but saving source does not bind a runtime. Current Desktop/τ hosts support new Skills and restricted pure tools, not arbitrary MCP-source builds, stdio launch, and version binding. Those need separate host integration. Old experiments cannot silently resume with the new editing protocol; preserve evidence and start a new experiment, reusing verified identical baseline execution when appropriate.

Conversation cards follow their own newest messages, pause when manually scrolled upward, resume at the bottom, and respect reduced motion. `input_visibility=opaque_fixture` declares internal task routing, withholding bubble content until real conversation evidence exists. Frontend polling uses `compact=true` to omit duplicated low-level events, tool copies, and internal requests while retaining conversations, scores, diagnosis, and diffs. Default APIs, journals, and assessment files retain full evidence.

Important executions from recently rejected candidates are under `attempts/round-N/`: failures, unstable cases, new cases absent from the parent, and locally improved paths on the current comparison metric. Entries link same-case analysis, regressions, and `training_improvements` metrics. Overall rejection does not make every step useless; local improvement does not establish overall benefit or causality. Unchanged passing parent traces are not duplicated. Dev-specific rejection details stay private, and rejected proposals are not presented as retained versions.

When the host explicitly binds read-only `file_read` and a workspace, tuning context includes only entry indices and priorities. Desktop/τ use `tuner_workspace` to persist full training evidence outside the package's 256-file/4 MiB quota; the host binds file tools to that directory. SDK callers without a persistent directory can still bundle small evidence. Without authorized file access, budgeted inline feedback remains the default, without implicit tool grants. Invalid diagnosis format or length permits two bounded repairs preserving original responses, without target reruns or numeric score changes. Diagnosis and priorities also receive editable scope to distinguish repairable Agent behavior from immutable environment faults.

Validation measurements and diagnoses remain available to the host and human UI, but never enter tuning inputs. Independent human-test material never enters training-priority synthesis.

## Python API and editable scope

See the [complete API and examples](https://github.com/ZHangZHengEric/Sage/blob/main/sagents/v2/optimization/README.md). `AgentPackageTestGenerator` independently generates reviewable suites; callers can provide `OptimizationSuite` and `OptimizationFinalSuite`.

`optimize(..., rounds=10, optimization_scope=("skills",), constraints=...)` restricts editable parts: `instructions`, `skills`, `tools`, `budgets`, and `resources`. Scope does not grant file or capability access; constraints separately authorize editable files, new paths, tools, Skills, and budget fields. New external names need working authorized host bindings; package Skills and pure tools can be explicitly authorized as below. Tool implementations, model routes, credentials, policies, and flow definitions stay protected.

Desktop uses fixed-rule validation only and builds no candidate or dataset review Agent. SDK hosts that explicitly supply `suite_reviewer=OptimizationAgent(...)` can still opt into extra model semantic diagnosis; the evaluation Agent is no longer reused automatically. Hard validation and semantic preflight are separate: protocol, required fields, duplicate IDs, splits, environment bindings, and scorer self-test errors block before execution and report the field or case ID. Model judgments about missing information, unsolvable cases, or policy conflicts are diagnoses only and must state evidence, impact, and uncertainty. Imported fixed suites still run with their original cases and scorer after a rejection is recorded, without rewriting `approved=false`. With semantic preflight enabled, generated drafts go back to the generator for bounded repairs (`SuitePreflightPolicy.generated_repairs`, default 2); failed cases are quarantined from formal training. If no valid required initial set remains, `OptimizationSuiteReviewRejected` with its `review` and `call` is kept, rather than deleting the exception to fake a valid experiment. Transport failures, invalid model responses, and runtime errors keep their own exceptions.

Importing `sage.rsi.dataset/v1` in Desktop creates an immutable dataset version. During semantic diagnosis, **Human review and decide whether to create an exclusion version** shows the original case, grading requirements, evidence, and impact; the reviewer then enters the defect type, reason, and evidence and explicitly confirms. Low scores, failures, instability, and temporary model inability are not exclusion reasons. Original cases are never physically deleted; exclusion markers record the case ID, reason, evidence, authenticated operator, time, and source dataset version. The tuning API offers no exclusion capability and cannot change cases, denominators, or grading criteria through proposals.

Confirmation only creates a new revised-set version and fills it into the pending launch configuration; it never starts, cancels, or changes the current experiment. The page shows original, excluded, and participating case counts, along with the basis used by the current experiment and the pending version. Full original test targets still use the original count as denominator; revised-set scores cannot be labeled as complete official-set scores. Doubts found in the current experiment are stored only as diagnosis records; applying a revision requires a new experiment, and old results and frozen denominators remain.

Each launch freezes the dataset version, participating IDs, exclusion records, and preflight policy; together with model, environment, and scorer bindings they participate in recovery validation. Recovery never adopts later dataset versions or accepts drift in snapshots, exclusion lists, or preflight policy. Preflight policy changes are engine changes, so old experiments must resume with the original engine. Dev/test questions, processes, and diagnoses stay out of tuning evidence, and detailed reads through model-side MCP also hide them. Dataset version metadata gives the optimizer only statistics and summary bindings of the full human basis; original test data and exclusion evidence remain in human interfaces.

Human interfaces use `POST /api/v2/agents/{agent_id}/rsi/datasets` to validate and import, `GET .../datasets/{version_id}` to view original data and exclusion markers, and `POST .../datasets/{version_id}/revisions` to create a new version with `confirmed=true`, an explicit source version, and concrete evidence. Launch requests select the immutable version through `dataset_version_id`; these three data-management capabilities are not registered as tuning or RSI MCP tools.

Import runs deterministic validation immediately and stores a `validation` report. After a successful import, the dataset details dialog opens automatically, showing total cases, train/dev/test counts, single-turn/multi-turn counts, multi-turn limits, reference-answer counts, coverage tags, and environment-tool checks. **View details** remains available for the pending version or an old experiment's frozen version; the dialog supports search by ID/content, split filters, and viewing original cases, rubrics, context, reference answers, and exclusion records. Errors point to fields or cases, and failed imports create no version. The report separates passed, not applicable, and not yet checked; scorers still need their own self-test, and environment bindings are revalidated at launch. Doubts such as empty multi-turn context are only prompts for human review. Sample cases and diagnoses are for users only and never enter tuning inputs.

`result.iterations` contains the baseline and valid candidate packages, changes, reviews, and available tests. Invalid proposals remain recorded without executable packages. Optional `journal_path` records progress and partial failure evidence; aborted runs have no normal result or automatic replay. Model feedback bounds diagnosis excerpts and history while preserving caller-visible records. Hosts must also set token/resource budgets and deadlines; excerpt limits are not total prompt budgets.

## Creatable capabilities and repeated evaluation

Hosts can set `OptimizationConstraints(allow_skill_changes=True, allow_skill_creation=True, allow_tool_changes=True, allow_tool_creation=True)` and select `skills`/`tools` in scope. `skill_definitions` maps names to complete versioned `SKILL.md` files; `skills` lists enabled names, without predeclaring every future name. Creation grants apply only inside packages, not to credentials, networking, or processes.

`tool_definitions` creates bounded pure JSON-expression tools with arithmetic, comparison, branching, `filter/map/sort` (`item` is the current element), and `length/sum/at`. Collections are limited to 256 items and execution to 20000 expression steps. They handle retrieved data, sorting, and checks without arbitrary code or external side effects. Existing business tools remain host-bound.

Prefilled `OptimizationCase` can include `reference_answer`. Eval receives it and the fixed rubric; targets receive only input and simulated users only user context. Training references may inform feedback; dev references and feedback remain hidden from tuning; test belongs to the independent human observer. Hosts must validate references rather than treating unverified model answers as truth.

`evaluation_repeats=3, evaluation_aggregation="mean"` selects using the three-score mean and preserves every execution and assessment. `passed` still requires every repetition to pass for reliability and stable success. Default `minimum` retains conservative legacy aggregation. `refresh_incumbent=True` remeasures the retained package after the candidate passes fixed-rule validation, avoiding indefinitely reusing lucky scores. Hosts supporting seeds can read shared trial identifiers from `OPTIMIZATION_TRIAL`.

With a complete fixed training suite, supply `suite` and `grow_training=False` to use all cases from baseline. Independent dev and overall-improvement selection remain. When growth is allowed, training challenges are added by default according to the regression gate. These are generic SDK options rather than benchmark-specific rules.

Growth and acceptance are independent decisions. Regressions use score drops or pass-to-fail changes on shared training cases and host-private dev cases; validation improvement can still be accepted, but unrepaired regressions pause growth. Regressions of a rejected candidate also pause growth in the next round, and existing cases are still fully remeasured. A round without complete measurement cannot count as "no regression". All training cases passing is an exception, but it must cover the current complete training set, not an old subset. New failures in stability remeasurement also count; independent test results do not. The pause reason is recorded in `training_growth_deferred`; `training_growth` in tuning requests only says whether growth happens and gives training statistics, never dev regression counts or pause reasons. A pause does not prove a training regression, so the tuner should decide the next step from existing training evidence. Recovery rebuilds the same growth decisions.

Trusted local hosts can use `examples/v2/desktop_optimization_mirror.py` to mirror external journals into Desktop history. Curves, matrices, processes, and diffs reuse production components. External versions stay read-only when they need uninstalled business tools. Mirroring is one-way observation and does not expose test scores to tuning.

## Desktop history and confirmation

Agent settings provide separate **RSI** and **Version history** entries. RSI contains background runs and candidates; Agent history contains manually saved or explicitly applied configurations. Unapplied candidates remain inside their run.

Leaving a page does not stop the sidecar job. Reopening shows persistent progress, answers, and review findings. Sidecar exit marks unfinished jobs interrupted; new local experiments can resume the same record, reusing completed cases, diagnosis, question-generation responses, tuning, and review decisions while preserving the original journal.

Optimization never changes the active configuration. Preview a version, select **Use this version**, and explicitly confirm. Backend fingerprint checks reject overwriting changed configurations, unfinished candidates, and semantic-review failures. Completed alternate iterations show whether final evaluation was performed.

Desktop supports simple Agents, native tools, temporary workspaces, and host sandbox limits. MCP is limited to explicit `sage.rsi.case/v1` stdio-isolated fixtures; arbitrary external MCP, Shell fixtures, and non-simple Agents are unsupported. A single sidecar persists jobs, with user recovery and explicit transient-model automatic recovery, not distributed takeover. Recovery verifies the model, Agent configuration, evaluation settings, and engine fingerprint. Disposable Desktop test workspaces allow unfinished local execution to restart; generic SDK hosts must reconcile unknown external outcomes. See the [Desktop implementation guide](https://github.com/ZHangZHengEric/Sage/blob/main/app/v2/desktop/README.md#rsi-与-agent-版本).

## Real-model experiments

The opt-in [domain benchmark](https://github.com/ZHangZHengEric/Sage/blob/main/examples/v2/optimizer_domains.py) reads an explicit `--catalog` JSON model catalog using `openai-responses` and makes billable calls. It exports original and candidate packages, suites, model/Session evidence, reviews, and comparisons. Credentials resolve only in memory; output directories must be new. It never activates a production Agent.

On 2026-10-12, Skill-only and tool-selection experiments each reached 3/3 final cases. Joint scope also reached 3/3 but changed only a Skill, so simultaneous instruction/Skill modification was not demonstrated. All used four proposal rounds with no new changes after the first accepted version. Skill/tool tests reused old final cases and measure regression; the clarified joint run used newly sealed cases. Preserve failures and review rejections; small samples do not establish general reliability.

### Offline reproducibility

To audit the saved [τ-bench retail dataset](../../assets/benchmarks/tau-retail-rsi.json) from the [historical τ-bench retail report](TAU_BENCH.md) without model calls, API keys, fees, or live logs, run the Python standard-library check below from the repository root. It validates raw `measurements` rows against the fixed 40-task [upstream retail test split](https://github.com/sierra-research/tau2-bench/blob/fc0055dc4e0a316c3f83133267fbd6faaa770992/data/tau2/domains/retail/split_tasks.json) (`trial 0–3` mapped to archived `seeds 20261021–20261024`) and exits nonzero before printing totals if any duplicate, missing, malformed, or unexpected entry is found:

```bash
python3 - <<'PY'
import json
from collections import Counter, defaultdict

# Pinned upstream retail test split (40 IDs):
# https://github.com/sierra-research/tau2-bench/blob/fc0055dc4e0a316c3f83133267fbd6faaa770992/data/tau2/domains/retail/split_tasks.json
TEST_TASKS = (
    "5", "9", "12", "17", "18", "26", "27", "32", "33", "36",
    "38", "39", "40", "42", "45", "49", "51", "53", "55", "56",
    "60", "61", "62", "64", "65", "68", "70", "71", "74", "77",
    "79", "86", "90", "94", "97", "100", "101", "102", "108", "111",
)
TRIAL_SEEDS = {0: 20261021, 1: 20261022, 2: 20261023, 3: 20261024}
EXPECTED = {(t, tr, s) for t in TEST_TASKS for tr, s in TRIAL_SEEDS.items()}
ARMS = ("test-baseline", "test-candidate")

rows = json.load(open("docs/assets/benchmarks/tau-retail-rsi.json", encoding="utf-8"))["measurements"]
cells, problems = defaultdict(dict), []
for r in rows:
    trial, seed, reward = r.get("trial"), r.get("seed"), r.get("reward")
    key = (str(r.get("task")), trial, seed)
    valid_ids = type(trial) is int and type(seed) is int and key in EXPECTED
    valid_reward = isinstance(reward, (int, float)) and not isinstance(reward, bool) and reward in (0, 1)
    if not valid_ids or r.get("phase") not in ARMS or not valid_reward:
        problems.append(f"unexpected row {key}: {r.get('phase')} reward={reward!r}")
    elif r["phase"] in cells[key]:
        problems.append(f"duplicate {r['phase']} row {key}")
    else:
        cells[key][r["phase"]] = reward == 1
problems += [f"missing {a} row {k}" for k in sorted(EXPECTED) for a in ARMS if a not in cells[k]]
if problems:
    print("problems:", problems)
    raise SystemExit(1)

print("problems: none")
for a in ARMS:
    ok = sum(cells[k][a] for k in EXPECTED)
    every = sum(all(cells[(t, tr, s)][a] for tr, s in TRIAL_SEEDS.items()) for t in TEST_TASKS)
    print(f"{a}: pass^1 {ok}/{len(EXPECTED)} ({ok / len(EXPECTED):.3%}), passed every repeat {every}/{len(TEST_TASKS)}")
label = {(True, True): "both passed", (False, True): "candidate win",
         (True, False): "candidate loss", (False, False): "both failed"}
print("paired trials:", dict(Counter(label[cells[k][ARMS[0]], cells[k][ARMS[1]]] for k in EXPECTED)))

def pass_counts(t):
    return tuple(sum(cells[t, tr, s][arm] for tr, s in TRIAL_SEEDS.items()) for arm in ARMS)

changes = [(t, *pass_counts(t)) for t in TEST_TASKS]
print("lost all-repeat pass:", [(t, b, c) for t, b, c in changes if b == 4 and c < 4])
print("gained all-repeat pass:", [(t, b, c) for t, b, c in changes if b < 4 and c == 4])
PY
```

On the checked-in file, it prints `problems: none`, `test-baseline: pass^1 120/160 (75.000%), passed every repeat 23/40`, `test-candidate: pass^1 133/160 (83.125%), passed every repeat 26/40`, and `{'candidate win': 28, 'candidate loss': 15, 'both passed': 105, 'both failed': 12}`. Note that the separate `Default gpt-6.1-sol` reference row in the historical report is not stored in `tau-retail-rsi.json` and comes from the original experiment artifacts rather than this file. This check audits a saved historical evaluation only: it does not rerun τ-bench, establish an equal-budget comparison, or prove general RSI effectiveness.

The task-level output shows why the all-repeat total alone is not enough. Six tasks newly passed every repeat, but three stopped doing so: task 27 went from 4/4 to 2/4, task 49 from 4/4 to 3/4, and task 60 from 4/4 to 0/4. The archive does not say which workflows are critical for your deployment. If a workflow must keep passing, define that requirement before you inspect the held-out results.

### Responsibilities of prompts, Skills, and tools

Skill names should name the reusable capability actually implemented, in concise lowercase hyphenated form showing the action and its object or domain; avoid optimization-process containers such as `rsi-guidance`. New Skill YAML headers contain `name` and `description`, describing what the Skill does and when to load it; the body defines preconditions, inputs, steps, result checks, and failure handling. Directory name, `name`, manifest bindings, and `load_skill` references must agree; renaming updates them together and removes old resources. Desktop no longer presets generic candidate names; the tuner chooses capability names within its authorized scope. Whether a name fits the actual procedure is a tuner writing requirement, not an extra model judgment; the framework checks consistency of declared metadata names, descriptions, and bindings and still accepts legacy Skills without YAML headers. Frozen historical versions stay unchanged.

The system prompt holds persistent rules, priorities, Skill triggers, and completion checks. Skills hold on-demand multistep procedures with inputs, branches, tool use, validation, and failure handling. Tools implement verifiable computation or controlled actions. Skills follow Voyager-inspired reusable and composable capability principles: descriptive names, clear prerequisites and observable completion, parameterized entities and values, and actual available dependencies, without invented tools, cycles, or copied exploration traces. Inspect real tool output, handle missing input, empty results, errors, and state changes, and define clarification, stopping, and recovery conditions. Never blindly replay unknown external effects. Failures identify bad decisions; successes help preserve working capabilities. Production prompts must exclude case answers, optimization commentary, and patch history, and must not turn one successful trace into an unconditional procedure.

File editing derives internal `system_prompt` differences from actual files; the tuner need not return them. Legacy SDK `system_prompt` fully replaces text, is mutually exclusive with `instruction_guidance`, and remains scope/permission/length constrained. Omitting it preserves the current candidate. New Desktop/τ experiments disable legacy append mode; old records remain unchanged. Experimental candidates still require explicit user application.

## Custom scoring and execution diagnosis

Built-in scoring defaults to **Quality**, preserving selection behavior. Explicit alternatives are **Quality and cost**, **Quality and latency**, and **Quality and token usage**. Desktop exposes them in scorer selection; MCP `rsi_start` uses names such as `builtin_scoring="quality_cost"`; SDK/API use `BuiltinScoring`. Resources come from actual target execution, not model estimates, and exclude tuning, generation, and evaluation overhead.

Each repetition records full-Session input, output, cached-input and reasoning tokens, cost, and `usage_reported`. Native runners read usage increments at execution boundaries from persistent events. Continuing a Run after user input adds only new usage; conversation turns are summed without duplication. Cached input is already included in total input. Missing or partial provider usage is not zero; token mode requires explicit `usage_reported=True`, including custom runners. Original values stay in existing audit and assessment records.

Efficiency selection uses `quality × (1 - weight + weight / (1 + usage / reference))`, default weight 0.2 and references of one host-reported cost unit, 60 seconds, or 10000 input/output tokens. SDK/API configuration is frozen into the recovery fingerprint. Zero quality cannot gain points by being cheap. Explicit efficiency modes permit tradeoffs, but goals and stability still use quality and pass state. Shared-case weights and repeat aggregation remain unchanged. Reports retain `grade.score`, `objective_score`, `score_metrics`, and round-level selection deltas; human-only test measures quality. Cost mode fails when real cost data is unavailable. External scorers can provide quality before the host applies the chosen efficiency mode.

Without a custom scorer, internal eval grades and diagnoses. With a Python scorer, `score(request)` owns rule checks, model judging, and numeric grades. The framework supplies standard data and evidence, validates the result, and offers a direct ModelProvider proxy using Sage adapters and concurrency budgets, without a separate host model-grading route. Eval still analyzes causes, strengths, unstable paths, and improvements but cannot change scores or pass states. Exceptions, timeouts, or explicit nonapplicability never fall back to internal scoring. Numeric scores drive selection/convergence, while test remains human-only. See the [dataset and scorer protocol](https://github.com/ZHangZHengEric/Sage/blob/main/evaluation_datasets/README.md).

Python files with the same name are versioned by source hash, never overwriting scorers bound to historical experiments. Importing identical content reuses the existing version; changed content creates and selects a new version. The selection list distinguishes same-name entries by short hash and shows first import time, self-test status, and a latest-version marker; old records without a time show "import time not recorded". Reimporting old content neither changes its first import time nor reorders it as the latest version.

### Dialogue completion

`dialogue_completion=user` lets the simulated user continue until scenario completion, inability to proceed, or the turn cap, followed by one scoring call and one diagnosis. Intermediate turns store execution only. Default `score` retains score-based completion. Dialogue identity combines the initial input with user context, so different scenarios sharing a greeting are not duplicates. Training and human-only test share simulator boundaries; targets see only actual user messages.

The page distinguishes scoring, diagnosis preparation, assessment repair, and recovery wait using actual phases and counts unfinished calls. Failure or cancellation closes a call; recovery wait does not keep old execution tasks active.

When an isolated Desktop training call times out or fails during execution, it resumes automatically from the audit checkpoint instead of ending the experiment on the first failure. Execution, question generation, scoring, diagnosis, tuning, and review keep their existing isolation and recovery grants; completed executions and saved scores are reused, and unfinished private editing/evaluation work is prepared again. Ordinary calls get at most 3 extra recoveries, and classified transient model transport errors at most 12; budgets are counted separately per round, role, case, and repetition, with backoff of 2, 4, and 8 seconds up to 60 seconds. Permission denials, frozen resource or configuration mismatches, unknown external side effects, and user cancellation are not bypassed by this mechanism. Exhausted retries still save the checkpoint and error metadata without private content, and never fabricate scores.

Default internal scoring must also diagnose full execution. A file containing scores only is invalid; inline evidence indices must reference the supplied simple conversation array, not nonexistent runtime events. External scoring remains the sole numeric authority.

Human-only test stores content-free error stage/code separately for execution, scoring, and diagnosis. Retry only explicit transient transport failures, never valid zero scores. Scoring/diagnosis retries reuse execution and existing scores. Tool-free internal roles are safely restartable; file roles require declared private-directory isolation, and target-dialogue restart requires an explicitly disposable simulated environment. SDK defaults grant neither write-role restart nor target restart. Exhausted errors stay errors, not zero-filled or silently omitted samples.

### Independently uploaded user simulators

Question generation / dataset import, user simulation, and scoring are three independent modules. The question generator explicitly produces the initial
user question `input`, user background and goal `user_context`, `mode=single_turn/dialogue`,
`max_turns`, plus `dialogue_completion`, grading rules, and environment. A single-turn case can still involve many internal tool steps.
User background goes only to the simulated user; grading rules and reference answers go only to evaluation.

The **User simulator** page uses the built-in RSI implementation by default; **Import user simulator** uploads Python separately for selection from the list.
Like scorers, versions bind to user, Agent, source, and dependencies; historical experiments keep their own selection.
A Python module and built-in custom instructions are mutually exclusive. The tau implementation is in
[`evaluation_datasets/tau_bench/user_simulator.py`](https://github.com/ZHangZHengEric/Sage/blob/main/evaluation_datasets/tau_bench/user_simulator.py).

A module exports `reply(request)` or a `USER_SIMULATOR` base-class instance returning standard `can_continue`,
`message`, and `rationale`, with `stop_reason` required when stopping; optional `state` is passed only within the current conversation.
It calls the current RSI internal model through `user_simulator_runtime.get_model_provider()`, sharing global and
per-round concurrency budgets without receiving remote keys. Import requires continue and stop self-tests; model self-tests use recorded responses,
and import neither starts RSI nor calls real models. With `dialogue_completion=user`, scoring happens only after the simulator ends or
turns run out, and ending does not by itself mean passing. See the [complete guide](https://github.com/ZHangZHengEric/Sage/blob/main/sagents/v2/optimization/USER_SIMULATORS.md)
for the protocol, uploadable examples, and ModelProvider usage.

### Next-step verification and mechanism experiments

Default eval first answers "what should be verified next": it separates Agent-controllable decisions, environment, simulated user, grading doubts, and
infrastructure problems, and keeps counterevidence and successful behaviors to protect. The training summary uses `next_action` to choose testing one mechanism,
supplementary measurement, reporting a measurement problem, or no edit. Without a supported mechanism, the current version stays; successful strategies are not forcibly rewritten.

A candidate with changes must submit an `experiment` before evaluation, declaring one main mechanism, the retained version hash, conditions,
edit locations, the gap in existing rules, expected observations, conditions that support/refute/leave it undecided, training and protection cases, and
regression risk. The host checks version bindings and case boundaries and stores the experiment card, actual changes, candidate content, and real measurements;
acceptance does not mean the causal hypothesis holds. Candidates without changes need no fabricated experiment card.

New training cases first run on the retained version, with complete results stored in a separate `training_challenge` phase, before the tuner
decides whether to edit. New cases are never deferred until after editing, and existing failures are never overwritten. The interface's supplementary mean uses complete
retained-version results rather than replacing the overall score with partial scores of new cases. Recovery distinguishes supplementary and candidate execution.

Long environment tasks can set the per-execution deadline through the start API's `call_timeout_seconds`, default 240 seconds,
shared by training and independent test; the overall deadline is still bounded by the host limit.
