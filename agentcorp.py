#!/usr/bin/env python3
"""
AgentCorp — 여러 독립 세션(예: 여러 개의 Claude Code 세션)이
파일시스템만으로 서로에게 이벤트를 보내고 반응하게 해주는 아주 작은 이벤트 버스.

서버가 필요 없습니다. 같은 `.bus/` 디렉토리를 공유하는 모든 프로세스가
서로의 peer가 됩니다.

== 모델: 블로킹이 아니라 "협조적 워커 루프" ==
한 에이전트는 일하면서 동시에 watch로 기다릴 수 없습니다. 그래서 보내는 쪽은
비동기로 이벤트를 쌓아두고, 받는 쪽은 작업 단계 사이사이에 버스를 값싸게
확인(check)하며 반응합니다. 인터럽트(우선순위 이벤트)는 먼저 꺼내집니다.

핵심 명령:
  send   --from A --to B --type cmd '...'        # 큐에 쌓기 (비동기)
  send   --from A --to B --type stop --prio interrupt '...'  # 인터럽트로 끼워넣기
  check  --as B                                  # 논블로킹: 대기/인터럽트 개수만, 종료코드로 신호
  next   --as B                                  # 하나만 꺼내 소비 (인터럽트 우선)
  inbox  --as B                                  # 대기 중인 것 전부 꺼내 소비
  watch  --as B [--once]                         # 올 때까지 블로킹 (idle 워커용)
  status --as B --set "빌드 3/5 단계 실행 중"     # 내 현재 상태 게시
  status                                         # 모든 peer 상태 보기
  log / peers

종료코드(check): 0=대기없음, 1=일반 대기, 2=인터럽트 대기  → 워커 루프에서 분기용
"""

import argparse
import json
import os
import sys
import time
import uuid
import signal
import subprocess

BUS_DIR = os.environ.get("AGENTCORP_DIR") or os.path.join(os.getcwd(), ".bus")
EVENTS_DIR = os.path.join(BUS_DIR, "events")
STATE_DIR = os.path.join(BUS_DIR, "state")     # consumed 세트 + 상태 + 활동시각
SEQ_FILE = os.path.join(BUS_DIR, ".seq")
LOCK_FILE = os.path.join(BUS_DIR, ".seq.lock")
SHUTDOWN_FILE = os.path.join(BUS_DIR, "SHUTDOWN")  # 존재하면 전체 정지(하드 킬 스위치)
AUDIT_LOG = os.path.join(BUS_DIR, "audit.log")      # 모든 이벤트의 영구 JSONL 기록
SESSIONS_DIR = os.path.join(BUS_DIR, "sessions")    # 세션별 활동 로그 / 메타 / 슬롯
CONFIG_FILE = os.path.join(BUS_DIR, "config.json")  # max_sessions 등 버스 설정
REGLOCK_FILE = os.path.join(BUS_DIR, ".reg.lock")   # 등록 임계구역 락
PAUSE_FILE = os.path.join(BUS_DIR, "PAUSE")          # 존재하면 메시 일시정지(죽이지 않음)
SUPERVISOR_PIDFILE = os.path.join(BUS_DIR, "supervisor.pid")

PRIO_INTERRUPT = "interrupt"
PRIO_NORMAL = "normal"


def ensure_dirs():
    os.makedirs(EVENTS_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)


def next_seq():
    """원자적으로 증가하는 전역 순번."""
    while True:
        try:
            fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.01)
    try:
        try:
            with open(SEQ_FILE) as f:
                n = int(f.read().strip() or "0")
        except FileNotFoundError:
            n = 0
        n += 1
        with open(SEQ_FILE, "w") as f:
            f.write(str(n))
        return n
    finally:
        os.close(fd)
        os.unlink(LOCK_FILE)


def event_seq(filename):
    try:
        return int(filename.split("-", 1)[0])
    except ValueError:
        return -1


def list_events():
    files = [f for f in os.listdir(EVENTS_DIR) if f.endswith(".json")]
    files.sort(key=event_seq)
    out = []
    for f in files:
        try:
            with open(os.path.join(EVENTS_DIR, f)) as fh:
                ev = json.load(fh)
            ev["_seq"] = event_seq(f)
            out.append(ev)
        except (json.JSONDecodeError, OSError):
            continue
    return out


def delivered_to(ev, me):
    if ev.get("from") == me:
        return False
    to = ev.get("to", "all")
    return to == "all" or to == me


# ---------- consumed 추적 (out-of-order 소비를 위해 high-water + 예외 세트) ----------
# 파일 형식: 첫 줄 'base <N>' (N 이하 전부 소비됨), 이후 각 줄에 N 초과로 소비된 seq.

