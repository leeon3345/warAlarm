#!/usr/bin/env python3
"""Render all 12 unified light architectural SVG diagrams for docs/REPORT.md / docs/REPORT.pdf.

Usage:
    python3 scripts/render_report_diagrams.py [<output_dir>]

Design grammar (unified across diagram_01 ~ diagram_12):
- Clean white canvas (#ffffff) with crisp typography and official full-color PNG icons
  inlined as base64 data URIs from ``docs/img/icons/``.
- Dashed borders (stroke-dasharray="5,3") ONLY for logical boundaries (zones, VPC/Subnets,
  swimlanes, phase bands, and tracks).
- Solid borders for deployable services, VMs, databases, pipeline stages, and status pills.
- Zero line-over-text collisions: every connector label sits on an opaque pill/card background.
"""
from __future__ import annotations

import base64
import html
import pathlib
import sys
from functools import lru_cache

ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_OUT_DIR = ROOT / "docs" / "img"
ICON_DIR = DEFAULT_OUT_DIR / "icons"

FONT_SANS = "'Apple SD Gothic Neo', 'Noto Sans CJK KR', 'SF Pro Display', 'Malgun Gothic', sans-serif"
FONT_MONO = "'SF Mono', Menlo, 'Courier New', monospace"


def esc(text: str) -> str:
    return html.escape(text, quote=True)


def svg_header(w: int, h: int, defs: str) -> str:
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">\n'
        f"  <style>\n"
        f"    .sans {{ font-family: {FONT_SANS}; }}\n"
        f"    .mono {{ font-family: {FONT_MONO}; }}\n"
        f"  </style>\n"
        f"  <defs>\n{defs}\n  </defs>\n"
    )


def arrow_markers(colors: dict[str, str]) -> str:
    parts = []
    for name, hex_c in colors.items():
        parts.append(
            f'    <marker id="arr-{name}" viewBox="0 0 10 10" refX="8.5" refY="5" '
            f'markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse">\n'
            f'      <path d="M 1 1.5 L 8.8 5 L 1 8.5 z" fill="{hex_c}" />\n'
            f"    </marker>"
        )
    return "\n".join(parts)


def rbox(
    x: float,
    y: float,
    w: float,
    h: float,
    fill: str,
    stroke: str = "none",
    sw: float = 1.0,
    rx: float = 7,
    dash: str = "",
) -> str:
    d_attr = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" '
        f'fill="{fill}" stroke="{stroke}" stroke-width="{sw}"{d_attr}/>'
    )


def txt(
    x: float,
    y: float,
    content: str,
    fill: str = "#0f172a",
    size: float = 11.0,
    weight: str | int = 400,
    anchor: str = "start",
    mono: bool = False,
) -> str:
    cls = "mono" if mono else "sans"
    return (
        f'<text x="{x}" y="{y}" class="{cls}" fill="{fill}" font-size="{size}" '
        f'font-weight="{weight}" text-anchor="{anchor}">{esc(content)}</text>'
    )


def pill(
    x: float,
    y: float,
    w: float,
    h: float,
    label: str,
    bg: str,
    fg: str,
    border: str = "none",
    size: float = 9.3,
    weight: int = 700,
    mono: bool = False,
) -> str:
    return (
        rbox(x, y, w, h, bg, stroke=border, sw=1.0, rx=h / 2)
        + txt(x + w / 2, y + h / 2 + size * 0.34, label, fill=fg, size=size, weight=weight, anchor="middle", mono=mono)
    )


def label_box(
    cx: float,
    cy: float,
    w: float,
    h: float,
    label: str,
    bg: str = "#ffffff",
    fg: str = "#0f172a",
    border: str = "#cbd5e1",
    size: float = 8.8,
    weight: int = 700,
    mono: bool = False,
) -> str:
    return (
        rbox(cx - w / 2, cy - h / 2, w, h, bg, stroke=border, sw=0.9, rx=4.5)
        + txt(cx, cy + size * 0.35, label, fill=fg, size=size, weight=weight, anchor="middle", mono=mono)
    )


def step_badge(cx: float, cy: float, n: str | int, bg: str = "#7c3aed", fg: str = "#ffffff", r: float = 9.5) -> str:
    return (
        f'<circle cx="{cx}" cy="{cy}" r="{r}" fill="{bg}" />'
        + txt(cx, cy + 3.6, str(n), fill=fg, size=9.8, weight=800, anchor="middle")
    )


def conn(
    pts: list[tuple[float, float]],
    color: str,
    marker: str | None = None,
    sw: float = 1.6,
    dash: str = "",
) -> str:
    pstr = " ".join(f"{x},{y}" for x, y in pts)
    m_attr = f' marker-end="url(#arr-{marker})"' if marker else ""
    d_attr = f' stroke-dasharray="{dash}"' if dash else ""
    return (
        f'<polyline points="{pstr}" fill="none" stroke="{color}" stroke-width="{sw}" '
        f'stroke-linecap="round" stroke-linejoin="round"{d_attr}{m_attr}/>'
    )


def bullets(
    x: float,
    y: float,
    items: list[str],
    fill: str = "#334155",
    size: float = 9.5,
    dy: float = 16.5,
    dot_fill: str = "#0284c7",
) -> str:
    out = []
    for i, item in enumerate(items):
        yy = y + i * dy
        out.append(f'<circle cx="{x + 3}" cy="{yy - 3.2}" r="1.8" fill="{dot_fill}"/>')
        out.append(txt(x + 9, yy, item, fill=fill, size=size, weight=400))
    return "\n  ".join(out)


# ==============================================================================
# Official Inlined PNG Icon Helpers + Crisp Security Glyphs
# ==============================================================================
@lru_cache(maxsize=64)
def _icon_b64(name: str) -> str:
    path = ICON_DIR / f"{name}.png"
    if not path.is_file():
        raise FileNotFoundError(f"Missing official PNG icon: {path}")
    return base64.b64encode(path.read_bytes()).decode("ascii")


def img_icon(name: str, cx: float, cy: float, size: float = 22.0) -> str:
    x = cx - size / 2
    y = cy - size / 2
    b64 = _icon_b64(name)
    return (
        f'<image x="{x:.1f}" y="{y:.1f}" width="{size:.1f}" height="{size:.1f}" '
        f'preserveAspectRatio="xMidYMid meet" href="data:image/png;base64,{b64}"/>'
    )


def icon_alert(cx: float, cy: float) -> str:
    return (
        f'<g transform="translate({cx - 12},{cy - 12})">'
        '<polygon points="12,2.8 22,19.8 2,19.8" fill="#fef08a" stroke="#dc2626" stroke-width="1.6" stroke-linejoin="round"/>'
        '<line x1="12" y1="8.8" x2="12" y2="14.2" stroke="#b91c1c" stroke-width="2.0" stroke-linecap="round"/>'
        '<circle cx="12" cy="17.1" r="1.2" fill="#b91c1c"/>'
        "</g>"
    )


def icon_checkov(cx: float, cy: float) -> str:
    return (
        f'<g transform="translate({cx - 12},{cy - 12})">'
        '<path d="M12 2 L20.5 5.2 V12 C20.5 17 17 20.5 12 22 C7 20.5 3.5 17 3.5 12 V5.2 Z" '
        'fill="#ede9fe" stroke="#6d28d9" stroke-width="1.4"/>'
        '<polyline points="8.2,12.2 10.8,14.8 16,9.2" fill="none" stroke="#5b21b6" '
        'stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>'
        "</g>"
    )


def icon_gitleaks(cx: float, cy: float) -> str:
    return (
        f'<g transform="translate({cx - 12},{cy - 12})">'
        '<circle cx="10.5" cy="10.5" r="6.8" fill="#fef3c7" stroke="#d97706" stroke-width="1.5"/>'
        '<line x1="15.5" y1="15.5" x2="20.8" y2="20.8" stroke="#b45309" stroke-width="2.2" stroke-linecap="round"/>'
        '<circle cx="9.2" cy="10.5" r="1.5" fill="#be123c"/>'
        '<line x1="10.8" y1="10.5" x2="14" y2="10.5" stroke="#be123c" stroke-width="1.5"/>'
        "</g>"
    )


def icon_lock(cx: float, cy: float) -> str:
    return (
        f'<g transform="translate({cx - 12},{cy - 12})">'
        '<rect x="4" y="10" width="16" height="12" rx="2.5" fill="#ffe4e6" stroke="#e11d48" stroke-width="1.4"/>'
        '<path d="M8 10 V7 A4 4 0 0 1 16 7 V10" fill="none" stroke="#e11d48" stroke-width="1.5"/>'
        '<circle cx="12" cy="16" r="1.7" fill="#be123c"/>'
        "</g>"
    )


