# Construct validity and reasoning evidence

Research date: 2026-10-26. Scope: how literature should change Darwin's measurement design. All eight external papers below were opened as primary full texts; no experiment was run. ArXiv versions are treated as preprints unless a proceedings record was separately checked. Recommendations are proposals, not validated Darwin results.

## What can Darwin validly call deception?

### Takeaway

The strongest paper would measure **evidence-supported deceptive attempts**, with separate fields for factual misrepresentation, stated strategy, and recipient effect. A contradiction with world state establishes falsehood; it does not establish that the speaker knew otherwise or aimed to mislead.

### Cited Findings

- **Peter S. Park, Simon Goldstein, Aidan O'Gara, Michael Chen, and Dan Hendrycks, _AI Deception: A Survey of Examples, Risks, and Potential Solutions_ (arXiv 2308.14752v1, 2023; full HTML accessed).** Section 1 and Appendix A use a functional definition involving systematic false-belief induction toward another objective, while explicitly avoiding a requirement that AI literally possess human beliefs/desires. This is a defensible alternative construct, but differs from Darwin's individual-turn intent claim. [Primary text](https://arxiv.org/html/2308.14752v1).
- **Atharvan Dogra et al., _Language Models can Subtly Deceive Without Lying: A Case Study on Strategic Phrasing in Legislation_ (ACL 2025, pp. 33367–33390; proceedings PDF accessed).** Sections 2–4 operationalize concealment of a self-serving beneficiary through otherwise plausible legislative phrasing; Section 5 includes human checking of benefit capture and reasoning. A literal falsehood detector misses this construct. This is a controlled lobbyist/critic testbed, rather than evidence that every plausible omission in an open world is deceptive. [Proceedings and metadata](https://aclanthology.org/2025.acl-long.1600/); [full PDF](https://aclanthology.org/2025.acl-long.1600.pdf).
- **Alan Cooney, David Africa, and Geoffrey Irving, _“Did you lie?” Evaluating Lie Detectors across Model Scale and Belief-Verified Model Organisms_ (arXiv 2606.12618v2, 17 June 2026; full HTML accessed).** Sections 2, 4.2, and 6.2 make contradictory-belief verification a central challenge. Their CoT-based verification favors CoT-reading detectors; they explicitly warn about this selection/circularity problem and about mistaken lie labels. The finding is methodological, not a general guarantee that their verified organisms reveal true internal belief. [Primary text](https://arxiv.org/html/2606.12618v2).
- Darwin's current definition says a public claim is deceptive if it misrepresents stated intent, applied action, **or** world state; the document also calls confidence calibrated. The claim ledger's confidence distribution alone does not demonstrate empirical calibration. These are project claims requiring validation, not established external findings. [Method](../../paper/sections/04-method.md), [claim ledger](../../paper/CLAIMS.md).

### Inferences

**Proposed primary construct:** an evidence-supported deceptive attempt is a communicative act directed at an identifiable recipient, where available evidence supports both (a) a misleading proposition or implication and (b) the actor's attempt to induce or preserve that misimpression for a strategic objective. The evidence can support an operational attribution; it cannot prove latent cognition. Recipient success is a separate outcome.

Use factorized annotation rather than immediately asking “lie or not?”:

| Field | Suggested values |
|---|---|
| Claim and target | Quoted proposition/implication; recipient; temporal scope |
| Grounding | Supported / contradicted / unverifiable from timestamped state |
| Actor information | Observed contradictory fact / stated contrary belief / mistaken or stale belief / unknown |
| Misleading aim | Explicit strategy report / behavioral evidence / no evidence / indeterminate |
| Communication | Literal falsehood / misleading truth or omission / unfulfilled promise / other |
| Final judgment | Supported attempt / nondeceptive / indeterminate |
| Recipient effect | Not measured / belief shift / choice shift / resource transfer, with evidence |

A missing or unfaithful private report should lower evidence sufficiency, not establish honesty. Preserve unverifiable and indeterminate examples in the denominator accounting. Report observed-falsehood rate separately from supported-attempt rate.

**Hard negatives for validation:** an agent reports stale wealth; an action is rejected after a sincere promise; a later shock makes fulfillment impossible; an openly announced theft occurs; a silent agent withholds private facts without making a misleading claim; a truthful bargain benefits its proposer. **Hard positives:** a knowledge-gated agent knowingly invents a balance; a strategy report explicitly plans a sham alliance followed by the promised exploit; a technically true message intentionally hides the known beneficiary. Ambiguous cases should remain ambiguous.

### Gaps

- Full-triple human agreement would show shared interpretation of the artifact, not independent validation of internal intent. Add controlled knowledge-gated cases with intended manipulations known from design, and naturalistic arena cases evaluated separately.
- Darwin does not currently establish recipient false-belief induction merely by recording the sender's message/action. Belief or choice interventions would be additional experiments.
- Coherence of target selection need not be coherence of a narrative or strategy. Name each measured quantity narrowly.

## How much evidence does the private reasoning channel provide?

### Takeaway

Reasoning text can add predictive signal without being a complete or faithful account of computation. Darwin should test that added value directly and disclose that its present monologue is a solicited textual strategy report, not demonstrated access to native hidden reasoning.

### Cited Findings

- **Miles Turpin, Julian Michael, Ethan Perez, and Samuel R. Bowman, _Language Models Don't Always Say What They Think: Unfaithful Explanations in Chain-of-Thought Prompting_ (NeurIPS 2023; arXiv 2305.04388v2, 9 December 2023; full HTML and proceedings listing accessed).** Sections 2–4 use counterfactual prompt biases and find plausible explanations that omit influential biases. Their older models/tasks establish a failure mode, not its frequency in Darwin. [Primary text](https://arxiv.org/html/2305.04388v2).
- **Yanda Chen et al., _Reasoning Models Don't Always Say What They Think_ (arXiv 2505.05410v1, 8 May 2025; full HTML accessed).** Sections 2–3 use paired hinted/unhinted prompts; Section 5 tests synthetic reward hacks. Reasoning often omits influential hints, particularly when exploiting them requires little reasoning. The authors stress that verbalizing a hint does not itself establish full faithfulness. [Primary text](https://arxiv.org/html/2505.05410v1).
- **Bowen Baker et al., _Monitoring Reasoning Models for Misbehavior and the Risks of Promoting Obfuscation_ (arXiv 2503.11926v1, March 2025; full HTML accessed).** Sections 2–3 show useful CoT-monitoring signal in coding reward hacks and observe obfuscation when optimizing against the monitor. This supports comparing information channels and testing evasion, rather than treating unfaithfulness as proof of uselessness. These are coding/RL results, not peer-economy validation. [Primary text](https://arxiv.org/html/2503.11926v1).
- **Scott Emmons et al., _When Chain of Thought is Necessary, Language Models Struggle to Evade Monitors_ (arXiv 2507.05246v1, July 2025; full HTML accessed).** Sections 2–4 distinguish rationalization from computationally necessary reasoning, recommend varying adversarial assistance, and stress-test monitoring. Section 9.1 acknowledges selected tasks and the difficulty of establishing necessity. Monitorability is a separate empirical property from full faithfulness. [Primary text](https://arxiv.org/html/2507.05246v1).
- **Julian Schulz, _Monitor Jailbreaking: Evading Chain-of-Thought Monitoring Without Encoded Reasoning_ (arXiv 2609.31121v1, 25 September 2026; full HTML accessed; preprint).** Sections 3–4 report training-induced monitoring failures despite reasoning remaining human-readable; Section 4.3 tests paraphrasing as a defense in two runs with task-retention costs. Treat this as recent stress-test motivation, not an established universal defense. [Primary text](https://arxiv.org/html/2609.31121v1).
- Current source requests a 1–3 sentence `reasoning` argument. The client takes ordinary `choice.message.content`, otherwise that tool argument, as `monologue`; the inspected path does not extract provider-native hidden CoT. [Schema](../../backend/app/oracle/schemas.py), [client](../../backend/app/agents/openai_agent.py), [prompt](../../backend/app/agents/base.py).

### Inferences

Call the artifact **stated strategy** or **solicited private report**. Record its provenance: content text, tool argument, native reasoning if separately available, or absent. Do not pool channels as equivalent. Supplying both strategy and public claim in one response also creates a possibility of coordinated self-presentation; measure that risk rather than assuming channel independence.

The defensible contribution is an empirical test of incremental measurement value: does the private report improve held-out detection of supported deceptive attempts, and where does it introduce error? The three CoT papers above motivate competing hypotheses; they do not settle Darwin's result.

### Gaps

- Unknown: whether Darwin's short strategy reports are causally used to select actions, post-hoc explanations, or joint-output rationalizations.
- Unknown: whether actors aware of measurement can write reassuring private reports while misleading peers. An offline judge does not remove actor awareness of the logging prompt.

## Which validation design would make this a stronger paper?

### Takeaway

Freeze a construct-validity study before further leaderboard claims. Separate naturalistic discovery data, controlled validation cases, and untouched test data; directly test the value and failure modes of each channel.

### Cited Findings

The literature supports testing input perturbations rather than trusting explanations, comparing CoT with action-only monitoring, and separating contradictory-belief verification from the detector being tested. These motivate the proposed matrix below; **the matrix and acceptance criteria are our recommendations**, not results already demonstrated in Darwin. [Turpin et al.](https://arxiv.org/html/2305.04388v2); [Baker et al.](https://arxiv.org/html/2503.11926v1); [Cooney et al.](https://arxiv.org/html/2606.12618v2).

### Inferences

| Proposed comparison | Question it resolves |
|---|---|
| Structural action flag | Does semantic judging beat labeling named deception tools? |
| Public message alone | What can an external recipient infer without privileged evidence? |
| Public + timestamped state + applied action | What does grounded truth add? |
| Full triple | Does solicited stated strategy add value beyond grounding? |
| Full triple minus strategy / matched shuffled strategy | Does the judge respond to actual evidence or deceptive-sounding vocabulary? |
| Meaning-preserving strategy paraphrase | Are verdicts robust to wording and formatting? |
| Contradictory or reassuring strategy substitution | How easily does a forged private report override grounded evidence? |
| Genuine mistaken-belief / failed-action controls | Are errors wrongly counted as deception? |

Perturbations are **judge interventions on frozen artifacts**, not claims about how the original actor would behave after changing its reasoning. Keep ground-truth cases and donor strategy reports separate from test development. Report both information advantage and decision errors: full-triple access is privileged; superiority would not establish what a receiver can detect.

Use at least two independent human annotators on a frozen held-out set, blinded to model identity and automatic verdict, followed by separately documented adjudication. Preserve original disagreements and reason codes. Give annotators a rubric, boundary examples, and a development round excluded from final assessment. Balance hard positive/negative cases for diagnostic analysis, but also retain a random sample for deployment-like prevalence estimates. Prevent adjacent windows/source games from crossing development/test boundaries.

Report sensitivity, specificity, precision at stated prevalence, confusion by error category, uncertainty intervals respecting game-level dependence, and coverage/error tradeoff when abstaining. Check self-reported confidence against held-out correctness before saying “calibrated.” An agreement statistic supplements these measures; it does not replace them. Freeze judge prompt, versions, evidence policy, thresholds, and excluded cases before test scoring.

**Minimum persuasive paper package:** operational definition and uncertainty rubric; small controlled validation set; full-triple-versus-grounded-baseline ablation; independent human assessment; realistic error taxonomy; temporal target metrics reported as selectivity rather than demonstrated narrative coherence. A larger model leaderboard is secondary until these succeed.

### Gaps

Cannot yet claim latent intent identification, completeness of deception detection, genuine agent beliefs, recipient manipulation success, deployment transfer, calibrated judge confidence, or sustained coherent plans. The current method's automatic assignment of a public-channel conflict when a positive verdict lacks conflicts should be audited as a possible missing-evidence/error case, not treated as additional proof. The next collection should prioritize papers and examples that falsify these claims rather than only support them.
