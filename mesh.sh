#!/usr/bin/env bash
# mesh.sh — 사용자 진입점. 목표 하나만 주면 나머지는 프로그램이 알아서 한다.
#   1) supervisor(관리자)가 안 떠 있으면 띄운다.
#   2) coordinator 피어 하나를 그 목표와 함께 spawn 한다.
#   3) coordinator 가 필요에 따라 워커 피어를 적절한 타이밍에 spawn 한다.
#
# 사용:
#   ./mesh.sh "결제 모듈을 구현하고 리뷰까지 받아줘"
#   ./mesh.sh --max 4 --mode terminal "..."   # 세션 상한/표시 모드 지정
#
# 관찰:  python3 agentcorp.py monitor
# 정지:  python3 agentcorp.py kill --all     (재가동: kill --clear)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export AGENTCORP_DIR="${AGENTCORP_DIR:-$HERE/.bus}"

MAX=""; MODE="bg"; PERM="accept"; PARK="--park"
while [[ $# -gt 0 ]]; do
  case "$1" in
    --max)   MAX="$2"; shift 2;;
    --mode)  MODE="$2"; shift 2;;      # bg | terminal
    --perm)  PERM="$2"; shift 2;;
    --no-park) PARK=""; shift;;
    --) shift; break;;
    -*) echo "알 수 없는 옵션: $1" >&2; exit 1;;
    *) break;;
  esac
done
GOAL="${*:-}"
if [[ -z "$GOAL" ]]; then echo "사용: ./mesh.sh \"<목표>\"" >&2; exit 1; fi

# 정지 sentinel 이 남아있으면 재가동
python3 "$HERE/agentcorp.py" kill --clear >/dev/null 2>&1 || true
[[ -n "$MAX" ]] && python3 "$HERE/agentcorp.py" config --max "$MAX" >/dev/null

# 1) supervisor 기동(이미 떠 있으면 그대로 둠)
if [[ ! -f "$AGENTCORP_DIR/supervisor.pid" ]] || ! kill -0 "$(cat "$AGENTCORP_DIR/supervisor.pid" 2>/dev/null)" 2>/dev/null; then
  echo "▶ supervisor 기동" >&2
  nohup python3 "$HERE/supervisor.py" >"$AGENTCORP_DIR/supervisor.log" 2>&1 &
  sleep 1
fi

# 2) coordinator 1명 spawn (목표 전달) — 이후는 coordinator 가 알아서 워커를 띄움
echo "▶ coordinator 에게 목표 전달: $GOAL" >&2
python3 "$HERE/agentcorp.py" spawn \
  --name coordinator --agent coordinator --perm "$PERM" $PARK \
  --mode "$MODE" --by operator \
  --task "$GOAL"

echo "—" >&2
echo "관찰: python3 agentcorp.py monitor    정지: python3 agentcorp.py kill --all" >&2