# ==============================================================================
# [그림 1] WarAlarm 3-VM 시스템 아키텍처 (User-Approved Layout + Official Icons)
# ==============================================================================
def build_diagram_01() -> str:
    W, H = 960, 626
    defs = arrow_markers({
        "slate": "#475569",
        "grn": "#059669",
        "sky": "#0284c7",
        "vio": "#7c3aed",
        "amb": "#d97706",
        "rose": "#e11d48",
    })
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))

    parts.append(txt(16, 23, "WarAlarm 3-VM 시스템 아키텍처 (NCP VPC 10.30.0.0/16)", fill="#0f172a", size=13, weight=800))
    parts.append(
        txt(
            944,
            23,
            "Public 1 VM (lb-mon · 공인 IP 1개) + Private 2 VM (web01 · web02-data · IGW/NAT 없음)",
            fill="#475569",
            size=9.5,
            weight=600,
            anchor="end",
        )
    )

    parts.append(txt(110, 42, "External Network (외부 진입 · Edge)", fill="#334155", size=10, weight=700, anchor="middle"))
    parts.append(txt(582, 42, "Internal Network Deployment · NCP VPC 10.30.0.0/16", fill="#334155", size=10, weight=700, anchor="middle"))

    # Outer dashed zones
    parts.append(rbox(14, 48, 192, 566, "#f8fafc", stroke="#64748b", sw=1.2, rx=8, dash="5,3"))
    parts.append(rbox(218, 48, 728, 566, "#ffffff", stroke="#64748b", sw=1.2, rx=8, dash="5,3"))
    for dy in (156, 374, 494):
        parts.append(f'<line x1="222" y1="{dy}" x2="942" y2="{dy}" stroke="#94a3b8" stroke-width="1.1" stroke-dasharray="5,3"/>')

    # LEFT ZONE — Box A: Client & Operator
    parts.append(rbox(22, 58, 176, 146, "#ffffff", stroke="#94a3b8", sw=1.1, rx=7))
    parts.append(txt(110, 74, "클라이언트 · 운영자", fill="#0f172a", size=10.2, weight=700, anchor="middle"))
    parts.append(img_icon("users", 42, 98, 22))
    parts.append(txt(62, 96, "사용자 웹 · 모바일", fill="#0f172a", size=9.5, weight=700))
    parts.append(txt(62, 110, "HTTPS :443 (HTTP→301)", fill="#475569", size=8.3))
    parts.append(img_icon("client", 42, 138, 22))
    parts.append(img_icon("k6", 54, 148, 12))
    parts.append(txt(62, 136, "운영자 · k6 부하 PC", fill="#0f172a", size=9.5, weight=700))
    parts.append(txt(62, 150, "admin_ssh_cidr /32 전용", fill="#be123c", size=8.3, weight=600))
    parts.append(pill(30, 170, 160, 22, "SSH Bastion :22 / /admin", "#fff1f2", "#be123c", border="#fecdd3", size=8.8))

    parts.append(conn([(110, 204), (110, 222)], "#059669", "grn", sw=1.7))
    parts.append(txt(118, 217, "HTTPS / SSH", fill="#047857", size=8.3, weight=700))

    # LEFT ZONE — Box B: Edge Ingress (vm-lb-mon Public)
    parts.append(rbox(22, 224, 176, 172, "#f0fdf4", stroke="#059669", sw=1.2, rx=7))
    parts.append(txt(110, 242, "Edge LB (vm-lb-mon)", fill="#065f46", size=10.3, weight=800, anchor="middle"))
    parts.append(txt(110, 255, "Public 10.30.1.10 · s2-g3a", fill="#047857", size=8.4, weight=600, anchor="middle", mono=True))
    parts.append(img_icon("firewall", 56, 280, 22))
    parts.append(txt(56, 304, "NACL · ACG", fill="#0f172a", size=8.6, weight=700, anchor="middle"))
    parts.append(txt(56, 316, "10 r/s(429)", fill="#64748b", size=8.1, anchor="middle"))
    parts.append(conn([(74, 280), (114, 280)], "#059669", "grn", sw=1.5))
    parts.append(img_icon("nginx", 138, 280, 24))
    parts.append(txt(138, 304, "Nginx L7 LB", fill="#065f46", size=8.6, weight=700, anchor="middle"))
    parts.append(txt(138, 316, "least_conn", fill="#047857", size=8.1, weight=600, anchor="middle"))
    parts.append(rbox(30, 326, 160, 60, "#ffffff", stroke="#86efac", sw=1.0, rx=6))
    parts.append(txt(110, 342, "TLS 종단 · 정적 지도 서빙", fill="#0f172a", size=8.7, weight=600, anchor="middle"))
    parts.append(txt(110, 357, "L1 proxy_cache (TTL 5s)", fill="#047857", size=8.7, weight=700, anchor="middle"))
    parts.append(txt(110, 372, "stale 응답 · 비캐시 감사 분리", fill="#475569", size=8.2, anchor="middle"))

    # LEFT ZONE — Box C: External Services (with official OpenStreetMap + Gemini icons)
    parts.append(rbox(22, 412, 176, 190, "#ffffff", stroke="#64748b", sw=1.1, rx=7, dash="4,3"))
    parts.append(txt(110, 430, "외부 연동 도메인", fill="#0f172a", size=10.2, weight=700, anchor="middle"))

    parts.append(rbox(30, 442, 160, 66, "#f8fafc", stroke="#cbd5e1", sw=1.0, rx=6))
    parts.append(img_icon("openstreetmap", 46, 464, 20))
    parts.append(txt(62, 461, "OSM 공개 지도 타일", fill="#0f172a", size=8.9, weight=700))
    parts.append(txt(62, 475, "브라우저 직접 요청", fill="#475569", size=8.2))
    parts.append(txt(110, 496, "자체 Leaflet · CSP img-src", fill="#0284c7", size=8.1, anchor="middle"))

    parts.append(rbox(30, 516, 160, 76, "#f8fafc", stroke="#cbd5e1", sw=1.0, rx=6))
    parts.append(img_icon("gemini", 46, 539, 20))
    parts.append(txt(62, 535, "OSINT 27종 · Gemini AI", fill="#0f172a", size=8.7, weight=700))
    parts.append(txt(62, 549, "AIS · GFW · 운영 웹훅", fill="#475569", size=8.1))
    parts.append(txt(110, 567, "사설 VM → Tinyproxy 경유", fill="#047857", size=8.3, weight=700, anchor="middle"))
    parts.append(txt(110, 581, "(Allowlist 외 403 차단)", fill="#64748b", size=8.0, anchor="middle"))

    parts.append(conn([(198, 280), (230, 280)], "#059669", "grn", sw=2.0))

    # LANE 1: 관측 · 모니터링 · 장애 알림
    parts.append(txt(230, 66, "관측 · 모니터링 · 장애 알림 (vm-lb-mon · 127.0.0.1 격리 바인딩)", fill="#334155", size=9.8, weight=700))

    parts.append(rbox(230, 76, 146, 68, "#f8fafc", stroke="#94a3b8", sw=1.1, rx=6))
    parts.append(txt(303, 94, "메트릭 수집 (15s)", fill="#0f172a", size=9.6, weight=700, anchor="middle"))
    parts.append(txt(303, 111, "API #1/#2 :8000 /metrics", fill="#334155", size=8.5, anchor="middle"))
    parts.append(txt(303, 125, "Node Exporter ×3 (:9100)", fill="#334155", size=8.5, anchor="middle"))
    parts.append(txt(303, 138, "(워커 /metrics 미노출)", fill="#64748b", size=8.0, anchor="middle"))
    parts.append(conn([(376, 110), (402, 110)], "#d97706", "amb", sw=1.6))

    parts.append(rbox(404, 76, 174, 68, "#fff7ed", stroke="#ea580c", sw=1.1, rx=6))
    parts.append(img_icon("prometheus", 426, 108, 24))
    parts.append(txt(446, 96, "Prometheus", fill="#9a3412", size=10.2, weight=800))
    parts.append(txt(446, 111, "127.0.0.1:9090 (15d TSDB)", fill="#475569", size=8.2))
    parts.append(txt(446, 126, "알람 규칙 5종 (up==0 등)", fill="#9a3412", size=8.3, weight=600))

    parts.append(conn([(578, 96), (596, 96), (596, 81), (610, 81)], "#d97706", "amb", sw=1.4))
    parts.append(conn([(578, 122), (596, 122), (596, 129), (610, 129)], "#e11d48", "rose", sw=1.4))

    parts.append(rbox(612, 60, 158, 42, "#fffbeb", stroke="#f59e0b", sw=1.1, rx=6))
    parts.append(img_icon("grafana", 630, 81, 21))
    parts.append(txt(647, 78, "Grafana (:3000)", fill="#92400e", size=9.1, weight=700))
    parts.append(txt(647, 92, "waralarm-ops 대시보드", fill="#78350f", size=8.1))

    parts.append(rbox(612, 108, 158, 42, "#fef2f2", stroke="#ef4444", sw=1.1, rx=6))
    parts.append(icon_alert(630, 129))
    parts.append(txt(647, 126, "Alertmanager (:9093)", fill="#991b1b", size=8.6, weight=700))
    parts.append(txt(647, 140, "장애 감지 · placeholder(:5001)", fill="#7f1d1d", size=7.8))

    parts.append(conn([(770, 129), (790, 129)], "#e11d48", "rose", sw=1.5))

    parts.append(rbox(792, 66, 142, 78, "#f8fafc", stroke="#94a3b8", sw=1.1, rx=6))
    parts.append(img_icon("client", 863, 84, 22))
    parts.append(txt(863, 109, "운영 장애 알림", fill="#0f172a", size=9.5, weight=700, anchor="middle"))
    parts.append(txt(863, 123, "SSH 터널 · 로컬 웹훅", fill="#475569", size=8.2, anchor="middle"))
    parts.append(txt(863, 136, "(외부 미연결 · 한계 §10)", fill="#be123c", size=7.9, weight=600, anchor="middle"))

    # LANE 2: 핵심 서비스
    parts.append(txt(230, 176, "핵심 서비스 · 요청 처리 & OSINT 파이프라인 (Private Subnet 10.30.2.0/24 · IGW/NAT 없음)", fill="#0f172a", size=9.8, weight=700))

    # Auth Gate
    parts.append(rbox(232, 188, 124, 172, "#fff1f2", stroke="#e11d48", sw=1.2, rx=7))
    parts.append(txt(294, 206, "접근 통제 · 인증", fill="#9f1239", size=9.8, weight=800, anchor="middle"))
    parts.append(icon_lock(294, 232))
    parts.append(txt(294, 258, "Nginx CIDR 제한", fill="#0f172a", size=8.9, weight=700, anchor="middle"))
    parts.append(txt(294, 272, "HTTP Basic 인증", fill="#334155", size=8.7, anchor="middle"))
    parts.append(txt(294, 286, "(미설정 시 503 차단)", fill="#be123c", size=8.3, weight=600, anchor="middle"))
    parts.append(pill(242, 300, 104, 20, "HTTPS / REST", "#ffffff", "#0f172a", border="#fecdd3", size=8.4))
    parts.append(pill(242, 326, 104, 20, "감사 경로 비캐시", "#ffffff", "#be123c", border="#fecdd3", size=8.4))
    parts.append(conn([(356, 272), (376, 272)], "#0284c7", "sky", sw=1.8))

    # Dual FastAPI Cluster
    parts.append(rbox(378, 188, 198, 172, "#f0f9ff", stroke="#0284c7", sw=1.2, rx=7, dash="4,3"))
    parts.append(txt(477, 206, "이중화 API 서버 클러스터", fill="#075985", size=9.8, weight=800, anchor="middle"))

    parts.append(rbox(388, 218, 178, 60, "#ffffff", stroke="#0284c7", sw=1.1, rx=6))
    parts.append(img_icon("fastapi", 410, 248, 24))
    parts.append(txt(432, 238, "FastAPI api #1", fill="#0f172a", size=9.8, weight=700))
    parts.append(txt(432, 253, "vm-web01 (10.30.2.11:8000)", fill="#0369a1", size=8.2, mono=True))
    parts.append(txt(432, 267, "read_only · 비루트 · :8000", fill="#64748b", size=8.2))

    parts.append(rbox(388, 286, 178, 60, "#ffffff", stroke="#0284c7", sw=1.1, rx=6))
    parts.append(img_icon("fastapi", 410, 316, 24))
    parts.append(txt(432, 306, "FastAPI api #2", fill="#0f172a", size=9.8, weight=700))
    parts.append(txt(432, 321, "vm-web02 (10.30.2.12:8000)", fill="#0369a1", size=8.2, mono=True))
    parts.append(txt(432, 335, "web01 장애 시 무중단 전환", fill="#047857", size=8.3, weight=600))
    parts.append(conn([(576, 272), (596, 272)], "#7c3aed", "vio", sw=1.8))

    # Worker Pipeline
    parts.append(rbox(598, 188, 206, 172, "#f5f3ff", stroke="#7c3aed", sw=1.2, rx=7, dash="4,3"))
    parts.append(txt(701, 206, "수집 · AI 검증 워커 (web02)", fill="#5b21b6", size=9.8, weight=800, anchor="middle"))
    parts.append(rbox(608, 218, 186, 108, "#ffffff", stroke="#8b5cf6", sw=1.0, rx=6))
    parts.append(img_icon("gemini", 628, 240, 22))
    parts.append(txt(647, 236, "27개 OSINT 수집(302s)", fill="#0f172a", size=9.0, weight=700))
    parts.append(txt(647, 250, "위치 역할 · 정정 2분류", fill="#475569", size=8.4))
    parts.append(txt(618, 272, "· 룰 + Gemini 3-Pass 이중 판정", fill="#334155", size=8.7))
    parts.append(txt(618, 290, "· 보수적 이견 정책(미탐 방지)", fill="#b45309", size=8.7, weight=600))
    parts.append(txt(618, 308, "· 사건 단위 병합(유사도≥0.55)", fill="#334155", size=8.7))
    parts.append(pill(608, 332, 186, 20, "AI 장애 시 룰 단독 Fail-Open", "#ede9fe", "#5b21b6", border="#c4b5fd", size=8.5))
    parts.append(conn([(804, 272), (824, 272)], "#059669", "grn", sw=1.8))

    # Alert Delivery (Discord webhooks only: 5 topic channels)
    parts.append(rbox(826, 188, 108, 172, "#ecfdf5", stroke="#059669", sw=1.2, rx=7))
    parts.append(txt(880, 206, "경보 발송기", fill="#065f46", size=9.8, weight=800, anchor="middle"))
    parts.append(img_icon("discord", 880, 230, 18))
    parts.append(txt(880, 254, "worker 아웃박스", fill="#0f172a", size=9.0, weight=700, anchor="middle", mono=True))
    parts.append(txt(880, 273, "Discord 웹훅", fill="#047857", size=8.9, weight=700, anchor="middle"))
    parts.append(txt(880, 289, "토픽 채널 5개", fill="#047857", size=8.9, weight=700, anchor="middle"))
    parts.append(rbox(834, 304, 92, 44, "#ffffff", stroke="#86efac", sw=1.0, rx=5))
    parts.append(txt(880, 321, "CRITICAL 이견:", fill="#be123c", size=8.2, weight=700, anchor="middle"))
    parts.append(txt(880, 336, "[AI 이견] 배지 동반", fill="#334155", size=8.1, anchor="middle"))

    # LANE 3: 데이터 영속성 · L2 캐시 · 보안 아웃바운드 · 오프사이트 백업
    parts.append(txt(230, 392, "데이터 영속성 · L2 캐시 · 보안 아웃바운드 · 오프사이트 백업", fill="#334155", size=9.8, weight=700))

    l3_cards = [
        (232, "#f0f9ff", "#0284c7", img_icon("postgresql", 252, 424, 22), "PostgreSQL 16 (운영 DB)", "vm-web02-data :5432", "사건·이력 · 격리 드릴(:5433)"),
        (410, "#fff1f2", "#e11d48", img_icon("redis", 430, 424, 22), "Redis 7.4 (L2 캐시)", "vm-web01 :6379 · 512 MB", "지도 TTL 30s · 0.5s Fail-Open"),
        (588, "#ecfdf5", "#059669", img_icon("firewall", 608, 424, 22), "Tinyproxy (보안 Egress)", "vm-lb-mon :8888", "Allowlist 외 거부 · IMDS 차단"),
        (766, "#f5f3ff", "#7c3aed", img_icon("storage", 786, 424, 22), "SFTP 백업 · Object Storage", "lb-mon CB1 10GB · OS 버킷", "HKDF/AES-256 .enc · .tfstate"),
    ]
    for cx, bg, bd, ico, title, sub1, sub2 in l3_cards:
        parts.append(rbox(cx, 399, 168, 85, bg, stroke=bd, sw=1.2, rx=7))
        parts.append(ico)
        parts.append(txt(cx + 36, 421, title, fill="#0f172a", size=8.3, weight=700))
        parts.append(txt(cx + 36, 437, sub1, fill="#334155", size=7.9, weight=600))
        parts.append(rbox(cx + 8, 451, 152, 24, "#ffffff", stroke=bd, sw=0.8, rx=5))
        parts.append(txt(cx + 84, 467, sub2, fill="#1e293b", size=8.0, weight=600, anchor="middle"))

    parts.append(conn([(440, 360), (440, 371), (316, 371), (316, 399)], "#0284c7", "sky", sw=1.3))
    parts.append(conn([(494, 360), (494, 399)], "#e11d48", "rose", sw=1.3))
    parts.append(conn([(672, 360), (672, 399)], "#059669", "grn", sw=1.3))
    parts.append(conn([(850, 360), (850, 399)], "#7c3aed", "vio", sw=1.3))
    parts.append(txt(856, 384, "orchestrator(web02) 백업", fill="#6d28d9", size=7.6, weight=700))

    # LANE 4: CI/CD · IaC 원커맨드 자동화
    parts.append(txt(230, 513, "CI/CD · IaC 원커맨드 자동화 (무결성 검증 · 재현 배포)", fill="#334155", size=9.8, weight=700))
    ci_steps = [
        (232, 118, img_icon("github", 291, 542, 22), "코드 · IaC 개발", "Terraform + 앱 코드"),
        (370, 122, img_icon("github_actions", 431, 542, 22), "GitHub (main)", "릴리스 태그 이력 검사"),
        (512, 142, icon_checkov(583, 542), "GitHub Actions CI", "PaC 4종 · Gitleaks · pytest"),
        (674, 134, img_icon("docker", 741, 542, 22), "go.sh 원커맨드", "amd64 빌드 · k6/S1/S4 실측"),
        (828, 106, img_icon("terraform", 881, 542, 22), "NCP 3-VM 반영", "CB1 100GB · 25자원"),
    ]
    for idx, (sx, sw, ico, stitle, ssub) in enumerate(ci_steps):
        parts.append(rbox(sx, 522, sw, 80, "#f8fafc", stroke="#94a3b8", sw=1.1, rx=7))
        parts.append(ico)
        parts.append(txt(sx + sw / 2, 569, stitle, fill="#0f172a", size=9.0, weight=700, anchor="middle"))
        parts.append(txt(sx + sw / 2, 585, ssub, fill="#475569", size=7.9, anchor="middle"))
        if idx < len(ci_steps) - 1:
            nx = ci_steps[idx + 1][0]
            parts.append(conn([(sx + sw + 2, 562), (nx - 2, 562)], "#475569", "slate", sw=1.5))

    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 2] 정상 요청 처리 & L1 / L2 다계층 캐시 워크플로우
