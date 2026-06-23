# AgentCorp — 다중 에이전트 협업 메시

> **목표 한 줄만 주면, 여러 Claude 에이전트가 서로를 띄우며 협업해 끝냅니다.**

## ⚡ 빠른 시작 (30초)

```bash
# 0) 최초 1회 — 훅/권한 설정 복사
cp .claude/settings.json.example .claude/settings.json

# 1) 목표를 던진다  ──  나머지는 알아서
./mesh.sh "scratch_demo/add.py 에 두 수를 더하는 함수를 만들고 리뷰까지 받아줘"

# 2) 무슨 일이 벌어지는지 본다
python3 agentcorp.py monitor

# 3) 다 끝나면 끈다
python3 agentcorp.py stop
```

그러면 이렇게 흘러갑니다 — 사람은 1번만 칩니다:

```
당신 ─목표→ coordinator 가 뜸 ─→ builder 를 띄워 코드 작성
                              └→ reviewer 를 띄워 검토
              리뷰 통과 → "완료" 보고 → 자동 정리
```

**실행 중 끼어들고 싶으면:**

```bash
python3 agentcorp.py tell --to coordinator "리뷰는 건너뛰고 배포부터"   # 방향 바꾸기
python3 agentcorp.py pause      # 잠깐 멈춤        python3 agentcorp.py resume   # 재개
python3 agentcorp.py stop       # 지금 당장 전부 종료
```

> 더 깊은 개념(이벤트 버스/인터럽트/상한/훅)은 아래에서 설명합니다. 위 5줄만 알면 일단 됩니다.

---

## 더 알아보기

AgentCorp 는 여러 개의 독립된 세션(여러 Claude Code 창/백그라운드 에이전트)이
**서버 없이 파일시스템(`.bus/`)만으로** 서로 이벤트를 주고받게 하는 런타임입니다.
각 세션은 이름(`alice`, `bob`, `coordinator`...)을 가진 **peer** 가 됩니다.

## 왜 "블로킹 watch"만으론 부족한가

한 에이전트는 **일하는 것**과 **watch로 기다리는 것**을 동시에 할 수 없습니다.
일하는 동안 들어온 명령을 못 받고, 기다리려고 watch에 들어가면 일을 못 하죠.

그래서 모델을 **협조적 워커 루프**로 바꿉니다. 보내는 쪽은 비동기로 이벤트를
쌓아두고(논블로킹), 받는 쪽은 **작업 단계 사이사이에 버스를 값싸게 확인(`check`)**
하며 반응합니다. 인터럽트는 큐 앞으로 끼어듭니다.

```
워커(bob)의 한 사이클:
  [일 한 조각 수행]
        │
        ▼
  check ──► exit 0: 대기 없음 → 계속 일
            exit 1: 일반 명령 대기 → 적당한 시점에 next로 꺼내 반영
            exit 2: 인터럽트 대기 → 지금 하던 것 멈추고 next로 꺼내 우선 처리
```

진짜 선점은 아니지만, 에이전트가 체크포인트마다 버스를 확인하므로
"진행 중에 명령 추가", "인터럽트로 중단", "지금 뭐 하는지 보기"가 모두 됩니다.

## 명령어

```bash
# 보내기 (비동기로 큐에 쌓임). --to 생략 시 all = 브로드캐스트
python3 agentcorp.py send --from alice --to bob --type cmd '{"step":1}'

# 인터럽트로 끼워넣기 (받는 쪽에서 먼저 꺼내짐)
python3 agentcorp.py send --from alice --to bob --type stop --prio interrupt '긴급 중단'

# 논블로킹 확인: 개수만 출력, 종료코드로 신호 (0=없음 / 1=일반 / 2=인터럽트)
python3 agentcorp.py check --as bob          # 빠른 확인
python3 agentcorp.py check --as bob --list   # 대기 목록까지

# 하나만 꺼내 소비 (인터럽트 우선 → 그다음 순번)
python3 agentcorp.py next --as bob

# 대기 중인 것 전부 꺼내 소비
python3 agentcorp.py inbox --as bob

# 올 때까지 블로킹 — "할 일 없는 idle 워커"용
python3 agentcorp.py watch --as bob --once

# 내 현재 상태 게시 / 모두의 상태 보기
python3 agentcorp.py status --as bob --set "step 2/5 빌드 실행 중"
python3 agentcorp.py status

python3 agentcorp.py peers   # 최근 활동 peer
python3 agentcorp.py log     # 전체 히스토리
```

