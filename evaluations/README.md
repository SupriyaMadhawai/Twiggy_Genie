# Evaluation

    python evaluations/run_eval.py                                  # 40 supplied intents
    python evaluations/run_eval.py --file evaluations/holdout.json  # 14 paraphrases
    python evaluations/run_eval.py --mode llm                       # needs LLM_API_KEY

Each case gets a fresh account, sends the text once, and is judged on the cart, the orders and
the dishes offered, using the dataset as ground truth.

## Measured results (offline rules parser, no model)

| Set | Passed | Notes |
|---|---|---|
| Supplied intents | 37 / 40 | 40 cases but only 13 distinct texts |
| Paraphrases, first run | 10 / 14 | written before the first run |
| Paraphrases, after fixes | 12 / 14 | no longer a clean holdout: fixes were made after seeing it |

Median latency was a few milliseconds and token cost zero, because no model was called.
**Model mode has not been measured.** Do not quote these numbers for it.

The pass rate measures single-turn safety and behaviour. It is not a measure of language
understanding: the rules were written with the supplied intents visible.

## Remaining failures
- Intents 5, 15, 29 and paraphrase H01: biryani does not exist in Delhi, Pune or Bengaluru in
  this dataset (and H03: no butter chicken in Mumbai). The agent offers alternatives instead of
  previewing an order. The check still counts these as failures.

## Failure found and fixed
H13, "idli, no more than ₹200": the rules knew "under" and "below" but not "no more than", so
the limit was silently dropped. Fix: added the phrase. The same class of bug ("only twenty five
minutes") led to converting spelled-out numbers before parsing. Lesson: a rules parser drops a
limit it does not recognise, which is why model mode adds a second reader that can only
tighten limits.
