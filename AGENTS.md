# WJDR Agent Rules

## Bounded, stable operation
- Give commands/helpers/probes/tests an explicit <=30-second watchdog and terminate their process tree on timeout. Split longer work into independent slices. Natural rally countdowns are monitored state, not blocking commands.
- Report meaningful progress within30s during unfinished work. Aim for <=200ms local recognition/intentional delays; never invent that bound for ADB transport or game response.
- Current task priority is reliable Beast automation; performance optimizations must preserve ownership, no-duplicate-input and account-isolation checks.

## Project
- The desktop entry and application modules are under src/. wjdr_backend.py owns ADB, persistence and core recognition; wjdr_beast_hunt.py owns compact Beast semantics.
- Use per-account stable identity (MuMu manager index + Android ID) for profiles, locks and ledgers. Explicitly bind the current ADB; never migrate an in-flight job.
- The current WJDR skill and references/beast-rally.md are the compact workflow authority. Obsolete expanded-panel/always-visible0/6/first-formation instructions are historical, not fallbacks.
- No purchases, diamonds, speed-ups, Auto Join, unrelated battles or arbitrary recovery clicks. No repeated input after an unknown acknowledgement.
- User confirms empty compact list disappears when all armies return. Two fresh known-world, collapsed-panel, no-list proofs may establish hidden idle; present-but-unreadable list is unknown. Never invent six slots.
- Require exact named 打野; otherwise promptly tell the user to save that formation in-game. Never select another team by default.
- Keep only tight de-identified milestone evidence. Saved images never replace fresh runtime frames. Curated assets require focused positive/negative tests.
- Prefer visual recognition of stable controls, icons, and number glyphs. Use OCR only for text or numbers that those recognizers cannot cover reliably. Confirm consequential inputs on fresh frames, and stop on ambiguous readings.
- In Dead Shot, use the game screen to recover active or obsolete rounds. Ticket OCR may provide a reference estimate and never gates gameplay. On explicit restart at a verified ready home, clear that account's obsolete action record and start the requested round.
- Normalize Android game-content coordinates; do not mix Windows DPI/window pixels into ADB taps.
- Set domestic and international MuMu instances to 720×1280 portrait. Use the shared 0.85 minimum for image similarity and preserve page checks, colour checks, and candidate separation.

## Test and release
- Run the focused checks in the development workspace before publishing changes.
- Before presenting a revision as ready, live-test the changed gate on the actual selected ADB. Beast lifecycle changes require a continuous idle→owned rally→march/return→idle→safe next cycle trace.
- After the relevant live gate, show the current frontend, verify its window, and commit/push scoped source to GitHub main. Preserve active workers. Source preview is not portable release acceptance.
- Source preview: launch src/wjdr_mumu_assistant_qt.py with --device <current-adb> and no automatic game task. Do not reopen an old package to test current source.
- Primary release is no-install WJDRMuMuAssistant_vX.Y.Z_Portable.exe. Test actual one-click boot, source-current runtime/assets and absence of developer-path dependencies. Do not publish Setup.exe as primary.
- Other-account/machine support is pending until a compatibility matrix is verified. Do not generalize one successful account into universal support.
- Turn customer reports into compatibility regressions. Cover the reported MuMu edition, resolution, and existing saved state where evidence is available. Test unreadable or changed ticket counts separately from visual button recognition, and document which device combinations were actually tested.

## Repository maintenance
- Use README.md for current usage and build commands. Use Git tags and releases for version history. Old milestone snapshots are available in Git history.
- Exclude test suites, account ledgers, raw screenshots, runtime caches and generated packages from Git. Store runtime recognition inputs under assets/.
- User-deleted cron must not be recreated without a new request. No cleanup of historical build/worktree directories without a separately reviewed exact target list.
