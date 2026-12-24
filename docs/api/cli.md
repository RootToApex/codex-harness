# 명령

`python3 harness.py <명령>`으로 부릅니다. 응답은 JSON 한 줄입니다(`migrate`만 표). 인자의 정본은 `python3 harness.py <명령> --help`입니다.

## 조회

| 명령 | 돌려주는 것 |
| --- | --- |
| `status [JOB] [--request-id ID]` | 작업 하나, 전체 목록, 또는 요청 하나의 처리 상태 |
| `progress JOB` | 단계와 남은 시간 |
| `result JOB` | 보고 요약, 변경 지문, 검사 결과, 파일 위치 |
| `obligations [--session SID]` | 처분할 일 전체 |
| `wait JOB [--timeout 초] [--brief]` | 작업이 멈추거나 끝날 때까지 기다린 뒤 결과 |
| `materialize JOB --dest NEW [--change-hash SHA] [--allow-drift]` | 변경을 적용한 사본. 원본은 그대로입니다 |

- `wait`는 `start`·`resume` 직후 백그라운드로 겁니다. `status`를 되풀이해 부르지 않습니다. 시간이 다 돼도 작업은 계속 돕니다.
- `progress`의 `phase`는 `queued`·`preparing`·`running`·`preserving`·`checking`·`finished`입니다. `tool_count_complete`가
  `false`면 도구 수를 일부만 센 것입니다.
- `materialize`의 `--dest`는 아직 없는 경로여야 하고 원본·상태 폴더·일꾼 홈과 겹치지 않아야 합니다. 원본이 시작 때와
  다르면 `drift_paths`와 함께 거부합니다. `--allow-drift`는 그 파일을 시작 때 내용으로 채웁니다.
- `status --json`은 받기만 하고 효과가 없습니다. 응답은 늘 JSON입니다.

## 바꾸는 명령

| 명령 | 하는 일 |
| --- | --- |
| `start --instruction FILE` | 작업 접수. 실행은 백그라운드에서 합니다 |
| `resume JOB --input FILE` | 답변이나 추가 지시를 주고 이어서 실행 |
| `steer JOB --input FILE --expect-run RUN` | 실행 중인 `app-server` 작업에 자료 전달 |
| `result JOB --reviewed SHA` | 그 변경을 검토했다고 기록 |
| `apply JOB --reviewed-hash SHA [--verification FILE] [--partial --remaining dropped\|successor:JOB --note TEXT]` | 검토한 변경을 원본에 적용 |
| `recover-apply JOB (--resume \| --rollback)` | 멈춘 적용을 마저 하거나 되돌림 |
| `close JOB --outcome 이유 [--successor JOB] [--note TEXT] [--verification FILE]` | 적용 없이 처분 |
| `cancel JOB --reason TEXT` | 취소하고 프로세스 회수 |
| `take JOB` | 책임을 지금 세션으로 옮김 |

- 모두 `--request-id`가 필수입니다. `start` 말고는 `--expect-revision`도 필수입니다. `--expect-epoch`는 생략하면 1이고
  `steer`에서는 필수입니다.
- 두 값은 직전 응답의 `revision`과 `responsible.epoch`에서 읽습니다. 검토를 기록하면 `revision`이 오르므로 `apply`에는
  그 응답의 값을 씁니다.
- 응답이 끊겨 다시 보낼 때는 같은 ID와 인자를, 거부된 뒤 다시 시도할 때는 새 ID를 씁니다.
- 실행이 안 끝났거나 이어갈 수 있는 작업이 있는데 같은 세션이 같은 지시서를 또 `start`하면 새로 만들지 않고 기존 작업을 `deduplicated: true`로 돌려줍니다.
- `start`의 지시서와 `resume`의 입력은 한 번만 읽습니다. 요청 지문, 검증, 실행 입력이 모두 그 내용을 쓰므로 접수 중에 파일이
  바뀌어도 서로 어긋나지 않습니다.
- Claude Code 세션의 환경 변수(`CLAUDE_CODE_SESSION_ID`, `CLAUDE_PID`)로 책임 세션을 확인합니다. `wait`도 이 값이 필요합니다.
- `close`의 `--note`는 `superseded`가 아니면 필수입니다. `superseded`에는 대신 `--successor`를 줍니다.
- `close`·`cancel`·`apply`의 `--keep-current`·`--ack-files`는 옛 형식에서 이행한 작업에만 씁니다.
- `handoff`는 폐지됐습니다. 부르면 거부합니다.

`steer`의 입력 파일은 16 KiB 이하의 JSON입니다.

```json
{"criterion_ids": ["C1"], "paths": ["README.md"], "note": "빠진 항목을 채운다"}
```

`paths`는 생략할 수 있습니다. 적는다면 지시서의 읽기·쓰기 범위 안이어야 합니다.

## 운영 명령

| 명령 | 하는 일 |
| --- | --- |
| `reconcile [--once]` | 정리기를 한 번 돌립니다. 보통 launchd가 부릅니다 |
| `migrate [--dry-run] [--restore FILE] [--wait-seconds 초]` | 옛 저장소 형식을 백업한 뒤 바꿉니다. `--dry-run`은 계획만 보입니다. 옛 적용이 대상 폴더에 남긴 임시 파일은 상태 폴더로 옮깁니다. `--restore FILE`은 지금 작업 DB 전체를 그 백업으로 바꾸며, 바꾸기 전의 DB는 `backups/`에 따로 남깁니다 |
| `remote HOST [--local-dir DIR] <명령>` | 다른 기기의 하네스에 명령을 보냅니다 |

원격에서 되는 명령은 `start`·`wait`·`status`·`result`·`resume`·`apply`·`recover-apply`·`close`·`cancel`·`take`와, 접수가
확정되지 않은 `start`를 다루는 `cancel-request`·`take-request`입니다. `_`로 시작하는 명령과 `fence`는 하네스가 스스로 부릅니다.

## 종료 코드

| 코드 | 뜻 | 보통 할 일 |
| --- | --- | --- |
| 0 | 명령 성공. 실패한 작업을 조회한 것도 성공입니다 | `state`를 봅니다 |
| 1 | 내부 오류, 감독을 띄우지 못했거나 사라짐 | `reason`을 보고 `status`로 확인 |
| 2 | 인자·형식 오류, 그 상태에서 할 수 없는 명령, 책임 세션이 아님 | 인자나 순서를 고칩니다 |
| 3 | `wait` 시간 초과, 저장소 이행 중, 원격 결과 미확정 | 기다렸다가 다시 확인 |
| 4 | `revision`·`epoch`·지문이 다름, 범위·비밀·내용 검사 위반, 검증 부족, 적용 충돌 | 최신 상태를 다시 읽고 판단 |
| 5 | 저장소 오류. 응답에 `storage_error`가 있습니다 | 디스크와 권한 확인 |

`wait`는 감독이 없어 보이면 작업을 다시 읽습니다. 상태·실행·감독이 그대로일 때만 `supervisor_lost`와 1을 돌려주고, 달라졌으면
새 상태로 판단합니다.

작업의 성패는 종료 코드가 아니라 `state`와 `reason`으로 판단합니다.
