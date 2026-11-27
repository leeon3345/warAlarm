#!/usr/bin/env bash
# Build docs/REPORT.pdf from docs/REPORT.md (T22 Step 4).
#
#   scripts/build_report_pdf.sh [--no-mermaid]
#
# 1. Mermaid: every ```mermaid block is rendered to docs/img/diagram_NN.svg with @mermaid-js/mermaid-cli (via npx,
#    pinned version). If rendering fails the block stays a plain code block and a WARNING is printed - the PDF is still built.
#    Chromium for mermaid: PUPPETEER_EXECUTABLE_PATH, else the Playwright Chromium found under ~/Library/Caches/ms-playwright
#    (or ~/.cache/ms-playwright).
# 2. Markdown -> HTML with pandoc (GFM tables), embedded print CSS: A4, 20 mm margins, 11 pt body, system Korean font
#    (Apple SD Gothic Neo / Noto Sans CJK KR / Malgun Gothic).
# 3. HTML -> PDF with Playwright Chromium (`page.pdf`). The python interpreter with playwright installed is taken from
#    WAR_ALARM_UI_CHECK_PYTHON (same variable as scripts/verify_all.py), else `python3`.
# 4. Prints the page count and whether the BODY (everything before a "## 부록" heading, if any) is within 10-30 pages.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DOCS="$ROOT/docs"
IMG="$DOCS/img"
SRC="$DOCS/REPORT.md"
OUT="$DOCS/REPORT.pdf"
PY="${WAR_ALARM_UI_CHECK_PYTHON:-python3}"
MERMAID_CLI="@mermaid-js/mermaid-cli@11.4.2"
DO_MERMAID=1
[[ "${1:-}" == "--no-mermaid" ]] && DO_MERMAID=0

warn() { printf 'WARNING: %s\n' "$*" >&2; }
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
[[ -f "$SRC" ]] || die "missing $SRC"
command -v pandoc >/dev/null || die "pandoc is required (brew install pandoc)"
"$PY" -c "import playwright" 2>/dev/null || die "python with playwright required: set WAR_ALARM_UI_CHECK_PYTHON (pip install playwright && python -m playwright install chromium)"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$DOCS/.REPORT_build.md" "$DOCS/.REPORT_build.html" "$DOCS/.REPORT_body.html"' EXIT
mkdir -p "$IMG"

find_chromium() {
  [[ -n "${PUPPETEER_EXECUTABLE_PATH:-}" ]] && { printf '%s' "$PUPPETEER_EXECUTABLE_PATH"; return; }
  local base c
  for base in "$HOME/Library/Caches/ms-playwright" "$HOME/.cache/ms-playwright"; do
    for c in "$base"/chromium-*/chrome-mac*/Chromium.app/Contents/MacOS/Chromium \
             "$base"/chromium-*/chrome-linux/chrome \
             "$base"/chromium_headless_shell-*/chrome-headless-shell-mac*/chrome-headless-shell \
             "$base"/chromium_headless_shell-*/chrome-linux/headless_shell; do
      [[ -x "$c" ]] && { printf '%s' "$c"; return; }
    done
  done
}

# ---- 1. extract + render mermaid blocks, build the working markdown -------------------------------------------------
rm -f "$IMG"/diagram_*.mmd
"$PY" - "$SRC" "$IMG" "$TMP/blocks.txt" <<'PY'
import re, sys
src, img, listing = sys.argv[1:4]
text = open(src, encoding="utf-8").read()
blocks = re.findall(r"```mermaid\n(.*?)```", text, flags=re.S)
with open(listing, "w") as fh:
    for i, body in enumerate(blocks, 1):
        name = f"diagram_{i:02d}"
        open(f"{img}/{name}.mmd", "w", encoding="utf-8").write(body)
        fh.write(name + "\n")
print(f"{len(blocks)} mermaid block(s) found")
PY

CHROME=""
if [[ "$DO_MERMAID" == "1" ]]; then
  CHROME="$(find_chromium || true)"
  if [[ -z "$CHROME" ]]; then
    warn "no Chromium found for mermaid-cli (set PUPPETEER_EXECUTABLE_PATH); diagrams stay as code blocks"
  else
    printf '{"executablePath": "%s", "args": ["--no-sandbox"]}\n' "$CHROME" > "$TMP/puppeteer.json"
  fi
fi
rendered=0
failed=0
while IFS= read -r name; do
  [[ -z "$name" ]] && continue
  rm -f "$IMG/$name.svg"
  if [[ "$DO_MERMAID" == "1" && -n "$CHROME" ]]; then
    if PUPPETEER_SKIP_DOWNLOAD=1 npx --yes "$MERMAID_CLI" -i "$IMG/$name.mmd" -o "$IMG/$name.svg" -p "$TMP/puppeteer.json" -b white >"$TMP/$name.log" 2>&1 && [[ -s "$IMG/$name.svg" ]]; then
      rendered=$((rendered + 1))
    else
      failed=$((failed + 1))
      warn "$name: mermaid render failed (kept as code block). Last log lines:"
      tail -3 "$TMP/$name.log" >&2 || true
      rm -f "$IMG/$name.svg"
    fi
  fi
