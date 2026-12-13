# IndexCal 설치 및 운영 가이드

## 로컬 실행

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
SECRET_KEY=$(openssl rand -hex 32) COOKIE_SECURE=0 .venv/bin/flask --app 'indexcal:create_app()' run
```

위 명령은 Python 3.12 기반 로컬 개발용이다. 기본 데이터 경로는 `./data`다. 공개 배치의 결과와 원본, 활성 공동 사본은 사이트에 접속할 수 있는 방문자가 읽을 수 있다. 숨긴 배치는 해당 회사의 수정 권한이 필요하다. 회사별 수정 비밀번호와 공동 설정 운영자 비밀번호는 별개이며, 비공개 자료나 식별정보를 공개 배치에 올리지 않는다. 운영 접속은 HTTPS 또는 접근이 제한된 신뢰 네트워크에서만 허용한다.

## Unraid Docker Manager

별도 DB나 Compose 서비스 없이 단일 이미지로 실행한다. 최신 체크아웃 기준으로 `docker build -t indexcal:local .`을 실행하거나 `docker save`/`docker load`로 이미지를 이전한다. 게시 이미지를 사용하는 환경은 해당 변경이 들어간 GHCR 태그나 다이제스트를 선택한다. 저장소 코드가 바뀌어도 기존 이미지에는 새 설정이 자동으로 반영되지 않는다. [Unraid 템플릿](../deploy/unraid/indexcal.xml)을 이용하거나 Docker Manager의 **Add Container / Edit** 화면에서 다음 값을 등록한다.

| 항목 | 값 |
|---|---|
| Repository | `indexcal:local` (호스트 빌드/로드), 또는 `ghcr.io/hsool/indexcal:<배포 태그>` |
| Network | bridge |
| Port | **Host `8080` → Container `8000/TCP`**. 사용 중이면 호스트 포트만 변경 |
| Path | **Host `/mnt/user/appdata/indexcal` → Container `/data`**, Read/Write |
| WebUI | 행에 지정한 포트로 `http://<Unraid 호스트>:8080/`, 또는 HTTPS 리버스 프록시 주소 |

다음 값은 Docker의 **Variable**로 설정한다(`Path`/`Port` 유형과 구분). `SECRET_KEY`와 `OPERATOR_PASSWORD`는 Unraid에서 마스킹한다.

