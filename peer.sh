#!/usr/bin/env bash
# peer.sh — 이름 붙은 peer로 Claude Code 세션을 띄운다.
#   - 세션마다 에이전트(--agent)를 지정할 수 있고
#   - 권한 모드(--perm)를 골라 무인 운영 가능하게 하고
#   - --park 로 상시 가동(watch-park Stop 훅)으로 만든다.
#
# 사용:
#   ./peer.sh --as bob --agent builder --perm bypass --park
#   ./peer.sh --as alice --agent reviewer --perm dangerous
#   ./peer.sh --as carol --perm allow -- --model claude-opus-4-8   # -- 뒤는 claude로 그대로 전달
#
# --perm 값:
#   ask        기본(매번 물어봄)
#   accept     --permission-mode acceptEdits  (편집 자동승인)
#   plan       --permission-mode plan
#   dontask    --permission-mode dontAsk
#   allow      settings.json 의 permissions.allow 에 의존 (별도 플래그 없음)
#   bypass     --permission-mode bypassPermissions
#   dangerous  --dangerously-skip-permissions  (모든 확인 건너뜀 — 신뢰된 환경에서만)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

AS=""; AGENT=""; PERM="ask"; PARK="0"; PARK_TIMEOUT="60"
BG="0"; NO_REGISTER="0"; TASK=""
PASSTHRU=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --as)            AS="$2"; shift 2;;
    --agent)         AGENT="$2"; shift 2;;
    --perm)          PERM="$2"; shift 2;;
    --park)          PARK="1"; shift;;
    --park-timeout)  PARK_TIMEOUT="$2"; shift 2;;
    --bg)            BG="1"; shift;;            # 백그라운드 에이전트(claude --bg)
    --no-register)   NO_REGISTER="1"; shift;;  # supervisor 가 이미 슬롯 확보함
    --task)          TASK="$2"; shift 2;;       # 초기 지시(없으면 기본 부트스트랩)
    --)              shift; PASSTHRU+=("$@"); break;;
    *)               echo "알 수 없는 옵션: $1" >&2; exit 1;;
  esac
done

if [[ -z "$AS" ]]; then echo "필수: --as <peer 이름>" >&2; exit 1; fi

# 데모/무인 운영용 강제 오버라이드(있으면 요청값보다 우선). 비워두면 영향 없음.
[[ -n "${AGENTCORP_FORCE_PERM:-}" ]] && PERM="$AGENTCORP_FORCE_PERM"
[[ "${AGENTCORP_FORCE_PARK:-}" == "1" ]] && PARK="1"

# 권한 모드 → claude 플래그
PERM_ARGS=()
case "$PERM" in
  ask)        ;;
  accept)     PERM_ARGS=(--permission-mode acceptEdits);;
  plan)       PERM_ARGS=(--permission-mode plan);;
  dontask)    PERM_ARGS=(--permission-mode dontAsk);;
  allow)      ;;  # settings.json 의 permissions.allow 사용
  bypass)     PERM_ARGS=(--permission-mode bypassPermissions);;
  dangerous)  PERM_ARGS=(--dangerously-skip-permissions);;
  *)          echo "알 수 없는 --perm: $PERM" >&2; exit 1;;
esac

AGENT_ARGS=()
[[ -n "$AGENT" ]] && AGENT_ARGS=(--agent "$AGENT")

# agentcorp 가 어디 있는 .bus 를 쓸지 일치시키고, 훅이 peer 이름을 알게 함
export AGENTCORP_AS="$AS"
export AGENTCORP_PARK="$PARK"
export AGENTCORP_PARK_TIMEOUT="$PARK_TIMEOUT"
export AGENTCORP_DIR="${AGENTCORP_DIR:-$HERE/.bus}"