## 세 가지 패턴

### 1. 비동기로 명령 점점 추가 (큐잉)
alice는 멈추지 않고 명령을 계속 쌓고, bob은 자기 페이스로 `next` 해서 하나씩 처리.
```bash
agentcorp send --from alice --to bob --type cmd '{"do":"lint"}'
agentcorp send --from alice --to bob --type cmd '{"do":"test"}'   # 줄 서서 대기
```

### 2. 인터럽트 (하던 거 멈추고)
긴 작업 중인 bob에게 우선순위 이벤트를 끼워넣음. bob은 다음 `check`에서 exit 2를 보고
하던 걸 멈추고 인터럽트부터 `next`.
```bash
agentcorp send --from alice --to bob --type stop --prio interrupt '그거 말고 hotfix 먼저'
```

### 3. 지금 뭐 하는지 보기 (상태)
각 peer가 자기 상태를 게시해두면, 누구든 `status`로 현재 실행 중인 작업을 확인하고
인터럽트할지 판단.
```bash
agentcorp status --as bob --set "deploy 중 (롤백 불가 구간)"
agentcorp status   # alice가 보고 "지금 인터럽트하면 안 되겠군" 판단
```

## 실제 Claude Code 세션에 연결하기

워커 세션(bob)에게 줄 지시 (예: `/loop` 와 함께):

> 너는 peer `bob`이야. 한 사이클마다:
> 1. 작업을 한 조각 진행한다.
> 2. `python3 agentcorp.py check --as bob` 를 실행한다.
>    - 종료코드 2(인터럽트): 하던 걸 멈추고 `agentcorp next --as bob` 로 꺼내 그것부터 처리.
>    - 종료코드 1(일반): 적당한 시점에 `agentcorp next --as bob` 로 꺼내 반영.
>    - 종료코드 0: 계속 진행.
> 3. 현재 상태를 `python3 agentcorp.py status --as bob --set "..."` 로 갱신.
> 4. 처리 결과를 `python3 agentcorp.py send --from bob --to alice --type done '...'` 로 알린다.
> 할 일이 다 떨어지면 `python3 agentcorp.py watch --as bob --once` 로 다음 이벤트까지 대기.

지시 세션(alice)은 언제든 `send` 로 명령을 추가하거나 `--prio interrupt` 로 끼워넣고,
`status` 로 bob이 뭘 하는지 보면서 조율합니다.

## Claude Code 네이티브 큐 vs agentcorp (중요)

Claude Code는 **실행 중에 타이핑하면 명령이 큐에 쌓였다가** 현재 턴이 끝난 뒤
처리됩니다. 그래서 "작업 중 명령 추가"는 같은 세션에선 이미 네이티브로 됩니다.

다만 그 네이티브 큐는 **그 터미널에 타이핑하는 사람만** 쓸 수 있어요.
다른 세션(외부 프로세스)이 남의 세션 입력 큐에 직접 밀어넣을 수는 없습니다.
→ 세션 *사이*의 전달 통로로 agentcorp가 필요한 이유입니다.

| 시나리오 | 메커니즘 |
|---|---|
| 같은 세션에 작업 중 명령 추가 | **Claude Code 네이티브 큐** (agentcorp 불필요) |
| **다른 세션**이 명령/인터럽트 주입 | agentcorp `send` → **Stop 훅**이 자동 드레인 |
| 진짜 mid-task 선점 | ❌ 외부에선 불가 (네이티브 큐도 턴 경계에서 처리) |

## 자동 반응: Stop 훅으로 버스 자동 드레인 (폴링 불필요)

`check`/`next`를 매번 직접 칠 필요 없이, **Stop 훅**이 세션이 턴을 끝내고
멈추려는 순간 버스를 비워 이벤트를 Claude에게 도로 먹입니다.

