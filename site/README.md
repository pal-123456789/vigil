# Vigil — the showcase site

A static site: plain HTML, CSS and JavaScript, no build step, no bundler, no framework, no
CDN, no font download, and no request that leaves the page's own origin. It is four files of
code, one directory of generated data, and this README.

```
site/
├── index.html          the page — all prose, in section order
├── styles.css          the whole design: system fonts, one accent, responsive at 375px
├── app.js              rendering, the fixture picker, the tamper demo, the reveal animation
├── chain.js            vigil-canon/2 + the trace hash chain, in JavaScript (browser and Node)
├── verify_chain.mjs    the proof: Node recomputes every hash in data/trace.jsonl
├── favicon.svg         inline SVG, no raster image anywhere in this site
├── .nojekyll           do not run Jekyll over this directory
├── data/               every number, command output, diff and the sealed trace
│   └── README.md       provenance: source path, byte count and SHA-256 for each artefact
└── _tools/
    ├── make_data.py    regenerates data/ from the repository
    └── refresh.sh      runs every command, captures the output, then calls make_data.py
```

## Publishing to GitHub Pages

No build step is needed, so the branch itself is the artefact.

1. Push this directory to the repository (it already sits at `site/` in the tree).
2. On GitHub: **Settings → Pages**.
3. Under **Build and deployment → Source**, choose **Deploy from a branch**.
4. Set **Branch** to your default branch and the folder to **`/site`**, then **Save**.
5. The site appears at `https://<owner>.github.io/<repo>/` within a minute or two.

Two notes that matter:

* **Use `/site`, not `/docs`.** GitHub Pages offers `/` and `/docs` as the only two folders
  for branch deploys. If you would rather use `/docs`, move this directory there and keep the
  relative paths — nothing inside the site references `/site`, so the move is safe.
* `.nojekyll` is present on purpose. Jekyll would otherwise try to process the directory, and
  `data/trace.jsonl` is a file whose exact bytes are the point.

Opening `site/index.html` directly from disk also works. `fetch()` cannot read a sibling file
from a `file://` origin, so `data/bundle.js` carries the same bytes as a script, and `app.js`
falls back to it. `verify_chain.mjs` asserts the bundle is byte-identical to the JSON files,
so the two cannot drift.

## What `verify_chain.mjs` is for

`data/trace.jsonl` is a real sealed trace: 57 lines, 56 chained events and a seal. Each line
carries `prev` and `hash`, where

```
hash = sha256_hex(prev_ascii + canon(body))
```

and `canon` is the project's canonical JSON (`vigil-canon/2`): sorted keys, no whitespace,
UTF-8, floats rounded to six decimal places, `-0.0` normalised to `0.0`, lone surrogates
replaced with U+FFFD.

The page verifies that chain in the browser. `verify_chain.mjs` is how you check the
verifier, without trusting the page:

```bash
node site/verify_chain.mjs        # exit 0 only if every assertion holds
```

It requires `chain.js` — the *same file* the browser loads — and then asserts:

* all 57 recorded `hash` fields equal the recomputed `sha256_hex(prev_ascii + canon(body))`;
* the final hash is the trace head, and it is the head measured at the commit this site was
  built from;
* `chain.js`'s own SHA-256, `crypto.subtle.digest('SHA-256', …)` and `node:crypto` agree,
  on the whole file and on a set of edge-case inputs;
* **407 values canonicalised by CPython itself** round-trip through `chain.js` byte for byte,
  including the cases where JavaScript's own number formatting would differ from Python's
  (`0.0` versus `0`, exponent notation thresholds, the `.0` on an integral float, and a
  half-to-even tie at the seventh decimal);
* a one-byte edit to a finding's rule id is detected, and reported at the right sequence
  number with the same reason string the CLI prints;
* the seal's recorded `head_hash` and `n_events` agree with the trace they sit in;
* the trace embedded in `data/bundle.js` is byte-identical to `data/trace.jsonl`.

If it prints `PASS`, the JavaScript in the page is not an approximation of the Python: it
reproduces the bytes.

## Refreshing `site/data/*` from the repository

Everything under `data/` is generated. Do not edit it by hand.

```bash
# from the repository root, with ~/.local/bin on PATH
./site/_tools/refresh.sh
```

That script runs each command the page quotes, captures its output into `data/cmd-*.txt`,
copies the sealed trace, runs `make_data.py`, and finishes by running `verify_chain.mjs`.
`make judge` is executed in a throwaway copy of the repository under `/tmp`, because it writes
`evidence/` and this directory does not own that.

To regenerate only the derived files, from captures that already exist:

```bash
uv run --quiet python site/_tools/make_data.py
node site/verify_chain.mjs
```

`make_data.py` reads, in this order:

| what | from |
|---|---|
| the trace | `evidence/review/run.jsonl` (or the copy the refresh script just made) |
| the fixture diffs and labels | `fixtures/*/fixture.json`, `fixtures/expected.json`, `fixtures/*/expected.json` |
| the per-fixture score | `data/cmd-score.txt`, parsed line by line |
| every headline number | `data/cmd-eval*.txt`, `data/cmd-score*.txt` |
| the ablation table | `data/cmd-eval-ablations.txt`, parsed row by row |
| the policy table | `data/cmd-policy.txt` |
| the canon vectors | `vigil.util.canon.canon_str`, run in this repository |

Nothing in that pipeline is typed by hand, which is why `data/measurements.json` carries the
capture each value came from.

## Constraints this site keeps

* **No network at runtime.** Relative paths only. The three runtime files are `chain.js`,
  `data/bundle.js` and `app.js`; the only computation that touches the platform is
  `crypto.subtle.digest`, which is local.
* **No fonts fetched.** System stacks only — a serif for display, a UI sans for text, a mono
  for anything a machine said.
* **No base64 images.** The one diagram set is hand-written inline SVG; the favicon is an SVG
  file.
* **No numbers without provenance.** Every figure on the page is parsed out of a captured
  command output by `make_data.py` and carries the command that produced it.
* **Accessibility.** Real heading order, a skip link, visible focus rings, `aria-live` on the
  tamper verdict, `aria-pressed` on the fixture picker, and verdicts that say `BROKEN` in text
  rather than relying on colour.
* **Motion.** One fade-and-slide on section entry. `prefers-reduced-motion` disables it in the
  CSS *and* short-circuits it in `app.js`, so the observer never runs.

## If you change the data model

`app.js` reads `data/measurements.json` and `data/fixtures.json` by key. If you add a field,
add it in `make_data.py` — never in the JSON — and re-run `verify_chain.mjs`.