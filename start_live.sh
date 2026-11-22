#!/usr/bin/env bash
# ==============================================================================
# warAlarm 서비스 간편 실행 스크립트
# 터미널 어느 위치에서 실행하더라도 프로젝트 경로로 자동 이동하여 실행됩니다.
# ==============================================================================

set -e

# 스크립트가 위치한 프로젝트 루트 디렉터리로 이동
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"

# Docker 실행 여부 확인
check_docker() {
    if ! docker info >/dev/null 2>&1; then
        echo "❌ Docker 데몬이 실행 중이지 않습니다. Docker Desktop을 먼저 실행해주세요."
        exit 1
    fi
}

ACTION="${1:-up}"

case "$ACTION" in
    up|start)
        check_docker
        echo "🚀 [warAlarm] Docker Compose 전체 스택(DB + Redis + API + Worker) 기동 중..."
        docker compose --profile app up -d

        echo ""
        echo "⏳ 서비스 상태 확인 중..."
        docker compose --profile app ps

        echo ""
        echo "================================================================="
        echo "✅ 서비스가 백그라운드에서 정상 기동되었습니다!"
        echo "   - 웹 상황판 대시보드 : http://127.0.0.1:8000/"
        echo "   - REST API 문서      : http://127.0.0.1:8000/docs"
        echo "   - 헬스체크           : http://127.0.0.1:8000/health/ready"
        echo ""
        echo "💡 유용한 명령어:"
        echo "   - 실시간 로그 보기   : $0 logs"
        echo "   - 수집 워커 로그 보기: $0 logs worker"
        echo "   - 서비스 중지        : $0 stop"
        echo "================================================================="
        ;;

    build)
        check_docker
        echo "🔨 [warAlarm] 컨테이너 이미지를 새로 빌드하고 기동합니다..."
        docker compose --profile app up -d --build
        ;;

    stop|down)
        check_docker
        echo "🛑 [warAlarm] Docker Compose 서비스를 중지합니다..."
        docker compose --profile app down
        echo "✅ 모든 서비스가 중지되었습니다."
        ;;

    reset|clean)
        check_docker
        echo "🧹 [warAlarm] 기존 컨테이너 및 DB 볼륨을 초기화합니다..."
        docker compose --profile app down -v
        echo "🚀 [warAlarm] 깨끗한 상태로 전체 스택을 다시 기동합니다..."
        docker compose --profile app up -d
        echo ""
        echo "⏳ 서비스 상태 확인 중..."
        docker compose --profile app ps
        ;;

    logs)
        check_docker
        SERVICE="${2:-}"
        if [ -n "$SERVICE" ]; then
            docker compose --profile app logs -f "$SERVICE"
        else
            docker compose --profile app logs -f
        fi
        ;;

    status|ps)
        check_docker
        docker compose --profile app ps
        ;;

    mock)
        echo "🧪 [warAlarm] Docker 없이 임시 SQLite 및 모의 데이터로 로컬 대시보드를 엽니다..."
        if [ -f ".venv/bin/python" ]; then
            .venv/bin/python scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
        else
            python3 scripts/run_local_mock.py --serve --host 127.0.0.1 --port 8000
        fi
        ;;

    db-only)
        check_docker
        echo "📦 [warAlarm] PostgreSQL 및 Redis만 도커로 기동합니다..."
        docker compose up -d
        docker compose ps
        ;;

    help|--help|-h)
        echo "사용법: $0 [명령어]"
        echo ""
        echo "명령어 목록:"
        echo "  up (기본값) : Docker 전체 스택(Postgres, Redis, API, Worker) 백그라운드 기동"
        echo "  build       : 이미지를 새로 빌드하며 전체 스택 기동"
        echo "  stop        : 실행 중인 전체 스택 중지"
        echo "  reset       : 기존 컨테이너 및 DB 볼륨 초기화 후 재실행"
        echo "  logs [svc]  : 서비스 로그 실시간 확인 (예: \$0 logs worker)"
        echo "  status      : 컨테이너 실행 상태 확인"
        echo "  mock        : Docker 없이 Mock 데이터로 즉시 웹 대시보드 서빙"
        echo "  db-only     : DB와 Redis만 백그라운드 기동"
        ;;

    *)
        echo "❌ 알 수 없는 명령어: $ACTION"
        echo "도움말: $0 help"
        exit 1
        ;;
esac