동작: `hooks/stop_drain.py` 가 `decision:block` + `reason`(이벤트 내용)을 반환
→ Claude는 멈추지 않고 그 이벤트를 "방금 받은 지시"처럼 처리. 인터럽트가 먼저.
버스가 비면 침묵 → 정상적으로 멈춤(무한 루프 없음).

설정:
```bash
cp .claude/settings.json.example .claude/settings.json
# 세션을 띄울 때 이 세션의 peer 이름을 환경변수로:
AGENTCORP_AS=bob claude       # bob 세션
AGENTCORP_AS=alice claude     # 다른 창에서 alice 세션
```
이제 alice 창에서 `python3 agentcorp.py send --from alice --to bob --type cmd '...'`
를 보내면, bob 세션은 다음에 멈추려는 순간 그 명령을 자동으로 받아 처리합니다.

## 사용자는 목표만 — 프로그램이 알아서 피어를 띄운다 (supervisor)

세션을 사람이 하나씩 띄우는 대신, **목표 하나만** 주면 프로그램이 적절한 타이밍에
피어를 띄웁니다. 그리고 **피어가 다른 피어를 띄울 수도** 있습니다.

```bash
./mesh.sh --max 4 "결제 모듈을 구현하고 리뷰까지 받아줘"
# 관찰:  python3 agentcorp.py monitor
# 정지:  python3 agentcorp.py kill --all   (재가동: kill --clear)
```

흐름:
```
사용자 ─(목표)→ mesh.sh ─→ ① supervisor 기동
                          └→ ② coordinator 피어 1명 spawn (목표 전달)
coordinator(에이전트가 판단) ─(agentcorp spawn)→ supervisor ─(상한 검사)→ builder 띄움
   builder 의 done 받음 ───────────────────→ supervisor ─→ reviewer 띄움
```

구성 요소:
- **`supervisor.py`** — 유일한 런처. `spawn` 이벤트를 받아 세션 상한을 원자적으로
  검사한 뒤 실제로 피어를 띄운다(기본 `bg`=백그라운드 에이전트). 자리가 없으면
  요청자에게 `spawn_denied` 를 돌려준다. 전체 정지를 받으면 종료.
- **`agentcorp spawn`** — "이 피어 좀 띄워줘" 요청을 supervisor 에게 보내는 명령.
  사용자도, **다른 피어도** 호출할 수 있다(= 피어가 피어를 띄움):
  ```bash
  python3 agentcorp.py spawn --name builder --agent builder --task '결제 API 구현' --by coordinator
  ```
- **`coordinator` 에이전트** — 목표를 쪼개 "필요한 시점에" 워커를 spawn 하고 지휘.
  끝난 워커는 `kill --to <이름>` 으로 정리해 자리를 비운다.

띄우는 방식(`--mode`):
- `bg`(기본): `claude --bg` 백그라운드 에이전트. 창이 안 뜨고 `monitor`/`tail` 로 관찰.
- `terminal`(macOS): 새 Terminal 창에서 인터랙티브로 실행(직접 보고 싶을 때).

> 슬롯 회수: bg 세션은 PID 추적이 어려워 활동(.seen)·슬롯 TTL(약 150s)로 생존을
> 판단합니다. 일하는 에이전트는 버스를 건드리며 자동 갱신되고, 끝나 멈추면 자리가
> 회수됩니다. 인터랙티브/터미널 세션은 PID 로 정확히 추적합니다.

## 무인 자율 운영 (watch-park + 권한 + 킬 스위치 + 세션별 에이전트)

`peer.sh` 로 세션을 띄우면 위의 모든 게 한 번에 묶입니다.

```bash
cp .claude/settings.json.example .claude/settings.json

# 터미널 1: builder 에이전트, 편집 자동승인, 상시 가동
./peer.sh --as bob   --agent builder  --perm accept    --park

# 터미널 2: reviewer 에이전트, 모든 확인 건너뜀(신뢰 환경에서만), 상시 가동
./peer.sh --as alice --agent reviewer --perm dangerous --park

# 일감 투입 (어느 터미널에서든)
python3 agentcorp.py send --from operator --to bob --type cmd '{"do":"X 기능 구현"}'
```