def consumed_path(me):
    return os.path.join(STATE_DIR, f"{me}.consumed")


def load_consumed(me):
    base, extra = 0, set()
    try:
        with open(consumed_path(me)) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                if line.startswith("base "):
                    base = int(line.split()[1])
                else:
                    extra.add(int(line))
    except (FileNotFoundError, ValueError):
        pass
    return base, extra


def save_consumed(me, base, extra):
    # 연속된 접두 구간을 base로 흡수해 파일이 무한히 커지지 않게 압축
    while (base + 1) in extra:
        base += 1
        extra.discard(base)
    tmp = consumed_path(me) + ".tmp"
    with open(tmp, "w") as f:
        f.write(f"base {base}\n")
        for s in sorted(extra):
            f.write(f"{s}\n")
    os.replace(tmp, consumed_path(me))


def is_consumed(seq, base, extra):
    return seq <= base or seq in extra


def pending_events(me):
    """나에게 배달되어야 하는데 아직 소비 안 한 이벤트들 (인터럽트 우선, 그다음 순번)."""
    base, extra = load_consumed(me)
    pend = [e for e in list_events()
            if delivered_to(e, me) and not is_consumed(e["_seq"], base, extra)]
    pend.sort(key=lambda e: (0 if e.get("prio") == PRIO_INTERRUPT else 1, e["_seq"]))
    return pend


def ack(me, seqs):
    base, extra = load_consumed(me)
    for s in seqs:
        if s > base:
            extra.add(s)
    save_consumed(me, base, extra)


def touch_peer(me):
    with open(os.path.join(STATE_DIR, f"{me}.seen"), "w") as f:
        f.write(str(time.time()))


def audit(record):
    """모든 이벤트/킬/상태 변화를 audit.log(JSONL)에 영구 기록. clear 에도 안 지워짐."""
    ensure_dirs()
    rec = {"ts": round(time.time(), 3), **record}
    with open(AUDIT_LOG, "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def session_log(peer, record):
    """세션별 활동 로그(.bus/sessions/<peer>.log). 훅에서 호출."""
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    rec = {"ts": round(time.time(), 3), **record}
    with open(os.path.join(SESSIONS_DIR, f"{peer}.log"), "a") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def session_meta(peer, **kv):
    """세션 메타(예: transcript 경로, session_id)를 갱신."""
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    path = os.path.join(SESSIONS_DIR, f"{peer}.meta")
    cur = {}
    try:
        with open(path) as f:
            cur = json.load(f)
    except (OSError, json.JSONDecodeError):
        pass
    cur.update({k: v for k, v in kv.items() if v is not None})
    cur["ts"] = round(time.time(), 3)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cur, f, ensure_ascii=False)
    os.replace(tmp, path)


def read_meta(peer):
    try:
        with open(os.path.join(SESSIONS_DIR, f"{peer}.meta")) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


import contextlib  # noqa: E402
import socket  # noqa: E402


@contextlib.contextmanager
def reg_lock():
    ensure_dirs()
    while True:
        try:
            fd = os.open(REGLOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            break
        except FileExistsError:
            time.sleep(0.01)
    try:
        yield
    finally:
        os.close(fd)
        try:
            os.unlink(REGLOCK_FILE)
        except FileNotFoundError:
            pass


def load_config():
    try:
        with open(CONFIG_FILE) as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def max_sessions():
    """세션 상한. 환경변수 AGENTCORP_MAX_SESSIONS 우선, 없으면 config.json. 0/미설정=무제한."""
    env = os.environ.get("AGENTCORP_MAX_SESSIONS")
    if env not in (None, ""):
        try:
            return int(env)
        except ValueError:
            pass
    try:
        return int(load_config().get("max_sessions", 0))
    except (ValueError, TypeError):
        return 0


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # 살아있으나 권한 없음
    except (TypeError, ValueError):
        return False


def slot_path(name):
    return os.path.join(SESSIONS_DIR, f"{name}.slot")


SLOT_TTL = 150  # bg/원격 세션의 활동 무신호 허용 시간(초)


def read_seen(name):
    try:
        with open(os.path.join(STATE_DIR, f"{name}.seen")) as f:
            return float(f.read().strip())
    except (OSError, ValueError):
        return 0


def live_slots():
    """살아있는 세션 슬롯 {name: data}. 죽은 세션 슬롯은 자동 회수한다.

    - pid 가 있고 같은 호스트면 PID 생존으로 판단(인터럽티브/터미널 세션).
    - 그 외(bg 세션 등)는 최근 활동(.seen)과 슬롯 ts 의 TTL 로 판단.
    """
    os.makedirs(SESSIONS_DIR, exist_ok=True)
    host = socket.gethostname()
    out = {}
    for f in os.listdir(SESSIONS_DIR):
        if not f.endswith(".slot"):
            continue
        name = f[:-len(".slot")]
        try:
            with open(os.path.join(SESSIONS_DIR, f)) as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError):
            continue
        if d.get("pid") and d.get("host") == host and d.get("mode") != "bg":
            alive = pid_alive(d["pid"])
        else:
            last = max(read_seen(name), d.get("ts", 0))
            alive = (time.time() - last) < SLOT_TTL
        if alive:
            out[name] = d
        else:
            try:
                os.remove(slot_path(name))  # 죽은 세션 슬롯 회수
            except FileNotFoundError:
                pass
    return out


