#!/usr/bin/env bash
# Build the submission zip: dist/<학번>_<이름>_최종과제.zip   (T22 Step 4)
#
#   scripts/package_submission.sh <학번> <이름>
#
# What goes in : README.md, docs/ (REPORT.md, REPORT.pdf, img/ and the other docs the report links to), terraform/ (policies;
#                tfvars.example only), src/, migrations/, deploy/ (.env.example only), scripts/, tests/, scenarios/,
#                evidence/, wiki/, tasks/, ai-log.md, THIRD_PARTY.md, LICENSE, pyproject.toml, Dockerfile,
#                docker-compose.yml, alembic.ini, plus .github/ (the CI the report cites), .gitignore, .gitleaksignore.
# What never goes in (enforced twice: rsync excludes AND a check of the finished zip, which fails the run):
#                .env / **/.env / .env.* (except .env.example), *.tfstate*, *.tfvars (except *.tfvars.example), *.tfplan,
#                .terraform/, *.pem, *.key, .venv/, .cache/, .claude/ (incl. worktree copies), demo.db, backups/, __pycache__/,
#                .pytest_cache/, .mypy_cache/, .ruff_cache/, .hypothesis/, node_modules/, dist/.
# Secret scan  : gitleaks runs on (1) a plain `git clone` copy of this repository - NEVER in the worktree: in a git worktree
#                `.git` is a file, the git scan fails and still prints "no leaks found" (a false pass; we saw it on 2026-11-27) -
#                and (2) the UNZIPPED package with --no-git. A scan that did not actually scan (0 commits, "failed to scan",
#                any ERR line) FAILS the run. gitleaks is the local binary, else the pinned docker image.
# Human check  : the evidence/ image list is printed; whether an IP, key or account is visible is decided by a person.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GITLEAKS_IMAGE="zricethezav/gitleaks:v8.21.2"
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
warn() { printf 'WARNING: %s\n' "$*" >&2; }
log() { printf '[package] %s\n' "$*"; }