| Key | 필수 여부·기본값 | 설정 방법 |
|---|---|---|
| `SECRET_KEY` | **필수**, 기본값 없음 | `openssl rand -hex 32`로 생성한 고유 값. 기존 세션을 유지하려면 재생성·업그레이드 시 같은 값 사용 |
| `OPERATOR_PASSWORD` | 선택 | 공동 설정 운영자 비밀번호(8~256자). 미지정은 기존 DB 설정 유지, 명시적 빈 값은 비활성화. [운영자 웹 권한](#운영자-웹-권한) 참고 |
| `COOKIE_SECURE` | 이미지 기본 `1`; Unraid 템플릿 기본 `0` | HTTPS는 `1`. 제한된 신뢰 LAN에서 직접 HTTP를 사용할 때만 `0` |
| `TRUSTED_HOSTS` | 선택, 기본 미제한 | 허용할 호스트 이름/IP를 쉼표로 구분. 설정할 때 WebUI 호스트 및 컨테이너 상태 확인용 `127.0.0.1` 포함 |
| `WRITE_GRANT_TTL_SECONDS` | 선택, `28800` (8시간) | 회사 수정 및 운영자 권한 만료 시간. 초 단위 정수 `1`~`86400` |
| `DATA_DIR` | 이미지 기본 `/data` | 일반적으로 변경하지 않는다. 변경 시 Path의 컨테이너 대상과 일치시킨다 |

컨테이너는 비루트 **UID 99/GID 100**으로 실행된다. 새 Appdata 디렉터리는 이 사용자에게 쓰기 가능해야 한다. 기존 데이터 경로의 권한을 무분별하게 변경하지 않는다. `/data/indexcal.sqlite3`에 원본 LOG, 분석·보정 결과, 공동 사본 및 판본 이력이 저장되므로 컨테이너를 교체해도 같은 마운트를 유지한다. 컨테이너의 `/healthz`는 DB 접근 상태를 확인한다.

### 일반 Docker 실행 예시 (HTTPS 프록시 뒤)

호스트의 `/srv/indexcal`을 먼저 준비하고 컨테이너 UID/GID가 쓸 수 있게 한다. 아래 `--env-file`은 권한을 제한한 로컬 파일로, 실제 `SECRET_KEY`와 필요한 선택 변수만 넣고 저장소에 커밋하지 않는다.

```bash
docker build -t indexcal:local .
docker run -d --name IndexCal --restart unless-stopped \
  -p 127.0.0.1:8080:8000 \
  --mount type=bind,src=/srv/indexcal,dst=/data \
  --env-file /path/to/private/indexcal.env \
  indexcal:local
curl --fail http://127.0.0.1:8080/healthz
```

이 예시는 호스트의 프록시 또는 로컬 점검만 접근할 수 있도록 루프백에 바인딩한다. Unraid WebUI로 신뢰 LAN에서 직접 HTTP 접속하는 경우에는 공개 범위를 LAN으로 제한하고 `COOKIE_SECURE=0`을 명시한다.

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

백업 및 비밀키를 제한된 별도 저장소에 복사한다. 복원은 서비스 종료 후 **새 Appdata 폴더/테스트 컨테이너**에서 먼저 검증한다. 백업 파일을 새 폴더의 `indexcal.sqlite3`로 복사하고 권한을 맞춘 후 기동한다. 원본 SHA-256, 보정 이력, 결과 재조회 및 재분석을 확인한다.

SQLite는 스키마 버전 8로 초기화되며 기존 버전은 순서대로 갱신된다. v7→v8에서는 각 배치의 최신 연구노트에 적힌 메모와 기존 배치 메모를 **자유 메모 한 칸**으로 한 번 합친다. 두 내용이 같으면 한 번만, 다르면 연구노트 메모 다음에 빈 줄을 두고 기존 배치 메모를 붙인다. 새 메모 테이블은 만들지 않고, 기존 연구노트 판본·등록된 공동 사본·원본 LOG와 기존 분석값은 그대로 둔다. 갱신된 DB를 이전 이미지로 직접 열지 말고, 되돌려야 하면 업데이트 전 백업을 별도 경로에 복원한다.

기동 시 성공한 과거 분석 중 기본 K-adj RSF 및 Soft-K 결과가 없는 항목을 별도 테이블에 보충할 수 있다. 최초 업데이트는 기존 분석 수에 비례하여 시간이 걸릴 수 있다. 원래 분석 JSON과 원본 CSV, 보정 이력은 유지하고 이미 보충된 결과를 다시 쓰지 않는다. 기존 재시도로 배치 연결이 사라진 이전 원본은 공개 조회하지 않고 DB에 보존한다. 예상하지 못한 스키마는 기동 오류로 처리한다.

### 회사·공동 자료의 접근 권한

회사 공용 비밀번호로 잠금을 해제한 사람은 배치를 숨기거나 다시 공개할 수 있다. 숨긴 배치의 상세, 원본 다운로드, 내보내기는 해당 회사의 유효한 수정 권한이 있는 세션에서만 가능하다. 삭제는 웹 작업 이력 및 조회/내보내기에서 영구 제외하는 논리 삭제로, 원본과 계산 데이터는 백업용으로 DB에 남는다. 이미 다른 접속자가 다운로드한 자료나 과거 복사본까지 회수하는 것은 아니다. 메모는 결과 CSV/Excel의 `batch_memo` 열에 함께 저장된다.

- 회사 범위의 비교 저장·설정 확정·재계산에는 해당 회사의 수정 권한이 필요하다.
- 방문자는 활성 공동 사본을 읽고 계산을 미리 볼 수 있다. 유효한 회사 수정 권한 또는 운영자 권한으로 공동 비교를 저장할 수 있다.
- 공동 설정 확정과 공동 재계산은 운영자만 할 수 있다. 운영자 권한만으로 다른 회사의 숨긴 배치 조회·수정이나 타사 사본 철회가 가능해지지 않는다.

분실한 회사 비밀번호는 운영자만 서버에서 재설정할 수 있다.

```bash
docker exec -it IndexCal python -m indexcal.admin reset-password COMPANY_ID
```

### 운영자 웹 권한

운영자 웹 권한은 회사별 수정 권한과 분리되어 있으며 기본값은 비활성이다. Unraid Docker Manager의 IndexCal 편집 화면에서 `OPERATOR_PASSWORD`(Variable, 비밀번호 마스킹) 값을 설정하고 Apply하면 컨테이너 기동 시 비밀번호를 해시로 저장한다. 웹 우측 상단의 **설정(톱니) → 공동 설정 운영자**에서 해당 비밀번호로 잠금을 해제하거나 다시 잠근다.

- 같은 비밀번호로 재시작하면 기존 해시와 로그인 권한을 유지한다(세션 만료 시간은 그대로 적용).
- 비밀번호를 변경하고 Apply하면 이전 운영자 로그인은 모두 무효화된다.
- 값을 명시적으로 빈 문자열로 설정하고 Apply하면 운영자 웹 접근을 비활성화한다. 변수 자체를 제거하면 DB의 기존 설정을 유지한다.
- Docker 관리자는 컨테이너 환경변수의 원문을 볼 수 있으므로 Docker 관리 화면 및 설정 파일 접근을 제한한다. 회사별 수정 비밀번호에는 영향이 없다.

환경변수를 지정하지 않는 환경에서는 서버의 로컬 관리 명령도 사용할 수 있다. 비밀번호는 두 번의 숨김 프롬프트로 입력한다.

```bash
docker exec -it IndexCal python -m indexcal.admin set-operator-password
```

비밀번호를 새로 설정하면 기존 운영자 세션 권한이 모두 무효화된다. 운영자 웹 접근을 사용하지 않거나 즉시 철회하려면 다음 명령을 실행한다.

```bash
docker exec IndexCal python -m indexcal.admin disable-operator
```

비활성화는 저장된 운영자 비밀번호 해시를 제거하고 기존 운영자 세션 권한을 무효화한다. 회사별 비밀번호와 수정 세션에는 영향을 주지 않는다. `OPERATOR_PASSWORD`가 설정되어 있으면 다음 기동 시 그 값이 우선 적용되므로 환경변수로 관리할 때는 Docker 설정에서 변경한다.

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

실측 자료는 저장소에 포함하지 않는다. `INDEXCAL_SAMPLE_DIR` 없이 실행하면 합성 자료 기반 테스트는 수행하되 실측 자료 전용 E2E·통합·standalone 테스트는 건너뛴다. 비교 스크립트는 제공받은 4 LOG/FIT 쌍과 알려진 UTC 글리치 행을 대상으로 **기존 v6 수치**를 독립 대조한다. 기기 FIT와의 차이는 로컬 JSON 보고서에 별도로 남긴다. Docker 스모크는 합성 LOG로도 실행할 수 있으며 운영 DB 대신 임시 볼륨에서 업로드·재기동·백업/복원을 확인한다. [수치 검증 정책](numerics.md) 참고.