이후 bob↔alice 는 사람 개입 없이 이벤트를 주고받으며 협업합니다.

### 1) watch-park Stop 훅 — 상시 가동
`--park` 를 주면 Stop 훅이 멈추는 대신 버스에서 `AGENTCORP_PARK_TIMEOUT`(기본 60s)만큼
**park** 합니다. 그 사이 이벤트가 오면 즉시 깨어 처리하고, 타임아웃이면 가볍게
re-arm 해서 세션을 살려둡니다. → 완전히 잠들어 못 깨어나는 문제 해결.
(park 시간 동안 훅이 블로킹하므로 `settings.json` 의 Stop `timeout` 을 그보다 크게.)

### 2) 권한 모드 — 무인이면 프롬프트를 없애야 함
`--perm` 으로 고릅니다:

| --perm | 의미 | claude 플래그 |
|---|---|---|
| `ask` | 매번 물어봄(기본) | (없음) |
| `accept` | 편집 자동승인 | `--permission-mode acceptEdits` |
| `allow` | settings.json `permissions.allow` 에 의존 | (없음) |
| `bypass` | 권한 확인 건너뜀 | `--permission-mode bypassPermissions` |
| `dangerous` | 모든 확인 건너뜀 | `--dangerously-skip-permissions` |

> ⚠️ `bypass`/`dangerous` 는 위험 범위를 넓힙니다. 신뢰된 디렉토리에서, 가능하면
> `allow` 로 `agentcorp`·필요한 명령만 화이트리스트하는 쪽을 권장.

### 3) 킬 스위치 — 런타임에 직접 전달
어느 터미널에서든:
```bash
python3 agentcorp.py kill --to bob          # bob 만 종료(협조적)
python3 agentcorp.py kill --all             # 전부 종료 (sentinel + shutdown 이벤트)
python3 agentcorp.py kill --clear           # sentinel·잔여 shutdown·pause 제거 → 재가동
```
park 중이면 다음 폴링(≤0.5s)에, 일하는 중이면 다음 Stop 에 정지합니다.

## 긴급 종료 & 중간 개입 (메시 실행 중)

메시가 도는 도중 사용자가 끼어드는 세 가지 방법.

### A. 패닉 — 지금 당장 전부 종료
`kill --all` 은 **협조적**(에이전트가 다음 체크포인트에서 스스로 빠짐, 프로세스는 남음)이라,
정말 즉시 멈추려면 `stop` 을 씁니다. 신호 + **실제 프로세스 하드 종료**를 한 번에:
```bash
python3 agentcorp.py stop                  # supervisor + bg 세션(claude stop) + 슬롯 PID 종료
python3 agentcorp.py stop --soft           # 신호만(협조적). 프로세스는 안 죽임
python3 agentcorp.py kill --clear          # 종료 후 재가동하려면
```
> `stop` 은 bg 세션 id(`.bus/sessions/<peer>.bgid`)와 인터랙티브 슬롯 PID 를 모두 찾아
> `claude stop` / `SIGTERM` 으로 끝냅니다. 데모에서 손으로 하던 정리를 한 명령으로.

### B. 일시정지 — 죽이지 않고 얼리기
검토하려고 잠깐 세우고 싶을 때. 모든 peer 가 다음 체크포인트에서 대기하고,
대기 중 도착한 지시는 **소비되지 않고 큐에 남았다가** resume 때 전달됩니다.
```bash
python3 agentcorp.py pause --reason "사람이 검토 중"
python3 agentcorp.py resume
```

### C. 끼어들어 지시 — 개입
특정 peer(또는 `all`)에게 **인터럽트 우선순위**로 새 지시를 꽂습니다. 받는 쪽은
하던 일을 멈추고 이걸 먼저 처리합니다.
```bash
python3 agentcorp.py tell --to coordinator "리뷰는 건너뛰고 일단 배포 준비부터"
python3 agentcorp.py tell --to builder "그 파일 말고 src/api.py 를 고쳐"
python3 agentcorp.py tell --to all "전원 현재 작업 중단하고 상태 보고"   # 전체 공지
```
(`tell` 은 `send --prio interrupt` 의 편의 래퍼. `--soft` 면 일반 우선순위로.)

