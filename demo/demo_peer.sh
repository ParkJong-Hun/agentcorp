#!/usr/bin/env bash
# 데모용 런처 스텁: supervisor 가 'peer.sh' 대신 이걸 호출하도록 AGENTCORP_PEER_SH 로 지정.
# 실제 claude 세션 대신 demo_agent.py(스크립트 두뇌)를 그 peer 로 띄운다.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# supervisor 가 넘기는 인자(--as/--agent/--task/--no-register/--bg/--perm 등)를 그대로 전달.
exec python3 "$HERE/demo_agent.py" "$@"
