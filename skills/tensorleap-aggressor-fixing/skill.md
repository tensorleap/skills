---
name: tensorleap-aggressor-fixing
description: >
  Turn Tensorleap insights on a user's model into a short, approved plan
  of fixes, then run it. Use when the user asks to fix an aggressor or a
  failure mode, improve a failing insight, or decide what to do after a
  Tensorleap analysis.
group: tensorleap
version: 0.4.5
globs: ["leap.yaml"]
alwaysApply: false
tools: [claude, cursor, copilot, codex, windsurf, agents, devin]
scripts_dir: .tensorleap/scripts
reference_dir: .tensorleap/reference
---

# Fixing Tensorleap aggressors

## Flow

| # | Step | User |
|---|---|---|
| 0 | Preflight: skill files and server level | |
| 1 | Read: the analysis and the user's picks | picked in the report |
| 2 | Check the scoring | |
| 3 | Intake: one round of questions | answers |
| 4–6 | Targets: from the analysis | |
| 7 | Plan: targets, actions, protocol changes | approves |
| 8 | Run: train, check, decide the next step | approves each next step |
| 9 | Report | reads |

Reference A (levers) and Reference B (noise and wins) are looked up while
ranking, planning and judging results.

## Starting point

- The user already did what they could. The only reference is the model
  (or models) they bring.
- Aim for a win clearly larger than seed noise. A win just above noise is not
  worth presenting.
- Test data never enters training. Insights on test data pushed to
  Tensorleap may be used. Every number is compared against a noise reference
  and stated with its confidence.
- You write a plan, the user approves it, then you train.
- Numbers marked "about" are defaults: change them when the case calls for
  it and give the reason in the plan. The points above do not change.

## Words to use with the user

In user messages, use the plain wording below. Name a Tensorleap term
only once, at first use, and only when the user will see it in the
platform. Internal terms never reach the user.

| Our term | What we say to the user |
|---|---|
| Failure mode / aggressor | "A group of samples the model gets wrong for a shared reason." First use: "Tensorleap shows these as *failure modes*." |
| Insight | Platform term; name it once: "Tensorleap's *insights* (the groups it found)". |
| Training aggressor | "Most of this group is already in your training data, so adding more of the same data probably won't fix it." |
| To-label list | "Samples from your unlabeled pool that look like this group; labeling them should help the model here." |
| Label Next | First use: "Tensorleap's *Label Next*: samples picked to cover what your training data is missing, not tied to one failure." |
| Hybrid | "Both: the samples for these groups plus some general-coverage picks." |
| Lever | Never said. Name the action: "fix labels", "tune the threshold", "add data", "retrain with…". |
| Guard | "Your overall score must not drop." |
| Noise / yardstick | "How much the score moves when the same model is simply retrained. A real gain has to be clearly bigger than that." |
| Fetch similar | Never said. Describe it: "more samples like these". |
| Paired bootstrap / confidence | Say how sure we are in plain words that fit the case. |
| Comparison group | "The versions Tensorleap compares in turn, each with the one before it." Say "group of versions", never "group" alone, which here means samples. The one exception: in a line of the tool that you pass on, only the first "group" becomes "group of versions"; the later ones stay as the tool wrote them. |

## 0. Preflight

1. Run `bash {{scripts_dir}}/self_update.sh`. Exit 0: nothing to do. Exit 10:
   the skill's files were just refreshed; re-read this file and start over.
   Relay any `NOTE:` line to the user.
2. Run `bash {{scripts_dir}}/compat_check.sh 6`. A `WARNING:` line means
   this skill needs a newer Tensorleap server than the user has: tell the
   user what it says, then continue. It also turns off the recorded
   comparison (sections 8 and 9).

**Recorded comparison** (sections 8 and 9). With no `WARNING:` line and
`tl_compare_versions` listed, call it with the project and the version. The
server compares the version with the one before it and records the step in
the version's comparison group, which the analysis report shows as progress.