def known_peers():
    """활동 흔적이 있는 peer 이름 목록."""
    names = set()
    try:
        for f in os.listdir(STATE_DIR):
            if f.endswith(".seen"):
                names.add(f[:-len(".seen")])
    except OSError:
        pass
    return sorted(names)


def shutdown_requested(me):
    """전체 정지 sentinel이 있거나, 나에게 온 'shutdown' 이벤트가 대기 중이면 True."""
    if os.path.exists(SHUTDOWN_FILE):
        return True
    return any(e.get("type") == "shutdown" for e in pending_events(me))


def paused():
    """메시 전체 일시정지 상태인지."""
    return os.path.exists(PAUSE_FILE)


# ---------- 명령들 ----------

def cmd_send(args):
    ensure_dirs()
    if args.data:
        try:
            data = json.loads(args.data)
        except json.JSONDecodeError:
            data = {"text": args.data}
    else:
        data = {}
    prio = PRIO_INTERRUPT if args.prio == PRIO_INTERRUPT else PRIO_NORMAL
    seq = _emit(args.sender, args.to, args.type, prio, data)
    touch_peer(args.sender)
    mark = "!" if prio == PRIO_INTERRUPT else ""
    print(f"sent #{seq}{mark} {args.sender} -> {args.to} [{args.type}]")


def cmd_check(args):
    """논블로킹. 대기 개수만 보고, 종료코드로 신호. (소비하지 않음)"""
    ensure_dirs()
    touch_peer(args.me)
    pend = pending_events(args.me)
    n_int = sum(1 for e in pend if e.get("prio") == PRIO_INTERRUPT)
    n_norm = len(pend) - n_int
    print(f"pending={len(pend)} interrupt={n_int} normal={n_norm}")
    if args.list:
        for e in pend:
            print_event(e)
    if n_int:
        sys.exit(2)
    if n_norm:
        sys.exit(1)
    sys.exit(0)


def cmd_next(args):
    """대기 중인 것 하나만 꺼내 소비. 인터럽트 우선. 없으면 종료코드 1."""
    ensure_dirs()
    touch_peer(args.me)
    pend = pending_events(args.me)
    if not pend:
        print("(none)", file=sys.stderr)
        sys.exit(1)
    e = pend[0]
    print_event(e)
    if not args.peek:
        ack(args.me, [e["_seq"]])


def cmd_inbox(args):
    """대기 중인 것 전부 꺼내 소비 (인터럽트 먼저 출력됨)."""
    ensure_dirs()
    touch_peer(args.me)
    pend = pending_events(args.me)
    for e in pend:
        print_event(e)
    if not pend:
        print(f"(inbox empty for '{args.me}')", file=sys.stderr)
    elif not args.peek:
        ack(args.me, [e["_seq"] for e in pend])


def cmd_watch(args):
    """이벤트가 올 때까지 블로킹 (할 일 없는 idle 워커용). --once면 1건만."""
    ensure_dirs()
    touch_peer(args.me)
    print(f"[watch] '{args.me}' 대기 중... (Ctrl-C 종료)", file=sys.stderr)
    deadline = time.time() + args.timeout if args.timeout else None
    while True:
        pend = pending_events(args.me)
        if pend:
            if args.once:
                e = pend[0]
                print_event(e)
                ack(args.me, [e["_seq"]])
            else:
                for e in pend:
                    print_event(e)
                ack(args.me, [e["_seq"] for e in pend])
            return
        if deadline and time.time() > deadline:
            print("[watch] timeout", file=sys.stderr)
            sys.exit(2)
        touch_peer(args.me)
        time.sleep(args.interval)


