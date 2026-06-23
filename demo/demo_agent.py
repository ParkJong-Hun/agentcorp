#!/usr/bin/env python3
"""
demo_agent — 데모용 '에이전트 두뇌' 스텁. 실제 Claude 세션 대신 이 스크립트가
peer 처럼 행동한다. agentcorp/supervisor 등 시스템 본체는 진짜로 동작하고,
LLM 추론만 결정적 규칙으로 대체한 것이다.

역할:
  coordinator  목표를 받아 builder/reviewer 를 적절한 타이밍에 spawn 하고 지휘.
               (상한 초과 spawn 도 한번 시도해 거부를 보여줌) 끝나면 mesh 정리.
  builder      cmd 를 받아 '구현'(잠깐 대기) 후 done 을 보냄.
  reviewer     review 를 받아 '검토' 후 approve 를 보냄.
"""
import argparse
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agentcorp  # noqa: E402

DEADLINE = time.time() + 90  # 안전 상한: 무슨 일이 있어도 90초 후 종료


def spawn(me, name, agent, task=""):
    agentcorp._emit(me, "supervisor", "spawn", agentcorp.PRIO_NORMAL,
                  {"name": name, "agent": agent, "perm": "accept",
                   "park": False, "mode": "bg", "task": task})
    agentcorp.session_log(me, {"event": "spawn", "text": f"spawn {name}({agent})"})


def send(me, to, etype, data, prio=agentcorp.PRIO_NORMAL):
    agentcorp._emit(me, to, etype, prio, data)
    agentcorp.session_log(me, {"event": "send", "text": f"-> {to} [{etype}] {data}"})


def setstatus(me, text):
    path = os.path.join(agentcorp.STATE_DIR, f"{me}.status")
    os.makedirs(agentcorp.STATE_DIR, exist_ok=True)
    import json
    with open(path, "w") as f:
        json.dump({"ts": round(time.time(), 3), "text": text}, f, ensure_ascii=False)
    agentcorp.audit({"kind": "status", "peer": me, "text": text})


def run(me, agent, task):
    agentcorp.ensure_dirs()
    agentcorp.touch_peer(me)
    agentcorp.session_log(me, {"event": "start", "text": f"{agent} online (task={task})"})
    setstatus(me, "online")
    send(me, "all", "hello", {"agent": agent})

    st = {"phase": "init", "done": False}

    while time.time() < DEADLINE and not st["done"]:
        agentcorp.touch_peer(me)
        if agentcorp.shutdown_requested(me):
            agentcorp.session_log(me, {"event": "shutdown", "text": "shutdown 수신"})
            break
        pend = agentcorp.pending_events(me)
        if pend:
            agentcorp.ack(me, [e["_seq"] for e in pend])
        for e in pend:
            handle(me, agent, st, e)
        proactive(me, agent, st, task)
        time.sleep(0.3)

    setstatus(me, "offline")
    agentcorp.session_log(me, {"event": "exit", "text": "퇴근"})
    # 슬롯 즉시 반납(자리 비우기)
    try:
        os.remove(agentcorp.slot_path(me))
    except FileNotFoundError:
        pass


def proactive(me, agent, st, task):
    if agent == "coordinator" and st["phase"] == "init":
        st["phase"] = "spawned"
        spawn(me, "builder", "builder", task)
        spawn(me, "reviewer", "reviewer")
        # 상한을 넘는 4번째 — 거부되는 걸 보여줌
        spawn(me, "extra", "builder")
        time.sleep(0.6)  # 워커가 올라올 짬
        send(me, "builder", "cmd", {"do": task or "구현"})
        st["phase"] = "await_build"


def handle(me, agent, st, e):
    et, frm, data = e.get("type"), e.get("from"), e.get("data", {})
    if agent == "coordinator":
        if et == "spawn_denied":
            agentcorp.session_log(me, {"event": "note", "text": f"DENIED: {data.get('name')} ({data.get('reason')})"})
        elif et == "done" and frm == "builder":
            setstatus(me, "빌드 완료 → 리뷰 요청")
            send(me, "reviewer", "cmd", {"review": "builder 결과"})
            st["phase"] = "await_review"
        elif et == "approve" and frm == "reviewer":
            setstatus(me, "리뷰 통과 → 완료 보고")
            send(me, "operator", "done", {"goal": "완료", "ok": True})
            agentcorp.session_log(me, {"event": "goal_done", "text": "목표 달성 — mesh 정리"})
            # 워커 정리 + 전체 종료
            for w in ("builder", "reviewer"):
                agentcorp._emit(me, w, "shutdown", agentcorp.PRIO_INTERRUPT, {"reason": "done"})
            st["done"] = True

    elif agent == "builder":
        if et == "cmd":
            setstatus(me, "구현 중...")
            time.sleep(1.5)  # 작업 시뮬레이션
            send(me, "coordinator", "done", {"task": data, "ok": True})
            setstatus(me, "대기")

    elif agent == "reviewer":
        if et == "cmd":
            setstatus(me, "검토 중...")
            time.sleep(1.0)
            send(me, "coordinator", "approve", {"ok": True})
            setstatus(me, "대기")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--as", dest="me", required=True)
    ap.add_argument("--agent", default="")
    ap.add_argument("--task", default="")
    # peer.sh 와 같은 인자들을 무시용으로 받아둠
    for ig in ("--no-register", "--bg", "--park"):
        ap.add_argument(ig, action="store_true")
    ap.add_argument("--perm", default="")
    args, _ = ap.parse_known_args()
    run(args.me, args.agent or "worker", args.task)


if __name__ == "__main__":
    main()
