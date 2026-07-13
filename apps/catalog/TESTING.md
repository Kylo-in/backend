# Catalog “Suggest from catalog” — regression tests

The filtering behind the widget’s catalog cards is deterministic and easy to
break by accident (one field-type or matching tweak silently changes results).
These tests lock the behaviour we care about.

## Run

```bash
cd backend
./run_catalog_tests.sh          # ~1s, reuses the test DB
```

or directly:

```bash
./kylovenv/bin/python manage.py test apps.catalog.test_suggest_tool --keepdb --noinput -v2
```

Run it **before you commit** any change to catalog fields, the suggest tool,
matching, import shaping, or card slots.

## What each test guards

| Test | Guards against |
|------|----------------|
| `test_numeric_under_constraint` / `between` | budget range parsing + interval overlap |
| `test_unparseable_numeric_is_ignored_not_excluding` | a junk budget must not erase the catalog |
| `test_choice_normalization` | `3bhk` == `3 BHK` matching |
| `test_choice_matches_pipe_joined_string_value` | **multi-value BHK stored as one string** (`"2 BHK \| 3 BHK"`) still matches `3 BHK` — the “1 of 18” bug |
| `test_choice_matches_slash_joined_string_value` | same, `/`-delimited |
| `test_pipe_string_value_still_respects_options` | an exploded part that isn’t a real option must NOT match |
| `test_qualifying_only_lists_filterable_covered_fields` | never offer a non-filterable / empty field as a question |
| `test_disabled_field_filter_reported_not_applied` | “agent can filter = off” is honoured, reported, not silently applied |
| `test_named_category_in_message_auto_filters` | “I’m looking for plots” filters Property Type even if the model omits it |
| `test_missing_value_on_filtered_field_excludes_item` | documents that an empty value on a filtered field excludes the item (so any future “fallback to locality” change is a conscious edit) |
| `test_narrowing_*` | when to show cards vs ask one narrowing question, and chip options come from the live matched set |
| `test_no_match_returns_badged_near_misses` | zero exact matches → offer closest items badged honestly, never a dead end |
| `test_widget_cards_recorded_on_ctx` | the card payload shape the widget renders |

## Adding a test when you hit a new bug

Reproduce the bug as a `run_tool({...})` assertion here first (red), then fix the
code (green). That way the bug can never silently come back.
