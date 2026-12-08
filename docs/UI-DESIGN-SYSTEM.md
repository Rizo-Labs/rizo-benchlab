# UI design system

The BenchLab UI is a dark-first instrument panel for measured data. It has three rules: show only what was measured, label every estimate as an estimate, and never let colour be the only signal. Everything below follows from those rules.

**Stack.** Vanilla ES modules with no build step, served from `/static`. Each route is loaded with dynamic `import()`. Chart.js 4 (UMD) and IBM Plex fonts are vendored. There is no CDN, and the CSP is unchanged: `default-src 'self'`, with inline style attributes only and no inline scripts.

| Layer | Files |
|---|---|
| Tokens | `static/css/tokens.css` (colour, type, space, shape, motion) |
| Base / components / pages | `static/css/base.css`, `components.css`, `pages.css` |
| Core libraries | `static/js/lib/` holds `dom` (escaping `html\`\`` templates, CSV with formula-injection guard), `api` (CSRF header, abort, server clock), `format`, `metrics` (definitions, compatibility, deltas, insights), `motion` and `store` (shared activity poller) |
| UI components | `static/js/ui/` holds `components`, `charts`, `dialog`, `popover`, `toast` and `icons` (inline SVG sprite, no icon font) |
| App shell / router | `static/js/main.js`, `shell.js` |
| Pages | `static/js/pages/*.js`. Each one is `export default {title, mount(root, params, ctx)}` and gets a fresh `.page-root`, so its listeners, timers and charts die with it |

## Colour

The palette is graphite with a faint blue undertone. Values live in `tokens.css`.

| Role | Tokens | Rule |
|---|---|---|
| Surfaces | `--bg`, `--surface-0…3`, `--line-1…3` | Depth comes from lightness steps, not shadows. Chart plates sit on `--surface-1` (`#12161c`). |
| Text | `--ink-1` 15.9:1, `--ink-2` 9.6:1, `--ink-3` 5.9:1, `--ink-4` (decorative only) | Text always wears ink tokens, never a series colour. |
| Interaction | `--accent` `#7cb8ff` | Used for focus, selection, links and the live lamp. Never used for data. |
| Status | `--ok`, `--warn`, `--serious`, `--crit` (plus `-ink` and `-wash`) | These meanings are reserved. Each status always appears with an icon and a word. |
| Series | `--s1…--s8`: `#3987e5 #d95926 #199e70 #c98500 #d55181 #0ca30c #9085e9 #e66767` | Fixed order, never cycled. `ColorSlots` keeps a run's colour stable while other runs are added or removed. A ninth series is not allowed (the maximum is 8 runs). |
| Reference | `--ref` `#6b7686` | Ideal-scaling lines, baselines and zero lines. |

**Validation.** The eight series colours were checked with the dataviz palette validator (`validate_palette.js`, OKLab ΔE ×100) in dark mode against `#12161c`, and every check passes:

* All eight colours fall inside the lightness band L 0.48–0.67, with chroma ≥ 0.10.
* The worst adjacent CVD pair is ΔE 8.4 (protan) and 8.7 (tritan), against a target of ≥ 8.
* The worst normal-vision pair is ΔE 19.3.
* Every colour has at least 3:1 contrast against the surface.

Series still get secondary encoding (HTML legends, direct labels and the Chart/Table toggle), so identity never rests on colour alone.

## Typography

| Use | Face |
|---|---|
| UI text | **IBM Plex Sans** variable (weights 100–700, widths 75–100) |
| Every number, unit, ID and command line | **IBM Plex Mono** (400/500/600), with `font-variant-numeric: tabular-nums` so columns align and live values don't jitter |

The scale is `--fs-2xs` 11 px to `--fs-hero` 48 px on a 15 px root. The root grows to 16 px at ≥2400 px and 18 px at ≥3200 px, so 4K screens get larger type rather than a wider measure. Eyebrows and axis captions are the only uppercase text.

## Space, shape and layout

* **Grid.** A 4 px grid (`--sp-1` 4 px to `--sp-16` 64 px) with page padding `clamp(1rem, 2.2vw, 3rem)`.
* **Radii.** 3, 5, 7 and 10 px. Shadows are used only for popovers and dialogs.
* **Breakpoints.** Pages reflow at 2400, 1499, 1280, 1080, 900 and 640 px.
  * At ≥1500 px, Results shows a split list and detail view. Below that, the detail replaces the list.
  * Below 900 px, the top navigation collapses into a sheet.
  * The layout is tested at 3840, 2560, 1920, 1440, 820/768 and 390 px.
* **Wide tables** scroll inside `.table-wrap`. The page itself must never scroll horizontally, and the e2e suite enforces this at every viewport.

## Components (in `ui/components.js` unless noted)

