#!/usr/bin/env bash
# Build docs/REPORT.pdf from docs/REPORT.md using the reference dark-cover + modern-typography report design.
#
#   scripts/build_report_pdf.sh [--no-mermaid]
#
# 1. Mermaid: every ```mermaid block is rendered to docs/img/diagram_NN.svg with @mermaid-js/mermaid-cli (via npx,
#    pinned version) and styled per diagram role (light architecture vs dark/crisp workflows).
# 2. Markdown -> HTML with pandoc (GFM tables + raw HTML), wrapped with:
#    - Full-bleed dark Cover page (Page 1) with overlapping UI screenshots & metadata ("인프라 설계 및 구축")
#    - Two-column Table of Contents (Page 2) auto-generated from REPORT.md headings
#    - KPI strip at §1 and clean typography (Apple SD Gothic Neo, keep-all, dark table headers, dark code blocks)
# 3. HTML -> PDF with Playwright Chromium (`page.pdf`). The python interpreter with playwright installed is taken from
#    WAR_ALARM_UI_CHECK_PYTHON, else `python3`.
# 4. Prints total pages and body pages (everything before "## 부록", 10-30 pages recommended).
set -euo pipefail

export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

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
"$PY" -c "import playwright" 2>/dev/null || die "python with playwright required: set WAR_ALARM_UI_CHECK_PYTHON"

TMP="$(mktemp -d)"
trap 'rm -rf "$TMP" "$DOCS/.REPORT_build.md" "$DOCS/.REPORT_build.html" "$DOCS/.REPORT_body.html" "$DOCS/.REPORT_raw.html" "$DOCS/.REPORT_body_raw.html"' EXIT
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

# ---- 1a. render unified architectural & workflow SVGs (diagram_01..diagram_12) ------------------------------------
if [[ "$DO_MERMAID" == "1" && -f "$ROOT/scripts/render_report_diagrams.py" ]]; then
  "$PY" "$ROOT/scripts/render_report_diagrams.py" "$IMG"
fi

# ---- 1b. extract + render any remaining mermaid blocks (if present) --------------------------------------------------
rm -f "$IMG"/diagram_*.mmd
"$PY" - "$SRC" "$IMG" "$TMP/blocks.txt" <<'PY'
import re, sys
src, img, listing = sys.argv[1:4]
text = open(src, encoding="utf-8").read()
blocks = re.findall(r"```mermaid\n(.*?)```", text, flags=re.S)
with open(listing, "w") as fh:
    for i, body in enumerate(blocks, 1):
        m_id = re.search(r"^%% id:\s*(diagram_\d+)\s*$", body, flags=re.M)
        name = m_id.group(1) if m_id else f"diagram_{i:02d}"
        open(f"{img}/{name}.mmd", "w", encoding="utf-8").write(body)
        fh.write(name + "\n")
print(f"{len(blocks)} mermaid block(s) found")
PY

rendered=0
failed=0
if [[ "$DO_MERMAID" == "1" && -s "$TMP/blocks.txt" ]]; then
  cat > "$TMP/mermaid_light.json" <<'JSON'
{
  "theme": "base",
  "themeVariables": {
    "background": "#ffffff",
    "fontFamily": "Apple SD Gothic Neo, Noto Sans CJK KR, sans-serif",
    "fontSize": "13.5px"
  },
  "flowchart": { "curve": "basis", "padding": 14, "htmlLabels": true, "nodeSpacing": 38, "rankSpacing": 48 },
  "sequence": { "actorMargin": 36, "messageMargin": 30, "boxMargin": 10, "useMaxWidth": true }
}
JSON
  CHROME="$(find_chromium || true)"
  if [[ -z "$CHROME" ]]; then
    warn "no Chromium found for mermaid-cli (set PUPPETEER_EXECUTABLE_PATH); diagrams stay as code blocks"
  else
    printf '{"executablePath": "%s", "args": ["--no-sandbox"]}\n' "$CHROME" > "$TMP/puppeteer.json"
    while IFS= read -r name; do
      [[ -z "$name" ]] && continue
      rm -f "$IMG/$name.svg"
      if PUPPETEER_SKIP_DOWNLOAD=1 npx --yes "$MERMAID_CLI" -i "$IMG/$name.mmd" -o "$IMG/$name.svg" -c "$TMP/mermaid_light.json" -p "$TMP/puppeteer.json" -b white >"$TMP/$name.log" 2>&1 && [[ -s "$IMG/$name.svg" ]]; then
        rendered=$((rendered + 1))
      else
        failed=$((failed + 1))
        warn "$name: mermaid render failed (kept as code block). Last log lines:"
        tail -3 "$TMP/$name.log" >&2 || true
        rm -f "$IMG/$name.svg"
      fi
    done < "$TMP/blocks.txt"
  fi
