"""Reproducible Wikidata Q-ID verification for the Korea theater gazetteer (B''-4).

Every ``KOREA_THEATER_GAZETTEER`` entry whose ``source`` is ``wikidata/Q...`` is checked
against the live Wikidata API:

1. ``wbgetentities``  -> ko/en labels + the P625 coordinate claim of the recorded Q-ID.
2. ``wbsearchentities`` -> does a label search (ko name, and the retrieved en label)
   actually surface that Q-ID? Recorded as corroborating evidence.
3. Great-circle distance between the recorded gazetteer coordinate and P625.

Verdict rules (B''-4):
  * label must match (the gazetteer name appears in the ko label, or the ko label appears
    in the gazetteer name/description), AND
  * distance must be within tolerance: 2.0 km for ``precision="exact"`` entries (point
    facilities / launch sites), 5.0 km for ``precision="representative"`` entries
    (시·군·도 center representative points).
  * ``precision="area"`` entries are reported but always marked ``REVIEW`` - an area
    representative point cannot be distance-verified against a single P625 point.

Anything else is a FAIL and must be reverted to ``source="unverified"`` /
``needs_review=True`` in ``src/war_alarm/domain/coordinates.py``.

Nothing is written back into the gazetteer by this script: it only produces the evidence
files that ``tests/test_gazetteer_normalization.py`` asserts against.

Usage:
    .venv/bin/python scripts/verify_gazetteer_wikidata.py
    .venv/bin/python scripts/verify_gazetteer_wikidata.py --out-dir scripts/output

Exit codes:
    0 - every queried entry produced a verdict (PASS or FAIL); the report was written.
    2 - the Wikidata API could not be reached; no verdict is trustworthy. In that case
        every ``wikidata/Q...`` entry must be reverted to unverified.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from war_alarm.domain.coordinates import KOREA_THEATER_GAZETTEER, GazetteerEntry  # noqa: E402

WIKIDATA_API = "https://www.wikidata.org/w/api.php"
USER_AGENT = "warAlarm-gazetteer-verify/1.0 (offline crisis-map gazetteer audit)"
REQUEST_TIMEOUT_SEC = 25.0
REQUEST_PAUSE_SEC = 1.0
SEARCH_RESULT_LIMIT = 20
GETENTITIES_BATCH = 40
# Wikidata answers bursts with HTTP 429; retry with exponential backoff instead of
# declaring the API unreachable.
MAX_RETRIES = 6
RETRY_BACKOFF_SEC = 4.0

# Distance tolerance by recorded precision (km).
TOLERANCE_KM: dict[str, float] = {"exact": 2.0, "representative": 5.0}

EARTH_RADIUS_KM = 6371.0088


class WikidataUnreachable(RuntimeError):
    """Raised when the Wikidata API cannot be queried at all."""


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres between two WGS84 points."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    d_phi = p2 - p1
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


def api_get(params: dict[str, str]) -> dict[str, Any]:
    """Issue one Wikidata action-API GET and return the parsed JSON body."""
    query = urllib.parse.urlencode({**params, "format": "json", "maxlag": "5"})
    request = urllib.request.Request(
        f"{WIKIDATA_API}?{query}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SEC) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code not in (429, 503, 504):
                raise WikidataUnreachable(f"HTTPError {exc.code}: {exc}") from exc
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            delay = float(retry_after) if (retry_after or "").isdigit() else RETRY_BACKOFF_SEC * (2**attempt)
            time.sleep(min(delay, 60.0))
            continue
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            time.sleep(RETRY_BACKOFF_SEC * (2**attempt))
            continue
        time.sleep(REQUEST_PAUSE_SEC)
        if "error" in payload:
            error = payload["error"]
            if error.get("code") == "maxlag":
                time.sleep(RETRY_BACKOFF_SEC * (2**attempt))
                last_error = RuntimeError(f"maxlag: {error}")
                continue
            raise WikidataUnreachable(f"API error: {error}")
        return payload
    raise WikidataUnreachable(f"{type(last_error).__name__}: {last_error} (after {MAX_RETRIES} attempts)")


def fetch_entities(qids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch ko/en labels and the P625 coordinate for each Q-ID (batched)."""
    out: dict[str, dict[str, Any]] = {}
    for start in range(0, len(qids), GETENTITIES_BATCH):
        batch = qids[start : start + GETENTITIES_BATCH]
        payload = api_get(
            {
                "action": "wbgetentities",
                "ids": "|".join(batch),
                "props": "labels|claims",
                "languages": "ko|en",
            }
        )
        for qid, entity in (payload.get("entities") or {}).items():
            if entity.get("missing") is not None:
                out[qid] = {"missing": True, "label_ko": None, "label_en": None, "coord": None}
                continue
            labels = entity.get("labels") or {}
            coord = None
            for claim in (entity.get("claims") or {}).get("P625", []):
                datavalue = (claim.get("mainsnak") or {}).get("datavalue") or {}
                value = datavalue.get("value") or {}
                if "latitude" in value and "longitude" in value:
                    coord = (float(value["latitude"]), float(value["longitude"]))
                    break
            out[qid] = {
                "missing": False,
                "label_ko": (labels.get("ko") or {}).get("value"),
                "label_en": (labels.get("en") or {}).get("value"),
                "coord": coord,
            }
    return out