[[ $# -eq 2 ]] || die "usage: $0 <학번> <이름>"
STUDENT_ID="$1"
STUDENT_NAME="$2"
[[ "$STUDENT_ID" =~ ^[0-9A-Za-z_-]+$ ]] || die "학번 may only contain letters, digits, _ and -"
[[ "$STUDENT_NAME" != *"/"* && "$STUDENT_NAME" != *".."* && -n "$STUDENT_NAME" ]] || die "이름 must not contain '/' or '..'"
for tool in zip unzip rsync git; do
  command -v "$tool" >/dev/null 2>&1 || die "$tool is required"
done

cd "$ROOT"
git rev-parse --git-dir >/dev/null 2>&1 || die "not a git repository"
ZIP="$ROOT/dist/${STUDENT_ID}_${STUDENT_NAME}_최종과제.zip"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
STAGE="$TMP/stage"
mkdir -p "$STAGE" "$ROOT/dist"

if [[ ! -f docs/REPORT.pdf ]]; then
  warn "docs/REPORT.pdf is missing - run scripts/build_report_pdf.sh first (the zip would lack the PDF)"
elif [[ docs/REPORT.md -nt docs/REPORT.pdf ]]; then
  warn "docs/REPORT.pdf is OLDER than docs/REPORT.md - rebuild it with scripts/build_report_pdf.sh"
fi

# ---- 1. stage ----------------------------------------------------------------------------------------------------
INCLUDE=(README.md docs demo terraform src migrations deploy scripts tests scenarios evidence wiki tasks ai-log.md THIRD_PARTY.md
         LICENSE pyproject.toml Dockerfile docker-compose.yml alembic.ini .github .gitignore .gitleaksignore)
EXCLUDES=(
  --include='.env.example' --include='*.tfvars.example'
  --exclude='.env' --exclude='.env.*' --exclude='*.tfstate' --exclude='*.tfstate.*' --exclude='*.tfvars' --exclude='*.tfplan'
  --exclude='.terraform/' --exclude='*.pem' --exclude='*.key' --exclude='.venv/' --exclude='.cache/' --exclude='.claude/'
  --exclude='demo.db' --exclude='backups/' --exclude='__pycache__/' --exclude='.pytest_cache/' --exclude='.mypy_cache/'
  --exclude='.ruff_cache/' --exclude='.hypothesis/' --exclude='node_modules/' --exclude='dist/' --exclude='.DS_Store'
  --exclude='.REPORT_build*' --exclude='backend.hcl'
)
present=()
for item in "${INCLUDE[@]}"; do
  if [[ -e "$item" ]]; then present+=("$item"); else warn "not found, skipped: $item"; fi
done
rsync -aR "${EXCLUDES[@]}" -- "${present[@]}" "$STAGE/"
log "staged $(find "$STAGE" -type f | wc -l | tr -d ' ') files"

# ---- 2. zip + verify forbidden patterns inside the finished zip ---------------------------------------------------------
rm -f "$ZIP"
(cd "$STAGE" && zip -qr -X "$ZIP" .)
unzip -Z1 "$ZIP" > "$TMP/listing.txt"
FORBIDDEN='(^|/)\.env$|(^|/)\.env\.[^/]*$|\.tfstate|\.tfvars$|\.tfplan$|(^|/)\.terraform/|\.pem$|\.key$|(^|/)\.venv/|(^|/)\.cache/|(^|/)\.claude/|(^|/)demo\.db$|(^|/)backups/|__pycache__|\.pytest_cache|\.mypy_cache|\.ruff_cache|\.hypothesis|node_modules|(^|/)dist/|(^|/)backend\.hcl$'
bad="$(grep -E "$FORBIDDEN" "$TMP/listing.txt" | grep -v -E '(^|/)\.env\.example$' || true)"
if [[ -n "$bad" ]]; then
  printf 'FORBIDDEN entries found inside the zip:\n%s\n' "$bad" >&2
  rm -f "$ZIP"
  die "zip removed; fix the exclude rules"
fi
log "zip check OK: no forbidden pattern among $(wc -l < "$TMP/listing.txt" | tr -d ' ') entries"

# ---- 3. gitleaks (clone copy, git mode + unzipped package, no-git) ------------------------------------------------
run_gitleaks() {  # run_gitleaks <dir> <extra args...>  -> prints output, returns gitleaks' exit code
  local dir="$1"
  shift
  if command -v gitleaks >/dev/null 2>&1; then
    (cd "$dir" && gitleaks detect --source . --redact --no-banner "$@") 2>&1
  else
    command -v docker >/dev/null || { echo "neither gitleaks nor docker found"; return 127; }
    # -w /repo + --source . keeps file paths relative, so .gitleaksignore fingerprints (path:rule:line) match in --no-git mode
    docker run --rm -v "$dir":/repo -w /repo "$GITLEAKS_IMAGE" detect --source . --redact --no-banner "$@" 2>&1
  fi
}
strip_ansi() { sed -E 's/\x1b\[[0-9;]*m//g'; }

CLONE="$TMP/clone"
git clone -q --no-hardlinks --local "$ROOT" "$CLONE"
HEAD_SHA="$(git rev-parse HEAD)"
git -C "$CLONE" checkout -q "$HEAD_SHA"
if [[ -n "$(git status --porcelain)" ]]; then
  warn "the working tree has uncommitted changes: the clone scan covers COMMITTED history only; the zip contents are scanned separately below"
fi
log "gitleaks (git mode) on a plain clone of $HEAD_SHA"
set +e
out_git="$(run_gitleaks "$CLONE" | strip_ansi)"
rc_git=$?
set -e
printf '%s\n' "$out_git" | tail -4
commits="$(printf '%s\n' "$out_git" | sed -nE 's/.*[^0-9]([0-9]+) commits scanned.*/\1/p' | tail -1)"
if [[ "$rc_git" -ne 0 ]] || printf '%s\n' "$out_git" | grep -qE 'failed to scan|ERR |leaks found: [1-9]'; then
  rm -f "$ZIP"
  die "gitleaks (git mode) reported a problem (exit $rc_git); zip removed"
fi
[[ -n "$commits" && "$commits" -gt 0 ]] || { rm -f "$ZIP"; die "gitleaks scanned 0 commits - that is a false pass, not a clean result; zip removed"; }
log "git mode: $commits commits scanned, no leaks"

UNZ="$TMP/unzipped"
mkdir -p "$UNZ"
unzip -q "$ZIP" -d "$UNZ"
log "gitleaks (--no-git) on the unzipped package"
set +e
out_dir="$(run_gitleaks "$UNZ" --no-git | strip_ansi)"
rc_dir=$?
set -e
printf '%s\n' "$out_dir" | tail -4
if [[ "$rc_dir" -ne 0 ]] || printf '%s\n' "$out_dir" | grep -qE 'failed to scan|ERR |leaks found: [1-9]'; then
  rm -f "$ZIP"
  die "gitleaks (--no-git) reported a problem (exit $rc_dir); zip removed"
fi
printf '%s\n' "$out_dir" | grep -qE 'scanned ~?[0-9]+ bytes|scan completed' || warn "could not confirm the --no-git scan read any bytes - inspect the output above"
log "unzipped package: no leaks"

# ---- 4. human check list -------------------------------------------------------------------------------------------
echo
echo "================ 사람이 확인할 것 (자동 판정 아님) ================"
echo "evidence/ 이미지 목록입니다. 캡처에 공인 IP·키·계정·웹훅 URL이 보이는지 직접 열어 확인하세요."
(cd "$STAGE" && find evidence \( -iname '*.png' -o -iname '*.jpg' -o -iname '*.jpeg' -o -iname '*.gif' \) | sort)
echo "=================================================================="
echo
log "OK: ${ZIP#"$ROOT"/} ($(du -h "$ZIP" | cut -f1)); commit $HEAD_SHA; uncommitted files are in the zip but not in that commit"