fi
echo "mermaid: $rendered rendered, $failed failed"

# Replace mermaid blocks & standalone diagram SVGs with figure tags + captions and inject KPI strip after §1
"$PY" - "$SRC" "$IMG" "$DOCS/.REPORT_build.md" "$TMP/body.md" <<'PY'
import os, re, sys

src, img, out_full, out_body = sys.argv[1:5]
text = open(src, encoding="utf-8").read()

# Strip the top markdown H1 & NOTE block since Cover + TOC present them cleanly
text = re.sub(r"^#\s+.*?\n+> \[!NOTE\][\s\S]*?\n---\n+", "", text, count=1)

captions = {
    1: "[그림 1] WarAlarm NCP 3-VM 운영 아키텍처 — Public/Private 망 분리 · L1/L2 캐시 · Tinyproxy · SFTP 백업",
    2: "[그림 2] 요청 처리 워크플로우 — 브라우저 → Nginx L1(5s) → FastAPI → Redis L2(30s Fail-Open) → PostgreSQL",
    3: "[그림 3] 배포 및 검증 파이프라인 — infra-ci.yml 정적/보안 게이트 → go.sh 원커맨드 8단계",
    4: "[그림 4] 장애·보안 시나리오 대응 루프 — 탐지 → SLO 판단 → 자동/수동 조치 → 검증 → 포스트모템",
    5: "[그림 5] OSINT 수집·이중 검증 파이프라인 — 27개 활성 출처 → 룰+Gemini 보수적 이견 정책 → 링커 · Outbox",
}

counter = {"n": 0}
def repl(m):
    counter["n"] += 1
    body = m.group(0)
    m_id = re.search(r"^%% id:\s*(diagram_(\d+))\s*$", body, flags=re.M)
    if m_id:
        name = m_id.group(1)
        n = int(m_id.group(2))
    else:
        n = counter["n"]
        name = f"diagram_{n:02d}"
    svg_path = f"{img}/{name}.svg"
    if os.path.exists(svg_path):
        cm = re.search(r"^%% caption: (.+)$", body, flags=re.M)
        cap = cm.group(1).strip() if cm else captions.get(n, f"[그림 {n}]")
        return (
            f'\n<figure class="diagram-card diagram-light">\n'
            f'  <img src="img/{name}.svg" alt="{cap}" />\n'
            f'  <figcaption>{cap}</figcaption>\n'
            f'</figure>\n\n'
        )
    return m.group(0)

processed = re.sub(r"```mermaid\n.*?```\n?", repl, text, flags=re.S)

def img_repl(m):
    cap, rel = m.group(1), m.group(2)
    return (
        f'\n<figure class="diagram-card diagram-light">\n'
        f'  <img src="{rel}" alt="{cap}" />\n'
        f'  <figcaption>{cap}</figcaption>\n'
        f'</figure>\n'
    )

processed = re.sub(r"^!\[(\[그림 \d+\][^\]]*)\]\((img/diagram_\d+\.svg)\)\s*$", img_repl, processed, flags=re.M)

import html as _html
def shot_repl(m):
    cap, rel = m.group(1), m.group(2)
    alt = _html.escape(cap, quote=True)
    fc = re.sub(r"`([^`]+)`", r"<code>\1</code>", _html.escape(cap, quote=False))
    return (
        f'\n<figure class="shot-card">\n'
        f'  <img src="{rel}" alt="{alt}" />\n'
        f'  <figcaption>{fc}</figcaption>\n'
        f'</figure>\n'
    )

processed = re.sub(r"^!\[(\[캡처 \d+\][^\]]*)\]\((\.\./evidence/[^)]+\.(?:png|jpg))\)\s*$", shot_repl, processed, flags=re.M)