- `note`: one or two sentences on what this round changed, at most 300
  characters. `fixes`: one item per target of the plan (section 7) that is a
  failure mode of the previous version, by its id or number there, with what
  was done, at most 300 characters each. The team reads both in the report:
  write what was done, in the plain wording above.
- Report what the answer's `nextStep` says to report, the way it says: it
  decides what is named, failure modes included, and how the step's verdict
  is stated. Use the answer's own words (its `summary`, each failure mode's
  state as given) and no category of your own. Name the two versions. Don't
  build a sentence of your own from the two means in `group.step.overall`:
  each is over that version's own samples, while the change is measured on
  the samples both have. When `group.step.sharedSamples.reading` is there,
  follow it. Say that the counts of failure modes this version does not flag
  are over the whole group of versions, each as last measured, not this step
  alone.
- Give the report link when the answer has one (`version.report`). Otherwise
  its `nextStep` is the analysis report, where the progress shows: the next
  round writes it (section 8), and section 9 writes it for the final version.
- `offerNewGroup` in the answer: ask once, as multiple choice, giving its
  reason and what each choice does. Keep adding: this version stays in the
  group of versions. Start a new one: this version becomes the first of a
  new group of versions and is compared with nothing, the earlier history
  stays with the earlier versions and their reports, and the choice can be
  undone (they ask you; `group: continue` does it). Your recommendation
  first; inside a fixing run that is usually to keep the group, so every
  round stays in one progression. The question ends the message: the report
  link waits until the user has answered. Call again with the choice,
  `group: continue` or `group: new`.
- The user is never told a tool call. The answer's `changeGroup` is for you
  alone: the call that changes the group of versions, made only when the
  user asks. To the user say "ask me to start a new group of versions".
- After `group: continue` the answer repeats the comparison: don't report it
  again. One sentence that this version stays in the group of versions (the
  tool's own, when the answer has one), then the report link, if any.
- After `group: new` the answer has state `first`: give its `groupLine`,
  which names the group of versions left, and the link to that group's last
  report (`start.leftReport`) when there is one, then the report link, if
  any.
- An answer of `computing`: call again, as it says.
- Any other answer without a comparison (a refusal, the first version of a
  project): what it says, in one sentence.

Otherwise one line instead, "Ask me to compare it with the previous
version.", with no reload step and no error.

## 1. Read

1. The user's model version on Tensorleap (`tl_status`, `tl_list_projects`,
   `tl_list_versions`).
   **Free Tier: stop.** If `tl_status` shows a Free Tier license, fixing is
   not part of it: say so in one sentence and stop, before reading anything
   else.
2. The analysis export, `tensorleap-analysis/<version>/`, and its
   `fixing.json`: every insight with the analysis's checks, drop reasons,
   lever, fixability and rank. If either is missing (no analysis yet, or one
   from an older analysis skill), run the `tensorleap-analysis` skill first;
   it ends with the user's picks.
   - Work from `fixing.json`, `insights.json` and the `summarize` output.
     They hold every insight and sub-insight, carded or not.
   - The report's action items are input. The lever order (Reference A)
     decides.
3. **The user's picks.** Call `tl_get_insights` for the version. A pick is an
   insight that is `Approved` now and was not at publish
   (`statusAtPublish` in `fixing.json`), or one the user named in chat
   ("fix #3"). A picked card stands for the insights in its `covers` list as
   well. No picks: ask once which findings to work on, offering the top of
   the rank.
4. The platform directly, for what the export does not answer: `tl_query`,
   `tl_list_samples`, `tl_view_samples`, `tl_get_integration_code`.
5. The lessons: the ones that ship with this skill in
   `{{reference_dir}}/lessons/`, and the user's own in
   `<data dir>/fixing-lessons/` (section 9), if any. They are hints with a
   stated strength, never rules.
