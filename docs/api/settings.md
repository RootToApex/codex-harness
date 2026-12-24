# 설정과 도구

## 환경 변수

| 이름 | 기본값 | 내용 |
| --- | --- | --- |
| `HARNESS_STATE_DIR` | `~/.local/state/codex-harness` | 상태 폴더 |
| `HARNESS_WORKER_HOME` | `~/.codex-worker` | 일꾼 전용 Codex 홈 |
| `HARNESS_CODEX_CMD` | 없음 | Codex 실행 명령. JSON 문자열 배열 |
| `HARNESS_MAX_WORKERS` | 상한 없음 | 동시 실행 수(1~16) |
| `HARNESS_IDLE_TIMEOUT` | 조사 600초, 수정 900초 | 이벤트가 없을 때의 제한 |
| `HARNESS_TOTAL_TIMEOUT` | 조사 1800초, 수정 3600초 | 실행 전체의 제한 |
| `HARNESS_CHECK_TIMEOUT` | 600초 | 하네스 검사 하나의 제한 |
| `HARNESS_TMP_BASE` | `/private/tmp` | 임시 폴더 자리를 둘 곳. 시험용 |
| `HARNESS_CONTENT_RULES` | `~/.config/codex-harness/content-rules.json` | 내용 검사 설정 파일 |

Codex 명령은 `HARNESS_CODEX_CMD`, 상태 폴더의 `codex_cmd.json`, `~/.local/bin/codex` 순서로 찾습니다.
상한을 두지 않아도 임시 폴더 자리가 열여섯이라 그보다 많이 돌지 않습니다.

## config.json

상태 폴더에 둡니다. 없으면 기본값을 씁니다.

| 키 | 내용 |
| --- | --- |
| `hub_roots` | 다른 후보가 없을 때 책임을 이어받을 세션의 폴더. 절대 경로 배열. 기본은 `~/work` |
| `remote_hosts` | 원격 기기 |
| `remote_dir_map` | 원격 폴더와 로컬 폴더의 앞부분 대응. 긴 것부터 맞춥니다. 기본은 `~/projects` → `~/work/projects` |

### 원격 기기

```json
{
  "remote_hosts": {
    "HOST": {
      "ssh": ["ssh", "-o", "ConnectTimeout=5", "HOST"],
      "harness": ["/path/to/python3", "/path/to/codex-harness/harness.py"]
    }
  },
  "remote_dir_map": {"~/projects": "~/work/projects"}
}
```

`HOST`는 정한 이름으로 바꿉니다. 비밀번호를 묻지 않고 접속되는 SSH 설정이 먼저 있어야 합니다.

## 내용 검사 설정

```json
{
  "private_terms": ["공개하면 안 되는 낱말"],
  "devices": ["기기 별명"],
  "exempt": {}
}
```

`exempt`에는 `{"/대상/폴더": [{"category": "ai_tool", "reason": "이유"}]}`처럼 폴더마다 풀 분류와 이유를 적습니다.
형식이 틀리면 적용을 거부합니다. 규칙은 [내용 검사](../policy/apply.md#내용-검사)에 있습니다.

## 설치기

`python3 tools/install_v2.py`가 아래를 바꿉니다. 훅 설정과 상태줄은 바꾸기 전에 `~/.claude/backups`에 백업합니다.
상태줄 스크립트가 없으면 새로 만듭니다. 되돌릴 때 쓸 설치 기록은 `~/.claude/backups/harness-v2-install.json`에 남깁니다.
`statusLine` 등록은 하지 않으므로 상태줄 스크립트를 직접 연결해야 보입니다. 이미 있는 스크립트의 모양이 예상과 다르면 고치지 않고 멈춥니다.

| 대상 | 바꾸는 것 |
| --- | --- |
| `~/.claude/settings.json` | 세션 훅 세 개 |
| `~/.claude/statusline/usage-status.sh` | 상태줄에 작업 요약 한 줄 |
| `~/.codex-worker` | 일꾼 지침과 설정. 인증은 `~/.codex/auth.json`으로 가는 링크 |
| `~/Library/LaunchAgents/com.codex-harness.reconcile.plist` | 60초마다 도는 정리기 |

| 인자 | 효과 |
| --- | --- |
| `--dry-run` | 바꿀 것만 표로 보입니다 |
| `--uninstall` | 되돌립니다. 설치 뒤 상태줄을 직접 고쳤으면 멈춥니다. 상태 폴더와 일꾼 홈은 남깁니다 |
| `--reconciler-only` | 정리기만. 원격에서 실행만 맡는 기기에 씁니다 |

`tools/launchd/install.sh <Python 절대 경로> <상태 폴더 절대 경로>`는 설치기 없이 정리기만 launchd에 등록하고, `tools/launchd/uninstall.sh`는 그것을 내리고 plist를 지웁니다.

일꾼 홈만 따로 만들 때는 `python3 setup_worker_home.py [HOME] [--dry-run] [--update]`를 씁니다. 일꾼 지침의 버전이 저장소와 다르면
`start`가 종료 코드 2로 거부하므로 `--update`로 맞춥니다. 직접 고친 `config.toml`은 덮어쓰지 않고 경고만 합니다.

`tools/hooks/brain_guard.py`는 설치기가 등록하지 않습니다. 세션이 brain 기록 DB를 `sqlite3`로 열거나 인계 폴더(`~/Documents/handoff`)와 Claude 메모리 폴더(`~/.claude/projects/*/memory`)를 `grep`·`rg`로 뒤지는 것을 막는 훅이며,
쓰려면 `settings.json`의 PreToolUse(Bash)에 직접 넣습니다. 실수를 막는 용도이지 보안 경계가 아닙니다.

## 상태줄

`tools/status_line.py`는 표준 입력의 `session_id`로 그 세션의 작업을 한 줄로 요약합니다. DB를 읽기만 하고, 읽지 못해도
종료 코드 0으로 끝납니다. 1초가 넘으면 출력 없이 멈춥니다. `--json`을 주면 같은 값을 JSON으로 냅니다.

| 표시 | 뜻 |
| --- | --- |
| `▶`·`⏸` | 실행 중, 대기 중 |
| `❓`·`🔁` | 답이 필요함, 이어갈 수 있음 |
| `📋` | 처분할 것(`review_ready`·`failed`·`apply_interrupted`) |
| `주인 없음` | 책임 세션이 없는 작업 |
| `원격미확정`·`정리실패` | 확인이 필요한 원격 요청과 정리 항목 |
| `고아`·`처분 기록 불가` | 책임 세션이 사라진 작업, 처분할 일을 저장하지 못한 경우 |
| `스레드 누적` | 그 Codex 스레드가 지금까지 쓴 토큰. `새`는 캐시를 뺀 입력 |
| `종료훅 오류` | 답변 종료 훅이 실패한 적이 있습니다. 3일 뒤 사라집니다 |
| `실행 자리 막힘`·`격리 점검 필요` | 임시 폴더 자리 문제, 격리 시험을 다시 할 때 |

## 토큰 사용량

`python3 tools/claude_usage_report.py [--root DIR] [--days N] [--json]`은 Claude Code 대화 기록의 토큰 수를 모아 보여 줍니다.
기본은 `~/.claude/projects`의 최근 21일입니다. 날짜는 한국 시간 자정에 바뀝니다. 세션 폴더의 `subagents/` 아래 기록도 세고,
여러 파일에 겹친 메시지는 한 번만 셉니다. 파일을 바꾸지 않습니다.