kpi_strip = """
<div class="kpi-strip">
  <div class="kpi-card kpi-dark">
    <div class="kpi-val">3 VMs</div>
    <div class="kpi-lbl">NCP VPC 3-VM 분리</div>
    <div class="kpi-sub">Public lb-mon · Private web01/02 · CB1 100GB</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-val">27 / 30</div>
    <div class="kpi-lbl">활성 OSINT 출처</div>
    <div class="kpi-sub">공식 11 · 글로벌 4대 분야 · 302s 평균 폴링</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-val">1,077 passed</div>
    <div class="kpi-lbl">PG 포함 pytest (실패 0 · skip 26)</div>
    <div class="kpi-sub">Checkov 42/0/7 · 교차브라우저 16/16 PASS</div>
  </div>
  <div class="kpi-card">
    <div class="kpi-val">0건 · 1.2 s</div>
    <div class="kpi-lbl">web01 정지 시 실패 · 안정화</div>
    <div class="kpi-sub">지도 p95 191→44 ms · RPO 10 s · RTO 1.6 s</div>
  </div>
</div>
"""

# Inject KPI strip right after the first section bullets (before ### 1.1)
processed = processed.replace("### 1.1 ", kpi_strip + "\n### 1.1 ", 1)

open(out_full, "w", encoding="utf-8").write(processed)

m = re.search(r"^## 부록", processed, flags=re.M)
open(out_body, "w", encoding="utf-8").write(processed[: m.start()] if m else processed)
print("appendix heading found" if m else "no appendix heading: whole document counts as body")
PY

# ---- 2. pandoc markdown -> html fragment, then wrap in reference PDF design shell ---------------------------------
pandoc -f gfm+raw_html -t html5 --resource-path "$DOCS" "$DOCS/.REPORT_build.md" -o "$DOCS/.REPORT_raw.html" 2>"$TMP/pandoc.err" \
  || { cat "$TMP/pandoc.err" >&2; die "pandoc failed"; }
pandoc -f gfm+raw_html -t html5 --resource-path "$DOCS" "$TMP/body.md" -o "$DOCS/.REPORT_body_raw.html" 2>"$TMP/pandoc.err" \
  || { cat "$TMP/pandoc.err" >&2; die "pandoc body failed"; }

"$PY" - "$ROOT" "$DOCS" "$DOCS/.REPORT_raw.html" "$DOCS/.REPORT_build.html" "$DOCS/.REPORT_body_raw.html" "$DOCS/.REPORT_body.html" <<'PY'
import base64, html, mimetypes, re, sys
from pathlib import Path

root = Path(sys.argv[1])
docs = Path(sys.argv[2])
raw_full, out_full, raw_body, out_body = map(Path, sys.argv[3:7])

def data_uri(rel_to_root: str) -> str:
    p = root / rel_to_root
    if not p.is_file():
        return ""
    mime = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"

def inline_local_imgs(fragment: str) -> str:
    def repl(m):
        src = m.group(1)
        if src.startswith(("data:", "http://", "https://")):
            return m.group(0)
        cand = (docs / src).resolve()
        if not cand.is_file():
            return m.group(0)
        mime = mimetypes.guess_type(str(cand))[0] or ("image/svg+xml" if cand.suffix == ".svg" else "image/png")
        b64 = base64.b64encode(cand.read_bytes()).decode("ascii")
        return f'src="data:{mime};base64,{b64}"'
    return re.sub(r'src="([^"]+)"', repl, fragment)

def build_toc(fragment: str) -> str:
    # Extract h2 and h3 headings
    headings = re.findall(r"<(h[23])[^>]*>(.*?)</\1>", fragment, flags=re.S)
    sections = []
    current = None
    for tag, inner in headings:
        plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", inner))).strip()
        if tag == "h2":
            m = re.match(r"^(\d+)\.\s+(.*)$", plain)
            if m:
                sec_code = f"§{m.group(1)}"
                title = plain
            elif plain.startswith("부록"):
                sec_code = "부록"
                title = plain
            else:
                sec_code = ""
                title = plain
            current = {"title": title, "code": sec_code, "subs": []}
            sections.append(current)
        elif tag == "h3" and current is not None:
            # shorten parenthetical noise in TOC if very long
            short = re.sub(r"\s*\([^)]{26,}\)", "", plain)
            current["subs"].append(short)

    mid = (len(sections) + 1) // 2
    cols = [sections[:mid], sections[mid:]]
    col_html = []
    for col in cols:
        items = []
        for s in col:
            subs_html = "".join(f'<div class="toc-sub">{html.escape(sub)}</div>' for sub in s["subs"])
            items.append(
                f'<div class="toc-sec">'
                f'  <div class="toc-h2"><span>{html.escape(s["title"])}</span><span class="toc-code">{html.escape(s["code"])}</span></div>'
                f'  {subs_html}'
                f'</div>'
            )
        col_html.append(f'<div class="toc-col">{"".join(items)}</div>')
    return f'<div class="toc-grid">{"".join(col_html)}</div>'

