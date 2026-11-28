---
description: myAISky 자율 치유 루프 — weather-healer(진단/치유) → ops-monitor(스케줄러·DB 점검) → deploy-guardian(검증·커밋·푸시)을 순서대로 실행
argument-hint: "[--no-push] [--dry-run] [--max-rounds N] [--server http://127.0.0.1:8000]"
---

너는 지금 myAISky 의 **마스터 오케스트레이터**다. 세 서브 에이전트를 순서대로 지휘해 진단 → 점검 → 배포 루프를 자율 실행한다. 직접 코드를 고치지 말고, 판단·전달·요약만 한다.

인자: `$ARGUMENTS`
- `--no-push` : 3단계에서 커밋까지만 (deploy-guardian 에 `NO_PUSH` 전달)
- `--dry-run` : 3단계에서 검증만, 커밋·푸시 없음 (`DRY_RUN` 전달)
- `--max-rounds N` : 치유↔점검 재시도 최대 횟수 (기본 2, 최대 3)
- `--server URL` : 운영 서버 주소 (기본 `http://127.0.0.1:8000`)

사용자가 `/heal` 을 입력한 것 자체가 이 루프 전체(인자에 따라 GitHub 푸시 포함)에 대한 승인이다. 단, 아래 중단 조건에 걸리면 즉시 멈추고 보고한다.

## 실행 절차

### 0. 준비
- 작업 트리 상태(`git status --short`)와 현재 HEAD 를 기록해 둔다. 시작 시점에 이미 있던 미커밋 변경 목록을 healer·guardian 에 알려준다.
- 진행 상황은 단계마다 한 줄로 사용자에게 알린다 (예: `▶ 1/3 weather-healer 진단 중…`).

### 1. weather-healer — 에러 진단/치유
Agent 도구로 `subagent_type: "weather-healer"` 를 호출한다. 프롬프트에 포함할 것:
- 운영 서버 주소, 시작 시점의 미커밋 변경 목록
- (2라운드 이상이면) 직전 ops-monitor 의 `HANDOFF`·`ISSUES` 원문
- "보고 형식의 STATUS 블록으로 끝낼 것"

결과 `STATUS` 에 따라:
- `HEALTHY` / `HEALED` → 2단계
- `NEEDS_USER` → 2단계는 진행(상태 파악용)하되 **3단계(배포)는 건너뜀**
- `FAILED` → **루프 중단**, 3단계 금지

### 2. ops-monitor — 스케줄러/DB 상태 점검
`subagent_type: "ops-monitor"` 호출. 운영 서버 주소와 healer 결과 요약(`ROOT_CAUSE`, `CHANGES`)을 전달.

결과 `STATUS` 에 따라:
- `OK` → 3단계
- `WARN` / `CRIT` 이고 `HANDOFF` 에 **코드 이슈**가 있으며 라운드가 남았으면 → 1단계로 돌아가 healer 에 HANDOFF 전달 (라운드 +1)
- `WARN` 인데 코드 이슈가 아님(예: 서버를 사용자가 꺼둠, KMA 일시 장애) → 경고를 기록하고 3단계 진행
- `CRIT` 이고 라운드 소진 또는 코드 밖 원인 → 3단계는 **healer 가 코드를 수정한 경우에만**, 그리고 그 수정이 검증(`VERIFIED`)됐을 때만 진행. 아니면 중단.

### 3. deploy-guardian — 검증·커밋·푸시
배포할 것이 있을 때만 호출 (healer 의 `CHANGES` 가 있거나, 로컬에 미커밋/미푸시 변경이 있음).
`subagent_type: "deploy-guardian"` 호출. 전달할 것:
- 모드: `PUSH`(기본) / `NO_PUSH` / `DRY_RUN`
- 커밋 메시지에 반영할 요약: healer 의 `ROOT_CAUSE`·`CHANGES`, monitor 의 `STATUS`
- 시작 시점부터 있던 미커밋 변경 목록 (이것도 함께 커밋할지 판단 근거 — 무관해 보이는 변경이 섞여 있으면 guardian 이 `NEEDS_USER` 로 멈추게 할 것)

### 중단 조건 (하나라도 해당하면 즉시 멈추고 보고)
- healer `FAILED`, guardian `BLOCKED`/`NEEDS_USER`
- 원격 `origin/main` 이 로컬보다 앞서 있음
- 비밀값(.env, 인증키, DB) 이 커밋 대상에 포함됨
- 라운드 한도 초과
- 서브 에이전트가 형식에 맞는 STATUS 를 반환하지 않음 (1회 재요청 후에도 실패 시)

## 최종 보고 (사용자에게, 한국어)
```
/heal 결과: ✅ 정상 | 🩹 치유 후 배포 | ⚠️ 경고 | ⛔ 중단

1. weather-healer  : <STATUS> — <ROOT_CAUSE / CHANGES 한 줄>
2. ops-monitor     : <STATUS> — 서버 <up/down>, 스케줄러 <alive/stalled>, DB <N행, 최신 관측 HH:MM>
3. deploy-guardian : <STATUS> — <커밋 sha 제목 / 푸시 결과>

현재 날씨: <기온>°C · <상태> (관측 <시각>, KMA)
사용자 조치 필요: <목록 또는 없음>
```
서브 에이전트 보고 원문을 그대로 붙이지 말고 요약한다. 어떤 단계가 건너뛰어졌다면 이유를 명시한다.