def cmd_status(args):
    ensure_dirs()
    if args.set is not None:
        if not args.me:
            print("status --set 에는 --as <name> 가 필요합니다", file=sys.stderr)
            sys.exit(1)
        touch_peer(args.me)
        path = os.path.join(STATE_DIR, f"{args.me}.status")
        with open(path, "w") as f:
            json.dump({"ts": round(time.time(), 3), "text": args.set}, f, ensure_ascii=False)
        audit({"kind": "status", "peer": args.me, "text": args.set})
        print(f"[{args.me}] {args.set}")
        return
    # 읽기: 모든 peer 상태
    now = time.time()
    rows = []
    for f in os.listdir(STATE_DIR):
        if f.endswith(".status"):
            name = f[:-len(".status")]
            try:
                with open(os.path.join(STATE_DIR, f)) as fh:
                    st = json.load(fh)
                rows.append((name, int(now - st.get("ts", now)), st.get("text", "")))
            except (OSError, json.JSONDecodeError):
                pass
    if not rows:
        print("(no status yet)")
    for name, ago, text in sorted(rows, key=lambda r: r[1]):
        print(f"{name:14s} ({ago}s ago)  {text}")


def cmd_peers(args):
    ensure_dirs()
    now = time.time()
    seen = {}
    for f in os.listdir(STATE_DIR):
        if f.endswith(".seen"):
            name = f[:-len(".seen")]
            try:
                with open(os.path.join(STATE_DIR, f)) as fh:
                    seen[name] = float(fh.read().strip())
            except (ValueError, OSError):
                pass
    if not seen:
        print("(no peers yet)")
        return
    for name, ts in sorted(seen.items(), key=lambda x: -x[1]):
        print(f"{name:14s} last active {int(now - ts)}s ago")


def claim_slot(name, pid=None, agent="", mode="session", limit=None):
    """원자적으로 상한을 검사하고 슬롯을 만든다. 반환 (ok, count, reason).

    이미 같은 이름이면 자리를 더 먹지 않고 갱신만 한다(ok). supervisor 와 peer.sh 가 공유.
    """
    ensure_dirs()
    if limit is None:
        limit = max_sessions()
    with reg_lock():
        live = live_slots()
        if name not in live and limit and len(live) >= limit:
            return False, len(live), f"세션 상한 {limit} 도달 (현재: {', '.join(sorted(live)) or '없음'})"
        data = {"host": socket.gethostname(), "ts": round(time.time(), 3),
                "agent": agent or "", "mode": mode}
        if pid:
            data["pid"] = pid
        tmp = slot_path(name) + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, slot_path(name))
        touch_peer(name)
        return True, len(set(live) | {name}), None


def cmd_register(args):
    """세션 슬롯 등록. 상한을 넘으면 거부(exit 3). 이미 있으면 갱신."""
    limit = args.max if args.max is not None else max_sessions()
    ok, n, reason = claim_slot(args.me, pid=args.pid, agent=args.agent, limit=limit)
    if not ok:
        print(f"[register] 거부: {reason}", file=sys.stderr)
        sys.exit(3)
    audit({"kind": "register", "peer": args.me, "agent": args.agent or "",
           "active": n, "limit": limit})
    print(f"[register] '{args.me}' 등록됨 ({n}/{limit or '∞'} 세션)")


def cmd_spawn(args):
    """새 피어를 띄워달라고 supervisor 에게 요청(spawn 이벤트). 사용자/피어 모두 호출 가능."""
    ensure_dirs()
    data = {"name": args.name, "agent": args.agent or "", "perm": args.perm,
            "park": bool(args.park), "mode": args.mode, "task": args.task or ""}
    prio = PRIO_INTERRUPT if args.now else PRIO_NORMAL
    seq = _emit(args.by, "supervisor", "spawn", prio, data)
    touch_peer(args.by)
    print(f"spawn 요청 #{seq}: '{args.name}' (agent={args.agent or '-'}, by {args.by}) → supervisor")


def cmd_unregister(args):
    with reg_lock():
        try:
            os.remove(slot_path(args.me))
            ok = True
        except FileNotFoundError:
            ok = False
    audit({"kind": "unregister", "peer": args.me})
    print(f"[unregister] '{args.me}' {'해제됨' if ok else '슬롯 없음'}")


def cmd_config(args):
    ensure_dirs()
    cfg = load_config()
    changed = False
    if args.max is not None:
        cfg["max_sessions"] = args.max
        changed = True
    if changed:
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CONFIG_FILE)
    eff = max_sessions()
    live = live_slots()
    print(f"max_sessions = {cfg.get('max_sessions', 0) or 0} "
          f"(유효값 {eff or '∞'}; 현재 활성 {len(live)})")
    if live:
        for name, d in sorted(live.items()):
            print(f"  - {name}  pid={d.get('pid')} agent={d.get('agent','')}")