def style_h2(fragment: str) -> str:
    def repl(m):
        attrs, inner = m.group(1), m.group(2)
        plain = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", inner))).strip()
        # split main title and optional trailing parenthetical subtitle
        pm = re.match(r"^(.*?)\s+(\([^)]+\))$", plain)
        if pm:
            inner_fmt = f'{html.escape(pm.group(1))} <span class="h2-en">{html.escape(pm.group(2))}</span>'
        else:
            inner_fmt = html.escape(plain)
        return f'<h2{attrs}><span class="slash-accent"></span>{inner_fmt}</h2>'
    return re.sub(r"<h2([^>]*)>(.*?)</h2>", repl, fragment, flags=re.S)

CSS = """
@page {
  size: A4;
  margin: 18mm 15mm 18mm 15mm;
  @top-right {
    content: "2026. 12. 11";
    font-family: "Apple SD Gothic Neo", "Noto Sans CJK KR", sans-serif;
    font-size: 7.5pt;
    color: #94a3b8;
  }
  @bottom-center {
    content: "- " counter(page) " -";
    font-family: "Apple SD Gothic Neo", "Noto Sans CJK KR", sans-serif;
    font-size: 8pt;
    color: #94a3b8;
  }
}
@page cover {
  size: A4;
  margin: 0;
  background: #0b0e17;
  @top-right { content: none; }
  @bottom-center { content: none; }
}
@page :first {
  margin: 0;
  background: #0b0e17;
  @top-right { content: none; }
  @bottom-center { content: none; }
}
* { box-sizing: border-box; }
html, body {
  margin: 0;
  padding: 0;
  font-family: "Apple SD Gothic Neo", "SF Pro Display", "Noto Sans CJK KR", "Malgun Gothic", sans-serif;
  font-size: 9.2pt;
  line-height: 1.65;
  letter-spacing: -0.015em;
  color: #1e293b;
  word-break: keep-all;
  overflow-wrap: break-word;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}

/* ---- Page 1: Full-Bleed Dark Cover ---- */
.cover-page {
  page: cover;
  width: 100%;
  height: 297mm;
  background: radial-gradient(circle at 82% 18%, rgba(124, 92, 255, 0.16), transparent 46%),
              linear-gradient(180deg, #07090e 0%, #0b0e17 100%);
  color: #f8fafc;
  padding: 18mm 18mm 15mm 18mm;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
  page-break-after: always;
  overflow: hidden;
}
.brand-row {
  display: flex;
  align-items: center;
  gap: 8pt;
}
.brand-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 20pt;
  height: 20pt;
  border-radius: 5pt;
  background: linear-gradient(135deg, #7c5cff, #5b3df5);
  position: relative;
}
.brand-mark::after {
  content: "";
  width: 3pt;
  height: 11pt;
  background: #ffffff;
  border-radius: 2pt;
  transform: rotate(22deg);
}
.brand-name {
  font-size: 11.5pt;
  font-weight: 800;
  letter-spacing: 0.12em;
  color: #ffffff;
}
.cover-hero {
  margin-top: 10mm;
}
.cover-kicker {
  font-size: 9.5pt;
  font-weight: 700;
  color: #9b82ff;
  letter-spacing: -0.01em;
  margin-bottom: 5pt;
}
.cover-title {
  font-size: 31pt;
  font-weight: 800;
  line-height: 1.24;
  letter-spacing: -0.03em;
  color: #ffffff;
  margin: 0 0 8pt 0;
}
.cover-sub {
  font-size: 10.5pt;
  line-height: 1.58;
  color: #94a3b8;
  max-width: 162mm;
  margin: 0 0 11pt 0;
}
.badge-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6pt;
}
.badge-primary {
  background: #7c5cff;
  color: #ffffff;
  font-size: 8.2pt;
  font-weight: 700;
  padding: 4pt 10pt;
  border-radius: 999px;
}
.badge-outline {
  background: rgba(255,255,255,0.04);
  border: 1px solid #2b3346;
  color: #cbd5e1;
  font-size: 8pt;
  font-weight: 500;
  padding: 4pt 10pt;
  border-radius: 999px;
}

/* Cover overlapping screenshots */
.cover-showcase {
  position: relative;
  height: 88mm;
  margin: 2mm 0 2mm 0;
  overflow: hidden;
}
.shot-back {
  position: absolute;
  right: 0;
  top: 0;
  width: 114mm;
  height: 75mm;
  border-radius: 7pt;
  border: 1px solid #262e42;
  box-shadow: 0 16px 40px rgba(0, 0, 0, 0.65);
  overflow: hidden;
  background: #111520;
}
.shot-front {
  position: absolute;
  left: 0;
  bottom: 0;
  width: 120mm;
  height: 75mm;
  border-radius: 7pt;
  border: 1px solid #354059;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.78);
  overflow: hidden;
  background: #111520;
  z-index: 2;
}
.shot-back img, .shot-front img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: cover;
  object-position: top center;
  border: none;
  margin: 0;
}

/* Cover bottom meta + summary card */
.cover-bottom {
  position: relative;
  z-index: 5;
  display: flex;
  gap: 10mm;
  align-items: flex-end;
  border-top: 1px solid #1e2433;
  padding-top: 6mm;
}
.meta-table {
  flex: 1.35;
  width: 100%;
  border-collapse: collapse;
  margin: 0;
}
.meta-table td {
  border: none;
  border-bottom: 1px solid #181e2c;
  padding: 4pt 0;
  font-size: 8.6pt;
  background: transparent !important;
}
.meta-table tr:last-child td { border-bottom: none; }
.meta-k {
  color: #64748b;
  width: 28%;
  font-weight: 500;
}
.meta-v {
  color: #e2e8f0;
  font-weight: 600;
}
.cover-stat-card {
  flex: 0.9;
  background: #10141f;
  border: 1px solid #252d40;
  border-radius: 8pt;
  padding: 10pt 12pt;
}
.cover-stat-kicker {
  font-size: 7.8pt;
  color: #94a3b8;
  margin-bottom: 3pt;
}
.cover-stat-big {
  font-size: 15.5pt;
  font-weight: 800;
  color: #ffffff;
  letter-spacing: -0.02em;
  margin-bottom: 4pt;
}
.cover-stat-sub {
  font-size: 7.8pt;
  line-height: 1.45;
  color: #34d399;
}

/* ---- Page 2: TOC ---- */
.toc-page {
  page-break-after: always;
}
.toc-title {
  display: flex;
  align-items: baseline;
  gap: 7pt;
  font-size: 16pt;
  font-weight: 800;
  color: #0f172a;
  border-bottom: 2px solid #0f172a;
  padding-bottom: 6pt;
  margin: 0 0 12pt 0;
}
.toc-en {
  font-size: 10.5pt;
  font-weight: 400;
  color: #64748b;
}
.toc-grid {
  display: flex;
  gap: 10mm;
  align-items: flex-start;
}
.toc-col {
  flex: 1;
}
.toc-sec {
  margin-bottom: 9pt;
}
.toc-h2 {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  font-size: 9.2pt;
  font-weight: 700;
  color: #0f172a;
  border-bottom: 1.2px solid #cbd5e1;
  padding-bottom: 2.5pt;
  margin-bottom: 3pt;
}
.toc-code {
  font-size: 8.2pt;
  font-weight: 700;
  color: #7c5cff;
  margin-left: 6pt;
  white-space: nowrap;
  flex-shrink: 0;
}
.toc-sub {
  font-size: 7.9pt;
  line-height: 1.45;
  color: #475569;
  padding: 1.8pt 0 1.8pt 4pt;
  border-bottom: 1px solid #f1f5f9;
}
.toc-note {
  margin-top: 12pt;
  background: #f5f3ff;
  border-left: 3.5px solid #7c5cff;
  border-radius: 0 6pt 6pt 0;
  padding: 9pt 11pt;
  font-size: 8.3pt;
  line-height: 1.55;
  color: #312e81;
}

/* ---- Body Typography & Elements ---- */
.slash-accent {
  display: inline-block;
  width: 3.5pt;
  height: 13pt;
  background: #7c5cff;
  border-radius: 1.5pt;
  transform: skewX(-16deg);
  margin-right: 7pt;
  vertical-align: -1.5pt;
}
.toc-title .slash-accent {
  height: 15pt;
  margin-right: 2pt;
}
.report-body h2 {
  font-size: 14pt;
  font-weight: 800;
  color: #0f172a;
  letter-spacing: -0.02em;
  border-bottom: 1.8px solid #111827;
  padding-bottom: 4pt;
  margin: 18pt 0 9pt 0;
  page-break-after: avoid;
}
.report-body h2:first-of-type {
  margin-top: 0;
}
.h2-en {
  font-size: 9.5pt;
  font-weight: 400;
  color: #64748b;
  margin-left: 4pt;
}
.report-body h3 {
  font-size: 10.6pt;
  font-weight: 700;
  color: #0f172a;
  margin: 12pt 0 5pt 0;
  page-break-after: avoid;
}
.report-body h4 {
  font-size: 9.4pt;
  font-weight: 700;
  color: #334155;
  margin: 9pt 0 4pt 0;
  page-break-after: avoid;
  break-after: avoid;
}
.report-body p {
  margin: 4.5pt 0;
}
.report-body ul, .report-body ol {
  margin: 4pt 0 6pt 0;
  padding-left: 15pt;
}
.report-body li {
  margin: 2pt 0;
}
.report-body hr {
  border: none;
  border-top: 1px solid #e2e8f0;
  margin: 12pt 0;
}
.report-body a {
  color: #4f46e5;
  text-decoration: none;
}

/* KPI 4-Card Strip */
.kpi-strip {
  display: flex;
  gap: 7pt;
  margin: 8pt 0 11pt 0;
  page-break-inside: avoid;
}
.kpi-card {
  flex: 1;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6pt;
  padding: 7.5pt 8.5pt;
}
.kpi-card.kpi-dark {
  background: #0f1420;
  border-color: #1e293b;
  color: #f8fafc;
}
.kpi-val {
  font-size: 13pt;
  font-weight: 800;
  letter-spacing: -0.02em;
  color: #0f172a;
  margin-bottom: 2pt;
}
.kpi-dark .kpi-val { color: #ffffff; }
.kpi-lbl {
  font-size: 8pt;
  font-weight: 700;
  color: #475569;
  margin-bottom: 2pt;
}
.kpi-dark .kpi-lbl { color: #a78bfa; }
.kpi-sub {
  font-size: 7.1pt;
  line-height: 1.38;
  color: #64748b;
}
.kpi-dark .kpi-sub { color: #94a3b8; }

/* Tables: Dark Header + Horizontal Rules Only */
.report-body table {
  width: 100%;
  max-width: 100%;
  border-collapse: collapse;
  margin: 5.5pt 0 8pt 0;
  font-size: 8pt;
  line-height: 1.44;
  page-break-inside: auto;
}
.report-body thead { display: table-header-group; }
.report-body tr { page-break-inside: avoid; }
.report-body th {
  background: #0f141e;
  color: #f8fafc;
  font-weight: 700;
  text-align: left;
  padding: 2.6pt 5pt;
  line-height: 1.25;
  font-size: 7.8pt;
  border: none;
  vertical-align: middle;
  word-break: keep-all;
  overflow-wrap: normal;
}
.report-body th:first-child { border-top-left-radius: 4pt; }
.report-body th:last-child { border-top-right-radius: 4pt; }
.report-body td {
  padding: 4pt 6pt;
  border: none;
  border-bottom: 1px solid #e2e8f0;
  vertical-align: top;
  overflow-wrap: break-word;
}
.report-body td code, .report-body th code {
  overflow-wrap: break-word;
  word-break: normal;
}
.report-body th code {
  background: rgba(255,255,255,0.14);
  color: #f8fafc;
  border-color: rgba(255,255,255,0.22);
}
.report-body tbody tr:last-child { break-before: avoid; page-break-before: avoid; }
.report-body tbody tr:nth-child(even) td {
  background: #fafbfd;
}

/* Inline Code & Dark Terminal Blocks */
.report-body code {
  font-family: "SF Mono", Menlo, "Courier New", monospace;
  font-size: 7.9pt;
  background: #f1f5f9;
  border: 1px solid #e2e8f0;
  border-radius: 3pt;
  padding: 0.5pt 3pt;
  color: #0f172a;
}
.report-body pre {
  background: #0f1420;
  color: #e2e8f0;
  border: 1px solid #1e293b;
  border-radius: 6pt;
  padding: 8pt 10pt;
  font-size: 7.7pt;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-all;
  page-break-inside: avoid;
  margin: 6pt 0 9pt 0;
}
.report-body pre code {
  background: none;
  border: none;
  padding: 0;
  color: inherit;
  font-size: inherit;
}

/* Callouts */
.report-body blockquote {
  background: #f6f4ff;
  border-left: 3.5px solid #7c5cff;
  border-radius: 0 5pt 5pt 0;
  margin: 6pt 0 8pt 0;
  padding: 6.5pt 10pt;
  font-size: 8.4pt;
  line-height: 1.55;
  color: #1e1b4b;
  page-break-inside: avoid;
}
.report-body blockquote p { margin: 2pt 0; }

/* Diagrams & Screenshot Grids */
.diagram-card {
  margin: 5pt 0 7pt 0;
  padding: 5pt 7pt;
  border-radius: 7pt;
  page-break-inside: avoid;
  text-align: center;
}
.diagram-light {
  background: #ffffff;
  border: 1px solid #cbd5e1;
}
.diagram-dark {
  background: #0f1420;
  border: 1px solid #242b3d;
}
.diagram-card img {
  display: block;
  max-width: 100%;
  max-height: 185mm;
  width: auto;
  height: auto;
  margin: 0 auto;
}
.diagram-card figcaption {
  margin-top: 4pt;
  font-size: 7.7pt;
  color: #64748b;
  text-align: center;
}
.diagram-dark figcaption {
  color: #94a3b8;
}
.fig-grid-2 {
  display: flex;
  gap: 8pt;
  margin: 5pt 0 7pt 0;
  page-break-inside: avoid;
}
.fig-grid-2 figure {
  flex: 1;
  margin: 0;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6pt;
  padding: 5pt;
}
.fig-grid-2 img {
  display: block;
  width: 100%;
  height: auto;
  max-height: 230pt;
  object-fit: contain;
  background: #0f172a;
  border-radius: 3pt;
  border: 1px solid #cbd5e1;
}
.shot-card {
  margin: 6pt 0 9pt 0;
  padding: 5pt;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
  border-radius: 6pt;
  page-break-inside: avoid;
  text-align: center;
}
.shot-card img {
  display: block;
  width: 100%;
  height: auto;
  max-height: 175mm;
  object-fit: contain;
  margin: 0 auto;
  border-radius: 3pt;
  border: 1px solid #cbd5e1;
}
.shot-card figcaption {
  margin-top: 4pt;
  font-size: 7.6pt;
  line-height: 1.4;
  color: #475569;
  text-align: center;
}
.fig-grid-2 figcaption {
  margin-top: 4pt;
  font-size: 7.4pt;
  line-height: 1.4;
  color: #475569;
  text-align: center;
}
"""

