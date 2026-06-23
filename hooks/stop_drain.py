#!/usr/bin/env python3
"""
Stop 훅: Claude 세션이 한 턴을 끝내고 idle로 빠지려는 순간 발화한다.

세 가지 모드를 한 곳에서 처리한다.

1) shutdown 요청이 있으면        → 멈추게 둔다(exit 0). 킬 스위치.
2) 버스에 이벤트가 쌓여 있으면    → 소비 후 block + reason 으로 Claude에게 먹임(자동 반응).
3) 비어 있고 PARK 모드이면        → 버스에 'park'해서 이벤트가 올 때까지 기다린다.
                                    이벤트가 오면 (2)처럼 먹이고, 타임아웃이면
                                    가볍게 re-arm 해서 세션을 계속 살려둔다.

환경변수:
  AGENTCORP_AS            이 세션의 peer 이름 (필수, 없으면 훅이 끼어들지 않음)
  AGENTCORP_PARK          "1" 이면 watch-park 모드(상시 가동). 미설정이면 드레인만 하고 멈춤 허용.
  AGENTCORP_PARK_TIMEOUT  park 1회 대기 시간(초, 기본 60). settings.json 의 Stop 훅 timeout 보다 작아야 함.
  AGENTCORP_PARK_INTERVAL park 폴링 주기(초, 기본 0.5)

킬 스위치: 어느 터미널에서든
  python3 agentcorp.py kill --to <peer>   # 그 peer만
  python3 agentcorp.py kill --all         # 전부(sentinel)
  python3 agentcorp.py kill --clear       # 재가동
"""

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agentcorp  # noqa: E402


def emit_block(reason):
    print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    sys.exit(0)


def format_events(pend):
    lines = []
    for e in pend:
        mark = "[!인터럽트] " if e.get("prio") == agentcorp.PRIO_INTERRUPT else ""
        data = json.dumps(e.get("data", {}), ensure_ascii=False)
        lines.append(f"- {mark}from {e['from']} / type={e['type']} / {data}")
    return "\n".join(lines)


def deliver(me, pend):
    agentcorp.ack(me, [e["_seq"] for e in pend])
    reason = (
        f"[agentcorp] 너('{me}') 앞으로 이벤트가 도착했다. 멈추지 말고 처리해라. "
        f"인터럽트 표시가 있으면 그것부터.\n"
        + format_events(pend)
        + f"\n\n처리 결과는 `python3 agentcorp.py send --from {me} --to <상대> --type done '...'` 로 알려라."
    )
    emit_block(reason)


def main():
    try:
        sys.stdin.read()
    except Exception:
        pass

    me = os.environ.get("AGENTCORP_AS")
    if not me:
        sys.exit(0)

    agentcorp.ensure_dirs()

    # 1) 킬 스위치 우선
    if agentcorp.shutdown_requested(me):
        agentcorp.ack(me, [e["_seq"] for e in agentcorp.pending_events(me)])
        print(f"[agentcorp] '{me}' shutdown 수신 — 종료합니다.", file=sys.stderr)
        sys.exit(0)

    # 2) 일시정지(pause): 죽이지 않고 멈춤. 이벤트는 소비하지 않고 대기열에 남겨둔다.
    if agentcorp.paused():
        agentcorp.touch_peer(me)
        emit_block("[agentcorp] 일시정지(pause) 상태다. 새 작업을 시작하지 말고 대기하라. "
                   "'대기'라고만 짧게 답하라. resume 되면 쌓인 지시가 전달된다.")

    # 3) 쌓인 이벤트
    pend = agentcorp.pending_events(me)
    if pend:
        deliver(me, pend)

    # 4) 비었음: PARK 모드면 버스에 park
    if os.environ.get("AGENTCORP_PARK") != "1":
        sys.exit(0)  # 드레인 전용: 그냥 멈춤 허용

    timeout = float(os.environ.get("AGENTCORP_PARK_TIMEOUT", "60"))
    interval = float(os.environ.get("AGENTCORP_PARK_INTERVAL", "0.5"))
    agentcorp.touch_peer(me)
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(interval)
        if agentcorp.shutdown_requested(me):
            agentcorp.ack(me, [e["_seq"] for e in agentcorp.pending_events(me)])
            print(f"[agentcorp] '{me}' shutdown 수신 — 종료합니다.", file=sys.stderr)
            sys.exit(0)
        if agentcorp.paused():
            emit_block("[agentcorp] 일시정지(pause) 상태다. 대기하라.")
        pend = agentcorp.pending_events(me)
        if pend:
            deliver(me, pend)
        agentcorp.touch_peer(me)

    # 타임아웃: 이벤트 없음 → 가볍게 re-arm 해서 계속 대기 상태 유지
    emit_block(
        f"[agentcorp] standby: {int(timeout)}초간 새 이벤트 없음. 아직 근무 중이다. "
        f"할 일이 없으면 '대기'라고만 짧게 답하고 멈추지 마라. "
        f"종료는 누군가 `python3 agentcorp.py kill` 을 보낼 때만 일어난다."
    )


if __name__ == "__main__":
    main()
