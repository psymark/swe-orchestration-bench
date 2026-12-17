# swe-orchestration-bench

A benchmark that compares ways of orchestrating coding agents, so that adopting one rests on evidence.

## Language

### What gets compared

**Arm**:
One setup under test: an agent, its models and effort, what is installed in it and how it is asked.
_Avoid_: Workflow (the thing an arm runs), configuration, contender

**Arm file**:
The written definition of one arm.

**Built-in arm**:
An arm shipped with the bench that uses no skills, so every user has something to compare against.
_Avoid_: Built-in baseline, control, floor

**Baseline**:
The arm that the others in a comparison are measured against.
_Avoid_: Comparison arm

### Tasks

**Task**:
A frozen code repository with a spec the agent sees, hidden tests and a reference solution.
_Avoid_: Problem, instance

**Hidden tests**:
The tests that judge a trial and that the agent never sees.

**Reference solution**:
A known correct change for a task, used to prove that the task can be solved.
_Avoid_: Oracle, gold patch

**Feature**:
A part of a task that is accepted only when all of its hidden tests pass.
_Avoid_: Target, lane

**Tier**:
A task's size class: S, M, L or XL.

**Control task**:
A small task that every arm is expected to solve, run to show what orchestration costs when it can't help.
_Avoid_: Control (on its own)

**Suite**:
A named list of tasks.

**Tuning tasks**:
The tasks whose failures may be studied to improve an arm.
_Avoid_: Dev split (the value `dev` in a task file)

**Reserved tasks**:
The tasks that are never studied or tuned on, so they show whether an improvement carries over.
_Avoid_: Holdout split (the value `holdout` in a task file)

**Validation**:
Proof that a task can be graded: the reference solution passes, the untouched repository fails and results don't change between tries.
_Avoid_: Check (on its own)

**Calibration**:
Trials run before a comparison to learn whether a task can tell arms apart and what limits it needs. They are never counted.
_Avoid_: Pilot, smoke test

### Running

**Trial**:
One attempt by one arm at one task.
_Avoid_: Run, attempt

**Run**:
One launch of the bench, holding one or more trials of the same arm and task.

**Repetition**:
One of several counted trials of the same arm on the same task. Their number is k.
_Avoid_: Rep, retry

**Self-test**:
A test that proves one of the bench's own claims, above all its security claims.
_Avoid_: Check (on its own)

### Limits

**Usage window**:
A period, five hours or seven days long, in which a subscription allows a fixed amount of use.
_Avoid_: Quota (for one window), rate limit

**Window share**:
The percentage of a usage window that has been used.
_Avoid_: Points, window points

**API-equivalent dollars**:
What a trial's usage would cost if it were billed by the token. No money is charged on a subscription.

**Dollar limit**:
The most API-equivalent dollars one trial may use.
_Avoid_: Budget (on its own), dollar cap

**Window budget**:
The largest window share one trial may use before the bench stops it and scores what it built.
_Avoid_: Budget (on its own)

**Window probe**:
The bench's own reading of the usage windows just before the agent starts, which a window-mode trial counts its window share from.

**Kill**:
The bench stopping a trial at one of its limits, with the trial still scored.

**Quota stop**:
The bench stopping a trial, unscored, because a usage window is too full to go on or to start fairly.
_Avoid_: Quota kill

**Exit reason**:
Why a trial ended.

**Finish rule**:
The bench ending a trial as completed, not as a kill, when the agent has given its final reply and nothing has happened for the stall limit.

### Results

**Grade**:
What the hidden tests say about the code a trial produced.

**Resolved**:
A trial that passes all the hidden tests and was not killed.
_Avoid_: Solved, passed

**Score**:
How much of the work was done, from 0% to 100%: the share of features accepted, or on a task without features, whether the trial resolved it. An arm's score averages each task first, so every task weighs the same.
_Avoid_: Primary success, feature score, success rate, resolve rate (which ignores features)

**Points**:
The difference between two percentages, as in "B's score is 18 points ahead of A's".
_Avoid_: Score points, percent (for a difference)

**Tests passed**:
The share of individual hidden tests that pass. It is not the score.
_Avoid_: Partial score

**Scored trial**:
A trial with a valid result.

**Unscored trial**:
A trial without a valid result, because something other than the arm's own work ended it or its evidence can't be trusted.
_Avoid_: Failed trial, void trial

**Counted trial**:
A scored trial that is used in a decision. Calibration trials and extra trials are scored but not counted.

**Reliability warning (⚑)**:
A mark on an arm that has unscored trials its agent caused or may have caused.
_Avoid_: Flag

**Tamper flag**:
A mark on a trial whose change may have interfered with the tests. The trial is still scored.

**Claim**:
The agent's own statement that the work is complete or incomplete.

**Overclaim**:
A claim of completion that the hidden tests contradict.

### Deciding

**Decision rule**:
The conditions for adopting an arm, written before any counted trial.

**Gate**:
A condition that must be met before the decision rule can adopt or reject an arm.
_Avoid_: Check

**Decision**:
The outcome of applying a decision rule: adopt, reject or undecided.
_Avoid_: Call, no call

**Verdict**:
A report's one-line reading of the difference between an arm and the baseline.