def search_rank(term: str, language: str, qid: str) -> int | None:
    """1-based rank of `qid` in a wbsearchentities label search, or None if absent."""
    if not term:
        return None
    payload = api_get(
        {
            "action": "wbsearchentities",
            "search": term,
            "language": language,
            "uselang": language,
            "type": "item",
            "limit": str(SEARCH_RESULT_LIMIT),
        }
    )
    for rank, hit in enumerate((payload.get("search") or []), start=1):
        if hit.get("id") == qid:
            return rank
    return None


def _squash(text: str) -> str:
    """Drop whitespace and separator punctuation so '서해 위성 발사장' == '서해위성발사장'.

    Wikidata and the gazetteer differ only in spacing/punctuation for several entries
    (e.g. '녕변 원자력 연구소' vs '영변(녕변) 원자력연구소 핵시설 단지'), so the comparison is
    made on the squashed forms. No transliteration or alias guessing is performed: an entry
    whose ko label is absent or genuinely different stays a FAIL.
    """
    return "".join(ch for ch in text if not ch.isspace() and ch not in "·()[]{}<>'\"“”‘’,.…-–—/|")


def labels_match(entry: GazetteerEntry, key: str, label_ko: str | None, label_en: str | None) -> tuple[bool, str]:
    """Whether a Wikidata label denotes the same place as the gazetteer entry.

    Two accepted forms of evidence, in this order:

    1. ko label: purely textual substring match on the squashed forms (spacing and separator
       punctuation removed), because Wikidata and the gazetteer differ only in spacing for
       several entries.
    2. en label: accepted ONLY when the queried English label is an exact member of the
       entry's `approved_en_labels` - an operator-approved, committed literal. No case
       folding, no whitespace normalization, and the script never derives a romanization
       itself. An entry with an empty `approved_en_labels` can never pass on its en label.

    Returns:
        (matched, how) where `how` is 'ko_label', 'approved_en_label' or 'none'.
    """
    if label_ko:
        haystack = _squash(f"{key} {entry.name} {entry.description}")
        needle = _squash(label_ko)
        if needle and needle in haystack:
            return True, "ko_label"
        if needle and (_squash(key) in needle or _squash(entry.name) in needle):
            return True, "ko_label"

    approved = tuple(getattr(entry, "approved_en_labels", ()) or ())
    if approved and label_en is not None and label_en in approved:
        return True, "approved_en_label"

    return False, "none"


@dataclass
class Row:
    key: str
    qid: str
    type: str
    precision: str
    recorded_lat: float
    recorded_lon: float
    label_ko: str | None
    label_en: str | None
    wd_lat: float | None
    wd_lon: float | None
    distance_km: float | None
    tolerance_km: float | None
    label_ok: bool
    label_match_via: str
    approved_en_labels: tuple[str, ...]
    search_rank_ko: int | None
    search_rank_en: int | None
    verdict: str
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.key,
            "recorded_qid": self.qid,
            "type": self.type,
            "precision": self.precision,
            "recorded_coord": [self.recorded_lat, self.recorded_lon],
            "wikidata_label_ko": self.label_ko,
            "wikidata_label_en": self.label_en,
            "wikidata_coord": [self.wd_lat, self.wd_lon] if self.wd_lat is not None else None,
            "distance_km": self.distance_km,
            "tolerance_km": self.tolerance_km,
            "label_match": self.label_ok,
            "label_match_via": self.label_match_via,
            "approved_en_labels": list(self.approved_en_labels),
            "search_rank_ko": self.search_rank_ko,
            "search_rank_en": self.search_rank_en,
            "verdict": self.verdict,
            "reason": self.reason,
        }