def cmd_kill(args):
    """킬 스위치. 특정 peer에 shutdown 이벤트를, 또는 전체 정지 sentinel을."""
    ensure_dirs()
    if args.clear:
        had = False
        try:
            os.remove(SHUTDOWN_FILE)
            had = True
        except FileNotFoundError:
            pass
        # 잔여 shutdown 이벤트도 제거해야 재가동 시 즉시 멈추지 않는다
        removed = 0
        for f in os.listdir(EVENTS_DIR):
            if not f.endswith(".json"):
                continue
            path = os.path.join(EVENTS_DIR, f)
            try:
                with open(path) as fh:
                    if json.load(fh).get("type") == "shutdown":
                        os.remove(path)
                        removed += 1
            except (OSError, json.JSONDecodeError):
                continue
        try:
            os.remove(PAUSE_FILE)  # 일시정지 상태도 함께 해제
        except FileNotFoundError:
            pass
        audit({"kind": "kill", "action": "clear", "by": args.by})
        print(f"[kill] 재가동: sentinel {'제거' if had else '없음'}, shutdown 이벤트 {removed}건 제거")
        return
    if args.all:
        with open(SHUTDOWN_FILE, "w") as f:
            f.write(str(time.time()))
        # 더불어 모두에게 shutdown 이벤트도 보냄 (지금 일하는 중이면 다음 체크에서 봄)
        _emit(args.by, "all", "shutdown", PRIO_INTERRUPT, {"reason": args.reason or "stop"})
        print("[kill] 전체 정지 요청 (sentinel + shutdown 이벤트)")
        return
    if not args.to:
        print("kill: --to <name> / --all / --clear 중 하나가 필요합니다", file=sys.stderr)
        sys.exit(1)
    _emit(args.by, args.to, "shutdown", PRIO_INTERRUPT, {"reason": args.reason or "stop"})
    print(f"[kill] '{args.to}' 에게 shutdown 전송")


def _emit(sender, to, etype, prio, data):
    """내부 공용 이벤트 발행기."""
    seq = next_seq()
    ev = {"id": uuid.uuid4().hex[:8], "ts": round(time.time(), 3),
          "from": sender, "to": to, "type": etype, "prio": prio, "data": data}
    fname = f"{seq:020d}-{ev['id']}.json"
    tmp = os.path.join(EVENTS_DIR, f".{fname}.tmp")
    with open(tmp, "w") as f:
        json.dump(ev, f, ensure_ascii=False)
    os.replace(tmp, os.path.join(EVENTS_DIR, fname))
    audit({"kind": "event", "seq": seq, "from": sender, "to": to,
           "type": etype, "prio": prio, "data": data})
    return seq


def cmd_tell(args):
    """특정 peer(또는 all)에게 인터럽트로 지시를 끼워넣는다 — '중간 개입' 편의 명령."""
    ensure_dirs()
    data = {"text": args.message}
    prio = PRIO_NORMAL if args.soft else PRIO_INTERRUPT
    seq = _emit(args.by, args.to, args.type, prio, data)
    touch_peer(args.by)
    mark = "" if args.soft else "!(인터럽트)"
    print(f"tell #{seq}{mark} {args.by} -> {args.to} [{args.type}]: {args.message}")


def cmd_pause(args):
    """메시 전체를 일시정지(죽이지 않음). 진행 중 작업은 다음 체크포인트에서 멈춰 대기."""
    ensure_dirs()
    with open(PAUSE_FILE, "w") as f:
        f.write(json.dumps({"ts": round(time.time(), 3), "reason": args.reason or ""},
                           ensure_ascii=False))
    audit({"kind": "pause", "by": args.by, "reason": args.reason or ""})
    print("[pause] 메시 일시정지. 모든 peer 가 다음 체크포인트에서 대기합니다. "
          "(해제: agentcorp resume)")


def cmd_resume(args):
    ensure_dirs()
    try:
        os.remove(PAUSE_FILE)
        print("[resume] 일시정지 해제. 대기 중이던 지시가 각 peer 에 전달됩니다.")
    except FileNotFoundError:
        print("[resume] 일시정지 상태가 아니었습니다.")
    audit({"kind": "resume", "by": args.by})


def _bg_session_ids():
    """띄워진 bg 세션 id 들을 수집한다(.bgid 파일 + spawn.out 의 'claude stop <id>' 파싱)."""
    ids = {}
    if not os.path.isdir(SESSIONS_DIR):
        return ids
    import re
    for f in os.listdir(SESSIONS_DIR):
        path = os.path.join(SESSIONS_DIR, f)
        if f.endswith(".bgid"):
            try:
                with open(path) as fh:
                    ids[fh.read().strip()] = f[:-len(".bgid")]
            except OSError:
                pass
        elif f.endswith(".spawn.out"):
            try:
                with open(path) as fh:
                    for m in re.finditer(r"claude (?:stop|logs) ([0-9a-f]{6,})", fh.read()):
                        ids.setdefault(m.group(1), f[:-len(".spawn.out")])
            except OSError:
                pass
    return ids


