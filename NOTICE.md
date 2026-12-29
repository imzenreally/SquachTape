# Upstream reuse / attribution notice

This is an **unofficial** computer-side SquachWatch USB management application. It is not an official upstream app, is not endorsed by upstream contributors, and does not imply their review or hardware acceptance.

## Source and license

**2026-12-30 UTC · SquachTape 2.9 modifications.** The SquachTape project added host-side history, monitoring, recording reports, analytics, an in-memory live read chart, equipment links and local trust annotations, and adapted the dashboard, packaging and documentation. Public source: https://github.com/imzenreally/SquachTape . The companion ZIP excludes firmware and container images. The repository also contains the unofficial R4 firmware source. On 2026-12-31 UTC SquachTape published changes to the USB protocol, snapshot handling, model synchronization, settings and list handling, diagnostic routing and build configuration, along with the matching host reader and dashboard. See the firmware README for modification details. Original artwork, license notices and upstream inputs remain attributed below.

Upstream: **SquachWatch-CYD**, by skizzophrenic and its contributors, https://github.com/skizzophrenic/SquachWatch-CYD .

Pinned tag **v1.56.0**, commit **d5179a1d687151c5efeec63547b54021617c265d**. Reused source/art is under the upstream **GNU General Public License version 3**; the complete upstream `LICENSE` is copied verbatim as this app's `LICENSE`. This derivative, including generated adaptations and new app source, is supplied under GPLv3 with corresponding source here. No upstream copyright or source headers were removed. Preserve this notice/license/source when redistributing and meet GPL obligations.

## Exact imported files

| Upstream path | Staged path | Changes |
|---|---|---|
| `LICENSE` | `LICENSE` | None; verbatim license |
| `include/state.h` | `third_party/squachwatch/include/state.h` | None; original SquachWatch header preserved; provenance for types/labels/confidence/vendor accessor |
| `src/detection_info.cpp` | `third_party/squachwatch/src/detection_info.cpp` | None; original header preserved; input to general INFO extraction |
| `cardputer-zero/assets/squachwatch.png` | `squachwatch/static/assets/squachwatch.png` | None to image bytes; CSS displays the original 256px square mascot at 104px desktop / 80px or 72px mobile, pixel-rendered |

Source URLs use the exact commit, e.g. `https://github.com/skizzophrenic/SquachWatch-CYD/blob/d5179a1d687151c5efeec63547b54021617c265d/cardputer-zero/assets/squachwatch.png`. These are provenance links, not runtime network dependencies.

SHA-256 of imported files:

```
LICENSE
1b3782ccad7b8614100cda30d3faf42fc39f2e97932908c543005053b654ca68
third_party/squachwatch/include/state.h
2fefda9c3126648ed057953824170b1ab3a0c43e76cbeeb61de864cbb2a34874
third_party/squachwatch/src/detection_info.cpp
21b5f04274d3dc22d5ca52435d81c4d477562b5df9e9af90461abcb5c69ea42b
squachwatch/static/assets/squachwatch.png
5556aaaacdfdfc11c02c61660406b7447d82f582c5e24a94147508dd5f1c12c6
```

## Generated adaptations / classifier boundary

`tools/generate_upstream_info.py` extracts **21** general type explanations from `EXPLAIN_TEXT` and label/numeric mappings from `DetectionType` / `detectionTypeName`, producing `squachwatch/upstream_info.json`. The generated file records exact source commit and hashes. `--check` reproduces the output deterministically. `classifier_info.py` publishes that material as general context, never as the actual rule which matched a sighting. The web disclosure adds explicit scope/provenance/limitations and omits dynamic drone/vendor/name-based pages because the required data is not exported.

Confidence labels follow the actual per-sighting enum: LOW_CONF=0 / MED_CONF=1 / HIGH_CONF=2. Numeric values come from the board row, not the type or MAC prefix. `Detection.vendor` and `vendorText()` semantics are retained as context, not reconstructed. Optional actual protocol `vendor` is displayed only if received; signature/match reason remains unavailable. No OUI table or substitute classifier was imported.

New app changes include the opt-in SQM1 adapter/grammar, confirmation/read-back workflow, management controls, a prominent mascot header, confidence badges/panel, a general upstream INFO disclosure and restrained pink/cyan accents. Original image pixels and explanatory text are unchanged; explanatory UI framing and generated JSON structure are adaptations.

No external AlleyCat art, movies, audio, music or CDN runtime material was imported. All included graphics are silent and local. All test protocol data/screenshots are synthetic; no private hardware addresses were copied into these assets or fixtures.

## SquachWare UI redesign / self-hosted fonts

Visual adaptation follows pinned upstream `docs/SQUACHWARE-AESTHETIC.md`, `include/theme.h`, `src/theme.cpp` and `docs/modes.png` (same commit above): exact mapped palette, square beveled window chrome, bracketed actions, color-coded observations and original Squachy. It is a responsive browser companion, not a device-screen recreation. No fake scan, signal trace, live counts or additional classifier was added.

Unmodified font binaries are self-hosted under `squachwatch/static/assets/fonts/`. Font files retain their separate **SIL Open Font License 1.1**, not GPL-only attribution. Full original copyright/license notices are at `third_party/fonts/{orbitron,vt323,sharetechmono}/OFL.txt`. Retrieved from Google Fonts source repository (fonts only; no runtime network resources):

| Local file | Source URL | SHA-256 |
|---|---|---|
| Orbitron.ttf | https://raw.githubusercontent.com/google/fonts/main/ofl/orbitron/Orbitron%5Bwght%5D.ttf | f42db2dd16e642258e35782916eceb1dcdbea06fb958d77ad71dc5963587e8fd |
| VT323.ttf | https://raw.githubusercontent.com/google/fonts/main/ofl/vt323/VT323-Regular.ttf | cf4de751ada78ceac033dbe16a687742939995b77bc2a052ae17a4957958594d |
| ShareTechMono.ttf | https://raw.githubusercontent.com/google/fonts/main/ofl/sharetechmono/ShareTechMono-Regular.ttf | 9ceab1f87414829af259c0f537573ae03ef7dd3147c0b27a36a1a0beb6732677 |

Orbitron project copyright 2018 (Reserved Font Name Orbitron); VT323 project copyright 2011; Share Tech Mono copyright 2012 Carrois Type Design / Ralph du Carrois (Reserved Font Name Share). No font modifications or renaming. Orbitron weight 900 headers, VT323 labels and Share Tech Mono 14–16px data/prose follow the upstream web mapping.
