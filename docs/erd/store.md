# 작업 저장소

상태 폴더(기본 `~/.local/state/codex-harness`)에 SQLite 파일 하나와 실행 원문이 있습니다. 표 정의의 정본은 코드입니다:
`harness.py`의 `Store`, `lifecycle.py`와 `remote.py`의 `SCHEMA`, `app_transport.py`의 `create_ledger`.

## 핵심 표

```mermaid
erDiagram
    jobs ||--|{ runs : "실행"
    jobs ||--o{ requests : "명령 접수"
    jobs ||--o| ops : "진행 중 명령"
    jobs ||--o{ apply_attempts : "적용 시도"
    jobs ||--o{ resources : "만든 자원"
    requests ||--o| steer_deliveries : "실행 중 지시"
    jobs {
        TEXT job_id PK
        TEXT state
        INTEGER revision
        INTEGER responsible_epoch
        INTEGER fence
        TEXT latest_run_id
        TEXT outcome
        TEXT data "지시서·지문 등 JSON"
    }
    runs {
        TEXT run_id PK
        TEXT job_id FK
        INTEGER sequence
        TEXT data
    }
    requests {
        TEXT request_id PK
        TEXT command
        TEXT fingerprint
        TEXT status
        TEXT result
        TEXT job_id
    }
    ops {
        TEXT op_id PK
        TEXT job_id UK
        TEXT command
        TEXT process
        INTEGER epoch
    }
    apply_attempts {
        TEXT attempt_id PK
        TEXT job_id
        TEXT request_id
        TEXT origin_state
        TEXT direction
        TEXT stage
    }
    resources {
        TEXT id PK
        TEXT job_id
        TEXT kind
        TEXT owner_run
        TEXT state
        TEXT error
    }
    steer_deliveries {
        INTEGER sequence PK
        TEXT request_id FK
        TEXT run_id
        TEXT state
    }
```

- DB 외래 키는 `runs → jobs`, `steer_deliveries → requests` 둘뿐입니다. 나머지 선은 `job_id`로 잇는 논리 관계입니다.
- `runs`는 `start`나 `resume` 한 번마다 한 줄입니다. `ops`는 작업마다 많아야 한 줄이어서 명령이 겹치지 않습니다.
- `steer_deliveries`는 `app-server` 작업을 처음 접수할 때 만듭니다.

## 그 밖의 표

| 표 | 내용 |
| --- | --- |
| `instances` | 살아 있는 세션을 가리는 정보(호스트·부팅·프로세스·시작 시각·폴더) |
| `waiters` | `wait`를 걸어 둔 프로세스 |
| `meta`·`instance_meta` | 변경 세대 번호 |
| `remote_jobs`·`remote_requests`·`remote_fences` | 원격 작업의 로컬 장부, 요청 확정 상태, 올려야 할 `fence` |
| `reconcile_cursor`·`reconcile_failures` | 정리기가 이어갈 자리와 항목별 연속 실패 수 |
| `migration_v2` | 옛 형식 이행 기록. 이행한 저장소에만 있습니다 |

## 늦거나 겹친 명령을 막는 값

| 값 | 언제 오르나 | 무엇을 막나 |
| --- | --- | --- |
| `revision` | 작업의 상태·책임·검토 지문·적용 결과 등이 바뀔 때, 트랜잭션마다 많아야 1 | 옛 화면을 보고 내린 명령 |
| `epoch` | 책임이 옮겨질 때 | 옛 책임 세션의 명령 |
| `fence` | 원격 작업의 `epoch`가 올랐을 때 | 원격에 늦게 닿은 옛 명령 |
| `request_id` | 호출한 쪽이 명령마다 새로 정합니다 | 같은 명령의 두 번 실행 |

같은 요청 ID를 같은 인자로 다시 보내면 저장된 결과를 돌려줍니다. 거부된 결과도 저장합니다. 인자가 다르면 종료 코드 2입니다.

## 자원 기록

하네스는 만들기 전에 `planned`로 적고, 만든 뒤 `live`, 치운 뒤 `released`로 바꿉니다. 이어가려고 남긴 작업 폴더는
`retained_for_resume`, 치우지 못한 것은 `error`입니다. 종류(`kind`)는 감독, 프로세스 묶음, 감시자, 일꾼, 검사, 작업 폴더,
worktree, 임시 폴더, 임시 폴더 자리입니다.

## 상태 폴더

| 경로 | 내용 |
| --- | --- |
| `harness.sqlite3` | 위의 표(WAL 방식) |
| `config.json` | 사용자가 적는 [설정](../api/settings.md#configjson) |
| `jobs/<작업>/instruction.json` | 접수한 지시서 |
| `jobs/<작업>/baseline.json` | 시작할 때의 파일 상태. 작업이 끝나면 지웁니다 |
| `jobs/<작업>/<실행>/` | 실행 원문. 아래 표 |
| `work/<작업>/tree/` | 일꾼의 작업 폴더. 실행이 끝나면 지우고, 이어갈 작업만 남깁니다 |
| `raw/<작업>/apply/`, `raw/<작업>/held/` | 적용 기록과 밀려난 원본 |
| `raw/<작업>/legacy-temps/` | 이행 때 보존한 옛 임시 파일과 그 출처를 적은 `manifest.json` |
| `obligations/<세션>.json` | 세션별 처분할 일 |
| `backups/` | 이행 전 백업 |

### 적용·이행의 저장 규칙

- 원본 폴더의 파일 교환은 두 부모 폴더를 링크 없이 연 채로 그 폴더 기준 이름으로 합니다. 부모를 확인한 뒤 경로 문자열로
  다시 부르지 않으므로, 확인과 교환 사이에 부모가 링크로 바뀌어도 대상 범위 밖에는 쓰지 않습니다. 열기가 막히면 충돌로 기록합니다.
- `obligations/<세션>.json`은 DB에서 다시 만들 수 있는 파생 파일입니다. 파일의 세대가 DB보다 높으면 게시를 건너뛰므로,
  `migrate --restore`는 배타 잠금 안에서 DB를 되돌리기 전과 뒤에 이 파일들만 지웁니다. 다음 게시가 복원된 DB의 세대로 새로 씁니다.
  파일이 없는 동안 DB를 읽지 못하면 목록은 빈 채로 경고(세대 없음)만 나옵니다.
- `legacy-temps/manifest.json`은 보존한 임시 파일마다 `source`·`preserved`·`sha256`을 적습니다. 이행을 다시 돌리면 이 목록을 읽어
  이미 옮긴 항목은 두고, 옮기지 못한 항목은 다시 모읍니다. 목록이 깨져 있으면 덮어쓰지 않고 오류로 멈춥니다.

실행 폴더의 파일:

| 파일 | 내용 |
| --- | --- |
| `input.txt` | 일꾼에게 준 지시문 |
| `command.json`·`permissions.json` | 실행 명령과 권한 표 |
| `stdout.jsonl`·`stderr.txt` | Codex 이벤트와 오류 원문 |
| `report.json`·`outputs/` | 일꾼의 보고와 상세 결과 |
| `changes.json`·`changes.patch`·`manifest.json` | 변경 묶음, 읽기용 패치, 보존 목록 |
| `check-N.*` | 하네스 검사의 결과와 출력 |
| `execution.json` | 하네스가 관찰한 실행 결과 |