def cmd_stop(args):
    """패닉 정지: 협조적 종료 신호 + 실제 프로세스 하드 종료(supervisor/bg 세션/슬롯 PID)."""
    ensure_dirs()
    # 1) 협조적 신호(아직 살아 체크 가능한 것들이 깔끔히 빠지도록)
    with open(SHUTDOWN_FILE, "w") as f:
        f.write(str(time.time()))
    _emit(args.by, "all", "shutdown", PRIO_INTERRUPT, {"reason": args.reason or "panic stop"})
    audit({"kind": "stop", "by": args.by, "reason": args.reason or ""})
    print("[stop] 전체 정지 신호 전송.")

    if args.soft:
        print("[stop] --soft: 프로세스는 직접 종료하지 않음(협조적 종료만).")
        return

    # 2) supervisor 종료
    try:
        with open(SUPERVISOR_PIDFILE) as f:
            spid = int(f.read().strip())
        os.kill(spid, signal.SIGTERM)
        print(f"[stop] supervisor(pid {spid}) 종료 신호.")
    except (OSError, ValueError):
        pass

    # 3) bg 세션 종료 (claude stop <id>)
    ids = _bg_session_ids()
    for sid, name in ids.items():
        try:
            subprocess.run(["claude", "stop", sid], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=20)
            print(f"[stop] bg 세션 {name}({sid}) stop.")
        except (OSError, subprocess.SubprocessError):
            pass

    # 4) 인터랙티브 세션 슬롯 PID 종료(최후의 수단)
    host = socket.gethostname()
    for name, d in live_slots().items():
        pid = d.get("pid")
        if pid and d.get("host") == host:
            try:
                os.kill(pid, signal.SIGTERM)
                print(f"[stop] 세션 {name}(pid {pid}) 종료 신호.")
            except OSError:
                pass

    # 5) 슬롯 정리
    if os.path.isdir(SESSIONS_DIR):
        for f in os.listdir(SESSIONS_DIR):
            if f.endswith(".slot"):
                try:
                    os.remove(os.path.join(SESSIONS_DIR, f))
                except FileNotFoundError:
                    pass
    print("[stop] 완료. 재가동하려면 `agentcorp kill --clear`.")


def _read_tail(path, n):
    try:
        with open(path) as f:
            return f.readlines()[-n:]
    except OSError:
        return []


def _fmt_audit(line):
    try:
        r = json.loads(line)
    except json.JSONDecodeError:
        return line.rstrip()
    t = time.strftime("%H:%M:%S", time.localtime(r.get("ts", 0)))
    kind = r.get("kind")
    if kind == "event":
        mark = "!" if r.get("prio") == PRIO_INTERRUPT else " "
        data = json.dumps(r.get("data", {}), ensure_ascii=False)
        return f"{t} {mark}[{r.get('type')}] {r.get('from')} -> {r.get('to')}  {data}"
    if kind == "status":
        return f"{t}  ~ {r.get('peer')}: {r.get('text')}"
    if kind == "kill":
        return f"{t}  ✗ kill/{r.get('action','')} by {r.get('by')}"
    return f"{t}  {line.rstrip()}"


def cmd_monitor(args):
    """모든 세션의 상태/대기/최근 이벤트를 실시간 대시보드로."""
    ensure_dirs()
    try:
        while True:
            now = time.time()
            peers = known_peers()
            lines = []
            live = live_slots()
            lim = max_sessions()
            lines.append(f"=== AgentCorp monitor === {time.strftime('%H:%M:%S')}   "
                         f"sessions {len(live)}/{lim or '∞'}   bus={BUS_DIR}")
            if os.path.exists(SHUTDOWN_FILE):
                lines.append("  ⚠ 전체 정지 sentinel ON (kill --clear 로 재가동)")
            lines.append("")
            lines.append(f"{'PEER':12} {'STATE':8} {'PEND':>4} {'AGE':>5}  STATUS")
            for p in peers:
                try:
                    with open(os.path.join(STATE_DIR, f"{p}.seen")) as f:
                        age = int(now - float(f.read().strip()))
                except (OSError, ValueError):
                    age = -1
                st = ""
                stf = os.path.join(STATE_DIR, f"{p}.status")
                if os.path.exists(stf):
                    try:
                        with open(stf) as f:
                            st = json.load(f).get("text", "")
                    except (OSError, json.JSONDecodeError):
                        pass
                pend = pending_events(p)
                n_int = sum(1 for e in pend if e.get("prio") == PRIO_INTERRUPT)
                pendstr = f"{len(pend)}" + ("!" if n_int else "")
                state = "online" if 0 <= age <= 90 else "idle"
                lines.append(f"{p:12} {state:8} {pendstr:>4} {age:>4}s  {st[:48]}")
            if not peers:
                lines.append("(아직 활동한 peer 없음)")
            lines.append("")
            lines.append(f"--- 최근 이벤트 (audit.log, 마지막 {args.events}건) ---")
            for ln in _read_tail(AUDIT_LOG, args.events):
                lines.append("  " + _fmt_audit(ln))
            out = "\n".join(lines)
            if not args.once:
                sys.stdout.write("\033[2J\033[H")  # 화면 클리어
            print(out)
            if args.once:
                return
            print(f"\n(갱신 {args.interval}s · Ctrl-C 종료)")
            time.sleep(args.interval)
    except KeyboardInterrupt:
        return


