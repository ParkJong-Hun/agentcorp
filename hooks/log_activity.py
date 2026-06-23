#!/usr/bin/env python3
"""
활동 로깅 훅: 세션이 무엇을 하는지를 .bus/sessions/<peer>.log 에 기록한다.
PostToolUse / UserPromptSubmit / SessionStart 등 여러 훅 이벤트에 연결한다.

이 훅은 절대 흐름을 막지 않는다(항상 exit 0). 모니터링 전용.

기록 내용:
  - PostToolUse:      어떤 도구를 어떤 입력으로 썼는지 (특히 Bash 명령 → agentcorp send 등이 보임)
  - UserPromptSubmit: 세션에 들어온 프롬프트(요약)
  - SessionStart:     session_id / transcript_path 를 메타로 저장 → monitor 가 풀 전문 위치를 알려줌

주의: Claude 의 자연어 응답 '전문'은 훅으로 들어오지 않는다. 풀 전문은 메타에 적힌
transcript_path 를 직접 보면 된다(`agentcorp monitor` 가 경로를 안내).
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import agentcorp  # noqa: E402


def short(v, n=160):
    s = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n] + "…"


def main():
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError:
        payload = {}

    me = os.environ.get("AGENTCORP_AS")
    if not me:
        sys.exit(0)

    event = payload.get("hook_event_name") or (sys.argv[1] if len(sys.argv) > 1 else "?")
    sid = payload.get("session_id")
    tpath = payload.get("transcript_path")
    if sid or tpath:
        agentcorp.session_meta(me, session_id=sid, transcript_path=tpath)

    rec = {"event": event}
    if event == "PostToolUse":
        tool = payload.get("tool_name", "?")
        ti = payload.get("tool_input", {})
        if tool == "Bash":
            rec["text"] = f"$ {short(ti.get('command', ''))}"
        else:
            key = ti.get("file_path") or ti.get("path") or ti.get("pattern") or ""
            rec["text"] = f"{tool} {short(key, 80)}".strip()
    elif event == "UserPromptSubmit":
        rec["text"] = f"prompt: {short(payload.get('prompt', ''))}"
    elif event == "SessionStart":
        rec["text"] = f"session start (id={sid})"
    else:
        rec["text"] = event

    try:
        agentcorp.session_log(me, rec)
    except Exception:
        pass  # 로깅 실패가 세션을 막으면 안 됨
    sys.exit(0)


if __name__ == "__main__":
    main()
