# Changelog

## [0.5.0](https://github.com/isyanpcr/LokaRPG/compare/v0.4.8...v0.5.0) (2026-12-29)


### Features

* harden text pipeline, deterministic Batch API v2, EN/JP QA, and Web UI activity log ([e4b0b1d](https://github.com/isyanpcr/LokaRPG/commit/e4b0b1d1c2defb9ec9a803213de559eb2ff7e3c9))


### Bug Fixes

* harden POSIX workspace lock traversal and stabilize cross-platform CI tests ([adf29e3](https://github.com/isyanpcr/LokaRPG/commit/adf29e387479b9b06ca199b6bb86658319696046))

## [0.4.9](https://github.com/isyanpcr/LokaRPG/compare/v0.4.8...v0.4.9) (2026-12-29)


### Features

* **text,js,layout:** harden JS regex/comment/spread and template `${...}` 4096-boundary scanning in `shield.py` and `inspector.py` to linear `O(n)`, preserve `<WordWrap>` namebox/continuation across pages, and tighten fullwidth/RGBA color-tag parity
* **batch,cache:** deterministic Batch API v2 (`batch_api.py`) and timeout/cancellation/exception-safe `AsyncCacheWriter` stale-dispatch abort and drain cleanup (`cache.py`)
* **l10n,qa:** linear `O(n)` single-pass Indonesian clitic-chain convergence across `PostEditor` and AI cleanup (`HP nya/ku/mu`, `MPku/TPmu/EPmu/SPnya/EXPnya/NPCnya/KTPmu`, `di HP`, Roman `II..XX`), NFKC JP/halfwidth speaker script-leak parity, and strict YAML profile/custom-rules HTTP 400 validation
* **web:** real-time Web UI Activity Log (`D-14`) with local/UNC/`file://` mixed-separator path redaction preserving JSON escapes, editor draft and dirty-artifact navigation guards, `"Campuran Pintar"` hybrid UX labeling, and `jobEpoch`/`resumeOpSeq` concurrency guards on 409 resync, resume, and cancel
* **ci,packaging:** tighten Windows portable packaging/asset verification and CI release gating

## [0.4.8](https://github.com/isyanpcr/LokaRPG/compare/v0.4.7...v0.4.8) (2026-12-28)


### Features

* complete v0.4.8 waves 1-5 (CI/supply-chain, security P0, JoiPlay/save-safe, runtime/mem, AI reliability) ([ec2e129](https://github.com/isyanpcr/LokaRPG/commit/ec2e129976a225fb234051350d293ac7d566dbdb))
* complete v0.4.8 waves 11-12 (3-layer plugins.js, full DB/cross-ref lock, MCP v2, Gettext .po, QAReporter, LokaBench Lite) ([76baecd](https://github.com/isyanpcr/LokaRPG/commit/76baecde67cf1237e01af17a9d5c9cd776456f1f))
* complete v0.4.8 waves 6-8 (deep ID L10n, SQLite FTS5/virtual editor, UX parity & mobile) ([bbc4f63](https://github.com/isyanpcr/LokaRPG/commit/bbc4f63e5b87c9606162da00614022504889bf4a))
* complete v0.4.8 waves 9-10 (WYSIWYG simulator, proof card, set-cover profiler, batch API, dynamic TM) ([6150e6b](https://github.com/isyanpcr/LokaRPG/commit/6150e6b394877305b4bc0ebd26eb03aa74f9c7d2))
* pembaruan v0.4.8 (Windows portable, UX 4 kartu, MCP v2, dan remediasi R1-R11) ([1d2bae1](https://github.com/isyanpcr/LokaRPG/commit/1d2bae154cd51a9f32a3253d84bb8f7530d1d02b))


### Bug Fixes

* **cache:** jaga batch executor yang belum jalan saat AsyncCacheWriter dibatalkan ([a0b874b](https://github.com/isyanpcr/LokaRPG/commit/a0b874ba35f9560d944cb7b9f67351ca9480714f))
* **security:** tutup alert CodeQL ReDoS postedit dan sanitasi URL tes ([4cb3a6c](https://github.com/isyanpcr/LokaRPG/commit/4cb3a6c57fd9fd168af90b667c17061879cbd5ad))

## [0.4.7](https://github.com/isyanpcr/LokaRPG/compare/v0.4.6...v0.4.7) (2026-12-26)


### Bug Fixes

* clear daemon worker busy flag before resolving future and stabilize CI tests ([8d64e2a](https://github.com/isyanpcr/LokaRPG/commit/8d64e2a90a79217a2748e9daa4fc1cf3dd6e2611))
* harden v0.4.7 runtime, security, UX, and JP-&gt;ID translation pipeline ([8ff0888](https://github.com/isyanpcr/LokaRPG/commit/8ff0888a72bc893952050bede88bb075c1706d02))
* normalize Windows extended-length prefix in assert_safe_workspace_path ([790865a](https://github.com/isyanpcr/LokaRPG/commit/790865a2bb5803b69c7d27208f0181acd7479865))
* resolve canonical workspace path in assert_safe_workspace_path on Windows Python 3.11 ([304fd9f](https://github.com/isyanpcr/LokaRPG/commit/304fd9f9588b1a250205d54dbc9987649509ec9a))

## [0.4.6](https://github.com/isyanpcr/LokaRPG/compare/v0.4.5...v0.4.6) (2026-12-25)


### Features

* **l10n,qa:** wave 1 v0.4.6 MZ skeleton fix, Unicode 18 QA calibration, escape/layout hardening, and unit_repairs schema v2 ([4d74702](https://github.com/isyanpcr/LokaRPG/commit/4d7470283f58e137172416a8d07b244632fbc688))
* **repair,cache:** wave 2 v0.4.6 backend AI auto-repair, incremental free cache flush, delta progress, and xlsx repair metadata ([2849e7e](https://github.com/isyanpcr/LokaRPG/commit/2849e7e9b2af48d9198d5d682cfa69551100cb90))
* **security,ci:** wave 4 workspace trust boundary, DNS pinning, ReDoS hardening, and PEP 740 release pipeline ([9540056](https://github.com/isyanpcr/LokaRPG/commit/954005602b7f79acbad16e4156bbc24e476ea93a))
* **web,core:** wave 3 precedence 6-tier, lock DAG, revisioned artifacts, and a11y modal ([4ac543e](https://github.com/isyanpcr/LokaRPG/commit/4ac543e96027cf165e139e17f2ed27e278d3a1a7))


### Bug Fixes

* **core,web,security,perf:** wave 5 post-audit P0/P1 stabilization and quick-win speedups ([93ab0cb](https://github.com/isyanpcr/LokaRPG/commit/93ab0cb8ec8172241cfa19bb5cb6934b91c96032))


### Miscellaneous Chores

* **ci:** keep python 3.15 smoke non-blocking at step level and target v0.4.6 ([6b46d91](https://github.com/isyanpcr/LokaRPG/commit/6b46d91ff859ce08437df2134f927079b4a8292a))

## [0.4.5](https://github.com/isyanpcr/LokaRPG/compare/v0.4.4...v0.4.5) (2026-12-25)


### Bug Fixes

* **ci:** remove shebang from verify_dist_assets.py to satisfy ruff EXE001 on Linux ([e1fc233](https://github.com/isyanpcr/LokaRPG/commit/e1fc2334fb4c70d66e68dd26cfca0c427f1816f6))
* **core:** wave 3 disk-streaming patch zip, targeted editor row patch with abort, and mz/mpp shielding ([f447310](https://github.com/isyanpcr/LokaRPG/commit/f4473103f7377408984ffcc6112d8fc08a529401))
* **l10n,deps:** harden Hendrix CSV, QA/profiler guards, README anchor, and dep floors ([b5c0af7](https://github.com/isyanpcr/LokaRPG/commit/b5c0af7df2602c0193423808f41abd24b540ecb7))
* **l10n:** wave 2 continuation quote guard, adjacent duplicate qa, tournament idioms, recurring profiler terms, and scroll hybrid routing ([9f21207](https://github.com/isyanpcr/LokaRPG/commit/9f2120782106f023d6445bd6597b7bf8cc9a7f5b))
* **release:** wave 1 publish.yml PyPI trigger, LF-normalized hashes, and shared dist asset check ([fca9d58](https://github.com/isyanpcr/LokaRPG/commit/fca9d58fea275f335d7d3106c369a41c2fc521f0))


### Documentation

* **readme:** wave 4 trim README to compact anti-slop structure and sync v0.4.5 scope ([86754cf](https://github.com/isyanpcr/LokaRPG/commit/86754cf515f2c3f4834d1fcfebb4b1a81939e022))

## [0.4.4](https://github.com/isyanpcr/LokaRPG/compare/v0.4.3...v0.4.4) (2026-12-23)


### Bug Fixes

* **jp:** wave 1 punctuation hygiene, wave-dash qa, xlsx severity, and battle log templates ([7a7fd43](https://github.com/isyanpcr/LokaRPG/commit/7a7fd4333d3da3b5ff944f94d2a63682a48df439))
* **jp:** wave 2 parser filters, inline role prefix, stat shielding, and yen escapes ([da71db5](https://github.com/isyanpcr/LokaRPG/commit/da71db537a2fe9a1a2f1d44be3403377e72328c7))
* **jp:** wave 3 furigana extraction, hybrid actor parity, script_leak tightening, and jp3 free cache ([f982db6](https://github.com/isyanpcr/LokaRPG/commit/f982db61be7c5e118100685161d848e91e1cd0f7))
* **jp:** wave 4 battle_log dangling-verb repair gate, states prompt rules, and jp3 ai cache ([53b1796](https://github.com/isyanpcr/LokaRPG/commit/53b1796579175d8de93866fd934cf827694bc896))
* **jp:** wave 6 gate 3 hotfixes for brackets, locations, dummy spacing, scroll credits, and furigana ([36bb199](https://github.com/isyanpcr/LokaRPG/commit/36bb19909eb349259fd3ec57af7d506e82e3cf66))
* **jp:** wave 7 peel full lenticular brackets, accept high-conf llm terms, and filter actor placeholders ([1f60c17](https://github.com/isyanpcr/LokaRPG/commit/1f60c171b892e7f0babf53a2c3646a802350ca82))
* **jp:** wave 8 profiler maps, actor note filter, quote repair, and jp number reconciliation ([5d15b9c](https://github.com/isyanpcr/LokaRPG/commit/5d15b9cb38241d6fee2b0d0c273e0917ed523d23))
* **jp:** wave 9 single-katakana speaker, katakana loanword prompt, and spaced 4-kanji actors ([5823194](https://github.com/isyanpcr/LokaRPG/commit/58231943ba98e1d233fd90f21087b12c78c933f9))
* **web:** wave 5 keyring downgrade warning, glossary drawer ux, sessionStorage hygiene, and docs ([1e70c25](https://github.com/isyanpcr/LokaRPG/commit/1e70c25f3034c104d5522a808bdb6a650e834a0f))

## [0.4.3](https://github.com/isyanpcr/LokaRPG/compare/v0.4.2...v0.4.3) (2026-12-23)


### Features

* v0.4.3 hardening, JP-&gt;ID QA calibration, glossary drawer, and web UI polish ([#39](https://github.com/isyanpcr/LokaRPG/issues/39)) ([84fb611](https://github.com/isyanpcr/LokaRPG/commit/84fb611276552e8263934328d127d826016cb268))


### Bug Fixes

* **ai:** absorb coarse-clock early wakeups during cooldown wait ([#37](https://github.com/isyanpcr/LokaRPG/issues/37)) ([7995824](https://github.com/isyanpcr/LokaRPG/commit/7995824f0fcf316692d2dff05f8ff770e1ab6c55))


### Miscellaneous Chores

* set release version 0.4.3 ([1e0c965](https://github.com/isyanpcr/LokaRPG/commit/1e0c965e2ae72c354e22b4e9ccd82e43d823017a))

## [0.4.2](https://github.com/isyanpcr/LokaRPG/compare/v0.4.1...v0.4.2) (2026-12-21)


### Bug Fixes

* harden v0.4.2 stability, security, 3-tier QA flags, and CI ([#35](https://github.com/isyanpcr/LokaRPG/issues/35)) ([e19caa6](https://github.com/isyanpcr/LokaRPG/commit/e19caa665cdbaa39f117c82112689f080201e08b))

## [0.4.1] (2026-12-20)


### Features

* **l10n:** add Japanese (`JP -> ID`) localization support for RPG Maker MV & MZ with deterministic Unicode script detection (`src/lokarpg/core/script_detect.py`) and global CLI flag `--source auto|en|ja`
* **web:** enable `Jepang (JP) -> Indonesia (ID)` language slot in the Web UI and update subtitle/CLI labels to `(EN/JP → ID)`
* **shield:** protect Japanese ruby tags (`strip_ruby_tags`, balanced bracket parsing) and escape codes (`\nd`, `\nt`, `\fn`, etc.) during translation shielding
* **parser:** extend map filename matching to `Map\d{3,}.json`, support `source_lang` script checks in event extraction, and match Japanese `System.json` entries using bundled `src/lokarpg/data/ja_id/` dictionaries (`short_phrases_id.json`, `system_messages_id.json`)
* **qa,postedit:** add Japanese script-leak detection, Japanese word-boundary handling, katakana/false-positive guards, ellipsis/fullwidth normalization, and Japanese QA/post-edit rules in `src/lokarpg/core/qa.py` and `src/lokarpg/l10n/en_id/postedit.py`
* **rules:** add JSON/YAML overlay loading support for `--glossary` and `--qa-rules` in `src/lokarpg/core/custom_rules.py`


### Security

* **rules:** reject YAML aliases via `_NoAliasSafeLoader` to prevent alias-bomb expansion, reject non-standard JSON constants, enforce 1 MB file limit in CLI/core (512 KB in Web UI/API), and validate regex AST safety (length, nesting depth, optional branch groups, rule count) to block ReDoS-prone patterns


### Documentation

* **release:** bump package version to `0.4.1` and document `EN/JP -> ID` support and scope limits in `README.md`, `pyproject.toml`, `src/lokarpg/__init__.py`, `src/lokarpg/cli.py`, and `src/lokarpg/web/templates/index.html`


### Known Scope Limits

* Additional Japanese/database fields (`terms.basic`/`params`/`elements`, `Actors.nickname`/`profile`, 2-line `description`, and event codes `320`/`324`/`325`) are not included in `0.4.1` and are scheduled for a later iteration.

## [0.4.0](https://github.com/isyanpcr/LokaRPG/compare/v0.3.9...v0.4.0) (2026-12-19)


### Bug Fixes

* **security:** harden shield and validator against polynomial ReDoS ([9807ba3](https://github.com/isyanpcr/LokaRPG/commit/9807ba3378dad102123702937b99db4733639d49))


### Documentation

* **benchmark:** add v0.4.0 head-to-head and dual blind LLM judge results ([eafa186](https://github.com/isyanpcr/LokaRPG/commit/eafa186be768a1a5ffbe8f0a75035e5c2787a4a9))
* **release:** update README, specs, and anonymized real-game benchmarks ([dc7e2d4](https://github.com/isyanpcr/LokaRPG/commit/dc7e2d4ab7cae8a07671e726db4915cac1003a5a))

## [0.3.9](https://github.com/isyanpcr/LokaRPG/compare/v0.3.8...v0.3.9) (2026-12-18)


### Features

* **web:** add in-app translation review editor ([5665252](https://github.com/isyanpcr/LokaRPG/commit/56652523fce4b689320bd31ef594b9d17bf956e5))

## [0.3.8](https://github.com/isyanpcr/LokaRPG/compare/v0.3.7...v0.3.8) (2026-12-18)


### Features

* add Chrome Built-in Translator in-tab browser bridge ([0438a21](https://github.com/isyanpcr/LokaRPG/commit/0438a21825b7a1334246ac48f71262bbf61ef48d))

## [0.3.7](https://github.com/isyanpcr/LokaRPG/compare/v0.3.6...v0.3.7) (2026-12-18)


### Features

* add OpenAI-compatible presets, live model discovery, temperature, and extra JSON params ([b6d60f9](https://github.com/isyanpcr/LokaRPG/commit/b6d60f99e4693d501326a7df868880abe4f7ca1f))

## [0.3.6](https://github.com/isyanpcr/LokaRPG/compare/v0.3.5...v0.3.6) (2026-12-18)


### Bug Fixes

* harden MV/MZ VisuMZ layout, shield tags, and ShortPhraseDict lookup ([02df0d3](https://github.com/isyanpcr/LokaRPG/commit/02df0d3d4a0b197cbc94876fede7d6d5f46f236a))

## [0.3.5](https://github.com/isyanpcr/LokaRPG/compare/v0.3.4...v0.3.5) (2026-12-17)


### Bug Fixes

* harden EN-ID localization, layout, multiline MT, and Hendrix CSV adapter ([2c2c0a6](https://github.com/isyanpcr/LokaRPG/commit/2c2c0a648db0429c190857351fff957cc4bcb3cc))

## [0.3.4](https://github.com/isyanpcr/LokaRPG/compare/v0.3.3...v0.3.4) (2026-12-16)


### Features

* overhaul Web UI and CLI, add multi-key pool, self-hosted fonts, previews, and fix CodeQL [#39](https://github.com/isyanpcr/LokaRPG/issues/39) ([036235b](https://github.com/isyanpcr/LokaRPG/commit/036235bae83a473dc798bd764c584d330f317256))


### Bug Fixes

* eliminate telemetry test race, resolve CodeQL [#40](https://github.com/isyanpcr/LokaRPG/issues/40) hashing alert, and drop duplicate itch previews ([36a6f66](https://github.com/isyanpcr/LokaRPG/commit/36a6f6694a75f1273e85cd851a1715fc582c40f1))


### Miscellaneous Chores

* pin release version to 0.3.4 ([9cf4d1a](https://github.com/isyanpcr/LokaRPG/commit/9cf4d1af3038c8238ff56bbf6ea50f88a6ca92e0))

## [0.3.3](https://github.com/isyanpcr/LokaRPG/compare/v0.3.2...v0.3.3) (2026-12-15)


### Bug Fixes

* v0.3.3 token efficiency, battle log routing, narrator register, custom rules UI, collapsed review, and QA polish ([1d3638c](https://github.com/isyanpcr/LokaRPG/commit/1d3638c02f5ea6e11d2dd1d13b7f56cae444c3d6))

## [0.3.2](https://github.com/isyanpcr/LokaRPG/compare/v0.3.1...v0.3.2) (2026-12-14)


### Bug Fixes

* harden EN-&gt;ID shielding, HTTP 503 recovery, QA repair, AIMD rate limits, and 2-sheet review ([385fa63](https://github.com/isyanpcr/LokaRPG/commit/385fa63044583e3cf324e85565185ab514221ca9))

## [0.3.1](https://github.com/isyanpcr/LokaRPG/compare/v0.3.0...v0.3.1) (2026-12-14)


### Bug Fixes

* stabilize ETA, harden DNT/QA filters, reduce RPD usage, and update README ([2022080](https://github.com/isyanpcr/LokaRPG/commit/2022080dc688aaf2bf8f58491b078c8c760b4763))

## [0.3.0](https://github.com/isyanpcr/LokaRPG/compare/v0.2.3...v0.3.0) (2026-12-13)


### Features

* add Hybrid mode, multi-provider AI/Ollama offline, live telemetry, and v0.3.0 benchmarks ([9645c50](https://github.com/isyanpcr/LokaRPG/commit/9645c5067de71e644163f8f18322257c2c95cdf3))
* add RPG Maker MZ Phase 1 support and security hardening ([8e8ce72](https://github.com/isyanpcr/LokaRPG/commit/8e8ce72ef44a5924ba42d510d21070fbd11bfd56))
* add RPG Maker MZ Phase 2 VisuStella and FOSSIL plugin support ([c084a74](https://github.com/isyanpcr/LokaRPG/commit/c084a74d01a1bc76ab97e3bff64884746bfbd725))
* integrate LokaRPG brand logos and favicons in README and Web UI ([6df3058](https://github.com/isyanpcr/LokaRPG/commit/6df3058b8accc4d07c1dadf320e2ad633cf99ccb))
* **l10n,qa:** protect MPP_ChoiceEX, dummy-name masking, MT auto-heal & EN-ID post-edit upgrades ([253f536](https://github.com/isyanpcr/LokaRPG/commit/253f536ae4493027017a400f9f9b9711c36ba1e1))


### Bug Fixes

* enforce deterministic JSON nesting depth limit in read_mv_json ([fbea834](https://github.com/isyanpcr/LokaRPG/commit/fbea83472b6cf2166e8c0beb480e289f34e4c57b))


### Performance Improvements

* **web,core:** speed up export/layout, 4-step UI, non-blocking job start & SSE shutdown ([7f1a835](https://github.com/isyanpcr/LokaRPG/commit/7f1a835f758e6491f5e8118ccd020a9387c615cd))

## [0.2.3](https://github.com/isyanpcr/LokaRPG/compare/v0.2.2...v0.2.3) (2026-12-13)


### Bug Fixes

* guard asset-bound commands, improve free/AI quality, support 3-level layout scan, and add CLI --version ([462c348](https://github.com/isyanpcr/LokaRPG/commit/462c34812fca54f7334e0d458aa8f7aba0ac0754))


### Documentation

* add CONTRIBUTING.md, GitHub issue forms, and PR template ([205d3bc](https://github.com/isyanpcr/LokaRPG/commit/205d3bc2e086a58fc17fae5adc8e5eebe4c04997))

## [0.2.2](https://github.com/isyanpcr/LokaRPG/compare/v0.2.1...v0.2.2) (2026-12-12)


### Bug Fixes

* correct CLI prog name and help text typo ([f888413](https://github.com/isyanpcr/LokaRPG/commit/f888413d53d8b61dda652426da2819d7584de04d))
* correct CLI prog name and help text typo ([9f2570f](https://github.com/isyanpcr/LokaRPG/commit/9f2570f5a80e4beedcf5877af0c00b111164a62d))
* harden AI resilience, CodeQL security, model presets, CLI banner, and ID polish ([b2ba83b](https://github.com/isyanpcr/LokaRPG/commit/b2ba83b2efe0724bc219ad5abc8368a975aafc6f))


### Documentation

* add Before/After EN-&gt;ID RPG Maker MV dialogue table to README ([95734f9](https://github.com/isyanpcr/LokaRPG/commit/95734f960f0b372312635ce0239109ed412e89e5))
* add Before/After EN-&gt;ID RPG Maker MV dialogue table to README ([57947b5](https://github.com/isyanpcr/LokaRPG/commit/57947b5862ac32c8caa773f3727b3121acdc8d12))
* add CLI preview screenshot ([1ef939d](https://github.com/isyanpcr/LokaRPG/commit/1ef939df39c935605703c05660e4398d066e8e80))
* **readme,bench:** redesign scannable README with v1.0 roadmap and fair 5-tool benchmark ([dbd8e94](https://github.com/isyanpcr/LokaRPG/commit/dbd8e94eba5860987675e8948dc4fd0dcd4e3ad0))
* **readme,bench:** streamline README, deepen ID naturalization, and add blind LLM-judge scores ([53dceaf](https://github.com/isyanpcr/LokaRPG/commit/53dceafdd90ecefebcb6b145566fb8fedfb8a575))
* **readme:** add DeepWiki badge and contributors grid ([f0613bd](https://github.com/isyanpcr/LokaRPG/commit/f0613bdc248028f51fba60d1424e5ce5c7690108))
* **readme:** add PyPI badge and pip install instructions ([6ec46f6](https://github.com/isyanpcr/LokaRPG/commit/6ec46f6ca1329da7d2fecd11d93d860ac41442cf))
* **readme:** use shields.io badge for DeepWiki ([0d9695b](https://github.com/isyanpcr/LokaRPG/commit/0d9695b39b196ef7b55e4036652ee995aeadfda3))