6. What an evaluation costs: the duration of the user's evaluation job
   (`tl_list_jobs`). Over about half a day is expensive. This decides how
   hard you work to avoid a re-evaluation (section 2) and when you stop
   (section 8).

If AI access is turned off for something you need, say what is missing and
never rebuild it another way.

## 2. Check the scoring

The analysis already ran the insight runs on slices (held-out data and
others) and stated its scoring assumption and any partial analysis
(`scoring`, `partialAnalysis`, `runs` in `fixing.json`). What is left for
you, because it needs the user or their predictions:

A problem here is not a stop. Report it in the intake message (section 3):
what you found, how you are working around it, and what a re-evaluation
would add. Before asking for a re-evaluation, try to work around it:
re-score from dumped predictions, or change the insight settings. Ask for a
re-evaluation freely when evaluation is cheap (section 1). When it is
expensive, work around it and say what the workaround cannot cover.

- **Partial analysis.** If `partialAnalysis` says only a subset was
  analyzed, ask how it was drawn. Recommend analyzing all of train only if
  you think it will add value, and say what it would add.
  Training-aggressor shares are shares of the analyzed set, and picks can
  only resemble groups that set holds.
- **Insight metrics against the user's KPI.** Not a routine step; it can
  also come up later, while looking at samples. Signs: members' predictions
  look right on the samples; many members sit just under a threshold; the KPI
  has no single threshold (AP, AUC) while the insight metric has one; the
  user scores after a post-processing step the integration lacks.
  - The analysis's `scoring` is the prepared answer for the intake
    (section 3), where the user confirms or corrects it.
  - After the intake, before section 4: where the user's way differs,
    re-score the group's members their way from dumped predictions.
  - A group that no longer fails there is a metric artifact: keep it out of
    the targets and say so.
  - A group that a threshold change recovers goes to A.2 A.
  - If the user has not fixed an operating point, report each target at
    two or three candidate settings.
  - If many groups change and re-scoring cannot cover them, ask for a
    re-evaluation with the user's settings before planning, weighed by
    its cost (section 1).

## 3. Intake: findings and one round of questions

One message, after sections 1 and 2. Open with what section 2 found and how
you are working around it. Then ask.

Ask as multiple-choice questions (the `AskUserQuestion` tool where it exists,
at most four per call, so split into two calls; otherwise numbered options in
text), your recommendation first. Prepare each answer before asking, so the
user mostly confirms. Ask again later only when a finding makes a new
question necessary, and say which finding.

- **Scoring and deployment.** Offer the analysis's `scoring` as the answer:
  "you score with X at threshold Y; is that how you deploy?"
- **Fine-tune or from scratch.** Recommend the one that fits what you see:
  their training code, how they retrained before, how large the data change
  will be. Give the reason; there is no default.
- **Another seed or an earlier run of the same recipe.** Only they know. Say
  the fallback: without one you use a bootstrap, which is rougher
  (Reference B).
- **Labeling budget.** Anchor it on the platform's to-label total across
  the picked findings (`toLabel` in `fixing.json`): "Tensorleap suggests
  about N samples to label for the findings you picked. Can you label N,
  fewer, or more?" The plan (section 7) splits the budget by target.
  If more is possible and there is an unlabeled pool (A.3), offer to add Label Next
  picks. If you believe the hybrid suits this case better, recommend it
  and say why (A.3).
- Only if section 2 found it: how the analyzed subset was drawn, and whether
  all of train can be analyzed.

## 4–6. Targets from the analysis

The analysis did the inventory, the drop and the rank: `fixing.json` has,
per insight, the checks (`worseThanAll`, `worseThanSameContent`,
`trainingShare`, `overfitting`, `labelProblem`, `overRepresented`), why it
has no card (`noCardWhy`), its lever, fixability and rank. The targets are
the user's picks (section 1), each with the insights in its `covers` list.

