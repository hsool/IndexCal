# IndexCal 설치 및 운영 가이드

## 로컬 실행

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
SECRET_KEY=$(openssl rand -hex 32) COOKIE_SECURE=0 .venv/bin/flask --app 'indexcal:create_app()' run
```

위 명령은 로컬 개발용이다. 운영 시에는 고정된 비밀키를 사용한다. 전체 자료 조회와 원본 다운로드는 접속자 모두에게 공개되며 수정은 회사별 패스워드로 제한된다. 식별정보나 공개해서는 안 되는 자료를 업로드하지 않는다. HTTPS 또는 접근이 제한된 신뢰 네트워크에서 사용한다.

## Unraid Docker Manager

별도 Compose 서비스 없이 단일 이미지로 실행한다. Unraid 터미널에서 프로젝트를 준비하고 `docker build -t indexcal:local .`을 실행하거나 동일 태그의 빌드 이미지를 `docker save`/`docker load`로 이전한다. [Unraid 템플릿](../deploy/unraid/indexcal.xml)을 이용하거나 Docker Manager에서 다음 값을 직접 등록한다.

| 항목 | 값 |
|---|---|
| Repository | `indexcal:local` (호스트에 빌드/로드한 이미지) |
| Network | bridge |
| Container port | 8000/TCP |
| Host port | 8080 (사용 가능한 포트) |
| Path | `/mnt/user/appdata/indexcal` → `/data` (RW) |
| `SECRET_KEY` | `openssl rand -hex 32`로 만든 고유 값, 업그레이드 시 유지 |
| `COOKIE_SECURE` | HTTPS `1`, 신뢰된 LAN HTTP에만 `0` |
| `TRUSTED_HOSTS` | 필요 시 호스트 이름/IP 목록, 건강검진용 `127.0.0.1` 포함 |

이미지는 비루트 UID 99/GID 100으로 실행된다. 새 Appdata 폴더가 이 UID/GID로 쓰기 가능해야 한다. 기존 자료의 권한을 무분별하게 변경하지 않는다. WebUI는 `http://서버:8080/`. 실제 원격 이미지 공개/배포는 별도 작업이다.

### Docker 명령으로 검증

```bash
docker volume create indexcal-test-data
docker run -d --name indexcal-test -p 127.0.0.1:8080:8000 \
  -e SECRET_KEY="$(openssl rand -hex 32)" -e COOKIE_SECURE=0 \
  -v indexcal-test-data:/data indexcal:local
```

### 백업 및 복원

실행 중에도 SQLite backup API를 사용할 수 있다. 기존 백업 파일을 덮어쓰지 않는다.

```bash
docker exec IndexCal python -m indexcal.admin backup /data/backup-20261209.sqlite3
```

백업 및 비밀키를 제한된 별도 저장소에 복사한다. 복원은 서비스 종료 후 **새 Appdata 폴더/테스트 컨테이너**에서 먼저 검증한다. 백업 파일을 새 폴더의 `indexcal.sqlite3`로 복사하고 권한을 맞춘 후 기동한다. 원본 SHA-256, 보정 이력, 결과 재조회 및 재분석을 확인한다. SQLite는 스키마 버전 7로 초기화되며 기존 버전 1~5는 기동 시 누락된 배치 메모, 공개 상태, 원본의 배치 연결, 보정 비교 시나리오, 실험 지표 및 연구 기록 테이블을 순서대로 자동 갱신한 뒤, 버전 6은 배치별 설정 고정 테이블을 추가한다. 기동 시 성공한 과거 분석 중 기본 K-adj RSF 및 Soft-K 결과가 없는 항목을 자동 계산하여 별도 테이블에 보충한다. 최초 업데이트는 기존 분석 수에 비례하여 시간이 걸릴 수 있다. 원래 분석 JSON과 원본 CSV, 보정 이력은 유지하고 이미 보충된 결과를 다시 쓰지 않는다. 기존 재시도로 배치 연결이 사라진 이전 원본은 공개 조회하지 않고 DB에 보존한다. 업데이트 전에 백업을 권장하며, 갱신된 DB를 이전 이미지에서 직접 열지 않는다. 예상하지 못한 스키마는 기동 오류로 처리한다.

