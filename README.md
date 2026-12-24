# codex-harness

Claude Code 세션이 조사나 코드 수정을 Codex CLI에 맡기고, 결과를 검토한 뒤 원본에 적용하는 로컬 실행기입니다.
일꾼은 격리된 사본에서만 일하고, 검토한 변경과 지문이 같은 것만 원본에 들어갑니다.
Python 표준 라이브러리만 쓰며 상주 서버가 없습니다.

하지 않는 것:

- 커밋·머지·push를 하지 않습니다. `apply`는 작업 트리의 파일만 바꿉니다.
- 모델을 자동으로 고르거나, 사용 한도에 걸린 작업을 자동으로 다시 돌리지 않습니다.
- 여러 파일을 한꺼번에 원자적으로 적용하지 않습니다. 중간에 멈추면 이어서 끝내거나 되돌립니다.
- 조사 모드의 외부 전송을 완전히 막지 못합니다. 네트워크가 켜져 있어 비밀 제외와 읽기 범위로 위험을 줄입니다. 옆 폴더에 brain이 있으면 그 검색 결과는 읽기 범위와 상관없이 전달됩니다([격리](docs/policy/isolation.md#보장하지-않는-것)).
- 실행 원문과 밀려난 원본을 자동으로 지우지 않습니다. 디스크 사용량은 직접 관리해야 합니다.

[설치와 첫 확인](#설치와-첫-확인) · [작업 맡기기](#작업-맡기기) · [주요 명령](#주요-명령) · [작동 방식](#작동-방식) · [시험](#시험) · [문서 안내](#문서-안내)

## 설치와 첫 확인

필요한 것: macOS, Python 3.9 이상, git, ChatGPT 계정으로 로그인한 Codex CLI, Claude Code.
Codex는 `~/.local/bin/codex`에서 찾습니다. 다른 곳에 있으면 상태 폴더의 `codex_cmd.json`에 `["/opt/homebrew/bin/codex"]`처럼
적습니다([설정](docs/api/settings.md#환경-변수)).
문서 검색 도구 [brain](https://github.com/RootToApex/brain)은 선택입니다. 하네스와 같은 폴더에 나란히 두면 일꾼이 검색을 쓰고, 없으면 검색만 실패합니다.

```sh
python3 harness.py --help               # 명령 목록
python3 harness.py status               # 작업 목록. 처음이면 빈 상태 폴더를 만든다
python3 tools/install_v2.py --dry-run   # 설치가 바꿀 것만 표로 보기
```

작업이 없을 때 `status`는 이렇게 답합니다.

```json
{"job_id":null,"state":"list","reason":"","result_path":"…/codex-harness","jobs":[],"unavailable_tmp_slots":[]}
```

바꿀 것을 확인했으면 `python3 tools/install_v2.py`로 설치합니다. 세션 훅, 일꾼 전용 Codex 홈, 정리기를 등록하고 상태줄 스크립트를
준비합니다. 상태줄은 직접 연결해야 보입니다. `--uninstall`로 되돌립니다. 바뀌는 파일은 [설치기](docs/api/settings.md#설치기)에 있습니다.

## 작업 맡기기

바꾸는 명령은 Claude Code 세션 안에서 부릅니다. 하네스가 그 세션을 작업의 책임자로 기록합니다.
[예시 지시서](examples/instruction-edit.json)를 복사해 대상 폴더, 범위, 모델을 바꾼 뒤 맡깁니다.

```sh
python3 harness.py start --instruction my-task.json --request-id START_ID
python3 harness.py wait JOB_ID          # 백그라운드로 건다
python3 harness.py result JOB_ID        # 보고, 변경 지문, 검사 결과

# 변경을 직접 본 뒤 검토를 기록하고 적용한다
python3 harness.py result JOB_ID --reviewed SHA --request-id REVIEW_ID --expect-revision REV --expect-epoch EPOCH
python3 harness.py apply JOB_ID --reviewed-hash SHA --request-id APPLY_ID --expect-revision REV --expect-epoch EPOCH
```

요청 ID는 명령마다 새로 정합니다. `SHA`는 응답의 `change_hash`, `REV`와 `EPOCH`는 **직전 응답**의 `revision`과
`responsible.epoch`입니다. 검토를 기록하면 `revision`이 오르므로 `apply`에는 새 값을 씁니다.

## 주요 명령

| 명령 | 하는 일 | 효과 |
| --- | --- | --- |
| `status`·`result`·`progress` | 목록, 결과, 진행 단계 보기 | 읽기만 |
| `obligations` | 처분하지 않은 작업 보기 | 읽기만 |
| `wait` | 멈추거나 끝날 때까지 기다리기 | 기다리는 동안 대기 기록만 남김 |
| `materialize` | 변경을 적용한 사본 만들기 | 새 폴더를 만듦. 원본은 그대로 |
| `start`·`resume` | 새로 맡기기, 답을 주고 이어가기 | 일꾼을 실행. Codex 사용량을 씀 |
| `steer` | 실행 중인 작업에 자료 더 주기 | 일꾼에게 전달. `app-server` 방식만 |
| `apply` | 검토한 변경 적용 | **원본 파일을 바꿈** |
| `recover-apply` | 멈춘 적용을 끝내거나 되돌리기 | **원본 파일을 바꿈** |
| `close`·`cancel` | 적용 없이 닫기, 취소하기 | 작업을 끝냄. 원본은 그대로 |
| `take` | 주인 없는 작업 맡기 | 책임 세션을 바꿈 |

인자와 종료 코드는 [명령 문서](docs/api/cli.md)에, 지시서 칸은 [지시서와 보고](docs/api/instruction-report.md)에 있습니다.

## 작동 방식

### 구성

```mermaid
flowchart LR
    H["Claude Code 세션"] -->|명령| CLI["harness.py"]
    CLI <--> DB[("상태 폴더")]
    CLI -->|launchd| SV["감독"]
    SV --> CX["Codex CLI<br/>(격리된 일꾼)"]
    SV <--> DB
    SRC["원본 폴더"] -->|범위만 복사| WT["작업 폴더"]
    CX <--> WT
    CLI -->|apply| SRC
    RC["정리기<br/>(60초마다)"] <--> DB
```

- 일꾼은 원본, 상태 폴더, 홈의 비밀 경로를 읽을 수 없습니다. 범위 안의 비밀 파일은 복사할 때 뺍니다.
- 수정 모드는 네트워크를 끕니다. 조사 모드는 네트워크를 켜는 대신 파일을 고치지 못합니다.
- 맡긴 세션이 끝나도 작업은 계속 돕니다. 정리기가 죽은 실행을 회수하고 책임을 다른 세션에 넘깁니다.

### 작업 하나의 순서

```mermaid
sequenceDiagram
    autonumber
    participant H as Claude Code 세션
    participant X as 하네스
    participant C as Codex 일꾼
    participant S as 원본 폴더
    H->>X: start (지시서)
    X-->>H: 작업 ID
    H->>X: wait (백그라운드)
    X->>S: 범위만 복사
    X->>C: 격리된 작업 폴더에서 실행
    C-->>X: 보고
    X->>X: 변경 지문 계산, 검사 실행
    X-->>H: 결과
    alt 변경을 받아들임
        H->>X: result --reviewed, apply
        X->>X: 지문·원본·내용 다시 확인
        X->>S: 파일 교환
    else 질문이 있거나 일부만 끝남
        H->>X: resume
    else 쓰지 않음
        H->>X: close
    end
```

- 검토 뒤 변경 묶음이 달라졌으면 적용을 거부합니다. 원본 파일이 달라졌으면 그 파일은 건드리지 않고 멈추며, 나머지 파일은 이미 바뀌었을 수 있습니다.
- 새 줄에 개인 경로나 기기 이름, 문서에 AI 도구 이름이 있어도 거부합니다. 풀 때는 이유를 적습니다([내용 검사](docs/policy/apply.md#내용-검사)).
- 조사처럼 변경이 없는 작업은 `apply` 대신 `close --outcome accepted --note "이유"`로 끝냅니다. 필수 `hub`·`ci` 검사가 있으면 `--verification`도 줍니다([외부 검증 증거](docs/api/instruction-report.md#외부-검증-증거)).

### 작업 상태

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running
    running --> review_ready
    running --> awaiting_input
    running --> awaiting_continue
    running --> failed
    awaiting_input --> queued: resume
    awaiting_continue --> queued: resume
    review_ready --> applied: apply
    awaiting_continue --> applied: 부분 적용
    review_ready --> apply_interrupted: 적용 중단
    apply_interrupted --> applied: recover-apply
    review_ready --> closed: close
    failed --> closed: close
    applied --> [*]
    closed --> [*]
```

- 그림에서 뺀 길이 있습니다. `cancel`은 `apply_interrupted`를 뺀 끝나지 않은 상태를 `cancelled`로 바꿉니다.
  `awaiting_*`도 `close`로 닫을 수 있습니다.
- 처분하지 않은 작업이 있으면 세션 훅이 답변 종료를 막고 알려 줍니다. 전체 규칙은 [작업 상태](docs/erd/state.md)에 있습니다.

### 왜 이렇게 만들었나

- **보고를 믿지 않습니다.** 일꾼이 다 했다고 해도 하네스가 직접 비교한 변경과 직접 돌린 검사로 판단합니다.
- **세션은 언제든 끊깁니다.** 실행을 세션 밖에 두고 기록을 먼저 남겨, 끊겨도 결과를 잃지 않습니다.
- **같은 명령이 두 번 올 수 있습니다.** 요청 ID와 `revision`으로 중복 실행과 늦게 온 명령을 막습니다.
- **지우기 전에 확인합니다.** 하네스가 만든 것만 치우고, 분명하지 않으면 남기고 알립니다.

## 시험

```sh
python3 -m unittest discover -s tests -v
```

가짜 Codex CLI와 임시 폴더를 쓰므로 모델을 부르지 않습니다. 저장소의 git 이력을 쓰므로 ZIP이 아니라 `git clone`으로 받은 폴더에서 돌립니다. 실제 샌드박스와 launchd를 쓰는 시험은 따로 돌리며
[시험 구조](docs/sa/overview.md#시험-구조)에 적었습니다. Codex CLI를 올린 뒤에는 격리 시험을 다시 돌려야 합니다.

## 문서 안내

| 알고 싶은 것 | 문서 |
| --- | --- |
| 일꾼이 무엇을 읽고 쓸 수 있나 | [격리와 비밀 차단](docs/policy/isolation.md) |
| 변경이 어떤 확인을 거쳐 들어가나 | [검토와 적용](docs/policy/apply.md) |
| 누가 작업을 책임지고 무엇이 지워지나 | [책임과 정리](docs/policy/responsibility.md) |
| 모듈이 어떻게 나뉘나 | [구성](docs/sa/overview.md) |
| 실행·정리기·원격이 어떻게 도나 | [실행 흐름](docs/sa/run-flow.md) |
| 무엇이 어디에 저장되나 | [작업 저장소](docs/erd/store.md), [작업 상태](docs/erd/state.md) |
| 명령, 지시서, 설정은 어떻게 쓰나 | [명령](docs/api/cli.md), [지시서와 보고](docs/api/instruction-report.md), [설정과 도구](docs/api/settings.md) |

옮겨 온 외부 저작물의 허가 고지는 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 있습니다.

## 만든 방법

방향과 결정은 제가 맡고, 구현과 검토에는 Claude Code와 Codex를 썼습니다.

## 라이선스

[MIT](LICENSE)입니다. 외부에서 옮겨 온 부분은 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)에 적힌 허가를 따릅니다.