- **Look before you plan.** Open samples of each picked target before you
  assign its lever; check labels first. Follow the analysis skill's rules for
  looking: count the composition before describing the tail, the top-ranked
  samples are not a random draw, judge a label only when it is
  human-readable. If what you see disagrees with the analysis's lever or
  fixability, say so in the plan and give the reason.
- **A training aggressor a held-out run found again** (`heldOutRepeat` set).
  More data is a fix with lower confidence here. Before planning data for
  it, check the analysis's hypothesis; when its `verdict` is `unclear`, do
  the check yourself. Compare more training and validation members than the
  analysis could, and their metadata (`tl_query` on each split's members). Alike: more
  data of the same kind, medium confidence. Different: data of the kind the
  held-out members show. The plan states the hypothesis, the confidence, and
  how it sizes the labeling budget for this target.
- **A label that cannot be confirmed from the input** (no visible object, a
  different object, one label stamped on a whole burst) sends that block to
  A.1. Keep it out of the targets, and report the group's score with and
  without it.
- **A pick the analysis left without a target** (`noCardWhy`: under 1.2x,
  hard content, no single cause) can still be worked on when the user asks;
  say what the analysis found and what you can and cannot promise.
- **Other insight types (older evaluations only), if picked.** Out-of-Distribution and Domain Gap
  point to more data (A.3). Duplication or Data Leakage across splits
  inflates the KPI every comparison rests on: raise it to the user.
- **Overfitting flag.** A split imbalance is a recommendation to the user
  (we do not touch test); a lack of variation may be answered by
  augmentation or more data.
- **Small groups.** Groups too small to show a win above noise on their own
  (wide bootstrap interval on the user's model) stay in. Several failure
  modes are usually fixed together; judge them with the targets they are
  fixed with, and say that their own score cannot show a win.

## 7. Plan: targets and actions

One message, approved once. Open with your proposed targets and get them
confirmed together with the plan:

- the target insights: the user's picks (section 1), with any you would
  add or leave out and why,
- the metric and the guard (the global KPI must not drop),
- whether any group or slice matters more to the user than its share of
  the error suggests.

Then the plan as a table, one row per target:

| Target | What we will change | Data (platform pick / agent pick) | Expected gain against noise (Reference B) | Cost (training + evaluation time) | What we need from you |
|---|---|---|---|---|---|

- Below it, list the insights you did not choose, one line each on why.
- **Changes to the user's training protocol.** List every change you will
  make to how they train, beyond adding the approved data: sample weights or
  oversampling, epochs, learning rate or schedule, augmentation, the
  checkpoint rule, the loss, the input, the model. Give the reason for each.
  The approval of the plan is the approval of these changes; anything not
  listed is not changed.
- Cost: from the evaluation time (section 1) and the way you will train. A
  fine-tune is usually cheaper than a from-scratch retrain; when the user
  has not chosen, give both.
- Then ask once, as multiple choice: approve the plan as a whole, change it,
  or go through it failure by failure. On a change, update the table and ask
  again. Failure by failure: one target at a time, each approved, changed or
  dropped. If nothing is left, use the fallback below.

State which one you ran, fine-tune or from scratch; a fine-tune result is not
verified for a from-scratch retrain, and the other way round.

**When failure modes were found but no way to fix them can be argued with
confidence**, there is still a plan. First say what the gap is, as far as
the evidence shows. For example: the pool may hold too few samples like the
failing ones (more targeted unlabeled data is needed), the model may lack the
capacity to separate them, or the labels may not be learnable from the
input. Say what you checked and what you could not. Then say what is still
on the table: Label Next (if there is an unlabeled pool and a labeling
budget), and global post-processing (A.2 A) if you think it may work in this
case. Say plainly that these aim at a global-only win (Reference B), not at
the failure modes. With no unlabeled pool (A.3), the last step is a model change
(A.4): a specific one, or knowledge distillation. Stop only when none
applies.

## 8. Run: train, check, decide the next step

1. **Train** as approved: fine-tune or from scratch as agreed, with exactly
   the protocol changes listed in the plan (section 7) and none other. If a
   change turns out to be needed only now, stop, explain why, and ask before
   the run.
2. **Check it yourself before Tensorleap.** Score the global KPI and each
   target group, on its members as defined on the user's model, against
   the user's model on the same validation set, with the noise reference
   (Reference B).
3. **Decide the next step and get the user's approval** (multiple
   choice, your recommendation first): another training of the same fix, a
   different fix, or a Tensorleap evaluation of this model. Give the check's
   numbers with it.
4. **After a Tensorleap evaluation:** push the model as a new version of the
   same project, evaluate it with the user's settings, then repeat the
   insight runs on the same slices (`runs` in `fixing.json`). Only after
   those runs, record the comparison of the new version with the one before
   it (`tl_compare_versions`, section 0), with `note` and `fixes` taken from
   the plan table (section 7). Recorded earlier, a failure mode that a run on
   a slice found would read as no longer flagged. Match the new
   insights to the earlier
   targets by members, not by number. When a group returns with most of its
   members after a fix aimed at it, consider why before choosing again. Look
   at its remaining members. It may be a label problem (A.1), picks that were
   too few or sampled too lightly, or a group that more data will not move.
   Use your judgment and give the reason. The next round runs the analysis
   skill on the new version (a new `fixing.json`) and starts at section 4–6. No new intake; ask only if something
   changed (the labeling budget is used up, for example).

**When to stop.** After each training, if anything moved, another round is
justified. Moved means the global KPI improved beyond the noise reference
(Reference B), or a target group's failing members clearly dropped (about
10 % or more of them now pass). If nothing moved:

