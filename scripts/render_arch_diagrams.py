#!/usr/bin/env python3
"""Render [그림 1] and [그림 6] architecture SVGs using `diagrams` + offline Iconify icons.

Outputs self-contained SVGs (all icon PNGs base64-inlined) into ``docs/img/``:
  - ``docs/img/diagram_01.svg``: WarAlarm NCP 3-VM 운영 아키텍처
  - ``docs/img/diagram_06.svg``: 네트워크·보안 구역도 (VPC·NACL·ACG·UFW/DOCKER-USER)
"""

from __future__ import annotations

import base64
import pathlib
import re

from diagrams import Cluster, Diagram, Edge
from diagrams.custom import Custom
from diagrams.generic.network import Firewall
from diagrams.generic.storage import Storage
from diagrams.onprem.client import Client, Users
from diagrams.onprem.database import PostgreSQL
from diagrams.onprem.inmemory import Redis
from diagrams.onprem.monitoring import Grafana, Prometheus
from diagrams.onprem.network import Internet, Nginx
from diagrams.programming.framework import FastAPI

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "docs" / "img"
ICON_DIR = OUT_DIR / "icons"

COMMON_GRAPH_ATTR = {
    "splines": "ortho",
    "rankdir": "LR",
    "nodesep": "0.50",
    "ranksep": "1.10",
    "pad": "0.45",
    "bgcolor": "white",
    "fontname": "Apple SD Gothic Neo",
    "fontsize": "13",
    "labelloc": "t",
    "labeljust": "l",
}

COMMON_NODE_ATTR = {
    "fontname": "Apple SD Gothic Neo",
    "fontsize": "9.5",
    "fontcolor": "#0f172a",
}

COMMON_EDGE_ATTR = {
    "fontname": "Apple SD Gothic Neo",
    "fontsize": "8.5",
    "fontcolor": "#334155",
    "penwidth": "1.45",
}


def _cluster_attr(
    *,
    bgcolor: str,
    pencolor: str,
    style: str = "rounded,dashed",
    fontsize: str = "10.5",
) -> dict[str, str]:
    return {
        "bgcolor": bgcolor,
        "pencolor": pencolor,
        "style": style,
        "penwidth": "1.35",
        "fontname": "Apple SD Gothic Neo",
        "fontsize": fontsize,
        "fontcolor": "#0f172a",
        "margin": "18",
    }


def _inline_svg_images(svg_path: pathlib.Path) -> None:
    """Replace local PNG file paths in Graphviz SVG with embedded data URIs."""
    raw = svg_path.read_text(encoding="utf-8")

    def _repl(match: re.Match[str]) -> str:
        attr_name = match.group(1)
        raw_path = match.group(2)
        if raw_path.startswith("data:"):
            return match.group(0)
        p = pathlib.Path(raw_path)
        if not p.is_file():
            raise FileNotFoundError(f"Missing referenced icon PNG in SVG: {p}")
        b64 = base64.b64encode(p.read_bytes()).decode("ascii")
        return f'{attr_name}="data:image/png;base64,{b64}"'

    updated = re.sub(r'(xlink:href|href)="([^"]+\.png)"', _repl, raw)
    for forbidden in ("/Users/", "/opt/", ".venv/"):
        if forbidden in updated:
            raise RuntimeError(f"Unexpected local path fragment {forbidden!r} in {svg_path}")
    svg_path.write_text(updated, encoding="utf-8")