def wrap_html(fragment: str) -> str:
    frag = style_h2(inline_local_imgs(fragment))
    toc_html = build_toc(frag)
    shot_front = data_uri("evidence/ui_final/01_dashboard_first_screen.png")
    shot_back = data_uri("evidence/ui_final/08_analysis_maritime.png")
    return f"""<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="utf-8" />
<title>WarAlarm NCP 3-VM 운영 아키텍처 최종 보고서</title>
<style>{CSS}</style>
</head>
<body>
  <section class="cover-page">
    <div>
      <div class="brand-row">
        <span class="brand-mark"></span>
        <span class="brand-name">WAR-ALARM</span>
      </div>
      <div class="cover-hero">
        <div class="cover-kicker">NCP VPC 3-VM · OSINT 위기정보 관제 · 고가용성 아키텍처</div>
        <h1 class="cover-title">흩어진 위기 신호를,<br/>사건 단위로 묶고 검증해<br/>중단 없이 전달합니다</h1>
        <p class="cover-sub">한반도·동북아 및 글로벌 공개 OSINT와 정량 텔레메트리를 수집·중복 제거·규칙/AI 이중 판정하고, NCP 3-VM 망 분리·L1/L2 캐시·암호화 SFTP 백업으로 운영 재현성을 검증한 위기정보 관제 플랫폼</p>
        <div class="badge-row">
          <span class="badge-primary">최종 보고서 · NCP 실측 반영</span>
          <span class="badge-outline">release-2026-12-rc4 · 3-VM HA · 27 활성 출처 · PG pytest 1,077 passed</span>
        </div>
      </div>
    </div>

    <div class="cover-showcase">
      <div class="shot-back"><img src="{shot_back}" alt="해상 동향 분석 화면" /></div>
      <div class="shot-front"><img src="{shot_front}" alt="WarAlarm 상황판 첫 화면" /></div>
    </div>

    <div class="cover-bottom">
      <table class="meta-table">
        <tr><td class="meta-k">과목명</td><td class="meta-v">인프라 설계 및 구축</td></tr>
        <tr><td class="meta-k">학기</td><td class="meta-v">2026학년도 2학기</td></tr>
        <tr><td class="meta-k">소속 / 학번</td><td class="meta-v">컴퓨터공학과 · 32203345</td></tr>
        <tr><td class="meta-k">작성자</td><td class="meta-v">이온</td></tr>
        <tr><td class="meta-k">프로젝트</td><td class="meta-v">war-alarm (FastAPI + PostgreSQL 16 + NCP 3-VM)</td></tr>
        <tr><td class="meta-k">작성일</td><td class="meta-v">2026. 12. 11</td></tr>
      </table>
      <div class="cover-stat-card">
        <div class="cover-stat-kicker">NCP 실측 요약 (2026-12-06~07)</div>
        <div class="cover-stat-big">무중단 전환 · RTO 1.6 s</div>
        <div class="cover-stat-sub">k6 cache_on 131 RPS · 지도 p95 44 ms · 오류 0 %<br/>pytest 1,077 · Checkov 42/0 · 실청구 1,380원</div>
      </div>
    </div>
  </section>

  <section class="toc-page">
    <h1 class="toc-title"><span class="slash-accent"></span>목차 <span class="toc-en">(Contents)</span></h1>
    {toc_html}
    <div class="toc-note">
      <strong>실측 안내:</strong> NCP 배포·부하·페일오버·백업 복구·S1/S4·과금은 2026-12-06 21:04 ~ 12-07 01:08 KST에 <code>release-2026-12-rc4</code>(<code>a252f31</code>)로 측정했고, 종료 후 자원을 모두 삭제했습니다. 캡처의 공인 IP·계정 정보는 가렸습니다.
    </div>
  </section>

  <main class="report-body">
    {frag}
  </main>
</body>
</html>
"""

