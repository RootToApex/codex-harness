# codex-harness 문서

기본값·SQL·JSON 형식의 정본은 코드입니다. 문서와 코드가 다르면 코드가 맞고 문서를 고칩니다.

| 문서 | 내용 |
| --- | --- |
| [policy/isolation.md](policy/isolation.md) | 두 모드의 권한, 비밀 파일 제외, 도구 차단, 보장하지 않는 것 |
| [policy/apply.md](policy/apply.md) | 검사, 내용 검사, 적용 방법, 멈춘 적용의 복구 |
| [policy/responsibility.md](policy/responsibility.md) | 책임 세션, 처분할 일, 세션 훅, 인수, 무엇을 지우나 |
| [sa/overview.md](sa/overview.md) | 구성도, 모듈의 책임, 시험 구조 |
| [sa/run-flow.md](sa/run-flow.md) | 감독의 단계, 전송 방식, 정리기, 검색 중계, 원격 실행 |
| [erd/store.md](erd/store.md) | DB 표, 겹친 명령을 막는 값, 상태 폴더의 파일 |
| [erd/state.md](erd/state.md) | 작업 상태, 닫는 이유, 실행 뒤 판정 |
| [api/cli.md](api/cli.md) | 명령, 필수 인자, 종료 코드 |
| [api/instruction-report.md](api/instruction-report.md) | 지시서, 보고, 외부 검증 증거의 형식 |
| [api/settings.md](api/settings.md) | 환경 변수, 설정 파일, 설치기, 상태줄, 사용량 도구 |

## 읽는 순서

- **처음 씁니다**: [README](../README.md) → [지시서와 보고](api/instruction-report.md) → [명령](api/cli.md)
- **막힌 작업을 풉니다**: [작업 상태](erd/state.md) → [책임과 정리](policy/responsibility.md) → [검토와 적용](policy/apply.md)
- **코드를 고칩니다**: [구성](sa/overview.md) → [실행 흐름](sa/run-flow.md) → [작업 저장소](erd/store.md)