def cmd_tail(args):
    """audit.log 또는 특정 peer 세션 로그를 출력/팔로우."""
    ensure_dirs()
    if args.audit:
        path, fmt = AUDIT_LOG, _fmt_audit
    elif args.me:
        path, fmt = os.path.join(SESSIONS_DIR, f"{args.me}.log"), (lambda l: l.rstrip())
    else:
        print("tail: --audit 또는 --as <peer> 필요", file=sys.stderr)
        sys.exit(1)
    for ln in _read_tail(path, args.n):
        print(fmt(ln))
    if not args.follow:
        return
    pos = os.path.getsize(path) if os.path.exists(path) else 0
    try:
        while True:
            time.sleep(0.3)
            if not os.path.exists(path):
                continue
            size = os.path.getsize(path)
            if size > pos:
                with open(path) as f:
                    f.seek(pos)
                    for ln in f:
                        print(fmt(ln))
                pos = size
    except KeyboardInterrupt:
        return


def cmd_log(args):
    ensure_dirs()
    for e in list_events():
        print_event(e)


def print_event(e):
    data = json.dumps(e.get("data", {}), ensure_ascii=False)
    mark = "!" if e.get("prio") == PRIO_INTERRUPT else " "
    print(f"#{e['_seq']:<4}{mark}[{e['type']}] {e['from']} -> {e['to']}  {data}")