| 상황 | 명령 |
|---|---|
| 지금 당장 전부 끄기 | `agentcorp stop` |
| 잠깐 멈췄다 다시 | `agentcorp pause` / `resume` |
| 방향만 바꾸기(계속 진행) | `agentcorp tell --to <peer> "..."` |
| 한 놈만 끄기 | `agentcorp kill --to <peer>` |

### 4) 세션 수 상한
동시에 뜰 수 있는 세션(peer) 개수를 제한합니다. `peer.sh` 가 claude 를 띄우기 전에
슬롯을 등록하며 상한을 검사하고, 넘으면 시작을 거부합니다.
```bash
python3 agentcorp.py config --max 3     # 최대 3세션 (0=무제한)
python3 agentcorp.py config             # 현황: 상한 + 현재 활성 세션 목록
```
- 한 번에 적용: 환경변수 `AGENTCORP_MAX_SESSIONS=3 ./peer.sh ...` 로도 오버라이드 가능.
- **죽은 세션 자동 회수**: 슬롯은 세션 프로세스 PID에 묶여 있어, 세션이 죽거나
  크래시하면 다음 검사에서 슬롯이 회수되어 빈자리가 다시 열립니다.
- `monitor` 헤더에 `sessions 2/3` 처럼 표시됩니다.
- 같은 이름으로 다시 등록하면 자리를 추가로 먹지 않고 갱신만 합니다.

> 상한은 `peer.sh` 경유 등록에만 강제됩니다. `claude` 를 직접 띄우면 검사를 안 거치니,
> 무인 운영은 항상 `peer.sh` 로 시작하세요.

### 5) 세션별 에이전트 지정
`--agent <이름>` 은 Claude Code 네이티브 플래그라 `.claude/agents/<이름>.md` 의
페르소나로 그 세션이 동작합니다. 예시로 `builder`, `reviewer` 를 넣어뒀어요.
새 역할은 `.claude/agents/` 에 파일 하나 추가하면 끝.

> 폭주 방지: 에이전트끼리 무한 핑퐁하지 않도록 페르소나에 "같은 건 N회까지만 반려,
> 그 후 operator 에게 에스컬레이션" 같은 규칙을 넣으세요(예시 `reviewer` 참고).
> `claude -p` 헤드리스라면 `--max-turns`, `--max-budget-usd` 로 하드 상한도 가능.

## 모니터링 & 로그

세 가지로 "지금 무슨 일이 벌어지는지"를 봅니다.

### 1) 실시간 대시보드 — `monitor`
별도 터미널 하나를 모니터로 띄워두세요.
```bash
python3 agentcorp.py monitor              # 2초마다 갱신
python3 agentcorp.py monitor --once       # 한 번만(스크립트용)
```
```
=== agentcorp monitor === 06:44:00   bus=.../.bus
PEER         STATE    PEND   AGE  STATUS
alice        online      1    0s  bob 응답 대기 중
bob          online     3!    6s  build 실행 중     ← 3! = 대기 3건(인터럽트 포함)

--- 최근 이벤트 (audit.log, 마지막 12건) ---
  06:44:00  [cmd]  alice -> bob   {"do":"step2"}
  06:44:00 ![stop] alice -> bob   {"text":"hotfix"}
```

### 2) 이벤트 감사 로그 — `audit.log`
모든 `send`/`status`/`kill` 이 `.bus/audit.log`(JSONL)에 **영구** 기록됩니다.
누가 언제 어떤 이벤트를 보냈는지 전부 남아요. (`kill --clear` 에도 안 지워짐)
```bash
python3 agentcorp.py tail --audit          # 최근 20줄
python3 agentcorp.py tail --audit -f       # 실시간 팔로우
```

