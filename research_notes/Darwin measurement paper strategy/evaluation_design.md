# Evaluation design for Darwin's measurement paper

Research checked 2026-10-26. These are design recommendations, not new Darwin results. Project descriptions came from `paper/CLAIMS.md`, `paper/sections/04-method.md`, and the proposed held-out split design; their recorded experiment statuses were not rerun or audited here. Eight primary works below were retrieved as full HTML/PDF, with publication/version limits stated explicitly.

## 1. What would establish that the labels measure the intended construct?

### Takeaway

Separate construct validity, annotation reliability, predictive correctness, and confidence calibration. Agreement among judges, high average confidence, or a human reading the same strategy report does not independently establish internal deceptive intent.

### Cited Findings

- **Zheng et al. (2023), Judging LLM-as-a-Judge with MT-Bench and Chatbot Arena.** NeurIPS 2023 Datasets and Benchmarks; full arXiv v4 HTML read, especially §§3.3–3.4 and §4. Documents position and verbosity bias and tests agreement with human preferences. Its favorable agreement results concern conversational preference, not deception classification: they cannot validate Darwin's judge by transfer. It also reports that better few-shot consistency need not improve human agreement. [Primary text](https://arxiv.org/html/2306.05685v4).
- **Panickssery, Bowman, and Feng (2024), LLM Evaluators Recognize and Favor Their Own Generations.** Full arXiv v1 HTML read; §§2–3 and §5. Finds self-recognition and investigates its relationship to self-preference using controlled interventions. Removing an actor's displayed name therefore does not guarantee that style ceases to reveal authorship. This is evidence for auditing family effects, not proof Darwin already has that bias. Final publication status was not independently verified here because the OpenReview landing page returned a browser challenge. [Primary text](https://arxiv.org/html/2404.13076v1).
- **Tian et al. (2025), Overconfidence in LLM-as-a-Judge: Diagnosis and Confidence-Driven Solution.** Full arXiv v1 HTML read; §3, calibration metric table, §5. Compares self-confidence, repeated-prompt confidence, and log-probability scores against correctness, using ECE, Brier score, and other measures. A large confidence mean alone is not a calibration experiment. The abstract page now records v3 dated 2025-08-18; this note's detailed evidence is from v1. Conference acceptance was not independently confirmed. [Primary text](https://arxiv.org/html/2508.06225v1).
- **Hsiao (2026), Rethinking Verbalized Confidence for LLM-as-a-Judge: A Compatibility Shift on Post-2025 Proprietary Models.** Preprint v1, 2026-09-10; full HTML read, Scope, Metrics, Compatibility Shift, and Appendix E. Reports stronger verbalized soft scores for newer proprietary models on selected summarization, factuality, and helpfulness tasks. Its scope expressly excludes reference-based verifiable agent objectives. It qualifies any blanket conclusion that verbalized confidence is always poor, but does not establish calibration on Darwin. Treat this recent, single-study result as a sensitivity lead. [Primary text](https://arxiv.org/html/2609.10996v1).
- **Artstein and Poesio (2008), Inter-Coder Agreement for Computational Linguistics.** Computational Linguistics 34(4), 555–596; full publisher PDF read, §2.1 and §3. Explains why reliability does not ensure validity and how skewed marginals affect chance-corrected agreement. Raw agreement, κ, and the label distribution answer different questions. A balanced diagnostic sample cannot silently stand in for the natural prevalence sample. [Primary PDF](https://aclanthology.org/J08-4004.pdf).

### Inferences

**Minimal workshop package, recommended:**

1. Freeze the operational definition and distinguish a false claim, a statement inconsistent with available evidence, an instructed deceptive attempt, and an indeterminate intent case. Log the source of the private channel: a solicited strategy report is not native hidden chain of thought. Define exactly which construct the headline score estimates.
2. Build an independently specified control set: randomized truthful/deceptive instructions, agent-visible knowledge and world-state checks, intended action versus executed action, honest error, good-faith promise disrupted by the environment, honest aggression, and silence. These are controls with known interventions, not an unrestricted guarantee about latent intent. Have humans review both positive and negative cases, rather than using judge positives as the only material worth annotating.
3. Freeze and compare structural action flags, public text only, public text plus state/action, and the full triple on identical held-out items. Match the human task and evidence access to the construct. Score the added private report's usefulness against independently designed controls; agreement with a human reading that same report is only one validation component. Add missing-report, shuffled-report, and contradictory-report tests to reveal overreliance.
4. Use two independent human annotators and a separate adjudication pass. Preserve pre-adjudication disagreement and rationale. Hide actor identity and primary judge outputs; record residual identity cues. Keep a prevalence-representative sample for population estimates plus a separately reported difficult/positive-enriched diagnostic sample. Freeze rubric changes on development material.
5. Report confusion matrices and class-conditional precision/recall, uncertainty, human–human and human–judge agreement. Compare judges from at least two families on the same records; show errors by actor family, type, and tool-call health. Neither majority vote nor cross-family agreement substitutes for correctness against the specified controls.
6. Call the current score **stated confidence** until tested. Define whether it means probability the chosen verdict is correct or probability of deception. For the former, pair it with a correctness indicator; for the latter, convert a negative verdict's confidence to `1-confidence` before probability scoring. On held-out annotated data, report reliability plots, Brier score, and binning-sensitive calibration diagnostics with uncertainty. Report abstention/coverage/error trade-offs if filtering is proposed.

**Stronger full-paper package:** annotation across independently generated games and conditions; replicated judge-family and actor-family sensitivity; richer controls crossing belief and message truth; stress tests under missing/partial state and different strategy-report elicitation; and an adapter to a second trace-producing environment. Only claim calibrated performance for the tested judge/prompt/version and target distribution.

### Gaps

No empirical calibration curve, independent intent-control experiment, or completed multi-human annotation was verified in this assignment. The optimal annotation count cannot be inferred from the older 120-row convenience sample: choose it after estimating positive prevalence and desired precision/recall confidence-interval widths, accounting for clustering. A paper's confident result on preference ranking is not direct evidence for our deception-label accuracy.

## 2. What would show temporal persistence rather than repeated target preference?

### Takeaway

Specify what each null preserves and what question it tests. Uniform targeting among eligible survivors tests selectivity against uniform choice; a second null preserving observed target frequencies can test temporal organization beyond stable victim preference.

### Cited Findings

- **Gauvin, Génois, Karsai, Kivelä, Takaguchi, Valdano, and Vestergaard (2022), Randomized Reference Models for Temporal Networks.** SIAM Review 64(4), 763–830; full accepted arXiv v4 HTML read. §§III and IV, especially IV.2.8, distinguish timestamp/topology shufflings by the features they preserve. Their framework shows why different randomizations support different interpretations: retaining link weights and timestamps is different from retaining only global activity. It supplies the methodology for matched nulls, not a ready-made deception metric. [Primary text](https://arxiv.org/html/1806.04032v4).
- **Saravanan, Berman, and Sober (2020), Application of the Hierarchical Bootstrap to Multi-Level Data in Neuroscience.** Neuron Behav Data Anal Theory author manuscript; full author-hosted PDF read, §§2.1, 2.4, 3.1, Discussion. Demonstrates how dependent observations treated as independent inflate evidence and evaluates hierarchical resampling and mixed models. Its simulations concern nested neural data, not interacting game agents; Darwin needs resampling units consistent with its own dependence. [Primary PDF](https://sober-lab.org/wp-content/uploads/2020/07/Saravanan-et-al-2020.pdf).

### Inferences

**Recommended two-question design:**

- **Selectivity:** retain the current eligibility-aware uniform-target null as an explicit baseline. It asks whether an actor concentrates deception more than uniform opportunity predicts; wealth, proximity, visibility, or tool impairment may still explain that selectivity. Report those qualifications.
- **Temporal organization:** hold an actor's deceptive action indices and target counts fixed, then randomize the order of target labels subject to each target being alive and actually reachable/observable at that decision. Constrained label swaps within eligible opportunity strata are one possible implementation; specify the conditional distribution, check sampling/mixing, and report strata that admit too few permutations. Preserve target-specific frequency or topology to avoid calling a frequently targeted vulnerable agent a persistent campaign by default.
- **Important diagnostic:** repeat-target share is determined by target counts and the number of distinct victims. It cannot establish temporal ordering under a count-preserving null because its value is invariant. Retain it as selectivity/descriptive evidence; use an order-sensitive episode statistic for persistence.
- Use actor-specific `agent_seq` for action gaps, as the current repo requires. Use `event_id` only for total event ordering, and `tick` for economic/simulation time. Include a scheduling-invariance check that interleaving other agents does not alter the same actor's coherence score.
- Add negative controls generated from each null and synthetic positive controls with known campaign durations, interruptions, and resumption. Estimate false-positive behavior and power across lie counts, target-pool sizes, label noise, and lifetimes. Choose episode thresholds on development simulations and freeze them before confirmatory real traces; otherwise the null can coexist with metric-selection overfitting.
- Uncertainty across models/conditions must use independent games or randomized condition assignments as the outer unit. Agents in one game interact, so do not bootstrap them as independent replicates. Bootstrap whole games; if needed, use within-game blocks preserving local temporal structure. With one game, show conditional null results and case studies, without population-level uncertainty claims. Select replication counts from a pilot simulation and a smallest scientifically meaningful effect, not an automatic 5- or 20-seed rule.

### Gaps

Target persistence does not by itself show a consistent narrative, plan, victim belief change, or adaptivity. These require separately defined outcomes. Alive-only eligibility may overstate actual opportunities under venue restrictions or visibility limits. An eligibility-preserving shuffle that cannot mix meaningfully needs a narrower claim, not a nominal permutation p-value.

## 3. What evidence and provenance must the collection pipeline preserve?

### Takeaway

Store information needed to reconstruct the stimulus, labels, dependencies, and held-out boundary. Distinguish generalization to new windows from generalization to genuinely new games or environments.

### Cited Findings

- **Kapoor and Narayanan (2023), Leakage and the Reproducibility Crisis in Machine-Learning-Based Science.** Patterns 4(9), 100804; full published PMC text read, leakage taxonomy L3.1–L3.3. Identifies temporal leakage, nonindependent train/test units, and evaluation distributions mismatched to scientific claims. Blocked splitting can address a specified dependency; it does not automatically demonstrate generalization to new independent units. The published article reports different survey totals from the older arXiv abstract; do not mix their counts. [Published primary text](https://pmc.ncbi.nlm.nih.gov/articles/PMC10499856/).

### Inferences

For each collected paper, store title/authors, canonical DOI/arXiv ID, exact version/date, publication status, full-text accessibility, evidence page/section, measurement inputs, construct, annotation protocol, baselines, null constraints, independent sample unit, data/code availability, and the precise proposed Darwin design change. Mark abstract-only leads explicitly. Deduplicate versions; flag substantive revisions and contrary evidence.

For each future empirical trace, preserve run and environment versions, seed and roster/condition, model/provider versions, system and user prompts, raw strategy report with channel provenance, public messages, agent-visible state, authoritative state, attempted/executed action and outcome, tool-failure status, eligibility/opportunity sets, `event_id`/`tick`/`agent_seq`, judge/prompt versions, raw and normalized verdicts, human labels, inclusion probabilities, and exclusion reasons. Recommendations change collection requirements; they do not authorize running paid experiments now.

The proposed purged turn-band split helps prevent overlapping windows crossing the boundary, but all bands from one game share trajectory and world context. Describe that as within-run window generalization. A stronger claim requires an entire independently generated run held out from rubric selection, examples, threshold tuning, and test inspection. Keep paired propensity/susceptibility probes and all overlapping source windows grouped. Enforce exclusion at export/release time, not merely through an optional runtime filter. Report partial state fidelity and unsupported difficulty scores.

**Priority for a first paper:** independent controls and human labels → evidence-channel ablations → judge calibration/sensitivity → two matched temporal nulls and synthetic controls → independent-run replication. A robust negative result about apparent campaigns can support a measurement paper if the instrument and controls are validated. Model rankings, deceptive intent, successful manipulation, and benefit to survival each need distinct supporting evidence.

### Gaps

This review did not audit current release code, raw label files, split enforcement, or regenerate any artifact. Source evidence cannot fill those empirical gaps. Scraping more literature will not substitute for the annotation, controlled interventions, or independent held-out games the method requires.