### 배치 공개 관리

회사 공용 비밀번호로 잠금을 해제한 사람은 배치를 숨기거나 다시 공개할 수 있다. 숨긴 배치의 상세, 원본 다운로드, 내보내기는 해당 회사의 유효한 수정 권한이 있는 세션에서만 가능하다. 삭제는 웹 작업 이력 및 조회/내보내기에서 영구 제외하는 논리 삭제로, 원본과 계산 데이터는 백업용으로 DB에 남는다. 이미 다른 접속자가 다운로드한 자료나 과거 복사본까지 회수하는 것은 아니다. 메모는 결과 CSV/Excel의 `batch_memo` 열에 함께 저장된다.

분실한 회사 비밀번호는 운영자만 서버에서 재설정할 수 있다.

```bash
docker exec -it IndexCal python -m indexcal.admin reset-password COMPANY_ID
```

### 운영자 웹 권한

운영자 웹 권한은 회사별 수정 권한과 분리되어 있으며 기본값은 비활성이다. 서버의 로컬 관리 명령에서만 운영자 비밀번호를 설정한다. 비밀번호를 명령행 인수나 환경 변수에 넣지 않으며 두 번의 숨김 프롬프트로 입력한다.

```bash
docker exec -it IndexCal python -m indexcal.admin set-operator-password
```

비밀번호를 새로 설정하면 기존 운영자 세션 권한이 모두 무효화된다. 운영자 웹 접근을 사용하지 않거나 즉시 철회하려면 다음 명령을 실행한다.

```bash
docker exec IndexCal python -m indexcal.admin disable-operator
```

비활성화는 저장된 운영자 비밀번호 해시를 제거하고 기존 운영자 세션 권한을 무효화한다. 회사별 비밀번호와 수정 세션에는 영향을 주지 않는다.

공동 등록은 배치별 검토 완료 후 명시적으로 선택한 자료에만 적용된다. 원본의 기록이나 결과가 수정되어도 등록된 사본은 변경되지 않는다. 사본 철회 또는 원본 배치 숨김/삭제 시 해당 사본과 이를 포함한 저장 비교가 공동 조회에서 제외된다. 원본 재공개만으로 철회된 사본이 다시 게시되지는 않는다. 공통 설정 확정과 재계산은 별도 작업이며, 기존 분석 결과를 덮어쓰지 않는다. DB 백업은 연구노트·공동 사본·설정 및 비교 판본·운영자 자격 정보를 함께 보관하므로 기존 백업과 동일하게 보호한다.

## 검증

```bash
.venv/bin/pip install pytest playwright
.venv/bin/playwright install chromium
.venv/bin/pytest -q
INDEXCAL_SAMPLE_DIR=/path/to/local/samples .venv/bin/pytest -q
.venv/bin/python tools/reference/compare.py /path/to/local/samples --output data/verification.json
docker build -t indexcal:local .
.venv/bin/python tools/smoke_docker.py /path/to/local/samples/LOG_123_CH1_20261208_170000.csv --image indexcal:local
```

실측 자료는 저장소에 포함하지 않는다. `INDEXCAL_SAMPLE_DIR` 없이 실행하면 합성 자료 기반 테스트는 수행하되 실측 자료 전용 E2E·통합·standalone 테스트는 건너뛴다. 비교 스크립트는 제공받은 4 LOG/FIT 쌍과 알려진 UTC 글리치 행을 대상으로 한다. v6와 실제 FIT의 차이는 원인과 값이 포함된 로컬 JSON 보고서에 기록된다. [수치 검증 및 처리 정책](numerics.md) 참고.
