#!/usr/bin/env python3
"""
supervisor — 피어를 '알아서' 띄우는 관리자 프로세스.

사용자는 목표만 주고, 실제 피어 기동은 이 프로그램이 담당한다.
피어가 다른 피어를 원하면 `agentcorp spawn` 으로 spawn 이벤트를 보내고,
supervisor 가 그것을 받아 상한을 검사한 뒤 실제로 띄운다.

동작:
  - 'supervisor' peer 로서 spawn 이벤트를 소비한다.
  - 각 요청마다 claim_slot 으로 세션 상한을 원자적으로 검사한다.
      · 자리 있으면: peer.sh 로 피어를 띄운다(기본 bg = 백그라운드 에이전트).
      · 자리 없으면: 요청자에게 spawn_denied 를 돌려준다.
  - 전체 정지(kill --all/sentinel)를 받으면 깨끗이 종료한다.

관찰: `python3 agentcorp.py monitor` / `tail` 로 띄워진 피어들을 본다.

사용:
  python3 supervisor.py            # 포그라운드
  python3 supervisor.py &          # 백그라운드 (mesh.sh 가 이렇게 씀)
"""

import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import agentcorp  # noqa: E402

ME = "supervisor"
PIDFILE = os.path.join(agentcorp.BUS_DIR, "supervisor.pid")
# 런처는 기본 peer.sh. 테스트/데모에서 AGENTCORP_PEER_SH 로 교체 가능.
PEER_SH = os.environ.get("AGENTCORP_PEER_SH") or os.path.join(HERE, "peer.sh")


def launch(req):
    """peer.sh 를 실제로 실행. 슬롯은 이미 supervisor 가 claim 했으므로 --no-register."""
    name = req.get("name")
    args = [PEER_SH, "--as", name, "--no-register"]
    if req.get("agent"):
        args += ["--agent", req["agent"]]
    args += ["--perm", req.get("perm", "accept")]
    if req.get("park"):
        args += ["--park"]
    if req.get("mode", "bg") == "bg":
        args += ["--bg"]
    if req.get("task"):
        args += ["--task", req["task"]]
    env = dict(os.environ)
    env["AGENTCORP_DIR"] = agentcorp.BUS_DIR
    # bg 모드: peer.sh 가 claude --bg 로 즉시 반환. terminal 모드: 새 창에서 실행.
    if req.get("mode", "bg") == "terminal" and sys.platform == "darwin":
        cmd = " ".join(_q(a) for a in args)
        osa = f'tell application "Terminal" to do script "cd {_q(HERE)} && {cmd}"'
        subprocess.Popen(["osascript", "-e", osa])
    else:
        logf = open(os.path.join(agentcorp.SESSIONS_DIR, f"{name}.spawn.out"), "a")
        subprocess.Popen(args, env=env, stdout=logf, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, start_new_session=True)


def _q(s):
    return "'" + str(s).replace("'", "'\\''") + "'"


def handle(req, requester):
    name = req.get("name")
    if not name:
        return
    mode = req.get("mode", "bg")
    ok, n, reason = agentcorp.claim_slot(name, agent=req.get("agent", ""), mode=mode)
    if not ok:
        agentcorp._emit(ME, requester, "spawn_denied", agentcorp.PRIO_NORMAL,
                      {"name": name, "reason": reason})
        agentcorp.audit({"kind": "spawn_denied", "name": name, "by": requester, "reason": reason})
        print(f"[supervisor] DENY '{name}' ({reason})", file=sys.stderr)
        return
    agentcorp.audit({"kind": "spawn", "name": name, "agent": req.get("agent", ""),
                   "mode": mode, "by": requester, "active": n})
    print(f"[supervisor] SPAWN '{name}' agent={req.get('agent') or '-'} mode={mode} ({n} 세션)",
          file=sys.stderr)
    launch(req)
    agentcorp._emit(ME, requester, "spawn_ok", agentcorp.PRIO_NORMAL, {"name": name})


def main():
    agentcorp.ensure_dirs()
    if os.path.exists(PIDFILE):
        try:
            with open(PIDFILE) as f:
                old = int(f.read().strip())
            if agentcorp.pid_alive(old):
                print(f"[supervisor] 이미 실행 중 (pid {old})", file=sys.stderr)
                return
        except (OSError, ValueError):
            pass
    with open(PIDFILE, "w") as f:
        f.write(str(os.getpid()))
    print(f"[supervisor] 시작 (pid {os.getpid()}, bus {agentcorp.BUS_DIR})", file=sys.stderr)
    agentcorp.touch_peer(ME)
    try:
        while True:
            if os.path.exists(agentcorp.SHUTDOWN_FILE):
                print("[supervisor] 전체 정지 감지 — 종료", file=sys.stderr)
                break
            pend = agentcorp.pending_events(ME)
            for e in pend:
                if e.get("type") == "spawn":
                    handle(e.get("data", {}), e.get("from", "operator"))
            if pend:
                agentcorp.ack(ME, [e["_seq"] for e in pend])  # spawn 외 이벤트도 흘려보냄
            agentcorp.touch_peer(ME)
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\n[supervisor] 중단", file=sys.stderr)
    finally:
        try:
            os.remove(PIDFILE)
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    main()