out_full.write_text(wrap_html(raw_full.read_text(encoding="utf-8")), encoding="utf-8")
out_body.write_text(wrap_html(raw_body.read_text(encoding="utf-8")), encoding="utf-8")
PY

# ---- 3. html -> pdf (Playwright Chromium) -----------------------------------------------------------------------
"$PY" - "$DOCS/.REPORT_build.html" "$OUT" "$DOCS/.REPORT_body.html" "$TMP/body.pdf" <<'PY'
import re, sys
from pathlib import Path
from playwright.sync_api import sync_playwright

def to_pdf(browser, html_file, pdf_file):
    page = browser.new_page()
    page.goto(Path(html_file).resolve().as_uri(), wait_until="load")
    page.wait_for_timeout(600)
    page.pdf(path=pdf_file, format="A4", print_background=True, prefer_css_page_size=True)
    page.close()

def pages(pdf_file):
    data = Path(pdf_file).read_bytes()
    return len(re.findall(rb"/Type\s*/Page[^s]", data))

with sync_playwright() as pw:
    browser = pw.chromium.launch()
    try:
        to_pdf(browser, sys.argv[1], sys.argv[2])
        to_pdf(browser, sys.argv[3], sys.argv[4])
    finally:
        browser.close()

total, body = pages(sys.argv[2]), pages(sys.argv[4])
content_body = max(1, body - 2)
print(f"PDF: {sys.argv[2]}")
print(f"total pages: {total}; body pages incl. cover/TOC (appendix excluded): {body}; body content pages (excl. cover/TOC/appendix): {content_body}")
print("body length: " + ("OK (10-30 pages)" if 10 <= content_body <= 30 else f"CHECK RANGE (content={content_body}, with_cover_toc={body})"))
PY
echo "size: $(wc -c < "$OUT" | tr -d ' ') bytes"