def render_diagram_01() -> pathlib.Path:
    """Build [그림 1] WarAlarm NCP 3-VM operational architecture SVG."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = str(OUT_DIR / "diagram_01")
    with Diagram(
        "WarAlarm NCP 3-VM 운영 아키텍처 (VPC 10.30.0.0/16 · Public 1 + Private 2)",
        filename=stem,
        outformat="svg",
        show=False,
        graph_attr=COMMON_GRAPH_ATTR,
        node_attr=COMMON_NODE_ATTR,
        edge_attr=COMMON_EDGE_ATTR,
    ):
        with Cluster(
            "External Inbound (사용자 · 운영자)",
            graph_attr=_cluster_attr(bgcolor="#f8fafc", pencolor="#94a3b8"),
        ):
            user = Users("사용자 브라우저\nHTTPS :443 / :80")
            admin = Custom("운영자 · k6 PC\nadmin_ssh_cidr /32", str(ICON_DIR / "k6.png"))
            osm = Custom("OSM 공개 타일\n브라우저 직접 :443", str(ICON_DIR / "openstreetmap.png"))

        with Cluster(
            "NCP VPC 10.30.0.0/16 · 단일 리전 (CB1 100 GB 상한)",
            graph_attr=_cluster_attr(bgcolor="#fcfcff", pencolor="#64748b"),
        ):
            with Cluster(
                "Public Subnet 10.30.1.0/24 · 공인 IP 1개 · NACL/ACG",
                graph_attr=_cluster_attr(bgcolor="#eef2ff", pencolor="#4f46e5"),
            ):
                with Cluster(
                    "vm-lb-mon (10.30.1.10 · c2-g3 2vCPU/4GB)",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#818cf8", style="rounded"
                    ),
                ):
                    nginx = Nginx("nginx 1.27\nTLS · least_conn\nL1 5s · 10r/s")
                    tinyproxy = Firewall("tinyproxy :8888\nAllowlist · IMDS 차단")
                    prom = Prometheus("Prometheus :9090\nAlertmanager :9093\n(127.0.0.1 격리)")
                    graf = Grafana("Grafana :3000\nwaralarm-ops")
                    sftp = Storage("SFTP Chroot :22\n10GB incoming\narchive 타이머")

            with Cluster(
                "Private Subnet 10.30.2.0/24 · IGW/NAT 없음",
                graph_attr=_cluster_attr(bgcolor="#ecfdf5", pencolor="#059669"),
            ):
                with Cluster(
                    "vm-web01 (10.30.2.11 · c2-g3 2vCPU/4GB)",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#34d399", style="rounded"
                    ),
                ):
                    api1 = FastAPI("FastAPI api #1\n:8000 (2 workers)")
                    redis = Redis("Redis 7.4 :6379\nL2 30s · 0.5s Fail-Open")

                with Cluster(
                    "vm-web02-data (10.30.2.12 · s2-g3 2vCPU/8GB)",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#34d399", style="rounded"
                    ),
                ):
                    api2 = FastAPI("FastAPI api #2\n:8000 (2 workers)")
                    pg = PostgreSQL("PostgreSQL 16 :5432\n운영 DB · migrate\ndb-drill (:5433)")
                    worker = Custom(
                        "worker\n27 출처 · 룰+Gemini\n긴장도 · 링커",
                        str(ICON_DIR / "gemini.png"),
                    )
                    orch = Custom(
                        "orchestrator\nHKDF/AES 백업 · 드릴\nDiscord/Tel/Slack",
                        str(ICON_DIR / "discord.png"),
                    )

        with Cluster(
            "External Outbound (허용 Egress)",
            graph_attr=_cluster_attr(bgcolor="#f8fafc", pencolor="#94a3b8"),
        ):
            ext = Internet("OSINT 27종 · Gemini\nAIS · GFW · 웹훅")

        # Left-to-right flow without cluster cycles (`dir="back"` keeps left=Public, right=Private)
        user >> Edge(color="#2563eb", xlabel=":443 HTTPS") >> nginx
        osm << Edge(color="#64748b", style="dashed", constraint="false") << user
        admin >> Edge(color="#d97706", style="dashed", xlabel="SSH :22 · /admin") >> nginx

        nginx >> Edge(color="#2563eb", xlabel=":8000") >> api1
        nginx >> Edge(color="#2563eb") >> api2

        api1 >> Edge(color="#0284c7", xlabel=":6379") >> redis
        redis >> Edge(dir="back", color="#0284c7", constraint="false") >> api2
        api1 >> Edge(color="#475569", xlabel=":5432") >> pg
        api2 >> Edge(color="#475569") >> pg

        pg >> Edge(dir="back", color="#475569", constraint="false") >> worker
        pg >> Edge(dir="back", color="#475569", constraint="false") >> orch

        # Egress & SFTP back to lb-mon using dir="back", then tinyproxy out to ext on far right
        tinyproxy >> Edge(dir="back", color="#0d9488", style="dashed", xlabel=":8888") >> worker
        tinyproxy >> Edge(dir="back", color="#0d9488", style="dashed", xlabel=":8888 웹훅") >> orch
        sftp >> Edge(dir="back", color="#059669", xlabel="SFTP :22") >> orch

        # Monitoring (left-to-right into web01/web02; Grafana beside Prometheus inside Public)
        prom >> Edge(color="#7c3aed", style="dashed", xlabel="15s scrape") >> api1
        prom >> Edge(color="#7c3aed", style="dashed") >> api2
        prom >> Edge(color="#7c3aed", constraint="false") >> graf

        tinyproxy >> Edge(color="#0d9488", minlen="3", xlabel="Allowlist 80/443") >> ext

    svg_file = pathlib.Path(f"{stem}.svg")
    _inline_svg_images(svg_file)
    return svg_file


def render_diagram_06() -> pathlib.Path:
    """Build [그림 6] Network & security zones SVG."""
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = str(OUT_DIR / "diagram_06")
    with Diagram(
        "NCP VPC 네트워크·보안 구역도 (NACL 197~199 DROP · ACG · UFW/DOCKER-USER IMDS 차단)",
        filename=stem,
        outformat="svg",
        show=False,
        graph_attr=COMMON_GRAPH_ATTR,
        node_attr=COMMON_NODE_ATTR,
        edge_attr=COMMON_EDGE_ATTR,
    ):
        with Cluster(
            "External Inbound",
            graph_attr=_cluster_attr(bgcolor="#f8fafc", pencolor="#94a3b8"),
        ):
            inet = Users("인터넷 사용자\n0.0.0.0/0")
            admin_pc = Client("운영자 · k6 PC\nadmin_ssh_cidr /32")

        with Cluster(
            "NCP VPC 10.30.0.0/16 · NACL(무상태) + ACG(상태유지) + UFW/DOCKER-USER",
            graph_attr=_cluster_attr(bgcolor="#fcfcff", pencolor="#64748b"),
        ):
            with Cluster(
                "Public Subnet 10.30.1.0/24 · nacl-public · IGW · 공인 IP 1개",
                graph_attr=_cluster_attr(bgcolor="#eef2ff", pencolor="#4f46e5"),
            ):
                with Cluster(
                    "vm-lb-mon 10.30.1.10 · acg-lb-mon",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#818cf8", style="rounded"
                    ),
                ):
                    lb_edge = Nginx("nginx :80→:443\nadmin_allow · 10r/s\nSFTP Chroot :22")
                    lb_proxy = Firewall("tinyproxy :8888\nFilterDefaultDeny\nIMDS DROP")
                    lb_mon = Prometheus("Prom/AM/Grafana\n(127.0.0.1 격리)")

            with Cluster(
                "Private Subnet 10.30.2.0/24 · nacl-private · LOCAL만 (IGW/NAT 없음)",
                graph_attr=_cluster_attr(bgcolor="#ecfdf5", pencolor="#059669"),
            ):
                with Cluster(
                    "vm-web01 10.30.2.11 · acg-web01",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#34d399", style="rounded"
                    ),
                ):
                    w1_api = FastAPI("api #1 :8000\nnode_exporter :9100")
                    w1_redis = Redis("Redis :6379\n(web02·web01만)")

                with Cluster(
                    "vm-web02-data 10.30.2.12 · acg-web02-data",
                    graph_attr=_cluster_attr(
                        bgcolor="#ffffff", pencolor="#34d399", style="rounded"
                    ),
                ):
                    w2_api = FastAPI("api #2 :8000 · worker\norchestrator · :9100")
                    w2_pg = PostgreSQL("PostgreSQL :5432\n(web01·web02 자신만)")

        with Cluster(
            "External Outbound",
            graph_attr=_cluster_attr(bgcolor="#f8fafc", pencolor="#94a3b8"),
        ):
            ext_allow = Internet("허용 외부 도메인\nOSINT · Gemini · 웹훅")

        inet >> Edge(color="#2563eb", xlabel="TCP 80·443") >> lb_edge
        admin_pc >> Edge(color="#d97706", style="dashed", xlabel="TCP 22 · /admin") >> lb_edge

        lb_edge >> Edge(color="#2563eb", xlabel="TCP 22·8000") >> w1_api
        lb_edge >> Edge(color="#2563eb", xlabel="TCP 22·8000") >> w2_api
        lb_mon >> Edge(color="#7c3aed", style="dashed", xlabel=":8000·:9100") >> w1_api
        lb_mon >> Edge(color="#7c3aed", style="dashed") >> w2_api

        w1_api >> Edge(color="#475569", xlabel="TCP 5432") >> w2_pg
        w1_redis >> Edge(dir="back", color="#0284c7", xlabel="TCP 6379") >> w2_api

        lb_proxy >> Edge(dir="back", color="#0d9488", style="dashed", xlabel="TCP 8888") >> w1_api
        lb_proxy >> Edge(dir="back", color="#0d9488", style="dashed", xlabel="TCP 8888") >> w2_api
        lb_edge >> Edge(dir="back", color="#059669", xlabel="SFTP :22") >> w2_api
        lb_proxy >> Edge(color="#0d9488", minlen="3", xlabel="80/443 Allowlist · NTP 123") >> ext_allow

    svg_file = pathlib.Path(f"{stem}.svg")
    _inline_svg_images(svg_file)
    return svg_file


def main() -> None:
    p1 = render_diagram_01()
    p6 = render_diagram_06()
    print(f"rendered {p1} ({p1.stat().st_size} bytes)")
    print(f"rendered {p6} ({p6.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