def build_parser():
    p = argparse.ArgumentParser(prog="agentcorp", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("send", help="이벤트 보내기")
    s.add_argument("--from", dest="sender", required=True)
    s.add_argument("--to", default="all", help="대상 peer 또는 'all' (기본 all)")
    s.add_argument("--type", required=True)
    s.add_argument("--prio", choices=[PRIO_NORMAL, PRIO_INTERRUPT], default=PRIO_NORMAL,
                   help="interrupt면 받는 쪽에서 먼저 꺼내짐")
    s.add_argument("data", nargs="?", default="", help="JSON 또는 텍스트")
    s.set_defaults(func=cmd_send)

    c = sub.add_parser("check", help="논블로킹: 대기 개수만, 종료코드(0/1/2)로 신호")
    c.add_argument("--as", dest="me", required=True)
    c.add_argument("--list", action="store_true", help="대기 목록도 출력")
    c.set_defaults(func=cmd_check)

    n = sub.add_parser("next", help="하나만 꺼내 소비 (인터럽트 우선)")
    n.add_argument("--as", dest="me", required=True)
    n.add_argument("--peek", action="store_true", help="소비 표시 안 함")
    n.set_defaults(func=cmd_next)

    i = sub.add_parser("inbox", help="대기 중인 것 전부 꺼내 소비")
    i.add_argument("--as", dest="me", required=True)
    i.add_argument("--peek", action="store_true")
    i.set_defaults(func=cmd_inbox)

    w = sub.add_parser("watch", help="올 때까지 블로킹 (idle 워커용)")
    w.add_argument("--as", dest="me", required=True)
    w.add_argument("--once", action="store_true")
    w.add_argument("--interval", type=float, default=0.5)
    w.add_argument("--timeout", type=float, default=0)
    w.set_defaults(func=cmd_watch)

    st = sub.add_parser("status", help="내 상태 게시 / 모두의 상태 보기")
    st.add_argument("--as", dest="me", default=None)
    st.add_argument("--set", default=None, help="설정할 상태 문구")
    st.set_defaults(func=cmd_status)

    rg = sub.add_parser("register", help="세션 슬롯 등록(상한 검사). peer.sh 가 자동 호출")
    rg.add_argument("--as", dest="me", required=True)
    rg.add_argument("--pid", type=int, default=os.getppid(), help="세션 프로세스 PID")
    rg.add_argument("--agent", default="")
    rg.add_argument("--max", type=int, default=None, help="이번 등록에만 적용할 상한(보통 config 사용)")
    rg.set_defaults(func=cmd_register)

    ur = sub.add_parser("unregister", help="세션 슬롯 해제")
    ur.add_argument("--as", dest="me", required=True)
    ur.set_defaults(func=cmd_unregister)

    sp = sub.add_parser("spawn", help="새 피어를 띄워달라고 supervisor 에 요청")
    sp.add_argument("--name", required=True, help="새 피어 이름")
    sp.add_argument("--agent", default="", help=".claude/agents/<name> 페르소나")
    sp.add_argument("--perm", default="accept", help="권한 모드(ask/accept/allow/bypass/dangerous)")
    sp.add_argument("--park", action="store_true", help="상시 가동(watch-park)")
    sp.add_argument("--mode", default="bg", choices=["bg", "terminal"], help="bg=백그라운드 / terminal=새 창")
    sp.add_argument("--task", default="", help="새 피어에게 줄 초기 지시")
    sp.add_argument("--by", default="operator", help="요청자(기록용)")
    sp.add_argument("--now", action="store_true", help="인터럽트 우선순위로 요청")
    sp.set_defaults(func=cmd_spawn)

    cf = sub.add_parser("config", help="버스 설정(예: 세션 상한) 보기/변경")
    cf.add_argument("--max", type=int, default=None, help="max_sessions 설정 (0=무제한)")
    cf.set_defaults(func=cmd_config)

    k = sub.add_parser("kill", help="킬 스위치(협조적): 정지 신호 보내기")
    k.add_argument("--by", default="operator", help="누가 보내는지(기록용)")
    k.add_argument("--to", help="이 peer에게 shutdown 이벤트")
    k.add_argument("--all", action="store_true", help="전체 정지 sentinel + 모두에게 shutdown")
    k.add_argument("--clear", action="store_true", help="전체 정지 sentinel 제거(재가동)")
    k.add_argument("--reason", help="정지 사유")
    k.set_defaults(func=cmd_kill)

    sp2 = sub.add_parser("stop", help="패닉 정지: 신호 + 실제 프로세스 하드 종료")
    sp2.add_argument("--by", default="operator")
    sp2.add_argument("--reason", help="정지 사유")
    sp2.add_argument("--soft", action="store_true", help="프로세스는 죽이지 않고 협조적 종료만")
    sp2.set_defaults(func=cmd_stop)

    pa = sub.add_parser("pause", help="메시 일시정지(죽이지 않음)")
    pa.add_argument("--by", default="operator")
    pa.add_argument("--reason", help="사유")
    pa.set_defaults(func=cmd_pause)

    rs = sub.add_parser("resume", help="일시정지 해제")
    rs.add_argument("--by", default="operator")
    rs.set_defaults(func=cmd_resume)

    tl = sub.add_parser("tell", help="특정 peer에 인터럽트로 지시 끼워넣기(중간 개입)")
    tl.add_argument("--to", required=True, help="대상 peer 또는 all")
    tl.add_argument("message", help="전달할 지시")
    tl.add_argument("--type", default="cmd", help="이벤트 종류(기본 cmd)")
    tl.add_argument("--by", default="operator")
    tl.add_argument("--soft", action="store_true", help="인터럽트 아닌 일반 우선순위로")
    tl.set_defaults(func=cmd_tell)

    m = sub.add_parser("monitor", help="모든 세션 실시간 대시보드")
    m.add_argument("--interval", type=float, default=2.0, help="갱신 주기(초)")
    m.add_argument("--events", type=int, default=12, help="표시할 최근 이벤트 수")
    m.add_argument("--once", action="store_true", help="한 번만 출력")
    m.set_defaults(func=cmd_monitor)

    t = sub.add_parser("tail", help="감사 로그/세션 로그 출력·팔로우")
    t.add_argument("--audit", action="store_true", help="전체 감사 로그")
    t.add_argument("--as", dest="me", help="특정 peer 세션 활동 로그")
    t.add_argument("-n", type=int, default=20, help="끝에서 N줄")
    t.add_argument("-f", "--follow", action="store_true", help="새 줄을 계속 팔로우")
    t.set_defaults(func=cmd_tail)

    sub.add_parser("peers", help="최근 활동 peer").set_defaults(func=cmd_peers)
    sub.add_parser("log", help="전체 히스토리").set_defaults(func=cmd_log)
    return p


def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except KeyboardInterrupt:
        print("\n[bye]", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