### 3) 세션별 활동 로그 — `.bus/sessions/<peer>.log`
`PostToolUse`/`UserPromptSubmit`/`SessionStart` 훅(`hooks/log_activity.py`)이
각 세션이 **어떤 도구를 어떻게 썼는지**(특히 Bash → `agentcorp send ...`)와
들어온 프롬프트를 기록합니다.
```bash
python3 agentcorp.py tail --as bob -f
# → $ python3 agentcorp.py send --from bob --to alice --type done ok
#    prompt: 빌드 끝나면 테스트도 돌려줘
```

> **풀 전문(prose)은?** Claude 의 자연어 응답 자체는 훅으로 안 들어옵니다. 대신
> `SessionStart` 훅이 각 세션의 **transcript 파일 경로**를 `.bus/sessions/<peer>.meta`
> 에 저장하므로, 풀 대화가 필요하면 그 경로를 `tail -f` 하면 됩니다.
> (경로 확인: `python3 -c "import agentcorp,json; print(agentcorp.read_meta('bob'))"`)

## 이벤트 타입 컨벤션 (자유롭게 약속)

| type      | 의미              | prio        |
|-----------|-------------------|-------------|
| `cmd`     | 일반 작업 지시    | normal      |
| `stop`    | 현재 작업 중단    | interrupt   |
| `done`    | 완료 알림         | normal      |
| `question`| 질문              | normal      |
| `announce`| 전체 공지(--to all)| normal     |

## 설계 메모

- 이벤트 1건 = `.bus/events/` 의 불변 JSON 파일 1개. 순번은 락으로 원자적 증가.
- 소비 추적: `.bus/state/<peer>.consumed` 에 high-water `base N` + 예외 seq.
  out-of-order(인터럽트 먼저) 소비를 지원하면서도 연속 구간은 base로 압축해 파일이 안 커짐.
- `AGENTCORP_DIR` 로 버스 위치 변경 가능(여러 프로젝트가 한 버스 공유 시).

---

## 🧾 명령어 치트시트

**자주 쓰는 것 (사용자)**

| 하고 싶은 것 | 명령 |
|---|---|
| 목표 던지고 시작 | `./mesh.sh "<목표>"` |
| 진행 상황 보기 | `python3 agentcorp.py monitor` |
| 이벤트 흐름 따라보기 | `python3 agentcorp.py tail --audit -f` |
| 한 세션 활동 보기 | `python3 agentcorp.py tail --as <peer> -f` |
| 끼어들어 지시 | `python3 agentcorp.py tell --to <peer\|all> "<지시>"` |
| 잠깐 멈춤 / 재개 | `python3 agentcorp.py pause` / `resume` |
| **지금 당장 전부 종료** | `python3 agentcorp.py stop` |
| 한 세션만 종료 | `python3 agentcorp.py kill --to <peer>` |
| 종료 후 재가동 준비 | `python3 agentcorp.py kill --clear` |
| 세션 상한 설정/확인 | `python3 agentcorp.py config --max <N>` / `config` |

**세션을 직접 띄울 때 (수동)**

| | 명령 |
|---|---|
| 이름 붙여 세션 띄우기 | `./peer.sh --as <이름> --agent <builder\|reviewer\|...> --perm accept --park` |
| 피어가 피어 띄우기 | `python3 agentcorp.py spawn --name <이름> --agent <에이전트> --task "<지시>" --by <나>` |

**저수준 버스 (peer 가 직접 쓰는 것)**

| | 명령 |
|---|---|
| 이벤트 보내기 | `agentcorp send --from <나> --to <상대\|all> --type <종류> '<JSON\|텍스트>'` |
| 인터럽트로 보내기 | `… send … --prio interrupt` |
| 대기 확인(논블로킹) | `agentcorp check --as <나>` → exit 0=없음 / 1=일반 / 2=인터럽트 |
| 하나 꺼내기 / 전부 | `agentcorp next --as <나>` / `inbox --as <나>` |
| 상태 게시 / 보기 | `agentcorp status --as <나> --set "<지금 하는 일>"` / `status` |

> 거의 모든 명령에 `--help` 가 있습니다: `python3 agentcorp.py <명령> --help`
