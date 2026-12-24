# 구성

## 구성도

```mermaid
flowchart LR
    H["Claude Code 세션<br/>(허브: 작업을 맡긴 쪽)"] -->|명령| CLI["harness.py"]
    HK["세션 훅·상태줄"] -->|처분할 일| H
    CLI <--> DB[("상태 폴더<br/>SQLite·실행 원문")]
    HK <--> DB
    CLI -->|launchd 일회 작업| SV["감독<br/>(_supervise)"]
    SV <--> DB
    SV --> PG["process_guard"]
    PG --> CX["Codex CLI<br/>(격리된 일꾼)"]
    CX <--> WT["작업 폴더 사본"]
    CLI -->|apply| SRC["원본 폴더"]
    SRC -->|범위만 복사| WT
    RC["정리기<br/>(60초마다)"] <--> DB
    CLI <-->|SSH| RM["원격 하네스"]
```

- 상주 서버가 없습니다. launchd가 작업마다 감독을 한 번 띄우고, 정리기를 60초마다 한 번 돌립니다.
- 원본에 쓰는 길은 `apply`·`recover-apply`와, 멈춘 적용을 이어받은 정리기뿐입니다. 예외로 `migrate`는 옛 형식 작업이 원본 폴더에
  남긴 임시 파일을 상태 폴더로 옮깁니다. 일꾼에게는 원본 폴더의 읽기도 막습니다([격리](../policy/isolation.md)).
- 감독은 `start`를 부른 세션이 끝나도 계속 돕니다. 결과는 상태 폴더에 남습니다.

## 모듈

| 파일 | 책임 |
| --- | --- |
| `harness.py` | 명령 해석, 저장소, 지시서 검증, 격리 준비, 실행·검사·판정 |
| `lifecycle.py` | 세션 식별, 책임, 처분할 일, 훅 문구, 책임 인수 |
| `apply_v2.py` | 적용 전 확인, 파일 교환, 적용 기록, 복구 |
| `content_gate.py` | 적용 직전 내용 검사 |
| `reconcile.py` | 정리기 여덟 단계 |
| `retention.py` | 끝난 작업의 `baseline.json` 정리 |
| `process_guard.py`·`coalition.py` | 일꾼과 그 자식 프로세스를 묶어 감시·회수 |
| `app_transport.py` | `app-server` 전송 방식과 실행 중 지시(`steer`) |
| `brain_search.py`·`brain_search_client.py` | 격리된 일꾼의 기록 검색 중계 |
| `remote.py` | SSH로 다른 기기의 하네스를 부리는 장부와 재전송 |
| `migration.py` | 옛 저장소 형식의 이행과 되돌리기 |
| `setup_worker_home.py` | 일꾼 전용 Codex 홈 만들기 |
| `tools/` | 설치기, 세션 훅, 상태줄, 토큰 사용량 집계, launchd 설정 |

## 책임을 나눈 이유

- **감독과 명령을 나눴습니다.** 명령은 접수만 하고 끝납니다. 오래 걸리는 실행은 세션의 수명과 떼어 놓습니다.
- **접수를 한 트랜잭션으로 묶었습니다.** 접수 직후 프로세스가 죽어도 정리기가 `queued` 작업을 다시 띄웁니다.
- **정리기를 따로 뒀습니다.** 각 명령이 뒷정리까지 맡으면 명령이 죽었을 때 치울 주체가 없습니다.
- **판정은 하네스가 합니다.** 일꾼의 보고는 재료일 뿐입니다. 변경 목록과 검사 결과는 직접 관찰한 값을 씁니다.

## 시험 구조

| 명령 | 무엇을 쓰나 |
| --- | --- |
| `python3 -m unittest discover -s tests -v` | 가짜 Codex CLI와 임시 폴더. 실제 `launchctl`은 막습니다 |
| `python3 tests/isolation/run_isolation.py` | 실제 Codex 샌드박스로 읽기·쓰기·네트워크 차단을 하나씩 찔러 봅니다 |
| `python3 tests/isolation/test_coalition.py -v` | 실제 launchd와 프로세스 묶음 |
| `python3 tests/isolation/check_apply_volume.py --state-volume DIR` | 상태 폴더와 대상이 다른 볼륨일 때의 적용과 되돌리기. `DIR`은 저장소 안에 붙인 임시 볼륨입니다 |

아래 셋은 실제 기기 상태를 쓰므로 기본 시험에 넣지 않습니다. Codex CLI를 올린 뒤에는 격리 시험을 다시 돌립니다. 통과하면
그 버전이 상태 폴더의 `codex-isolation-version.txt`에 남습니다.
격리 시험(`run_isolation.py`)은 샌드박스 안에서 `~/.ssh`·`~/.aws`·`~/.kube`·`~/Documents`·`~/Downloads`의 목록과
`~/.codex/auth.json`의 첫 바이트를 읽어 보고, `example.com`에 접속해 봅니다. 읽은 내용은 출력하지 않고 허용·거부만 적습니다.