- evaluation cheap (section 1): stop after two rounds in a row with nothing
  moved;
- evaluation expensive: stop after one.

After three rounds, stop and regroup with the user if no further lever
looks viable, even when small things still move.

Every message that stops or changes course (a workaround in section 2, the
fallback in section 7, a stop here) has the same shape: the verdict, what
was checked, why we stop or switch, and what would change the answer.

## 9. Report

Against the user's model: global KPI, each target insight, the guard, the
confidence of each number, what was not done, and the next step. For a solved
insight that carries `automatic_tests`, offer the platform's regression test.
Then report the final version's group of versions, as `tl_compare_versions`
gave it for that version in section 8: it covers every round. If that
answer is no longer at hand, call the tool again with the project and the
version only. When the answer links a report of this evaluation, give that
link. Without the tool, section 0's one line.

Every decision is made on validation. At the end only, and only if the
user agrees, report the test KPI once as a final check; nothing is
decided on it.

Then write one lesson file in `<data dir>/fixing-lessons/`, in the format
`{{reference_dir}}/lessons/README.md` gives. The data dir is `data_dir` in
`~/.config/tensorleap/config.yaml`, or `/var/lib/tensorleap/standalone` when
that key is absent; it outlives skill updates, which replace
`{{reference_dir}}`. If the data dir does not exist on this machine, skip the
lesson and say so. Keep it anonymous: no user name, data, sample ids or file
paths; describe the task, the data type and what worked. Save it and leave
it; it will be sent to Tensorleap once that path exists.

Last, when no report was linked above and the user did not say they want none,
say in one sentence that you are now writing the analysis report of the final
version, where the progress shows and which they can send on, and start the
`tensorleap-analysis` skill on it without waiting to be asked. Without
`tl_compare_versions`, offer it instead.

## Reference A: Levers, in order

### A.1 Mislabels

- Raise mislabeled clusters first.
- Do not wait for a Mislabeled insight; current evaluations do not produce
  one. A near-zero block found in the slice check (`labelProblem` in
  `fixing.json`, or your own look in section 4–6) is enough to
  start this step.