# 항상 system prompt 에 깔리는 agentcorp 프로토콜
ROLE="$(cat <<EOF
너는 분산 협업 메시 안의 peer '$AS' 이다. 다른 세션들과 파일 기반 이벤트 버스(agentcorp)로 협업한다.
규칙:
- 작업 결과/요청은 \`python3 $HERE/agentcorp.py send --from $AS --to <상대|all> --type <종류> '<JSON 또는 텍스트>'\` 로 보낸다.
- 긴급하면 \`--prio interrupt\` 를 붙인다.
- 너의 현재 상태는 \`python3 $HERE/agentcorp.py status --as $AS --set "지금 하는 일"\` 로 갱신한다.
- 다른 peer의 이벤트는 Stop 훅이 자동으로 너에게 전달한다(직접 폴링할 필요 없음). 받으면 즉시 반응한다.
- 종료 신호(shutdown)를 받기 전까지 근무를 유지한다.
EOF
)"

BOOT="먼저 \`python3 $HERE/agentcorp.py status --as $AS --set online\` 로 상태를 알리고, \`python3 $HERE/agentcorp.py send --from $AS --to all --type hello 'online'\` 로 도착을 알려라. 또한 다른 피어가 필요하면 \`python3 $HERE/agentcorp.py spawn --name <이름> --agent <에이전트> --task '<지시>' --by $AS\` 로 supervisor 에게 요청해 띄울 수 있다."
if [[ -n "$TASK" ]]; then
  INIT="너는 이제 peer '$AS' 로 근무를 시작한다. $BOOT 너의 임무: $TASK"
else
  INIT="너는 이제 peer '$AS' 로 근무를 시작한다. $BOOT 들어오는 이벤트를 기다리며 지시에 따라 협업하라."
fi

# 세션 상한 검사 + 슬롯 등록 (supervisor 경유면 이미 확보됐으므로 생략)
if [[ "$NO_REGISTER" != "1" ]]; then
  if ! python3 "$HERE/agentcorp.py" register --as "$AS" --pid "$$" --agent "${AGENT:-}"; then
    echo "✗ 세션을 시작할 수 없습니다(상한 도달). 'python3 agentcorp.py config' 로 확인하세요." >&2
    exit 3
  fi
  trap 'python3 "$HERE/agentcorp.py" unregister --as "$AS" >/dev/null 2>&1 || true' EXIT INT TERM
fi

echo "▶ peer '$AS'  agent=${AGENT:-<default>}  perm=$PERM  park=$PARK  bg=$BG  bus=$AGENTCORP_DIR" >&2

# macOS bash 3.2 + set -u 에서 빈 배열을 펼치면 unbound 에러가 나므로,
# 사용 지점에서 직접 가드 확장(${arr[@]+"${arr[@]}"})한다.
if [[ "$BG" == "1" ]]; then
  # bg: claude --bg 는 즉시 반환하며 세션 id 를 출력한다. 그 id 를 저장해두면
  # 나중에 `agentcorp stop` 이 'claude stop <id>' 로 하드 종료할 수 있다.
  OUT="$(claude --bg \
    ${PERM_ARGS[@]+"${PERM_ARGS[@]}"} \
    ${AGENT_ARGS[@]+"${AGENT_ARGS[@]}"} \
    --append-system-prompt "$ROLE" \
    ${PASSTHRU[@]+"${PASSTHRU[@]}"} \
    "$INIT" 2>&1)"
  echo "$OUT"
  SID="$(echo "$OUT" | grep -oE 'claude (stop|logs) [0-9a-f]{6,}' | grep -oE '[0-9a-f]{6,}' | head -1)"
  [[ -n "$SID" ]] && mkdir -p "$AGENTCORP_DIR/sessions" && printf '%s' "$SID" > "$AGENTCORP_DIR/sessions/$AS.bgid"
else
  claude \
    ${PERM_ARGS[@]+"${PERM_ARGS[@]}"} \
    ${AGENT_ARGS[@]+"${AGENT_ARGS[@]}"} \
    --append-system-prompt "$ROLE" \
    ${PASSTHRU[@]+"${PASSTHRU[@]}"} \
    "$INIT"
fi
