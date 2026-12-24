# 실행 흐름

작업 하나의 큰 순서는 [README](../../README.md#작동-방식)에 있습니다. 여기서는 감독 안의 단계, 두 전송 방식, 정리기, 검색 중계,
원격 실행을 다룹니다.

## 감독 안에서

```mermaid
sequenceDiagram
    autonumber
    participant S as 감독
    participant W as 작업 폴더
    participant G as process_guard
    participant C as Codex CLI
    participant D as 상태 폴더
    S->>S: 임시 폴더 자리를 기다림
    S->>W: 범위만 복사, 기준 상태 기록
    S->>G: 감시자 시작
    G->>C: 격리 설정으로 실행
    C->>W: 읽기, 허용된 곳만 쓰기
    C-->>S: 이벤트와 마지막 보고
    G->>G: 남은 자식 프로세스 회수
    S->>D: 변경 묶음과 change_hash 보존
    alt 하네스 검사가 있음
        S->>S: 작업 폴더 사본에서 검사
    end
    S->>D: 상태 판정과 execution.json
    S->>W: 이어갈 작업이 아니면 삭제
```

- 결과를 보존한 뒤에만 작업 폴더를 지웁니다. 보존에 실패하면 폴더를 남기고 오류로 알립니다.
- 시간 제한은 둘입니다. 이벤트가 한동안 없으면 `idle_timeout`, 전체 시간이 넘으면 `total_timeout`입니다.
  기본값은 [설정](../api/settings.md#환경-변수)에 있습니다.
- 사용 한도나 일시 오류로 멈춰도 자동으로 다시 시도하지 않습니다. 부분 결과를 남기고 `awaiting_continue`가 됩니다.
- 판정 규칙은 [상태](../erd/state.md#실행이-끝났을-때의-판정)에 있습니다.

## 전송 방식

| | `exec`(기본) | `app-server` |
| --- | --- | --- |
| 실행 | `codex exec` 한 번 | `codex app-server`와 메시지 교환 |
| 실행 중 추가 지시 | 못 합니다 | `steer`로 합니다 |

지시서의 `transport`로 고르고 도중에 바꿀 수 없습니다. 나중에 자료를 더 줄 일이 있으면 처음부터 `app-server`로 맡깁니다.

`steer`의 규칙:

- 완료 기준 번호, 경로, 짧은 메모만 보냅니다. 목표나 범위는 바꾸지 못하고 제한 시간도 늘지 않습니다.
- `server_accepted`는 서버가 받았다는 뜻입니다. 일꾼이 반영했는지는 결과로 확인합니다.
- 실행 중이고 차례(turn)가 열려 있을 때만 받습니다. 원격 작업에는 쓰지 못합니다.
- 5초 안에 응답이 없으면 `unknown`입니다. 두 번 전달될 수 있으므로 자동으로 다시 보내지 않습니다.

## 정리기

launchd가 60초마다 `reconcile`을 돌립니다. 한 번에 끝나는 프로세스이고 순서는 고정입니다.

1. 감독이 죽은 `running` 작업의 결과 보존과 판정
2. 감독이 없는 `queued` 작업 다시 띄우기
3. 만들다 만 자원 기록 대조
4. 프로세스·작업 폴더·임시 폴더 회수, 끝난 작업의 부산물 정리
5. 책임 세션이 죽은 작업 인수
6. 중단된 적용 이어가기
7. 세션별 처분할 일 갱신
8. 원격 요청 확정과 재전송

- 로컬 단계는 4초, 원격은 20초, 전체는 55초를 넘지 않습니다. 못 끝낸 자리는 기록해 두고 다음에 이어갑니다.
- 한 항목이 실패해도 나머지는 계속합니다. 같은 항목이 세 번 이어서 실패하면 `status`와 상태줄에 드러납니다.

## 기록 검색 중계

일꾼은 홈 폴더를 읽지 못하므로 로컬 검색 도구(brain)를 직접 부를 수 없습니다. 감독이 대신 검색해 결과만 넘깁니다.

```mermaid
sequenceDiagram
    autonumber
    participant C as 일꾼
    participant F as TMPDIR의 FIFO
    participant S as 감독
    participant B as brain
    C->>F: brain search "질문"
    F->>S: 검색 요청
    S->>B: 문서 검색 실행
    B-->>S: 결과 JSON
    S->>S: 비밀 경로 결과 제거
    alt 남은 결과가 모자람
        S->>B: 더 넓게 한 번 더
        B-->>S: 결과 JSON
    end
    S-->>C: 최대 12,000자
```

- 받는 명령은 `brain search`뿐이고 원본은 문서(`docs`)로 고정입니다. 인자는 `-k`(1~50, 기본 8), `--axis`,
  `--mode bm25|vec|hybrid`(기본 `hybrid`), `--source docs`입니다.
- 요청 ID는 어떤 문자열이어도 그대로 응답에 돌려줍니다. 짝이 없는 서로게이트 문자도 JSON 이스케이프로 적어 중계가 멈추지 않습니다.
- 기본 방식이 30초 안에 끝나지 않으면 `bm25`로 한 번 더 찾습니다. 중계 전체는 45초, 일꾼 쪽은 60초에서 끊습니다.
- brain은 하네스 폴더의 형제 폴더(`../brain`)에 있어야 합니다. 없으면 검색만 실패하고 작업은 계속됩니다.

## 원격 실행

`remote HOST <명령>`은 SSH로 다른 기기의 하네스를 부립니다. HOST는 [설정](../api/settings.md#원격-기기)에 적은 이름입니다.

- 책임 기록은 로컬 장부에만 있습니다. 원격은 `fence` 번호만 갖고, 그보다 낮은 `epoch`의 명령을 거부합니다.
- 보내기 전에 요청을 로컬에 먼저 적습니다. 응답이 끊기면 결과를 추측하지 않고 `remote_unconfirmed`로 두고(종료 코드 3),
  정리기가 같은 요청 ID로 확인하거나 다시 보냅니다. 원격은 같은 ID를 두 번 실행하지 않습니다.
- 접수가 확정되지 않은 `start`는 `cancel-request`로 거두거나 `take-request`로 맡습니다.
- `remote HOST status --request-id`는 원격 장부에 없으면 로컬 요청 기록에서 찾습니다. 로컬에서 처리했거나 거부한
  `take`·`take-request`·`cancel-request` 등의 저장된 결과를 돌려주며 원격으로 보내지 않습니다. 그 요청의 작업이나 대상 요청이
  다른 호스트에 속하거나 어느 호스트의 것인지 알 수 없으면 거부합니다.
- `apply`는 원격 기기의 폴더를 바꿉니다. 로컬 폴더로 가져오지 않습니다.