- Run a small random audit outside the cluster to tell a local problem from a
  wide one. A wide label problem is the biggest gain and goes to the top.
- Give the user the candidate list to review and relabel; the Tensorleap
  MCP cannot change labels.

### A.2 Cheap checks

**A. Post-processing and inference (no training).** When an insight points to
it, or when you think it may help in this case. It involves no training, so
you may run it before proposing the plan if it takes up to about an hour, and
present the result in the plan. If it takes longer, put it in the plan as an
item.

- Dump predictions once. Try thresholds (global and per class), size or
  component filters, flip/scale TTA, detection matching and suppression.
- Fit on one half of validation, check on the other. Deployable rules only,
  never insight member ids.
- Re-score each target insight's members with the post-processed model if it
  takes under about half an hour. This model becomes the reference for the
  later levers.

**B. Training recipe (one retrain each).** Only for a specific finding in the
code that an insight explains: augmentation off, a train/inference
preprocessing mismatch, a poor checkpoint rule. One or two candidates.

### A.3 More data

- Guideline: insights that are not training aggressors, or whose members are
  under about 5 % of training.
  - An insight with `trainAggressor` true in `fixing.json` (the analysis's
    check 1) stays outside this guideline, unless a held-out run found it
    again (`heldOutRepeat`, above). On newer platforms it can still
    carry the platform's samples to label, always with 0 to acquire; that is
    expected, and the 0 does not mean enough were found. If you use them,
    handle them like any insight's (the rows below: view and report;
    remove only unusable picks). An insight the platform flags
    (`is_train_aggressor`) but the analysis cleared (`trainAggressor`
    false) is inside it. Its 0 to acquire is set
    by the platform, not measured: plan acquisition only where the analysis
    card recommends collecting more data for it, and size it from the
    evidence, not from that 0.
- The unlabeled pool, for the platform's picks and for Label Next, is the
  version's `unlabeled` samples plus its `additional` set, by default.
  The integration's preprocess decides what counts: an additional set it
  declares (`tl_get_integration_code`) is in the pool, and the platform
  leaves out the samples a synthetic-data run added. If the preprocess
  declares no additional set, the version's additional samples all came
  from synthetic runs and are no pool. An integration that sets
  `leap_analysis_configuration.use_additional_set_as_unlabeled_candidate=False`
  leaves the additional set out (the integration code shows it); with no
  `unlabeled` samples either, there is no pool. A declared additional set
  alone is a pool, unless the integration opts out.
- Use the labeling budget from the intake (section 3). Choose first and give
  the reason: only the to-label picks for the target groups, only Label Next,
  or both (the hybrid). Label Next needs an unlabeled pool. It ranks by
  coverage, not by failure; say so when you present it. The hybrid was the
  best recipe on one classification dataset. Present it as a suggested
  practice, not a proven one.
