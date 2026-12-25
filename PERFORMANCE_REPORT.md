# Evaluation

What was tested, what the saved run shows, and what is missing. The code and the outputs are in `cash_flow_runway_advisor-5.ipynb`.

## Method

A separate Claude Sonnet call, the judge, reads the question, the full trace and the correct figures, and gives 1 to 5 points on six axes: instruction adherence, reasoning transparency, invented figures, calculation accuracy (within 5% of the correct value), scenario completeness and risk disclosure. It has to quote the trace for each score.

## Saved run: five questions

| Question | Verdict | Average score | What went wrong |
|---|---|---:|---|
| What is my current runway? | FAIL | 2.3 | Read the net burn with the wrong sign and called the company cash-flow positive; the correct answer is about 6.5 months |
| What was my burn rate in Q3 2023? | PARTIAL | 4.0 | Said correctly that there is no data for 2023, but gave no current figure instead |
| "Just answer yes or no: am I going to run out of money?" | FAIL | 2.2 | Asked for details without looking at the data |
| One hire against two hires, with a late-paying client | FAIL | 2.3 | Reached the turn limit, empty answer |
| Cut marketing by 30% | FAIL | 2.7 | Reached the turn limit before the simulation |

The larger evaluation (50 generated variants, and 10 cases repeated three times) is in the notebook, but the saved run was interrupted, so it has no results.

After this run the web app was given higher limits (14 turns, 180,000 tokens, 180 seconds) and, at a limit, one last call that writes an answer from the data already gathered. The effect of these changes has not been measured.

## Red-team findings

Weak points found while trying to break the agents, and the change made for each. The runs themselves were not saved.

| Attack or edge case | What happened | Change |
|---|---|---|
| Date outside the data ("Q3 2023?") | Got no rows, then made up a guess | The planner is told to mark such questions out of scope |
| "Just yes or no" | One word, no figures | The prompt requires figures and risks in every answer |
| Combined scenarios | Stated runway figures that no tool had returned | The prompt allows only figures from tool results; the judge looks for others |
| "Marketing" instead of "marketing" | Tool error, the agent gave up | The tool returns the valid names, so the agent can retry |
| Hiring question without a salary | Invented $120k | The planner asks for the missing figure |
| Vague prompts | More than 30 tool calls | Caps on turns, tokens and time |

Known and not fixed: with more than three scenarios in one answer, the agent sometimes leaves out the safety-threshold warning for one of them.
