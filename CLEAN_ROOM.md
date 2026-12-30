# Clean-room audit

malleable started as a clean-room reimplementation of ideas from an earlier private project. This repository was made from an empty folder, and no git history was copied.

## What came from the earlier project

Some general code was carried over and adapted: the compiler, naming rules, deterministic ordering, checks, storage of pinned views, and the interfaces around them. Tests for those behaviors were adapted to new, invented data. The layout of the development checks also follows the earlier project's.

- The earlier project's private data model, data sources and hosting features were left out.
- The prompts, demo data and column definitions in this repository are new.
- The gate and the language-model planners do not contain prompts from the earlier project.

The rule that coupon codes are not case-sensitive also comes from the earlier project. It is a general fact, and its sentence and its check were written again.

## Data

- `malleable init --demo` generates its shop from a fixed seed in `src/malleable/demo.py`. The brands, items, prices, and codes are invented.
- The benchmark generates its data in SQL. Its brands are called `brand-0` to `brand-49`.
- No page, capture, real brand, real price, or real code from the earlier project is here.

## How this was checked

- `gitleaks` and `trufflehog` over the full git history.
- A search of every file for internal paths, the names of the earlier project and its products, the brands and domains in its data, and its prompts.
- A comparison of long lines with the earlier project's files, to find shared code.

Keep these checks in mind when adding to this repository: add only new code, new synthetic data, or general code that is safe to share.