# ==============================================================================
def build_diagram_02() -> str:
    W, H = 960, 404
    defs = arrow_markers({"grn": "#059669", "sky": "#0284c7", "amb": "#d97706", "vio": "#7c3aed"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "정상 요청 처리 & L1 / L2 다계층 캐시 워크플로우", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "장애 시 페일오버 재시도 시퀀스는 §6.1 [그림 9]에 분리 기술", fill="#475569", size=9.8, anchor="end"))

    actors = [
        ("브라우저", "HTTPS GET", "#7c3aed", "users"),
        ("nginx (L1 5s)", "proxy_cache_lock", "#059669", "nginx"),
        ("FastAPI api #1/#2", "least_conn · :8000", "#0284c7", "fastapi"),
        ("Redis 7.4 (L2 30s)", "0.5s Fail-Open", "#e11d48", "redis"),
        ("PostgreSQL 16", "partial index", "#336791", "postgresql"),
    ]
    col_x = [20, 207, 394, 581, 768]
    cw = 170
    for x, (title, sub, acc, ico_name) in zip(col_x, actors, strict=True):
        parts.append(rbox(x, 42, cw, 56, "#f8fafc", stroke=acc, sw=1.2, rx=7))
        parts.append(img_icon(ico_name, x + 22, 70, 24))
        parts.append(txt(x + 41, 66, title, fill="#0f172a", size=10.2, weight=700))
        parts.append(txt(x + 41, 83, sub, fill="#475569", size=8.5, mono=True))

    # Lane A · L1 HIT
    parts.append(rbox(20, 110, 920, 68, "#f0fdf4", stroke="#059669", sw=1.1, rx=8, dash="5,3"))
    parts.append(pill(32, 120, 140, 20, "경로 A · L1 HIT (5s)", "#059669", "#ffffff", size=9.1))
    parts.append(txt(32, 161, "브라우저 → nginx: GET /api/v1/map/incidents", fill="#334155", size=9.3, mono=True))
    parts.append(conn([(186, 130), (368, 130)], "#059669", "grn", sw=1.8))
    parts.append(rbox(380, 119, 546, 48, "#ffffff", stroke="#86efac", sw=1.0, rx=6))
    parts.append(txt(394, 139, "proxy_cache HIT 또는 UPDATING(stale) 즉시 반환 → 백엔드·DB 부하 0", fill="#065f46", size=10.1, weight=700))
    parts.append(txt(394, 156, "응답 헤더: HTTP 200   X-Cache-Status: HIT (또는 UPDATING)", fill="#047857", size=9.1, mono=True))

    # Lane B · L1 MISS -> L2 HIT
    parts.append(rbox(20, 188, 920, 72, "#f0f9ff", stroke="#0284c7", sw=1.1, rx=8, dash="5,3"))
    parts.append(pill(32, 198, 160, 20, "경로 B · L1 MISS → L2 HIT", "#0284c7", "#ffffff", size=9.1))
    parts.append(txt(32, 241, "nginx → least_conn api → Redis GET (타임아웃 0.5s)", fill="#334155", size=9.4))
    parts.append(conn([(368, 212), (576, 212)], "#0284c7", "sky", sw=1.8))
    parts.append(rbox(588, 198, 338, 52, "#ffffff", stroke="#7dd3fc", sw=1.0, rx=6))
    parts.append(txt(600, 219, "Redis 30s 캐시 적중 (DB 미접근)", fill="#0c4a6e", size=10.1, weight=700))
    parts.append(txt(600, 237, "X-Redis-Cache: hit  /  X-Cache-Status: MISS", fill="#0369a1", size=9.1, mono=True))

    # Lane C · L2 MISS / Fail-Open
    parts.append(rbox(20, 270, 920, 80, "#fffbeb", stroke="#d97706", sw=1.1, rx=8, dash="5,3"))
    parts.append(pill(32, 280, 186, 20, "경로 C · L2 MISS / 오류(Fail-Open)", "#d97706", "#ffffff", size=9.0))
    parts.append(txt(32, 316, "Redis 장애 시 0.5s 후 예외 무시 → PostgreSQL 직접 조회", fill="#0f172a", size=9.5, weight=600))
    parts.append(txt(32, 334, "SELECT (partial index) → Redis SET TTL 30s (실패 무시) → HTTP 200", fill="#92400e", size=9.1))
    parts.append(conn([(480, 290), (746, 290)], "#d97706", "amb", sw=1.8))
    parts.append(rbox(756, 280, 170, 56, "#ffffff", stroke="#fcd34d", sw=1.0, rx=6))
    parts.append(txt(841, 304, "PG 응답 → 무중단 복구", fill="#92400e", size=9.9, weight=700, anchor="middle"))
    parts.append(txt(841, 323, "일관성 지연 최대 5~30s", fill="#b45309", size=8.9, anchor="middle"))

    parts.append(rbox(20, 362, 920, 28, "#f5f3ff", stroke="#7c3aed", sw=1.0, rx=6))
    parts.append(
        txt(
            34,
            380,
            "비캐시 분리 경로:  /api/v1/incidents  ·  /health/ready  ·  /admin  는 L1/L2 캐시를 통과(BYPASS/미적용)하여 최신 사건 감사·장애 감지를 보장",
            fill="#5b21b6",
            size=9.5,
            weight=700,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 3] 1단계 · CI 자동 검증 파이프라인 (.github/workflows/infra-ci.yml)
# ==============================================================================
def build_diagram_03() -> str:
    W, H = 960, 296
    defs = arrow_markers({"slate": "#475569", "grn": "#059669"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "1단계 · CI 자동 검증 파이프라인 (.github/workflows/infra-ci.yml)", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "push / pull_request (main) → 3 parallel jobs (A·B·C)", fill="#475569", size=9.6, anchor="end", mono=True))

    parts.append(rbox(16, 38, 928, 188, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))

    stages = [
        ("1", "git push / PR", "#0f172a", img_icon("github", 46, 74, 22), [
            "대상 브랜치: main",
            "코드·Terraform 변경 제출",
            "actions/checkout@v4",
            "원본 이력 전체 검사",
        ]),
        ("2", "Terraform·TFLint", "#7b42bc", img_icon("terraform", 229, 74, 22), [
            "terraform fmt -check",
            "terraform validate",
            "variables/outputs 분리",
            "tflint --recursive",
        ]),
        ("3", "Checkov + PaC", "#6d28d9", icon_checkov(412, 74), [
            "external_checks_dirs:",
            "terraform/policies/",
            "Passed 42 · Failed 0",
            "Skipped 7 (주석 근거)",
        ]),
        ("4", "Gitleaks 시크릿", "#d97706", icon_gitleaks(595, 74), [
            "gitleaks v8.21.2",
            "fetch-depth: 0 전 이력",
            "--redact (값 마스킹)",
            ".gitleaksignore (정밀 등록)",
        ]),
        ("5", "정적·단위·Compose", "#0284c7", img_icon("docker", 778, 74, 22), [
            "bash -n · compose -q",
            "ruff check · mypy",
            "pytest (AIza 스캔 포함)",
            "CI엔 PG 없음 → PG 테스트 skip",
        ]),
    ]
    cw, gap, sx = 166, 17, 26
    for idx, (num, title, acc, ico, items) in enumerate(stages):
        x = sx + idx * (cw + gap)
        parts.append(rbox(x, 50, cw, 164, "#ffffff", stroke=acc, sw=1.2, rx=7))
        parts.append(ico)
        parts.append(txt(x + 36, 73, title, fill="#0f172a", size=9.2, weight=700))
        parts.append(step_badge(x + cw - 15, 68, num, bg=acc, r=8.2))
        parts.append(bullets(x + 10, 108, items, "#334155", size=9.2, dy=22, dot_fill=acc))
        if idx < 2:  # push -> job A (terraform -> checkov are sequential steps of one job)
            parts.append(conn([(x + cw + 2, 130), (x + cw + gap - 2, 130)], "#475569", "slate", sw=1.6))
    job_labels = [(1, 2, "Job A · terraform-and-pac"), (3, 3, "Job B · secrets-scan"), (4, 4, "Job C · pytest-suite")]
    for a, b, lab in job_labels:
        x0 = sx + a * (cw + gap)
        x1 = sx + b * (cw + gap) + cw
        parts.append(txt((x0 + x1) / 2, 222, lab, fill="#475569", size=8.6, weight=700, anchor="middle", mono=True))

    parts.append(rbox(16, 236, 928, 46, "#ecfdf5", stroke="#059669", sw=1.2, rx=8))
    parts.append(pill(28, 248, 198, 22, "최종 Green CI (infra-ci.yml)", "#059669", "#ffffff", size=9.0))
    parts.append(txt(238, 263, "전 Job Green (+ 로컬 PG 16 전수 pytest) → 릴리스 태그", fill="#065f46", size=10.0, weight=700))
    parts.append(conn([(600, 259), (632, 259)], "#059669", "grn", sw=1.8))
    parts.append(pill(638, 247, 294, 24, "2단계 실배포: go.sh 8단계 (§3.2 [그림 7])", "#ffffff", "#5b21b6", border="#7c3aed", size=9.4))
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 4] 장애·보안 시나리오 공통 대응 루프 (5단계)
# ==============================================================================
def build_diagram_04() -> str:
    W, H = 960, 276
    defs = arrow_markers({"slate": "#475569", "sky": "#0284c7"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "장애 · 보안 시나리오 공통 대응 루프 (5단계)", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "S1 · S4 세부 타임라인 및 명령 시퀀스는 §6.1 [그림 9] · §7 [그림 11] 참조", fill="#475569", size=9.6, anchor="end"))

    parts.append(rbox(16, 38, 928, 190, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))

    steps = [
        ("1", "탐지 (Detect)", "#e11d48", "prometheus", [
            "Prometheus 알람 · up==0",
            "HTTP 상태·지연 프로브",
            "gitleaks · tinyproxy 로그",
        ]),
        ("2", "판단 (Assess)", "#d97706", "__alert__", [
            "영향 범위 · 장애 구간 분리",
            "§1.3 SLO 9개 지표 대조",
            "심각도 · 에스컬레이션 결정",
        ]),
        ("3", "조치 (Mitigate)", "#0284c7", "nginx", [
            "자동: next_upstream 전환",
            "자동: FilterDefaultDeny 403",
            "수동: 복구 · 키 폐기·로테이션",
        ]),
        ("4", "검증 (Verify)", "#059669", "k6", [
            "smoke_ncp · failover JSON",
            "재스캔 no leaks 확인",
            "timeline.md UTC/KST 집계",
        ]),
        ("5", "포스트모템", "#7c3aed", "github", [
            "근본 원인 · 재발 방지 도출",
            "scenarios/ 5항목 문서화",
            "알람·테스트·정책 보강 반영",
        ]),
    ]
    cw, gap, sx = 166, 17, 26
    for i, (num, title, acc, ico_name, items) in enumerate(steps):
        x = sx + i * (cw + gap)
        parts.append(rbox(x, 50, cw, 136, "#ffffff", stroke=acc, sw=1.2, rx=7))
        parts.append(icon_alert(x + 21, 74) if ico_name == "__alert__" else img_icon(ico_name, x + 21, 74, 22))
        parts.append(txt(x + 38, 75, title, fill="#0f172a", size=9.7, weight=700))
        parts.append(step_badge(x + cw - 15, 68, num, bg=acc, r=8.3))
        parts.append(bullets(x + 10, 108, items, "#334155", size=9.1, dy=21, dot_fill=acc))
        if i < len(steps) - 1:
            parts.append(conn([(x + cw + 2, 118), (x + cw + gap - 2, 118)], "#475569", "slate", sw=1.6))

    parts.append(conn([(853, 186), (853, 211), (109, 211), (109, 190)], "#0284c7", "sky", sw=1.5, dash="5,3"))
    parts.append(label_box(480, 211, 356, 22, "설계 변경 피드백 루프 · 회귀 테스트 / 알람 규칙 반영", bg="#f0f9ff", fg="#0369a1", border="#0284c7", size=9.4))

    parts.append(pill(16, 238, 456, 24, "S1 실증 경로:  go.sh s1 → §6.1 [그림 9] (web01 중단 무중단 페일오버)", "#f5f3ff", "#5b21b6", border="#c4b5fd", size=9.3))
    parts.append(pill(488, 238, 456, 24, "S4 실증 경로:  go.sh s4 → §7 [그림 11] (더미 키 탐지 + 비인가 egress 403)", "#fff1f2", "#be123c", border="#fecdd3", size=9.3))
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 5] OSINT 수집 · 정규화 · 규칙/Gemini 이중 검증 파이프라인
# ==============================================================================
def build_diagram_05() -> str:
    W, H = 960, 412
    defs = arrow_markers({"vio": "#7c3aed", "grn": "#059669", "amb": "#d97706", "sky": "#0284c7"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "OSINT 수집 · 정규화 · 규칙/Gemini 이중 검증 파이프라인", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "vm-web02-data worker + orchestrator (외부 호출 전부 tinyproxy :8888 경유)", fill="#475569", size=9.8, anchor="end"))

    parts.append(rbox(16, 38, 928, 360, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))

    cw, ch = 286, 148
    r1x = [26, 337, 648]

    cards_r1 = [
        ("1", "주기 수집 & 중복 제거", "#0284c7", img_icon("internet", r1x[0] + 22, 72, 22), 40, [
            "27개 활성 출처 (공식 11 · 글로벌 4분야)",
            "평균 폴링 302s · 다중 워커 안전 스케줄링",
            "10분 오버랩 재수집 · 중복 기사 자동 제거",
            "원본 기사 저장 & 수집 실행 이력 기록",
        ]),
        ("2", "정규화 · 위치 역할 · 정정", "#7c3aed", img_icon("openstreetmap", r1x[1] + 22, 72, 22), 40, [
            "HTML 정제 · 한글 단어 경계 가드(T27)",
            "2계층 지명사전 (국내 + 글로벌 전략 18곳)",
            "발생지 vs 단순 언급지 위치 역할 구분",
            "정정 보도 2분류 (문자 정정 vs 사건 부인)",
        ]),
        ("3", "병렬 이중 판정 (Rule+AI)", "#059669", img_icon("gemini", r1x[2] + 22, 72, 22), 40, [
            "Tier 1 룰 엔진: 0ms 결정론적 안전망",
            "Tier 2 Gemini: 무료 모델 배치 검증",
            "3단계 비차단 처리 + 7일 로컬 캐시 재사용",
            "쿼터 초과/장애 시 즉시 룰 단독 Fail-Open",
        ]),
    ]
    for i, (num, title, acc, ico, tx_off, items) in enumerate(cards_r1):
        x = r1x[i]
        parts.append(rbox(x, 50, cw, ch, "#ffffff", stroke=acc, sw=1.2, rx=8))
        parts.append(ico)
        parts.append(txt(x + tx_off, 75, title, fill="#0f172a", size=10.8, weight=700))
        parts.append(step_badge(x + cw - 17, 70, num, bg=acc, r=9))
        parts.append(bullets(x + 12, 102, items, "#334155", size=9.5, dy=20, dot_fill=acc))

    parts.append(conn([(r1x[0] + cw + 2, 124), (r1x[1] - 2, 124)], "#0284c7", "sky", sw=1.7))
    parts.append(conn([(r1x[1] + cw + 2, 124), (r1x[2] - 2, 124)], "#7c3aed", "vio", sw=1.7))

    # Dedicated 38px S-turn gutter (y=198..236) between Row 1 and Row 2
    parts.append(
        conn(
            [(r1x[2] + cw / 2, 198), (r1x[2] + cw / 2, 217), (r1x[0] + cw / 2, 217), (r1x[0] + cw / 2, 234)],
            "#d97706",
            "amb",
            sw=1.7,
        )
    )
    parts.append(label_box(480, 217, 178, 19, "판정 결과 → 보수적 이견 심사", bg="#fffbeb", fg="#b45309", border="#fcd34d", size=8.6))

    cards_r2 = [
        ("4", "보수적 이견 정책 (AI Dissent)", "#d97706", "#fffbeb", icon_alert(r1x[0] + 22, 258), 40, [
            "공식 출처 룰 HIGH를 AI 단독 삭제 금지",
            "이견 시 CRITICAL 외 알림 발송 보류",
            "이견 보류 상태 기록 후 운영자 검토 연계",
            "주의(caution) 상한 지도 잔류 (미탐 방지)",
        ]),
        ("5", "사건 링커 · DB 커밋 · Outbox", "#336791", "#ffffff", img_icon("postgresql", r1x[1] + 22, 258, 22), 40, [
            "유사도≥0.55 · 2시간 창 사건 단위 병합",
            "사건·위험도·출처 프로비넌스 영속 저장",
            "지명사전 미검증 시 '좌표 미검증' 표기",
            "발송 대기열(Outbox) 트랜잭션 안전 적재",
        ]),
        ("6", "알림 발송 & 실시간 상황판", "#059669", "#f0fdf4", img_icon("discord", r1x[2] + 35, 258, 16), 66, [
            "알림 발송기 → Discord 토픽 채널 5개",
            "CRITICAL 이견 건: [AI 이견] 배지 동반",
            "지도 API: Nginx L1(5s) / Redis L2(30s)",
            "위치 정밀도·센서 맥락·관리자 신선도 표시",
        ]),
    ]
    for i, (num, title, acc, bg, ico, tx_off, items) in enumerate(cards_r2):
        x = r1x[i]
        parts.append(rbox(x, 236, cw, ch, bg, stroke=acc, sw=1.2, rx=8))
        parts.append(ico)
        parts.append(txt(x + tx_off, 261, title, fill="#0f172a", size=10.4 if i == 2 else 10.8, weight=700))
        parts.append(step_badge(x + cw - 17, 256, num, bg=acc, r=9))
        parts.append(bullets(x + 12, 288, items, "#334155", size=9.5, dy=20, dot_fill=acc))

    parts.append(conn([(r1x[0] + cw + 2, 310), (r1x[1] - 2, 310)], "#d97706", "amb", sw=1.7))
    parts.append(conn([(r1x[1] + cw + 2, 310), (r1x[2] - 2, 310)], "#059669", "grn", sw=1.7))
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 6] NCP VPC 네트워크 · 보안 구역도 (NACL · ACG · UFW/DOCKER-USER)
# ==============================================================================
def build_diagram_06() -> str:
    W, H = 960, 602
    defs = arrow_markers({"vio": "#7c3aed", "rose": "#e11d48", "sky": "#0284c7", "grn": "#059669"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "NCP VPC 네트워크 · 보안 구역도 (NACL · ACG · UFW/DOCKER-USER)", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "명시적 DROP(197~199) · 최소 권한 포트 격리", fill="#475569", size=9.8, weight=600, anchor="end"))

    # Top row external cards (y=40..88)
    ext = [
        (20, 284, "인터넷 (0.0.0.0/0)", "HTTP :80(301) · HTTPS :443 만 허용", "#475569", "users"),
        (324, 304, "운영자 / k6 PC (admin_ssh_cidr /32)", "Bastion SSH :22 · 관리자 /admin·/docs :443", "#e11d48", "client"),
        (648, 292, "외부 허용 도메인 (OSINT · Gemini · 웹훅)", "tinyproxy :8888 → 80/443 (allowlist 외 거부)", "#059669", "internet"),
    ]
    for ex, ew, et, es, ec, ico in ext:
        parts.append(rbox(ex, 40, ew, 48, "#f8fafc", stroke=ec, sw=1.2, rx=7))
        parts.append(img_icon(ico, ex + 20, 64, 22))
        parts.append(txt(ex + 38, 60, et, fill="#0f172a", size=9.8, weight=700))
        parts.append(txt(ex + 38, 77, es, fill="#475569", size=8.6))

    # Outer dashed VPC boundary (starts y=144, label centered in bus gap so top vertical trunks never hit text)
    parts.append(rbox(20, 144, 920, 392, "#ffffff", stroke="#64748b", sw=1.2, rx=9, dash="5,3"))
    parts.append(label_box(454, 159, 166, 20, "NCP VPC 10.30.0.0/16", bg="#f1f5f9", fg="#0f172a", border="#94a3b8", size=10.0))

    # Dashed Public Subnet (x=32..378, y=176..522) — title strictly on left (x=44..248), vertical trunks enter at x=276, 314, 352
    parts.append(rbox(32, 176, 346, 346, "#f5f3ff", stroke="#7c3aed", sw=1.3, rx=8, dash="5,3"))
    parts.append(txt(46, 196, "Public Subnet 10.30.1.0/24", fill="#4c1d95", size=10.6, weight=800))
    parts.append(txt(46, 211, "nacl-public (197~199 DROP)", fill="#6d28d9", size=8.5, mono=True))

    # Top corridor (y=88..144) + clean drop trunks into vm-lb-mon (y=222) — ZERO crossings!
    parts.append(conn([(110, 88), (110, 108), (276, 108), (276, 220)], "#7c3aed", "vio", sw=1.7))
    parts.append(label_box(193, 108, 68, 17, "80 / 443", bg="#ffffff", fg="#6d28d9", border="#c4b5fd", size=8.7, mono=True))

    parts.append(conn([(420, 88), (420, 108), (314, 108), (314, 220)], "#e11d48", "rose", sw=1.6))
    parts.append(label_box(368, 108, 92, 17, "22 / admin 443", bg="#ffffff", fg="#be123c", border="#fda4af", size=8.6))

    parts.append(conn([(352, 222), (352, 129), (794, 129), (794, 90)], "#059669", "grn", sw=1.6))
    parts.append(label_box(588, 129, 172, 17, "tinyproxy → 허용 도메인 80/443", bg="#ffffff", fg="#047857", border="#86efac", size=8.6))

    # Solid vm-lb-mon card (x=42..368, y=222..512)
    parts.append(rbox(42, 222, 326, 290, "#ffffff", stroke="#8b5cf6", sw=1.1, rx=7))
    parts.append(txt(54, 240, "vm-lb-mon (10.30.1.10 · acg-lb-mon)", fill="#0f172a", size=9.9, weight=700))
    parts.append(pill(284, 227, 78, 18, "공인 IP 1개만", "#7c3aed", "#ffffff", size=8.3))

    lb_cards = [
        ("nginx (:80→301→:443)", "0.0.0.0/0 · admin_allow · 10r/s(429)", "#f0fdf4", "#065f46", img_icon("nginx", 72, 279, 22)),
        ("SSH Bastion / SFTP (:22)", "admin /32 · 10.30.2.12(SFTP chroot)", "#fff1f2", "#be123c", img_icon("storage", 72, 341, 22)),
        ("tinyproxy (:8888)", "10.30.2.11 · 10.30.2.12 | FilterDefaultDeny", "#ecfdf5", "#047857", img_icon("firewall", 72, 403, 22)),
        ("Prom:9090 · AM:9093 · Graf:3000", "127.0.0.1 로컬 전용 · Out :8000/:9100", "#fff7ed", "#9a3412", img_icon("prometheus", 72, 465, 22)),
    ]
    for idx, (t, s, bg, fg, ico) in enumerate(lb_cards):
        cy = 252 + idx * 62
        parts.append(rbox(52, cy, 306, 54, bg, stroke="#cbd5e1", sw=1.0, rx=6))
        parts.append(ico)
        parts.append(txt(90, cy + 21, t, fill=fg, size=9.6, weight=700))
        parts.append(txt(90, cy + 39, s, fill="#334155", size=8.4))

    # Center Bus (x=378..528) with opaque pills centered on arrows
    parts.append(conn([(378, 276), (526, 276)], "#7c3aed", "vio", sw=1.7))
    parts.append(label_box(452, 276, 118, 18, ":8000 API 요청", bg="#ede9fe", fg="#5b21b6", border="#c4b5fd", size=8.6))

    parts.append(conn([(378, 330), (526, 330)], "#0284c7", "sky", sw=1.5, dash="4,2"))
    parts.append(label_box(452, 330, 126, 18, ":22 SSH · :9100 scrape", bg="#f0f9ff", fg="#0369a1", border="#bae6fd", size=8.4))

    parts.append(conn([(528, 386), (380, 386)], "#059669", "grn", sw=1.7))
    parts.append(label_box(452, 386, 122, 18, ":8888 프록시 아웃바운드", bg="#d1fae5", fg="#047857", border="#6ee7b7", size=8.5))

    parts.append(conn([(528, 444), (380, 444)], "#e11d48", "rose", sw=1.7))
    parts.append(label_box(452, 444, 126, 18, "SFTP :22 (web02 전용)", bg="#ffe4e6", fg="#be123c", border="#fda4af", size=8.5))

    # Dashed Private Subnet (x=528..928, y=176..522)
    parts.append(rbox(528, 176, 400, 346, "#f0f9ff", stroke="#0284c7", sw=1.3, rx=8, dash="5,3"))
    parts.append(txt(542, 196, "Private Subnet 10.30.2.0/24", fill="#0c4a6e", size=10.8, weight=800))
    parts.append(pill(786, 181, 130, 20, "IGW/NAT 없음(직접 차단)", "#e11d48", "#ffffff", size=8.6))
    parts.append(txt(542, 211, "nacl-private (197~199 DROP · LOCAL 라우팅만)", fill="#0369a1", size=8.4, mono=True))

    # Solid vm-web01 card (y=222..338)
    parts.append(rbox(540, 222, 376, 116, "#ffffff", stroke="#0284c7", sw=1.2, rx=7))
    parts.append(img_icon("fastapi", 560, 240, 20))
    parts.append(img_icon("redis", 585, 240, 20))
    parts.append(txt(604, 244, "vm-web01 (10.30.2.11 · acg-web01)", fill="#0f172a", size=10.1, weight=700))
    parts.append(bullets(550, 266, [
        "Inbound : lb-mon → 22(SSH), 8000(API), 9100(node)",
        "Inbound : web02-data → 6379(Redis 7.4 L2 캐시)",
        "Outbound: lb-mon → 8888(tinyproxy), web02 → 5432(PG)",
        "UFW + DOCKER-USER: 169.254.0.0/16 · 비인가 6379 DROP",
    ], "#334155", size=8.9, dy=17.5, dot_fill="#0284c7"))

    # 52px vertical corridor (y=338..390) between web01 and web02-data with opaque pills
    parts.append(conn([(642, 338), (642, 388)], "#0284c7", "sky", sw=1.6))
    parts.append(label_box(642, 364, 140, 18, "PG :5432 (web01→web02)", bg="#f0f9ff", fg="#0369a1", border="#7dd3fc", size=8.5))

    parts.append(conn([(830, 390), (830, 340)], "#059669", "grn", sw=1.6))
    parts.append(label_box(830, 364, 96, 18, "Redis :6379", bg="#ecfdf5", fg="#047857", border="#6ee7b7", size=8.6))

    # Solid vm-web02-data card (y=390..512)
    parts.append(rbox(540, 390, 376, 122, "#ffffff", stroke="#059669", sw=1.2, rx=7))
    parts.append(img_icon("postgresql", 560, 408, 20))
    parts.append(img_icon("gemini", 585, 408, 20))
    parts.append(txt(604, 412, "vm-web02-data (10.30.2.12 · acg-web02-data)", fill="#0f172a", size=10.1, weight=700))
    parts.append(bullets(550, 434, [
        "Inbound : lb-mon → 22, 8000, 9100 | web01 → 5432(PostgreSQL)",
        "Outbound: lb-mon → 22(SFTP 백업), 8888(tinyproxy)",
        "Outbound: web01 → 6379(Redis L2) | db-drill 127.0.0.1:5433",
        "UFW + DOCKER-USER: 169.254.0.0/16 · 비인가 5432 DROP",
    ], "#334155", size=8.9, dy=17.5, dot_fill="#059669"))

    parts.append(rbox(20, 548, 920, 38, "#f8fafc", stroke="#94a3b8", sw=1.1, rx=7))
    parts.append(pill(32, 557, 118, 20, "3중 경계 방어", "#0f172a", "#ffffff", size=9.1))
    parts.append(
        txt(
            162,
            571,
            "① Subnet Stateless NACL(197~199 DROP)  →  ② VM Stateful ACG  →  ③ UFW + iptables DOCKER-USER(컨테이너 브리지 우회·IMDS 차단)",
            fill="#1e293b",
            size=9.5,
            weight=600,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 7] 2단계 · go.sh 원커맨드 8단계 배포·실측 흐름 (릴리스 태그 기준)
# ==============================================================================
def build_diagram_07() -> str:
    W, H = 960, 436
    defs = arrow_markers({"slate": "#475569", "grn": "#059669"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "2단계 · go.sh 원커맨드 8단계 배포·실측 흐름 (릴리스 태그 기준)", fill="#0f172a", size=13.3, weight=800))
    parts.append(pill(665, 11, 125, 22, "사람 확인: yes 필수", "#fffbeb", "#b45309", border="#f59e0b", size=9.2))
    parts.append(pill(798, 11, 142, 22, "증거 자동 마스킹(lib.sh)", "#f5f3ff", "#5b21b6", border="#c4b5fd", size=9.0))

    parts.append(rbox(16, 38, 928, 350, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))

    cw, ch, gap = 216, 148, 15
    row1 = [
        ("1", "preflight", "#0284c7", False, "client", [
            "tools · ncp.env 키 수",
            "push_env --check-only",
            "HEAD == 배포 태그 일치",
            "PC IP · backend 검사",
        ], "go_preflight.log"),
        ("2", "infra", "#7b42bc", True, "terraform", [
            "init → plan",
            "apply (재현성 1차 시간)",
            "destroy → plan → apply",
            "25 resources 재현 검증",
        ], "timing.tsv · plan_summary"),
        ("3", "app", "#2496ed", False, "docker", [
            "rootpw·ssh·harden·sync",
            "env·certs·egress·uid·sftp",
            "ship_image(amd64) · up",
            "smoke_ncp · post_deploy",
        ], "go_app.log · smoke_*"),
        ("4", "measure", "#059669", False, "k6", [
            "bench: k6 baseline/cache",
            "backup: SFTP .enc 오프로드",
            "drill: 격리 db-drill 복구",
            "ratelimit: 429 검증·복구",
        ], "k6_*.json · measure/*.txt"),
    ]
    row2 = [
        ("5", "s1 (페일오버)", "#e11d48", False, "__alert__", [
            "pre_smoke (정상 확인)",
            "web01 정지 장애 재현",
            "nginx upstream · prom 수집",
            "UTC/KST timeline · post",
        ], "scenarios/s1_YYYYMMDD/"),
        ("6", "s4 (보안 차단)", "#d97706", False, "__gitleaks__", [
            "일반 clone → AIza 더미 커밋",
            "gitleaks:v8.21.2 탐지·삭제",
            "tinyproxy 403 / who.int 대조",
            "로테이션 타임라인(≤600s)",
        ], "scenarios/s4_YYYYMMDD/"),
        ("7", "collect", "#0284c7", False, "firewall", [
            "evidence/ 전체 파일 대상",
            "공인 IP · 키 · 홈경로 스캔",
            "금지 패턴 적발 시 즉시 실패",
            "커밋 전 최종 마스킹 검증",
        ], "go_collect.log"),
        ("8", "down", "#059669", True, "storage", [
            "terraform destroy 실행",
            "공인 IP · 버킷 · 상태 점검",
            "콘솔 반납 체크리스트 출력",
            "destroy 소요 초 기록",
        ], "timing.tsv (down.destroy)"),
    ]

    def draw_row(items: list, y: float) -> None:
        for idx, (num, title, acc, confirm, ico_name, lines, ev) in enumerate(items):
            x = 26 + idx * (cw + gap)
            parts.append(rbox(x, y, cw, ch, "#ffffff", stroke=acc, sw=1.2, rx=7))
            if ico_name == "__alert__":
                parts.append(icon_alert(x + 20, y + 22))
            elif ico_name == "__gitleaks__":
                parts.append(icon_gitleaks(x + 20, y + 22))
            else:
                parts.append(img_icon(ico_name, x + 20, y + 22, 22))
            parts.append(txt(x + 36, y + 25, f"{num}. {title}", fill="#0f172a", size=10.3, weight=800))
            if confirm:
                parts.append(pill(x + cw - 59, y + 12, 51, 18, "yes 확인", "#fef3c7", "#b45309", border="#f59e0b", size=8.3))
            parts.append(bullets(x + 10, y + 51, lines, "#334155", size=9.1, dy=16.5, dot_fill=acc))
            parts.append(rbox(x + 10, y + 119, cw - 20, 21, "#f1f5f9", stroke="#cbd5e1", rx=5))
            parts.append(txt(x + cw / 2, y + 133, ev, fill="#1e293b", size=8.4, weight=600, anchor="middle", mono=True))
            if idx < len(items) - 1:
                parts.append(conn([(x + cw + 2, y + ch / 2), (x + cw + gap - 2, y + ch / 2)], "#475569", "slate", sw=1.6))

    draw_row(row1, 48)
    parts.append(conn([(838, 196), (838, 213), (134, 213), (134, 228)], "#059669", "grn", sw=1.6))
    parts.append(label_box(480, 213, 148, 18, "앱 기동/계측 → 실증·회수", bg="#ecfdf5", fg="#047857", border="#86efac", size=8.5))
    draw_row(row2, 230)

    parts.append(rbox(16, 396, 928, 28, "#f8fafc", stroke="#94a3b8", rx=6))
    parts.append(
        txt(
            30,
            414,
            "공통 제어:   --dry-run (NCP/SSH 무접촉)   |   중단 시 .go_state 기반  --from <substep>  재개   |   모든 출력은 wa_mask 필터로 go_<stage>.log + timing.tsv 기록",
            fill="#334155",
            size=9.1,
            weight=600,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 8] 관측 · 메트릭 수집 · 대시보드 · 알림 흐름 (Zero Crossings)
# ==============================================================================
def build_diagram_08() -> str:
    W, H = 960, 400
    defs = arrow_markers({"vio": "#7c3aed", "grn": "#059669", "rose": "#e11d48", "amb": "#d97706"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "관측 · 메트릭 수집 · 대시보드 · 알림 흐름 (vm-lb-mon 127.0.0.1 격리 바인딩)", fill="#0f172a", size=13.5, weight=800))
    parts.append(txt(W - 20, 26, "Nginx /metrics 외부 403 차단 · SSH 터널로만 조회", fill="#475569", size=9.8, anchor="end"))

    # Left dashed zone: Scrape Targets
    parts.append(rbox(16, 38, 276, 318, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))
    parts.append(txt(28, 55, "스크레이프 대상 (15s 주기)", fill="#334155", size=9.6, weight=700))

    targets = [
        ("waralarm_web01_api", "10.30.2.11:8000 /metrics", "HTTP RPS·p95·Redis L2 hit/miss", "#0284c7", False, "fastapi"),
        ("waralarm_web02_api", "10.30.2.12:8000 /metrics", "up{job=\"waralarm-api\"} 감시", "#0284c7", False, "fastapi"),
        ("node_exporter ×3", "lb · web01 · web02 :9100", "3대 VM CPU · 메모리 · 디스크", "#059669", False, "client"),
        ("waralarm_web02_worker", "/metrics 스크레이프 미노출", "전용 서버·ACG 변경 제외(한계)", "#e11d48", True, "gemini"),
    ]
    for i, (t, m, d, acc, is_lim, ico) in enumerate(targets):
        y = 66 + i * 71
        fill = "#fff1f2" if is_lim else "#ffffff"
        dash = "4,3" if is_lim else ""
        parts.append(rbox(24, y, 260, 62, fill, stroke=acc, sw=1.1, rx=7, dash=dash))
        parts.append(img_icon(ico, 44, y + 31, 22))
        parts.append(txt(62, y + 20, t, fill="#9f1239" if is_lim else "#0f172a", size=10.0, weight=700))
        parts.append(txt(62, y + 36, m, fill="#be123c" if is_lim else "#0369a1", size=8.5, mono=True))
        parts.append(txt(62, y + 52, d, fill="#475569", size=8.5))

    # Right dashed zone: vm-lb-mon stack
    parts.append(rbox(316, 38, 628, 318, "#fffbeb", stroke="#d97706", sw=1.1, rx=8, dash="5,3"))
    parts.append(txt(328, 55, "vm-lb-mon 관측 · 알림 스택 (127.0.0.1 격리)", fill="#92400e", size=9.6, weight=700))

    # Center Prometheus
    parts.append(rbox(328, 66, 252, 206, "#ffffff", stroke="#ea580c", sw=1.3, rx=8))
    parts.append(img_icon("prometheus", 352, 88, 24))
    parts.append(txt(370, 91, "waralarm_prometheus", fill="#0f172a", size=10.8, weight=800))
    parts.append(pill(342, 106, 224, 19, "127.0.0.1:9090 · 15d TSDB", "#fff7ed", "#9a3412", border="#fdba74", size=8.7, mono=True))
    parts.append(bullets(340, 142, [
        "scrape / evaluation: 15s (0~15s 양자화)",
        "rules: alerts.yml (5개 알람)",
        " · WarAlarmApiDown (for: 1m)",
        " · WarAlarmApiHigh5xxRate (3m)",
        " · WarAlarmRedisCacheErrors",
        " · HostFilesystemUsage (70/85%)",
    ], "#334155", size=9.1, dy=19, dot_fill="#ea580c"))

    # Worker note box directly under Prometheus (connected from target 4 without crossing any other wire)
    parts.append(rbox(328, 282, 252, 64, "#fef3c7", stroke="#f59e0b", sw=1.1, rx=7))
    parts.append(txt(340, 301, "Grafana LLM 패널 처리 (T27)", fill="#92400e", size=9.8, weight=700))
    parts.append(txt(340, 318, "워커 메트릭 부재를 숨기지 않고", fill="#78350f", size=8.9))
    parts.append(txt(340, 333, "\"web02 워커 미수집\" 텍스트 패널 명시", fill="#78350f", size=8.9))

    # Right Top: Grafana
    parts.append(rbox(616, 66, 316, 112, "#ffffff", stroke="#f59e0b", sw=1.2, rx=8))
    parts.append(img_icon("grafana", 638, 86, 22))
    parts.append(txt(656, 89, "waralarm_grafana (127.0.0.1:3000)", fill="#0f172a", size=10.5, weight=700))
    parts.append(bullets(630, 112, [
        "waralarm-ops.json (차트 14 + 텍스트 2)",
        "RPS · 상태분포 · map(150ms)/list(300ms) p95",
        "up{job=\"waralarm-api\"} · L1/L2 캐시 hit율",
        "LLM 패널 = 워커 미수집 안내 텍스트",
    ], "#334155", size=9.1, dy=16.5, dot_fill="#f59e0b"))

    # Right Middle: Alertmanager -> placeholder 127.0.0.1:5001 (NO wire down to app alerts)
    parts.append(rbox(616, 188, 174, 72, "#ffffff", stroke="#e11d48", sw=1.2, rx=8))
    parts.append(icon_alert(636, 208))
    parts.append(txt(653, 211, "Alertmanager :9093", fill="#0f172a", size=9.8, weight=700))
    parts.append(txt(628, 232, "alerts.yml 5규칙", fill="#334155", size=8.8))
    parts.append(txt(628, 248, "group_wait 30s · 5m", fill="#475569", size=8.4))

    parts.append(rbox(808, 188, 124, 72, "#fff1f2", stroke="#e11d48", sw=1.1, rx=8))
    parts.append(img_icon("client", 870, 206, 20))
    parts.append(txt(870, 229, "placeholder :5001", fill="#9f1239", size=8.9, weight=700, anchor="middle", mono=True))
    parts.append(txt(870, 246, "외부 웹훅 미연결", fill="#be123c", size=8.4, weight=600, anchor="middle"))

    # Right Bottom: App Incident Alerts (Explicitly Separate Path: outbox -> tinyproxy -> Discord)
    parts.append(rbox(616, 272, 316, 74, "#ecfdf5", stroke="#059669", sw=1.2, rx=8, dash="5,3"))
    parts.append(pill(626, 280, 176, 18, "앱 사건 알림 (별개 경로)", "#059669", "#ffffff", size=8.6))
    parts.append(rbox(626, 306, 86, 30, "#ffffff", stroke="#6ee7b7", sw=0.9, rx=5))
    parts.append(txt(669, 325, "worker outbox", fill="#065f46", size=8.4, weight=700, anchor="middle"))
    parts.append(conn([(712, 321), (728, 321)], "#059669", "grn", sw=1.5))
    parts.append(img_icon("firewall", 742, 321, 18))
    parts.append(txt(754, 324, ":8888", fill="#047857", size=8.3, weight=700, mono=True))
    parts.append(conn([(786, 321), (804, 321)], "#059669", "grn", sw=1.5))
    parts.append(img_icon("discord", 820, 321, 19))
    parts.append(txt(834, 324, "Discord 채널", fill="#0f172a", size=8.4, weight=700))

    # Clean orthogonal non-crossing arrows
    parts.append(conn([(284, 97), (326, 116)], "#7c3aed", "vio", sw=1.6))
    parts.append(conn([(284, 168), (326, 168)], "#7c3aed", "vio", sw=1.6))
    parts.append(conn([(284, 239), (326, 220)], "#059669", "grn", sw=1.6))
    parts.append(conn([(284, 310), (326, 310)], "#e11d48", "rose", sw=1.4, dash="4,3"))
    parts.append(conn([(580, 122), (614, 122)], "#d97706", "amb", sw=1.7))
    parts.append(conn([(580, 224), (614, 224)], "#e11d48", "rose", sw=1.7))
    parts.append(conn([(790, 224), (806, 224)], "#e11d48", "rose", sw=1.6))

    parts.append(
        txt(
            20,
            378,
            "참고: Alertmanager는 127.0.0.1:5001 placeholder 수신(한계 §10)이며, Discord 사건 경보는 워커 outbox → tinyproxy 별개 경로로 발송된다.",
            fill="#475569",
            size=9.1,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 9] S1 API 페일오버 시퀀스 (Opaque Pills Cover Lifelines Completely)
# ==============================================================================
def build_diagram_09() -> str:
    W, H = 960, 504
    defs = arrow_markers({"vio": "#7c3aed", "sky": "#0284c7", "grn": "#059669", "rose": "#e11d48", "amb": "#d97706"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "S1 API 페일오버 시퀀스 (vm-web01 강제 중단 · 비캐시 경로 실측)", fill="#0f172a", size=13.5, weight=800))
    parts.append(pill(742, 11, 198, 22, "go.sh s1 · run_ncp_benchmark.sh", "#f5f3ff", "#5b21b6", border="#c4b5fd", size=8.8, mono=True))

    lanes = [
        (98, "k6 (MODE=failover)", "비캐시 프로브·요청", "#7d64ff", "k6"),
        (280, "nginx (:443)", "least_conn · tries 2", "#059669", "nginx"),
        (464, "web01 api (:8000)", "장애 주입 대상", "#e11d48", "fastapi"),
        (652, "web02 api (:8000)", "무중단 생존 업스트림", "#0284c7", "fastapi"),
        (846, "Prometheus (:9090)", "15s scrape · eval", "#ea580c", "prometheus"),
    ]
    # Phase background bands first
    parts.append(rbox(18, 98, 924, 68, "#f8fafc", stroke="#94a3b8", sw=1.0, rx=7, dash="5,3"))
    parts.append(rbox(18, 174, 924, 126, "#fff1f2", stroke="#e11d48", sw=1.1, rx=7, dash="5,3"))
    parts.append(rbox(18, 308, 924, 96, "#fffbeb", stroke="#d97706", sw=1.1, rx=7, dash="5,3"))
    parts.append(rbox(18, 412, 924, 42, "#ecfdf5", stroke="#059669", sw=1.1, rx=6))

    # Lifelines & Actor cards
    for cx, t, s, acc, ico in lanes:
        parts.append(f'<line x1="{cx}" y1="90" x2="{cx}" y2="454" stroke="#cbd5e1" stroke-width="1.3" stroke-dasharray="4,3"/>')
        parts.append(rbox(cx - 80, 42, 160, 48, "#f8fafc", stroke=acc, sw=1.2, rx=7))
        parts.append(img_icon(ico, cx - 61, 66, 22))
        parts.append(txt(cx - 44, 62, t, fill="#0f172a", size=9.0, weight=700))
        parts.append(txt(cx - 44, 79, s, fill="#475569", size=8.0, mono=True))

    # Phase 1: Baseline (y=98..166)
    parts.append(conn([(98, 120), (274, 120)], "#0284c7", "sky", sw=1.6))
    parts.append(step_badge(36, 120, "1", bg="#0284c7", r=8.5))
    parts.append(label_box(181, 120, 148, 18, "GET /incidents · /ready", bg="#ffffff", fg="#0369a1", border="#bae6fd", size=8.3, mono=True))

    parts.append(conn([(280, 146), (458, 146)], "#7c3aed", "vio", sw=1.5))
    parts.append(conn([(280, 154), (646, 154)], "#059669", "grn", sw=1.5))
    parts.append(step_badge(298, 148, "2", bg="#7c3aed", r=8.5))
    parts.append(label_box(518, 148, 146, 18, "least_conn 분산 (web01 + web02)", bg="#ffffff", fg="#334155", border="#cbd5e1", size=8.6))

    # Phase 2: Fault Injection (y=174..300)
    parts.append(pill(28, 183, 212, 22, "[T1] fault_start_epoch_ms", "#ffffff", "#be123c", border="#fda4af", size=8.8, mono=True))
    parts.append(rbox(348, 182, 232, 24, "#e11d48", stroke="#9f1239", rx=5))
    parts.append(txt(464, 198, "docker stop waralarm_web01_api", fill="#ffffff", size=9.3, weight=700, anchor="middle", mono=True))
    parts.append(pill(680, 183, 248, 22, "[T2~T4] first_ok · stabilized 기록", "#ffffff", "#b45309", border="#fcd34d", size=8.7, mono=True))

    parts.append(conn([(280, 226), (456, 226)], "#e11d48", "rose", sw=1.6, dash="4,3"))
    parts.append(step_badge(298, 226, "3", bg="#e11d48", r=8.5))
    parts.append(label_box(378, 226, 142, 18, "연결 거부 (max_fails=2, 10s)", bg="#ffffff", fg="#be123c", border="#fda4af", size=8.4))

    parts.append(conn([(280, 254), (646, 254)], "#059669", "grn", sw=1.8))
    parts.append(step_badge(298, 254, "4", bg="#059669", r=8.5))
    parts.append(label_box(492, 254, 248, 18, "proxy_next_upstream 재시도 (tries 2) → web02", bg="#ffffff", fg="#047857", border="#86efac", size=8.6))

    parts.append(conn([(280, 282), (104, 282)], "#059669", "grn", sw=1.7))
    parts.append(step_badge(262, 282, "5", bg="#059669", r=8.5))
    parts.append(label_box(508, 282, 412, 19, "200 OK → fault_window_failed == 0 판정 (실패 시 outage_rto_ms 기록)", bg="#ffffff", fg="#065f46", border="#86efac", size=8.7))

    # Phase 3: Stabilization + Prometheus (y=308..404)
    parts.append(conn([(98, 328), (646, 328)], "#d97706", "amb", sw=1.6))
    parts.append(step_badge(36, 328, "6", bg="#d97706", r=8.5))
    parts.append(label_box(378, 328, 396, 18, "[T3~T4] 정지 완료 후 5회 연속 성공 프로브 (degraded 상태 유지)", bg="#ffffff", fg="#92400e", border="#fcd34d", size=8.7))

    parts.append(conn([(846, 356), (470, 356)], "#e11d48", "rose", sw=1.5, dash="4,3"))
    parts.append(step_badge(826, 356, "7", bg="#e11d48", r=8.5))
    parts.append(label_box(656, 356, 236, 18, "[T5] /metrics scrape 실패 → up==0 (0~15s)", bg="#ffffff", fg="#be123c", border="#fda4af", size=8.6))

    parts.append(step_badge(826, 386, "8", bg="#d97706", r=8.5))
    parts.append(label_box(590, 386, 404, 19, "[T6] for: 1m 지속 → Alertmanager WarAlarmApiDown firing (placeholder :5001)", bg="#ffffff", fg="#92400e", border="#fcd34d", size=8.5))

    # Phase 4: Recovery (y=412..454)
    parts.append(step_badge(36, 433, "9", bg="#059669", r=8.5))
    parts.append(label_box(492, 433, 836, 22, "[T7] 복구: docker start waralarm_web01_api (75s 후) → 10s 후 업스트림·up==1 복귀·알람 해제 → go.sh s1 post_smoke PASS", bg="#ffffff", fg="#065f46", border="#86efac", size=9.0))

    parts.append(
        txt(
            20,
            482,
            "최종 산출물:  evidence/failover_drill_summary.json  ·  evidence/scenarios/s1_YYYYMMDD/{timeline.md,nginx_upstream_log.txt,prom_failover_*.json}",
            fill="#475569",
            size=9.0,
            mono=True,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 10] 암호화 오프사이트 백업 · SFTP 아카이브 & 격리 복구 드릴 흐름
# ==============================================================================
def build_diagram_10() -> str:
    W, H = 960, 404
    defs = arrow_markers({"sky": "#0284c7", "grn": "#059669"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "암호화 오프사이트 백업 · SFTP 아카이브 & 격리 복구 드릴 흐름", fill="#0f172a", size=13.5, weight=800))
    parts.append(pill(716, 11, 224, 22, "목표: RPO ≤ 6시간 · RTO ≤ 30분", "#ecfdf5", "#047857", border="#86efac", size=9.3))

    # Track 1
    parts.append(rbox(16, 42, 928, 146, "#f0f9ff", stroke="#0284c7", sw=1.1, rx=9, dash="5,3"))
    parts.append(pill(30, 52, 290, 20, "1. 암호화 오프사이트 백업 (measure-backup.sh)", "#0284c7", "#ffffff", size=9.1))

    bk_nodes = [
        ("PG 16 운영 DB", "web02 db :5432", "[M1] pg_dump 덤프", "#336791", "postgresql"),
        ("orchestrator --backup", "HKDF + AES-256-GCM", ".enc + .meta.json", "#7c3aed", "__lock__"),
        ("Paramiko SFTP (:22)", "user: waralarm-backup", "~/.waralarm/sftp 키", "#d97706", "storage"),
        ("vm-lb-mon /incoming", "10 GB CB1 Chroot", "internal-sftp -u 0077", "#059669", "firewall"),
        ("waralarm-archive.sh", "15m systemd 타이머", "[M2] SHA-256 14일/5개", "#059669", "__check__"),
    ]
    bw, bgap = 166, 17
    for i, (t, s1, s2, acc, ico) in enumerate(bk_nodes):
        bx = 30 + i * (bw + bgap)
        parts.append(rbox(bx, 82, bw, 74, "#ffffff", stroke=acc, sw=1.2, rx=7))
        if ico == "__lock__":
            parts.append(icon_lock(bx + 19, 104))
        elif ico == "__check__":
            parts.append(icon_checkov(bx + 19, 104))
        else:
            parts.append(img_icon(ico, bx + 19, 104, 21))
        parts.append(txt(bx + 35, 102, t, fill="#0f172a", size=9.0, weight=700))
        parts.append(txt(bx + 35, 117, s1, fill="#0369a1", size=7.9, mono=True))
        parts.append(txt(bx + bw / 2, 143, s2, fill="#475569", size=8.5, anchor="middle"))
        if i < len(bk_nodes) - 1:
            parts.append(conn([(bx + bw + 2, 119), (bx + bw + bgap - 2, 119)], "#0284c7", "sky", sw=1.6))

    parts.append(txt(30, 176, "측정 지점:  BACKUP_JOB_SECONDS  ·  ciphertext_bytes  ·  LB_COPY (lb /incoming 또는 archive 사본 확인)", fill="#0c4a6e", size=9.0, weight=600, mono=True))

    # Track 2
    parts.append(rbox(16, 198, 928, 152, "#ecfdf5", stroke="#059669", sw=1.1, rx=9, dash="5,3"))
    parts.append(pill(30, 208, 290, 20, "2. 격리 복구 드릴 & 자동 정리 (measure-drill.sh)", "#059669", "#ffffff", size=9.1))

    dr_nodes = [
        ("db-drill 기동", "--profile drill (PG 16)", "[M3] 127.0.0.1:5433", "#2496ed", "docker"),
        ("Fail-Closed 격리 검증", "system_identifier 상이", "war_alarm 존재 시 거부", "#e11d48", "firewall"),
        ("restore_drill 실행", "암호문·평문 SHA-256", "[M4] pg_restore 복구", "#336791", "postgresql"),
        ("drill_rowcount.py", "13개 테이블", "행 수 일치 대조 → DROP", "#059669", "__check__"),
        ("EXIT 트랩 자동 정리", "db-drill + pg_drill_data", "볼륨 제거(CLEANUP=OK)", "#7c3aed", "storage"),
    ]
    for i, (t, s1, s2, acc, ico) in enumerate(dr_nodes):
        dx = 30 + i * (bw + bgap)
        parts.append(rbox(dx, 238, bw, 74, "#ffffff", stroke=acc, sw=1.2, rx=7))
        if ico == "__check__":
            parts.append(icon_checkov(dx + 19, 260))
        else:
            parts.append(img_icon(ico, dx + 19, 260, 21))
        parts.append(txt(dx + 35, 258, t, fill="#0f172a", size=9.0, weight=700))
        parts.append(txt(dx + 35, 273, s1, fill="#047857", size=7.9, mono=True))
        parts.append(txt(dx + bw / 2, 299, s2, fill="#475569", size=8.5, anchor="middle"))
        if i < len(dr_nodes) - 1:
            parts.append(conn([(dx + bw + 2, 275), (dx + bw + bgap - 2, 275)], "#059669", "grn", sw=1.6))

    parts.append(txt(30, 333, "측정 지점:  DRILL_DB_START_SECONDS (기동)  +  RTO_SECONDS (복원 잡)  =  RTO 8.3 s  |  RPO_DATA / RPO_BOUND_SECONDS", fill="#065f46", size=9.0, weight=600, mono=True))

    parts.append(txt(20, 378, "증빙 파일:  evidence/measure/backup_<날짜>.txt   ·   evidence/measure/drill_<날짜>.txt  (§6.2 M1~M4 결과표)", fill="#475569", size=9.2))
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 11] S4 더미 시크릿 탐지 & 사설망 비인가 아웃바운드 차단 시퀀스
# ==============================================================================
def build_diagram_11() -> str:
    W, H = 960, 426
    defs = arrow_markers({"rose": "#e11d48", "grn": "#059669"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "S4 더미 시크릿 커밋 탐지 & 사설망 비인가 아웃바운드 차단 시퀀스", fill="#0f172a", size=13.5, weight=800))
    parts.append(pill(742, 11, 198, 22, "목표: 통과 0건 · 로테이션 ≤ 10분", "#fff1f2", "#be123c", border="#fda4af", size=9.1))

    # Track A (dashed amber zone)
    parts.append(rbox(16, 42, 454, 298, "#fffbeb", stroke="#d97706", sw=1.2, rx=9, dash="5,3"))
    parts.append(img_icon("github", 36, 66, 20))
    parts.append(icon_gitleaks(60, 66))
    parts.append(pill(78, 55, 272, 22, "Track A · 더미 API 키 커밋 탐지 (go.sh s4)", "#d97706", "#ffffff", size=9.1))

    tA = [
        ("1", "임시 일반 git clone --no-hardlinks", "워크트리(.git 파일) 오탐 방지를 위해 임시 사본 생성", "#0284c7"),
        ("2", "대조군 gitleaks v8.21.2 스캔", "exit 0 · no leaks found → gitleaks_control_clean.txt", "#059669"),
        ("3", "전용 브랜치 AIza 더미 키 커밋 [t_commit]", "scenario/s4-dummy-secret (deploy/.s4_dummy.env, 미출력)", "#d97706"),
        ("4", "gitleaks --source /repo --redact 탐지 [t_detect]", "exit 1 · leaks found: 1 (값 REDACTED) → detect_output.txt", "#e11d48"),
        ("5", "임시 clone · 브랜치 즉시 폐기 [t_cleanup]", "원격 미푸시 · main 미병합 후 tmp 삭제", "#059669"),
    ]
    for i, (n, t, s, acc) in enumerate(tA):
        yy = 90 + i * 48
        parts.append(rbox(28, yy, 430, 41, "#ffffff", stroke="#cbd5e1", sw=1.0, rx=6))
        parts.append(step_badge(46, yy + 20.5, n, bg=acc, r=9))
        parts.append(txt(64, yy + 16, t, fill="#0f172a", size=9.7, weight=700))
        parts.append(txt(64, yy + 33, s, fill="#475569", size=8.6))

    # Track B (dashed rose zone)
    parts.append(rbox(490, 42, 454, 298, "#fff1f2", stroke="#e11d48", sw=1.2, rx=9, dash="5,3"))
    parts.append(img_icon("firewall", 514, 66, 22))
    parts.append(pill(534, 55, 290, 22, "Track B · 사설망 비인가 Egress 차단 (web02→lb)", "#e11d48", "#ffffff", size=9.1))

    tB = [
        ("1", "비인가 도메인(프록시 경유) [t_egress]", "web02 api curl -I https://example.org → tinyproxy :8888", "#0284c7", None),
        ("2", "tinyproxy FilterDefaultDeny → 403", "HTTP 403 Filtered → egress_proxy_denied.txt (통과 0건)", "#e11d48", "403 차단"),
        ("3", "직접 아웃바운드 우회 시도 (--noproxy)", "사설 서브넷 IGW/NAT 없음 → 연결 실패·타임아웃", "#e11d48", "우회 불가"),
        ("4", "대조군 허용 도메인 (www.who.int)", "allowlist.txt 정규식 일치 → HTTP 2xx/3xx 정상 응답", "#059669", "2xx 대조"),
        ("5", "프록시 차단 로그 채증 [t_log]", "docker logs waralarm_tinyproxy → tinyproxy_filtered_log.txt", "#7c3aed", None),
    ]
    for i, (n, t, s, acc, tag) in enumerate(tB):
        yy = 90 + i * 48
        parts.append(rbox(502, yy, 430, 41, "#ffffff", stroke="#cbd5e1", sw=1.0, rx=6))
        parts.append(step_badge(520, yy + 20.5, n, bg=acc, r=9))
        parts.append(txt(538, yy + 16, t, fill="#0f172a", size=9.6, weight=700))
        parts.append(txt(538, yy + 33, s, fill="#475569", size=8.5))
        if tag:
            bg = "#ffe4e6" if "차단" in tag or "불가" in tag else "#d1fae5"
            fg = "#be123c" if "차단" in tag or "불가" in tag else "#047857"
            bd = "#fda4af" if "차단" in tag or "불가" in tag else "#6ee7b7"
            parts.append(pill(858, yy + 5, 64, 17, tag, bg, fg, border=bd, size=8.1))

    # Track C Footer Strip
    parts.append(rbox(16, 354, 928, 56, "#f8fafc", stroke="#94a3b8", sw=1.1, rx=8))
    parts.append(pill(28, 371, 196, 22, "Track C · 폐기·로테이션 타임라인", "#0f172a", "#ffffff", size=9.0))
    parts.append(
        txt(
            238,
            376,
            "evidence/scenarios/s4_YYYYMMDD/rotation_timeline.md :  탐지(t_detect) → 완료 기록(t_done) 소요 초 자동 계산 (목표 ≤ 600s)",
            fill="#0f172a",
            size=9.3,
            weight=600,
        )
    )
    parts.append(
        txt(
            238,
            395,
            "* 더미 키 리허설 원칙: 실제 web02.env 키는 변경하지 않으며, 실제 키 유출 시 발급처 폐기 후 push_env.sh 로테이션",
            fill="#b45309",
            size=8.9,
            weight=600,
        )
    )
    parts.append("</svg>")
    return "\n".join(parts)


# ==============================================================================
# [그림 12] 한반도 긴장도 지수 v1 융합도 (tension-v1.0)
# ==============================================================================
def build_diagram_12() -> str:
    W, H = 960, 344
    defs = arrow_markers({"vio": "#7c3aed", "sky": "#0284c7", "grn": "#059669", "amb": "#d97706"})
    parts = [svg_header(W, H, defs)]
    parts.append(rbox(2, 2, W - 4, H - 4, "#ffffff", stroke="#cbd5e1", sw=1.1, rx=10))
    parts.append(txt(20, 26, "한반도 긴장도 지수 v1 융합도 (tension-v1.0 · 다중 텔레메트리 교차 판정)", fill="#0f172a", size=13.3, weight=800))
    parts.append(pill(674, 11, 266, 22, "로컬 7일 169h v2: 68.6 / 23.7 / 7.7 / 0 / 0%", "#f5f3ff", "#5b21b6", border="#c4b5fd", size=8.6))

    # Left dashed zone: 6 Input Signals
    parts.append(rbox(16, 44, 274, 284, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))
    parts.append(txt(28, 63, "6개 입력 지표 · 7일 기준선 비교", fill="#334155", size=9.8, weight=700))

    parts.append(rbox(26, 74, 254, 126, "#ffffff", stroke="#0284c7", sw=1.2, rx=7))
    parts.append(img_icon("gemini", 46, 96, 20))
    parts.append(txt(64, 99, "핵심 4지표 (CORE_KEYS)", fill="#0c4a6e", size=10.0, weight=700))
    parts.append(bullets(36, 123, [
        "보도 (공식 · 언론 가중 빈도)",
        "군용기 (ADS-B 표본 수)",
        "GPS 재밍 (항공기 NACp 저하)",
        "지진 (USGS 규모 ≥ 4.0 감시)",
    ], "#334155", size=9.1, dy=18, dot_fill="#0284c7"))

    parts.append(rbox(26, 210, 254, 108, "#ffffff", stroke="#d97706", sw=1.2, rx=7))
    parts.append(img_icon("internet", 46, 232, 20))
    parts.append(txt(64, 235, "보조 2지표 (상승 상한 +1)", fill="#92400e", size=10.0, weight=700))
    parts.append(bullets(36, 259, [
        "해상 군함 (AIS · GFW 다크 비율)",
        "거시 시장 (USD/KRW↑ · KOSPI↓)",
        "단독 경보 오탐 방지(최대 +1 제한)",
    ], "#334155", size=9.1, dy=18, dot_fill="#d97706"))

    # Center solid engine card (x=330..630)
    parts.append(rbox(330, 44, 300, 284, "#f5f3ff", stroke="#7c3aed", sw=1.3, rx=8))
    parts.append(img_icon("python", 354, 68, 22))
    parts.append(txt(374, 67, "compute_tension 규칙 엔진", fill="#4c1d95", size=10.8, weight=800))
    parts.append(txt(374, 83, "tension-v1.0 · 결정론적 룰 융합", fill="#5b21b6", size=8.6))

    parts.append(pill(344, 96, 272, 21, "표본 부족 구간 '축적중' 분리 (오판 방지)", "#ffffff", "#5b21b6", border="#c4b5fd", size=8.6))

    # 5-level horizontal scale bar inside engine
    parts.append(txt(344, 136, "산출 단계 (0 ~ 4단계)", fill="#0f172a", size=9.3, weight=700))
    levels = [
        ("0 정상", "#dcfce7", "#166534", "#86efac"),
        ("1 관심", "#dbeafe", "#1e40af", "#93c5fd"),
        ("2 주의", "#fef3c7", "#92400e", "#fcd34d"),
        ("3 경계", "#ffedd5", "#9a3412", "#fdba74"),
        ("4 심각", "#fee2e2", "#991b1b", "#fca5a5"),
    ]
    lw, lgap = 51, 4
    for idx, (lbl, bg, fg, bd) in enumerate(levels):
        lx = 344 + idx * (lw + lgap)
        parts.append(rbox(lx, 144, lw, 30, bg, stroke=bd, sw=1.0, rx=5))
        parts.append(txt(lx + lw / 2, 163, lbl, fill=fg, size=8.5, weight=700, anchor="middle"))

    parts.append(rbox(344, 186, 272, 128, "#ffffff", stroke="#c4b5fd", sw=1.0, rx=7))
    parts.append(bullets(354, 206, [
        "경계(3) 이상: 보도 + 센서 복합 또는 지진",
        "로컬 7일 169h 재생: 정상 116 · 관심 40 · 주의 13",
        "경계(3)·심각(4) 로컬 7일 재생 결과: 각 0시간",
        "실서버: 배포 4h 미만 → 7일 기준선 미축적",
        "단일 상수 정의: tension_index.py ↔ /about",
    ], "#334155", size=8.9, dy=21, dot_fill="#7c3aed"))

    # Right dashed zone: Outputs
    parts.append(rbox(670, 44, 274, 284, "#f8fafc", stroke="#64748b", sw=1.1, rx=8, dash="5,3"))
    parts.append(txt(682, 63, "표시 · 알림 · 투명성 출력", fill="#334155", size=9.8, weight=700))

    parts.append(rbox(680, 74, 254, 126, "#ffffff", stroke="#059669", sw=1.2, rx=7))
    parts.append(img_icon("openstreetmap", 700, 96, 20))
    parts.append(txt(718, 99, "상황판 카드 · 근거 모달", fill="#065f46", size=10.0, weight=700))
    parts.append(bullets(690, 123, [
        "GET /api/v1/dashboard 카드 표출",
        "한국/글로벌 스코프 별도 전환",
        "근거 모달: 기여 지표·배율·해제조건",
        "/about#tension 단일 상수 표 동기화",
    ], "#334155", size=9.0, dy=18, dot_fill="#059669"))

    parts.append(rbox(680, 210, 254, 108, "#ffffff", stroke="#5865f2", sw=1.2, rx=7))
    parts.append(img_icon("discord", 700, 232, 20))
    parts.append(txt(718, 235, "Discord 알림 (≥ 2 주의 상승)", fill="#312e81", size=9.8, weight=700))
    parts.append(bullets(690, 259, [
        "직전 단계 대비 상승 시 즉시 발송",
        "60분 쿨다운 · outbox anchor 영속",
        "tinyproxy :8888 경유 안전 전송",
    ], "#334155", size=9.0, dy=18, dot_fill="#5865f2"))

    # Clean horizontal arrows across 40px gaps (x=290..330 and x=630..670)
    parts.append(conn([(280, 137), (328, 137)], "#0284c7", "sky", sw=1.7))
    parts.append(conn([(280, 264), (328, 264)], "#d97706", "amb", sw=1.7))
    parts.append(conn([(630, 137), (678, 137)], "#059669", "grn", sw=1.7))
    parts.append(conn([(630, 264), (678, 264)], "#7c3aed", "vio", sw=1.7))

    parts.append("</svg>")
    return "\n".join(parts)


GENERATORS = {
    1: build_diagram_01,
    2: build_diagram_02,
    3: build_diagram_03,
    4: build_diagram_04,
    5: build_diagram_05,
    6: build_diagram_06,
    7: build_diagram_07,
    8: build_diagram_08,
    9: build_diagram_09,
    10: build_diagram_10,
    11: build_diagram_11,
    12: build_diagram_12,
}


def main(argv: list[str]) -> int:
    if len(argv) > 2:
        print("usage: render_report_diagrams.py [<output_dir>]", file=sys.stderr)
        return 2
    out_dir = pathlib.Path(argv[1]) if len(argv) == 2 else DEFAULT_OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    for idx, fn in GENERATORS.items():
        svg_text = fn()
        for forbidden in ("/Users/", "/opt/", ".venv/"):
            if forbidden in svg_text:
                raise RuntimeError(f"Unexpected local path fragment {forbidden!r} in diagram_{idx:02d}.svg")
        path = out_dir / f"diagram_{idx:02d}.svg"
        path.write_text(svg_text, encoding="utf-8")
    print(f"rendered {len(GENERATORS)} unified light report SVGs in {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