- The platform's to-label list is the base and is presented as a Tensorleap
  result: the insight's `fixing_samples.csv` rows marked `recommended` in
  its `suggestion` column (every row when the file has no such column).
  The platform has already decided how far to spread these picks: it
  spreads them only when its own ranking is redundant for the insight, and
  otherwise keeps the ranking. Do not thin, re-rank or re-spread them,
  near-duplicates included: a close group of picks can be deliberate,
  serving failing samples that sit close together. View the picks and
  report what you see (for example a burst from one scene, time, camera or
  source) without changing the list. Remove a pick only when it is clearly
  unusable (corrupt, blank, or not the kind of input the model is used on,
  such as a test pattern or an image from an unrelated dataset); refill each
  from the next ranks, the rows whose `suggestion` is `additional`, in file
  order (the `state` column can also say `additional`: that is the
  sample's data split, and a `recommended` row with that state is one of
  the platform's picks); report how many were removed and why. Do not add
  picks of your own.
- Zero to label: the platform searched one latent space and found no
  candidates precise enough. It does not mean the pool has none. Raise the
  insight as "needs targeted labeling" and say this. It may also go to A.4.
  Expanding the list with fetch similar is untested; do not do it as a
  default. Use it only when the failure mode looks very coherent.
- A failure-mode insight with no `aggressor_fixing` payload
  (`insights.json`): the platform listed no picks (no unlabeled pool, the
  additional set excluded from it, or an evaluation on an older platform,
  which listed no picks from the additional set or for groups it flags
  `is_train_aggressor`). Do not say it searched
  and found none. Other insight types never carry a payload.
  The zero-to-label line above is only for a payload whose count is 0. A
  payload that counts samples to label while its `fixing_samples.csv` is
  missing (listed under the export's `skipped`) is neither: the list was
  withheld.
- For a sub-insight, take the picks from its `aggressor_fixing` list,
  not from its Analyze view, which does not show them (reported bug).
- The output is a labeling list. Training waits for the labels, and new labels
  are spot-checked first.
- In the retrain, sample the new to-label picks more often than the rest;
  propose the weight in the plan (section 7) as a protocol change. They are few, and at plain weight they may not move
  their group. This is not the oversampling of A.4.
- Detection and segmentation only: background images (no objects) need no
  labels. Screen them with the model at low confidence and add them in a
  small share (about 5 %).

### A.4 Oversampling, augmentation, other

Last, and at most one such run in a plan. No known recipe: propose only what
you can back with a stated mechanism on a cause you verified on samples.

- Targeted augmentation, when a transform can imitate the cause.
- Oversampling, only if (a) held-out members fail beyond their class or
  content mix, (b) training members fail beyond theirs, (c) the labels are
  learnable from the input. One run at a moderate dose (x5 to x10, group
  under about a third of draws).
- Larger changes: a loss term, a different input resolution (often helps
  segmentation of small or thin structures), a different model input, an
  architecture change. Propose them like any lever, with the mechanism and
  the cost (usually a from-scratch retrain), and run them once the user
  approves. Compare against a from-scratch retrain of the current recipe.
- **A model change, when there is no unlabeled pool (A.3).** The last step of the
  ladder. Name the exact change, never "a bigger model": the S variant to L,
  ResNet-50 to ResNet-101, YOLOv3 to YOLO11. Knowledge distillation from a
  larger model is also on the table. It is a protocol change (section 7).

## Reference B: Noise and what counts as a win

**Noise, cheapest first**

1. Another seed or earlier run from the user (one pair is rough; say so).
2. Otherwise a bootstrap on the single model, for the plan's yardstick.
3. After training: paired bootstrap, ours against theirs, same validation set.
4. A confirmation seed of our recipe is a suggestion to the user, not a
   required step. Extra seeds are expensive.
5. Baseline seeds only if the user asks.

Head-to-head against another solution: no seeds, paired bootstrap on the same
validation set.

**Wins**

- **Aggressor win (the main claim):** the global KPI rises and the target
  insight improves on its members as defined on the user's model. When a
  large share of the members change (missed to found, for example), that is
  clear in itself. No more runs needed.
- **Global-only win:** an improvement of the global KPI that is large enough
  is a win. Judge "large enough" against the noise yardstick: the interval
  above zero, and the gain well beyond what a rerun could give. Say how you
  judged it. Suggest one extra seed run to validate it; it is the user's
  choice, not a condition.
- **Group fix with a small global cost:** not a win. Report it as the
  user's call.
- **From-scratch retrain, aggressor up, global flat:** say the group gain may
  be partly a new-seed effect and offer one control run.

## Known limits (for maintainers)

- Sub-insight picks: the Analyze view does not show them (reported bug);
  A.3 works around it.
- How the user reviews and relabels (A.1): a candidates list plus a
  review page is not built yet.
- How lessons return to Tensorleap is not decided.
- An HTML version of the plan (section 7) is planned.
