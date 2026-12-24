# 지시서와 보고

형식의 정본은 `schemas/instruction.schema.json`과 `schemas/report.schema.json`입니다. 바로 쓸 수 있는 예는
[수정 지시서](../../examples/instruction-edit.json)와 [조사 지시서](../../examples/instruction-research.json)입니다.

## 지시서

| 칸 | 내용 |
| --- | --- |
| `schema_version` | `"1"` |
| `title`, `axis`, `goal` | 제목, 분류, 목표 |
| `acceptance_criteria` | 완료 기준. 하나 이상. 보고에서 순서대로 `C1`, `C2`로 부릅니다 |
| `mode` | `research` 또는 `edit` |
| `model`, `model_reason`, `reasoning_effort` | 모델, 고른 이유, `low`·`medium`·`high`·`xhigh`·`max` |
| `target_dir` | 대상 폴더의 절대 경로. 링크는 안 됩니다 |
| `read_scope`, `write_scope` | `target_dir` 기준 상대 경로. `*` 같은 묶음 표현과 `..`는 안 됩니다 |
| `read_exclude` (생략 가능) | 읽기 범위에서 뺄 경로. 실행 중에 계속 바뀌는 폴더를 적습니다 |
| `inputs`, `related_decisions` | 참고 자료, 관련 결정(`id`, `text`) |
| `prohibitions`, `fixed_decisions`, `worker_discretion` | 금지, 이미 정한 것, 일꾼이 정해도 되는 것 |
| `checks` | 검사 목록. 아래 표 |
| `report_requirements` | 보고에 바라는 것 |
| `parent_job_id` | 이어받는 작업의 ID 또는 `null` |
| `empty_reasons` | 빈 목록으로 둔 칸의 이유 |
| `transport` (생략 가능) | `exec`(기본) 또는 `app-server` |
| `content_exempt` (생략 가능) | [내용 검사](../policy/apply.md#내용-검사)에서 뺄 분류와 이유 |

- 모르는 칸이 있으면 거부합니다.
- 빈 목록은 `empty_reasons`에 칸 이름과 이유를 적어야 합니다. `related_decisions`·`read_exclude`·`content_exempt`는 예외입니다.
- 조사 모드의 `write_scope`는 비웁니다.
- 모델을 자동으로 고르거나 바꾸지 않습니다. 모델 이름이 비면 접수하지 않고, 쓸 수 없는 모델이면 실행에서 실패합니다.
- 대상 폴더는 상태 폴더나 일꾼 홈과 겹칠 수 없습니다.

### `checks`

| 칸 | 내용 |
| --- | --- |
| `id`, `expected` | 이름과 기대 결과 |
| `command`, `cwd` | 인자 배열과 실행 폴더 |
| `required` | 적용의 조건인지 |
| `actor` | `worker`·`harness`·`hub`·`ci`. 뜻은 [검사](../policy/apply.md#검사)에 있습니다 |

`harness` 검사는 수정 모드에서만 씁니다. `command`의 첫 값은 있는 실행 파일의 절대 경로여야 하고, 스크립트는 해석기를 앞에 둡니다.
`cwd`는 읽기 범위 안의 폴더입니다.

## 보고

일꾼은 정해진 JSON으로 답합니다. 모든 칸이 필수이며 없으면 빈 목록이나 `null`을 씁니다.

| 칸 | 내용 |
| --- | --- |
| `schema_version` | `2` |
| `status` | `completed`·`partial`·`blocked`·`failed` |
| `summary`, `findings`, `observations` | 요약, 알아낸 것, 지시 밖에서 본 것 |
| `criteria_results` | 기준별 충족 여부와 근거 |
| `blocking_questions`, `blockers` | 답이 필요한 질문, 막힌 것 |
| `remaining_work`, `extension_request` | 남은 일, 시간 연장 요청 |
| `files_read`, `files_changed`, `checks`, `sources` | 읽고 바꾼 파일, 돌린 검사, 출처 |
| `uncertainties` | 확인하지 못한 것 |

- `completed`는 기준을 모두 충족하고 질문·남은 일·막힌 것이 없을 때만 씁니다. `partial`에는 남은 일이, `blocked`에는 질문이나
  막힌 것이 있어야 합니다. 어긋나면 보고 형식 오류로 보고 `awaiting_continue`가 됩니다.
- 긴 결과는 `outputs/`에 파일로 둡니다. 100 MiB와 1,000개를 넘으면 형식 오류입니다.
- `files_changed`와 `checks`는 일꾼의 주장입니다. 적용 판단에는 하네스가 비교한 변경과 직접 돌린 검사를 씁니다.

## 외부 검증 증거

`hub`·`ci` 검사는 `apply`나 `close`의 `--verification`에 JSON 파일로 줍니다. 명령을 실행하지 않고 값만 대조합니다.
`id`와 `command`는 지시서의 검사와 똑같아야 하고 `source`와 `environment`는 비울 수 없습니다.
`exit_code`가 0이고 `passed`가 참이며 `error`가 없거나 비어 있어야 충족입니다.

```json
{
  "job_id": "JOB_ID",
  "change_hash": "SHA256",
  "checks": [
    {
      "id": "integration",
      "actor": "ci",
      "source": "https://ci.example.com/run/1",
      "environment": "ubuntu",
      "command": ["make", "test"],
      "exit_code": 0,
      "passed": true
    }
  ]
}
```

`close --outcome accepted`의 증거에는 `run_id`와 `artifact_hash`도 넣습니다. 값은 `result`의 응답에 있습니다.
