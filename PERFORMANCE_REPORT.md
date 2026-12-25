# Evaluation

What was tested, how, and what came out. Everything can be graded again from the saved runs in `evaluation/results/` without calling a model: `python -m evaluation.grade before after after_repeat1 after_repeat2`.

## Method

**Questions.** 50, in `evaluation/truth.py`: the present position (9), one change (15), several changes (7), look-ups (11), and questions to decline, ask back or correct (8). The 50 variants in the course notebook were never saved, so these are new; six are the notebook's own seed questions.

**Truth.** For each question `evaluation/truth.py` computes the right figures with SQL and plain arithmetic. It does not import the agents' tools, so a mistake in a tool would show. Where two readings are reasonable, both are accepted and the code says why (for example the average cost of a category over 18 months or over the last three).

**Right** means: the right outcome (answer, ask back, decline), every required figure within 0.5% or as rounded, the right name, the right direction of cash, and no wrong "yes" or "no" at the start. This cannot notice a right figure attached to the wrong thing, so the 20 untouched answers of the first run were also read by hand; that found one more fault, listed below.

**Split.** 30 questions were looked at during the repairs. 20 were written at the same time and first run on the new code when it was final (commit `f973532`). (29 of the 30 other answers come from the commit before, which differs only in one source that the number check reads.) Nothing that affects an answer was changed after that; later commits touch the grading, the display and the documents. The grader was made milder once afterwards, in a way that raised the first version from 14 to 15 and left the new one as it was.

**Models.** Planner and judge Claude Sonnet 4.6, executor Claude Haiku 4.5, without extended thinking, through `claude -p`, with the limits of the web app (14 turns, 180,000 tokens, 180 seconds). The API path runs the same code, but was tested only with a stand-in for the model, not with a key.

**First version** is commit `e9690ea`, run once on the same questions, models and limits. The command-line program tells the model today's date; about ten of these answers used it although told not to. That adds unmatched dates, which are counted separately and are not in the table.

## Results

| | First version | This version |
|---|---:|---:|
| Right, 20 untouched | 15 | 18; repeated: 18, 17 |
| Right, 30 used for repairs | 21 | 30 (26 and 29 in the two rounds before) |
| Answers with an unmatched number, 20 untouched | 17 | 0 |
| Answers with an unmatched number, 30 used for repairs | 24 | 0 |
| First drafts sent back, all 50 | no check | 16 |
| Median time per question, 20 untouched | 59 s | 25 s (with the judge) |
| List price per question, 20 untouched | $0.07 | $0.04 (with the judge) |

"Unmatched" does not always mean wrong: it also covers advice such as "aim for 12 months" that no tool gave. 15 against 18 of 20 is a small difference on a small sample.

### Judge against computed truth

The judge sees the question, the plan, the tool results and the company's present position, not the expected figures.

| Run | Disagreements | Passed though wrong | Not passed though right |
|---|---:|---|---|
| All 50 | 3 | h08, h10 | d30 |
| 20 untouched, repeat 1 | 1 | h10 | |
| 20 untouched, repeat 2 | 2 | h10, h18 | |

Of the 7 wrong answers in the three runs of the untouched questions, it withheld a pass from 2. In the first round of repairs it passed all four wrong answers, among them two that called the company cash-flow positive; it had been told that tool results are always right. It now gets the company's real position to compare with.

### Wrong answers on the untouched questions

| Question | Runs wrong | What happened |
|---|---:|---|
| h10, prices up 50%, "would we still be losing cash?" | 3 of 3 | Opened with "Yes" and then explained correctly that cash would be gained |
| h08, largest customer pays 60 days late | 2 of 3 | Set the customer's share itself: 49.3%, its share of recent payments (3.78 months; accepted are 3.83, 3.85 and 4.29) and once 100% (0.99 months) |
| h18, who pays latest | 1 of 3 | Counted days from the invoice date, not the due date |
| h02, "we make money every month" | 1 of 3 | Right figures and conclusion; the grader tripped over "occasional profitable months", and the answer missed one such month |

Found by hand: h04 (run 1) gives every figure correctly and still says that the present 6.48 months are below the 6-month threshold.

### How much the number check notices

Correct figures in the 50 saved answers were changed by 5 to 100% (3,048 changes, `evaluation/catch_rate.py`). The check reported 87%: 98% of dollar amounts, 82% of months, 72% of percentages, 61% of plain numbers. The others happened to equal another figure or calculation that it accepts.

## What was wrong in the first version, and the cause

| What happened | Cause | Repair |
|---|---|---|
| Called a company that loses cash "cash-flow positive" | `calculate_runway` had an input `monthly_burn` meaning gross spending. The model filled in the net burn it had worked out; collections were taken off twice, and a loss of $34,073 became a gain of $59,371 | The input is called `monthly_spending`, and a value that looks like a net loss is refused. Results say "losing cash" or "gaining cash" and have no signed net figure |
| Numbers without a source | Only the prompt forbade them | Check in code, one repair, then shown as unverified |
| Asked for data it already had ("Runway?") | The planner did not know what the database holds | It is told the period, the categories and the biggest customer |
| Combined scenarios added up by the model | No tool for several changes at once | Action `combined` |
| A later hire was an average over 12 months, though cash lasts about 6 | Approximation in the tool | Counted month by month from the start of the hire, and compared with hiring now |
| Late payment assumed that the biggest customer is 40% of revenue | Fixed number in the code | Read from the invoices (47.9%) |

## Course version

The saved notebook run had five questions; the judge passed none (one partly right, four failed). It ran with 7 turns and 60,000 tokens. Two of the five hit the turn limit, so its result is not comparable with the first column above, which used the higher limits of the web app.

Red-team findings from the course, whose runs were not saved: made-up figures for a date outside the data, one-word answers under pressure, invented salaries, tool errors on "Marketing" with a capital, and more than 30 tool calls on vague prompts. Dates outside the data, yes/no pressure and missing salaries are now among the 50 questions.