| Component | Notes |
|---|---|
| `pageHead`, `sectionHead`, `empty`, `errorBlock`, `skeleton` | Page scaffolding. Loading uses skeletons, not spinners. Every empty state says what to do next. |
| `status` | Lamp, icon and word for each run status. A running run has a slow pulse, which stops under reduced motion. |
| `deltaTag(d)` | Signed % from `metrics.delta(base, value, higherIsBetter)`. "Better" respects lower-is-better metrics. A change of ±1 % shows as *same* (noise). Comparisons that are not like-for-like show as `≠` with the reasons. |
| `basis` / `prov` | Shows where each figure came from. `basis` is *measured*, *estimate* or *no figure* (procurement). `prov` is *verified*, *hypervisor*, *inferred* or *unavailable* (hardware). |
| `seg` / `tabs` | Segmented controls and tabs with roving tabindex and arrow-key navigation. |
| `kv`, `runRef`, `sparkline`, `kbdHint`, `stagger` | Small building blocks. |
| `chartCard` / `bindChartCard` (`ui/charts.js`) | Every chart has a Chart/Table toggle, an HTML legend with series toggles, an HTML tooltip and a crosshair on line charts. |
| `openDialog` / `confirmDialog` (`ui/dialog.js`) | Built on native `<dialog>`, which provides the focus trap, Esc, an inert background and focus return. |
| `openPopover`, `toast` | Toasts sit in a polite live region, dismiss after 4.5 s and pause while hovered. Error toasts use `role="alert"`. |

### Chart rules

These follow the bundled dataviz method.

* **One y-axis per chart.** Two measures become small multiples, never a dual axis.
* **Marks.** Lines are 2 px with straight segments. Markers are at least 8 px, and bars have rounded data ends.
* **Grid and axes** are recessive (`--line-1`, `--ink-3`).
* **Log axes:**
  * Memory latency is log–log.
  * Storage latency percentiles use a log y-axis.
  * Ticks are powers of 2 for working sets and decades for latency.
* **Cache-boundary markers on the memory chart** appear only when the cache sizes come from the hardware inventory. Each marker carries its provenance. If any size is hypervisor-reported rather than verified, the markers start hidden and are labelled as such.
* **Not-like-for-like bars** in Compare use a hatched pattern fill, have a tooltip that gives the reasons, and are counted separately in the summary.
* **Procurement scatter.** Hollow points mean the power figure is estimated. perf/W is withheld unless power was measured at the wall.

## Motion

All timings are tokens: `--dur-1` 120 ms (hover, press), `--dur-2` 200 ms (reveal, tab), `--dur-3` 320 ms (page, dialog) and `--dur-4` 600 ms (count-ups, chart morphs). The easings are `--ease-out` and `--ease-std`.

| Where | What |
|---|---|
| Route change | View Transitions API cross-fade and lift, with a `.page-enter` fallback where it is unsupported |
| In-page swaps | `localTransition()` (`.swap-in` fade) for filters, tabs, detail open and close, and the runner's composer → live view → summary |
| Numbers | `countUp()` on hero readouts and KPI cards. It interpolates from the previous value and never invents intermediate states for live data. |
| Charts | Chart.js animation for the first draw and for morphs between modes (throughput / speed-up / efficiency) |
| Runner | Per-test track. A segment fills only when the backend reports that test done. The running test shows an indeterminate marching hatch and the status icon spins. Remaining time is labelled "estimate", switches to "longer than estimated" past 1.25×, and is computed from the server clock. There is no percentage bar and no fake progress. Results animate in as each test finishes. The completion summary appears only once the run's status is terminal. |
| Feedback | `flash()` when a value changes, `shake()` on an invalid form, and entrance and exit animations on dialogs, popovers and toasts |

**Reduced motion.** `prefers-reduced-motion: reduce` collapses every animation and transition to 0.01 ms in `base.css`. It disables view-transition animations, skips count-ups (values are set directly) and Chart.js animation, makes `scrollIntoView` instant, and closes dialogs without an exit animation. State changes still happen; only movement is removed. The e2e test `test_10_reduced_motion` asserts this across pages.

## Accessibility

* **Semantics and keyboard:**
  * The page uses landmarks, and each route has a single `h1`.
  * After each route change, `#main` receives programmatic focus and `document.title` is updated.
  * Every control is a real button or input.
  * Radio groups, tabs and segmented controls use roving tabindex and arrow keys.
  * In Results, the run table can be navigated by keyboard and Esc closes the detail view.
* **Focus.** A visible `:focus-visible` ring (2 px, `--accent`). Inputs use a 3 px focus wash instead. `#main` is the only exception: it receives focus programmatically and is not a control, so it shows no ring.
* **Colour.** Never the only signal: statuses carry an icon and a word, deltas carry a sign, "better"/"worse" wording and a direction arrow, and chart series carry legends, direct labels and table views.
* **Live regions.** A polite region announces toasts and runner progress. Validation errors use `role="alert"`.
* **Contrast.** Body and secondary text exceed 7:1 and labels exceed 4.5:1 on panels. `--ink-4` is decorative only.
* **Limits.** Testing was in Chromium only, with no screen-reader pass. See the engineering report's known limitations.

## Dependencies

| Dependency | Version | Where | Licence |
|---|---|---|---|
| Chart.js (UMD build) | 4.6.2, vendored | `static/vendor/chart.umd.js` | MIT |
| IBM Plex Sans variable, IBM Plex Mono | `@fontsource` 5.3.0 | `static/vendor/fonts/` (see its README) | SIL OFL 1.1 |
| Playwright (tests only) | from `requirements-dev.txt` | development environment | Apache-2.0 |

There are no new Python runtime dependencies and no Node toolchain at runtime.
