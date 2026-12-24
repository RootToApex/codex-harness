# 작업 상태

상태 그림은 [README](../../README.md#작업-상태)에 있습니다. 여기에는 뜻, 옮겨 가는 조건, 판정 규칙을 적습니다.
`applied`·`closed`·`cancelled` 셋이 끝 상태입니다. 실행 자리는 `running`만 차지합니다.

## 상태와 갈 수 있는 곳

| 상태 | 뜻 | 다음 상태 |
| --- | --- | --- |
| `queued` | 접수됨. 감독이나 자리를 기다림 | `running`, `awaiting_continue`·`failed`(감독을 띄우지 못함), `cancelled` |
| `running` | 준비·실행·보존·검사 중 | `review_ready`, `awaiting_input`, `awaiting_continue`, `failed`, `cancelled` |
| `awaiting_input` | 일꾼이 질문하고 멈춤 | `queued`(`resume`), `failed`(이어갈 자료가 없음), `closed`, `cancelled` |
| `awaiting_continue` | 일부만 끝났거나 멈춤. 이어갈 수 있음 | `queued`(`resume`), `failed`(이어갈 자료가 없음), `applied`(부분 적용), `apply_interrupted`, `closed`, `cancelled` |
| `review_ready` | 실행이 끝나 검토를 기다림 | `applied`, `apply_interrupted`, `closed`, `cancelled` |
| `failed` | 이어갈 수 없는 실패 | `closed`, `cancelled` |
| `apply_interrupted` | 적용이 중간에 멈춤 | `applied`, 적용 전 상태 |
| `applied` | 원본에 적용됨 | 끝 |
| `closed` | 적용 없이 처분됨 | 끝 |
| `cancelled` | 취소됨 | 끝 |

- `running`의 취소는 요청을 먼저 기록하고 프로세스를 회수한 뒤 `cancelled`가 됩니다. 다른 상태는 바로 바뀝니다.
- 옛 형식에서 이행한 작업에는 `awaiting_resume`이 있을 수 있습니다. 새로 생기지 않습니다.
- 이행 때 적용 여부를 확인하지 못한 `apply_interrupted` 작업은 `apply`·`close`·`cancel`로도 풀 수 있습니다.

## 닫는 이유

| `--outcome` | 쓸 수 있는 상태 | 조건 |
| --- | --- | --- |
| `accepted` | `review_ready` | 변경이 하나도 없는 작업. 조사 결과를 받아들일 때 씁니다 |
| `rejected` | `review_ready`·`awaiting_*` | |
| `superseded` | `review_ready`·`awaiting_*`·`failed` | `--successor`. 후속 지시서의 `parent_job_id`가 닫을 작업이어야 합니다 |
| `failure_acknowledged` | `failed` | |

## 실행이 끝났을 때의 판정

위에서부터 먼저 맞는 것을 씁니다.

| 관찰한 것 | 상태 |
| --- | --- |
| 취소 요청 | `cancelled` |
| 정상 완료, 필수 하네스 검사 통과 | `review_ready` |
| 정상 완료, 필수 하네스 검사 실패 | `awaiting_continue`(`checks_failed`) |
| 일꾼의 질문 | `awaiting_input` |
| 부분 완료, 막힘, 시간 초과, 사용 한도, 일시 오류, 보고 형식 오류 | `awaiting_continue` |
| 범위 위반, 스레드 불일치, 이벤트 형식 오류, 그 밖의 실패 | `failed` |

`awaiting_*`가 되려면 Codex 스레드, 작업 폴더, 변경 지문이 모두 남아 있어야 합니다. 하나라도 없으면 `failed`입니다.
감시자가 식별하기 전에 끝났으면 식별만 건너뛰고 남긴 결과로 판정합니다. 끝나는 중일 수 있어 최대 1초 기다리고,
그래도 끝나지 않았는데 식별하지 못하면 `failed`입니다.
감독이 죽은 작업은 정리기가 같은 기준으로 `awaiting_continue`나 `failed`로 가릅니다.