done < "$TMP/blocks.txt"
echo "mermaid: $rendered rendered, $failed failed"

"$PY" - "$SRC" "$IMG" "$DOCS/.REPORT_build.md" <<'PY'
import os, re, sys
src, img, out = sys.argv[1:4]
text = open(src, encoding="utf-8").read()
counter = {"n": 0}
def repl(m):
    counter["n"] += 1
    name = f"diagram_{counter['n']:02d}"
    if os.path.exists(f"{img}/{name}.svg"):
        return f"![다이어그램 {counter['n']}](img/{name}.svg)\n"
    return m.group(0)
open(out, "w", encoding="utf-8").write(re.sub(r"```mermaid\n.*?```\n?", repl, text, flags=re.S))
PY

# ---- 2. markdown -> html ------------------------------------------------------------------------------------------
cat > "$TMP/style.css" <<'CSS'
@page { size: A4; margin: 20mm; }
html { font-size: 11pt; }
body { font-family: "Apple SD Gothic Neo", "Noto Sans CJK KR", "Malgun Gothic", "NanumGothic", sans-serif; line-height: 1.55; color: #111; }
h1 { font-size: 20pt; border-bottom: 2px solid #333; padding-bottom: 4pt; }
h2 { font-size: 15pt; margin-top: 18pt; border-bottom: 1px solid #999; padding-bottom: 2pt; page-break-after: avoid; }
h3 { font-size: 12.5pt; margin-top: 12pt; page-break-after: avoid; }
table { border-collapse: collapse; width: 100%; margin: 6pt 0; font-size: 9pt; page-break-inside: auto; }
tr { page-break-inside: avoid; }
th, td { border: 1px solid #888; padding: 3pt 5pt; vertical-align: top; }
th { background: #eee; }
code { font-family: Menlo, "Courier New", monospace; font-size: 9pt; background: #f2f2f2; padding: 0 2pt; }
pre { background: #f6f6f6; border: 1px solid #ccc; padding: 6pt; font-size: 8.5pt; white-space: pre-wrap; page-break-inside: avoid; }
pre code { background: none; }
img { max-width: 100%; page-break-inside: avoid; }
blockquote { border-left: 3px solid #999; margin: 6pt 0; padding: 2pt 8pt; color: #333; background: #fafafa; }
CSS

build_html() {  # build_html <markdown> <html-out>
  pandoc -f gfm -t html5 --standalone --metadata title="WarAlarm 리포트" --metadata lang=ko \
    --resource-path "$DOCS" -c "$TMP/style.css" --embed-resources "$1" -o "$2" 2>"$TMP/pandoc.err" \
    || { cat "$TMP/pandoc.err" >&2; die "pandoc failed"; }
}

# split body / appendix at a "## 부록" heading (if the report has one)
"$PY" - "$DOCS/.REPORT_build.md" "$TMP/body.md" <<'PY'
import re, sys
text = open(sys.argv[1], encoding="utf-8").read()
m = re.search(r"^## 부록", text, flags=re.M)
open(sys.argv[2], "w", encoding="utf-8").write(text[: m.start()] if m else text)
print("appendix heading found" if m else "no appendix heading: whole document counts as body")
PY
build_html "$DOCS/.REPORT_build.md" "$DOCS/.REPORT_build.html"
build_html "$TMP/body.md" "$DOCS/.REPORT_body.html"

# ---- 3. html -> pdf (Playwright Chromium) -----------------------------------------------------------------------
"$PY" - "$DOCS/.REPORT_build.html" "$OUT" "$DOCS/.REPORT_body.html" "$TMP/body.pdf" <<'PY'
import re, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

def to_pdf(browser, html, pdf):
    page = browser.new_page()
    page.goto(Path(html).resolve().as_uri(), wait_until="load")
    page.wait_for_timeout(500)
    page.pdf(path=pdf, format="A4", print_background=True, prefer_css_page_size=True,
             margin={"top": "20mm", "bottom": "20mm", "left": "20mm", "right": "20mm"})
    page.close()

def pages(pdf):
    data = Path(pdf).read_bytes()
    n = len(re.findall(rb"/Type\s*/Page[^s]", data))
    return n

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    try:
        to_pdf(browser, sys.argv[1], sys.argv[2])
        if sys.argv[3] != sys.argv[1]:
            to_pdf(browser, sys.argv[3], sys.argv[4])
    finally:
        browser.close()
total, body = pages(sys.argv[2]), pages(sys.argv[4])
print(f"PDF: {sys.argv[2]}")
print(f"total pages: {total}; body pages (appendix excluded): {body}")
print("body length: " + ("OK (10-30 pages)" if 10 <= body <= 30 else f"OUT OF RANGE ({body}); the guide recommends 10-30 pages"))
PY
echo "size: $(wc -c < "$OUT" | tr -d ' ') bytes"
