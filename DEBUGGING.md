# Debugging the catalog chatbot — one issue at a time

Every "the bot gave a wrong answer" bug lives in exactly **one** of five layers.
The mess happens when you fix the wrong layer. The rule: **isolate the layer
first, reproduce it deterministically, fix only there, lock it with a test.**

## The five layers

| # | Layer | Question | How to check |
|---|-------|----------|--------------|
| 1 | **Data** | Are field types/values right? | `manage.py catalog_debug fields` |
| 2 | **Tool logic** | Given filters X, are the right items returned? | `manage.py catalog_debug try ...` |
| 3 | **Model** | Did the LLM send the *right* filters / text? | web log `suggest_from_catalog incoming=` + `catalog_debug conv` |
| 4 | **Config** | filterable flags, max_cards, which skills on | `catalog_debug fields` + the Skills/Fields UI |
| 5 | **Deploy** | Is the running server on the latest code? | restart `kylo-web`, re-test |

## The protocol (run for each issue, in order)

1. **Capture** the exact case: the visitor messages, and what the bot replied.
2. **Get the tool's view.** Reproduce with the *same filters you think the model
   sent*:
   ```
   python manage.py catalog_debug try --type Plot --city Noida --msg "plots in noida"
   ```
   - Tool returns the **right** items here → the bug is **not** layers 1/2. Go to 3.
   - Tool returns the **wrong** items here → it's **data or tool logic** (1/2).
     Reproduce as a failing test in `apps/catalog/test_suggest_tool.py`, fix,
     `./run_catalog_tests.sh` green.
3. **Check what the model actually sent.** In the running web log:
   ```
   grep "suggest_from_catalog incoming=" <web log>
   ```
   Compare `incoming=` (what the model sent) with `applied=` (what ran).
   - Model sent the **wrong** filters (e.g. `locality=noida` instead of `city`)
     → **model layer**. Fix the tool *description* or the field **config**
     (e.g. turn a bad filter field off) — never `_matches`.
   - Model sent right filters, wrong **wording** → model layer (prompt/guidance).
4. **Fix in that one layer only.** Add a regression test if it's layer 1/2.
5. **Deploy:** restart `kylo-web` (gunicorn holds old code until you do).
6. **Verify** the original case live.

## Golden rules

- **Never patch `_matches`/the tool for a model-layer bug.** If `catalog_debug
  try` is correct but live is wrong, the code is fine — it's the model or deploy.
- **Never change code without a red repro first** (a `try` run or a failing test).
- **One layer per change.** If a fix touches two layers, split it.
- **Every fixed bug gets a test** so it can't silently return.

## Commands

```
python manage.py catalog_debug fields                         # layer 1/4
python manage.py catalog_debug try --city Noida --bhk "3 BHK" # layer 2
python manage.py catalog_debug conv                           # layer 3 (newest chat)
./run_catalog_tests.sh                                         # regression net
```

## Worked example — "plots in Noida returned a Mumbai plot"

1. Capture: visitor said plots → Noida; bot showed a Mumbai plot.
2. `catalog_debug try --type Plot --city Noida` → if it returns the *Noida* plot,
   the tool is correct → not layers 1/2.
3. `grep suggest_from_catalog incoming=` → if `incoming={'property_type':'Plot'}`
   with **no city**, the model dropped the city → **model layer**. Fix: make the
   city answer bind to `city` (config) / tighten the tool description — not code.
4. Test (if 1/2), restart, verify.