def build_rows() -> list[Row]:
    targets = [
        (key, entry)
        for key, entry in KOREA_THEATER_GAZETTEER.items()
        if entry.source.startswith("wikidata/Q")
    ]
    qids = [entry.source.split("/", 1)[1] for _key, entry in targets]
    entities = fetch_entities(qids)

    rows: list[Row] = []
    for key, entry in targets:
        qid = entry.source.split("/", 1)[1]
        info = entities.get(qid) or {"missing": True, "label_ko": None, "label_en": None, "coord": None}
        label_ko = info.get("label_ko")
        label_en = info.get("label_en")
        coord = info.get("coord")

        rank_ko = search_rank(key, "ko", qid)
        rank_en = search_rank(label_en or "", "en", qid) if label_en else None

        label_ok, label_via = labels_match(entry, key, label_ko, label_en)
        tolerance = TOLERANCE_KM.get(entry.precision)
        distance = None
        if coord is not None:
            distance = haversine_km(entry.latitude, entry.longitude, coord[0], coord[1])

        if info.get("missing"):
            verdict, reason = "FAIL", "Q-ID does not exist on Wikidata"
        elif entry.precision == "area":
            verdict, reason = "REVIEW", "area precision: a single P625 point cannot verify an area representative point"
        elif coord is None:
            verdict, reason = "FAIL", "entity has no P625 coordinate claim"
        elif not label_ok:
            approved = tuple(getattr(entry, "approved_en_labels", ()) or ())
            verdict, reason = "FAIL", (
                f"label mismatch (ko={label_ko!r}, en={label_en!r}, approved_en_labels={approved!r})"
            )
        elif tolerance is None:
            verdict, reason = "FAIL", f"no distance tolerance defined for precision={entry.precision!r}"
        elif distance is not None and distance > tolerance:
            verdict, reason = "FAIL", f"distance {distance:.2f}km exceeds {tolerance:.1f}km tolerance"
        else:
            verdict, reason = "PASS", f"label match via {label_via}, {distance:.2f}km <= {tolerance:.1f}km"

        rows.append(
            Row(
                key=key,
                qid=qid,
                type=entry.type,
                precision=entry.precision,
                recorded_lat=entry.latitude,
                recorded_lon=entry.longitude,
                label_ko=label_ko,
                label_en=label_en,
                wd_lat=coord[0] if coord else None,
                wd_lon=coord[1] if coord else None,
                distance_km=round(distance, 3) if distance is not None else None,
                tolerance_km=tolerance,
                label_ok=label_ok,
                label_match_via=label_via,
                approved_en_labels=tuple(getattr(entry, "approved_en_labels", ()) or ()),
                search_rank_ko=rank_ko,
                search_rank_en=rank_en,
                verdict=verdict,
                reason=reason,
            )
        )
    return rows


def render_markdown(rows: list[Row], queried_at: str) -> str:
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.verdict] = counts.get(row.verdict, 0) + 1

    lines = [
        "# B''-4 Gazetteer Wikidata Q-ID Verification",
        "",
        f"- Queried at (UTC): `{queried_at}`",
        f"- Source of truth: `https://www.wikidata.org/w/api.php` (`wbsearchentities` + `wbgetentities`)",
        f"- Script: `scripts/verify_gazetteer_wikidata.py`",
        f"- Entries checked: {len(rows)}  |  "
        + "  |  ".join(f"{verdict}: {counts[verdict]}" for verdict in sorted(counts)),
        "- Tolerance: `precision=exact` → 2.0 km, `precision=representative` → 5.0 km,"
        " `precision=area` → not distance-verifiable (REVIEW).",
        "",
        "| 지명 | 기록된 Q-ID | 조회 라벨(ko) | 조회 라벨(en) | 승인 en라벨 | 조회 좌표 | 기록 좌표 | 거리(km) | 허용(km) | 라벨일치 | ko검색순위 | en검색순위 | 판정 | 근거 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        wd_coord = f"{row.wd_lat:.4f}, {row.wd_lon:.4f}" if row.wd_lat is not None else "-"
        dist = f"{row.distance_km:.3f}" if row.distance_km is not None else "-"
        tol = f"{row.tolerance_km:.1f}" if row.tolerance_km is not None else "-"
        lines.append(
            f"| {row.key} | {row.qid} | {row.label_ko or '-'} | {row.label_en or '-'} | "
            f"{', '.join(row.approved_en_labels) or '-'} | {wd_coord} | "
            f"{row.recorded_lat:.4f}, {row.recorded_lon:.4f} | {dist} | {tol} | "
            f"{('O(' + row.label_match_via + ')') if row.label_ok else 'X'} | {row.search_rank_ko or '-'} | {row.search_rank_en or '-'} | "
            f"**{row.verdict}** | {row.reason} |"
        )
    lines.append("")
    fails = [row for row in rows if row.verdict != "PASS"]
    if fails:
        lines.append("## Not verified (must be `source=\"unverified\"`, `needs_review=True`)")
        lines.append("")
        for row in fails:
            lines.append(f"- `{row.key}` ({row.qid}): {row.verdict} — {row.reason}")
        lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--out-dir",
        default=str(REPO_ROOT / "scripts" / "output"),
        help="Directory the verification report is written to (default: scripts/output).",
    )
    args = parser.parse_args()
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    queried_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    try:
        rows = build_rows()
    except WikidataUnreachable as exc:
        print(f"[FATAL] Wikidata API unreachable: {exc}", file=sys.stderr)
        print(
            "[FATAL] No Q-ID could be verified. Every 'wikidata/Q...' gazetteer entry must be "
            "reverted to source='unverified', needs_review=True.",
            file=sys.stderr,
        )
        return 2

    md_path = out_dir / "gazetteer_wikidata_verification.md"
    json_path = out_dir / "gazetteer_wikidata_verification.json"
    md_path.write_text(render_markdown(rows, queried_at), encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "queried_at_utc": queried_at,
                "api": WIKIDATA_API,
                "tolerance_km": TOLERANCE_KM,
                "results": [row.as_dict() for row in rows],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    for row in rows:
        print(
            f"{row.verdict:6s} | {row.key:8s} | {row.qid:14s} | ko={str(row.label_ko):24s} | "
            f"dist={('%.3f' % row.distance_km) if row.distance_km is not None else '-':>8s} km | {row.reason}"
        )
    print()
    print(f"Report: {md_path}")
    print(f"Report: {json_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
