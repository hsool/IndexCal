# IndexCal 설치 및 운영 가이드

## 로컬 실행

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.lock
.venv/bin/pip install --no-deps -e .
SECRET_KEY=$(openssl rand -hex 32) COOKIE_SECURE=0 .venv/bin/python -m indexcal.admin web
```

위 명령은 Python 3.12 기반 로컬 개발용이다. 기본 데이터 경로는 `./data`다. 공개 배치의 결과와 원본, 활성 공동 사본은 사이트에 접속할 수 있는 방문자가 읽을 수 있다. 숨긴 배치는 해당 회사의 수정 권한이 필요하다. 회사별 수정 비밀번호와 운영자 인증 비밀번호는 별개이며, 비공개 자료나 식별정보를 공개 배치에 올리지 않는다. 운영 접속은 HTTPS 또는 접근이 제한된 신뢰 네트워크에서만 허용한다.

컨테이너 이미지는 다음 세 운영 진입점을 함께 제공한다.

- `web`: Gunicorn 웹 프로세스. 새 빈 `/data`는 현재 스키마로 초기화하지만, 기존 DB의 암묵적 업그레이드는 거부한다.
- `basis-worker`: 연구실 후보 계산 기준의 독립 재계산 워커. 이미 현재 스키마인 DB만 연다.
- `upgrade`: 쓰기를 중단하고 백업한 뒤 한 번만 실행하는 명시적 스키마 업그레이드.

`backup`과 `check`는 각각 SQLite backup API 백업과 읽기 전용 `quick_check`·스키마 확인에 사용한다. 웹과 워커를 서로 다른 이미지 판본으로 실행하지 않는다.

## Unraid Docker Manager

별도 DB나 Compose 서비스 없이 같은 이미지와 Appdata를 공유하는 **웹 컨테이너 하나와 워커 컨테이너 하나**로 실행한다. 최신 체크아웃 기준으로 `docker build -t indexcal:local .`을 실행하거나 `docker save`/`docker load`로 이미지를 이전한다. 게시 이미지를 사용하는 환경은 해당 변경이 들어간 불변 태그나 다이제스트를 선택한다. 저장소 코드가 바뀌어도 기존 이미지에는 새 설정이 자동으로 반영되지 않는다. 운영 이미지 변경과 실제 배포에는 코드 승인과 별도의 운영 승인이 모두 필요하다.

[Unraid 템플릿](../deploy/unraid/indexcal.xml)은 `web`을 Post Arguments로 명시한다. Docker Manager의 **Add Container / Edit** 화면에서 다음 값을 등록한다.

| 항목 | 값 |
|---|---|
| Repository | `indexcal:local` (호스트 빌드/로드), 또는 승인된 `ghcr.io/hsool/indexcal:<불변 태그/다이제스트>` |
| Network | bridge |
| Port | **Host `8080` → Container `8000/TCP`**. 사용 중이면 호스트 포트만 변경 |
| Path | **Host `/mnt/user/appdata/indexcal` → Container `/data`**, Read/Write |
| Post Arguments | `web` |
| WebUI | 행에 지정한 포트로 `http://<Unraid 호스트>:8080/`, 또는 HTTPS 리버스 프록시 주소 |

다음 값은 Docker의 **Variable**로 설정한다(`Path`/`Port` 유형과 구분). `SECRET_KEY`와 `OPERATOR_PASSWORD`는 Unraid에서 마스킹한다.

| Key | 필수 여부·기본값 | 설정 방법 |
|---|---|---|
| `SECRET_KEY` | **필수**, 기본값 없음 | `openssl rand -hex 32`로 생성한 고유 값. 기존 세션을 유지하려면 재생성·업그레이드 시 같은 값 사용 |
| `OPERATOR_PASSWORD` | 선택 | 운영자 인증 비밀번호(8~256자). 미지정은 기존 DB 설정 유지, 명시적 빈 값은 비활성화. [운영자 웹 권한](#운영자-웹-권한) 참고 |
| `COOKIE_SECURE` | 이미지 기본 `1`; Unraid 템플릿 기본 `0` | HTTPS는 `1`. 제한된 신뢰 LAN에서 직접 HTTP를 사용할 때만 `0` |
| `TRUSTED_HOSTS` | 선택, 기본 미제한 | 허용할 호스트 이름/IP를 쉼표로 구분. 설정할 때 WebUI 호스트 및 웹 상태 확인용 `127.0.0.1` 포함 |
| `WRITE_GRANT_TTL_SECONDS` | 선택, `28800` (8시간) | 회사 수정 및 운영자 권한 만료 시간. 초 단위 정수 `1`~`86400` |
| `DATA_DIR` | 이미지 기본 `/data` | 일반적으로 변경하지 않는다. 변경 시 Path의 컨테이너 대상과 일치시킨다 |

웹이 정상 기동해 빈 DB 초기화 또는 명시적 업그레이드를 마친 뒤 템플릿을 복제해 워커를 만든다. 복제본은 이름을 `IndexCalWorker`로 바꾸고, **웹 포트와 WebUI를 제거**하며, 같은 Repository 값과 같은 Appdata를 Read/Write로 연결한다. Post Arguments는 다음처럼 지정한다.

```text
basis-worker --owner unraid-indexcal-worker
```

워커에는 외부 포트를 열지 않는다. 웹과 워커는 모두 비루트 **UID 99/GID 100**으로 실행되므로 Appdata는 이 사용자에게 쓰기 가능해야 한다. 기존 데이터 경로의 권한을 무분별하게 변경하지 않는다. `/data/indexcal.sqlite3`에 원본 LOG 바이트와 SHA-256, 분석·보정 결과, 계산 기준 판본, 공동 사본 및 연구 이력이 함께 저장된다. 컨테이너를 교체해도 같은 마운트를 유지한다.

### 일반 Docker 실행 예시

호스트의 `/srv/indexcal`을 먼저 준비하고 UID 99/GID 100이 쓸 수 있게 한다. `--env-file`은 권한을 제한한 로컬 파일로, 실제 `SECRET_KEY`와 필요한 선택 변수만 넣고 저장소에 커밋하지 않는다.

새 설치는 웹을 먼저 시작해 상태 확인이 성공한 뒤 워커를 시작한다.

```bash
docker build -t indexcal:local .
docker run -d --name IndexCal --restart unless-stopped \
  -p 127.0.0.1:8080:8000 \
  --mount type=bind,src=/srv/indexcal,dst=/data \
  --env-file /path/to/private/indexcal.env \
  indexcal:local web
curl --fail http://127.0.0.1:8080/healthz
docker run -d --name IndexCalWorker --restart unless-stopped \
  --mount type=bind,src=/srv/indexcal,dst=/data \
  indexcal:local basis-worker --owner indexcal-worker
```

이 예시는 웹을 루프백에만 바인딩한다. Unraid WebUI로 신뢰 LAN에서 직접 HTTP 접속하는 경우에는 공개 범위를 LAN으로 제한하고 `COOKIE_SECURE=0`을 명시한다. 웹 컨테이너의 이미지 상태 확인은 `/healthz`를 호출한다. 워커 컨테이너의 이미지 상태 확인은 PID 1이 살아 있는 동안 같은 DB의 현재 스키마를 읽기 전용으로 확인한다.

### 워커 상태, 대기 및 재시작

```bash
docker inspect --format '{{.Name}} process={{.State.Status}} health={{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}} restarts={{.RestartCount}}' IndexCal IndexCalWorker
docker logs --since 30m IndexCalWorker
docker restart IndexCalWorker
```

워커는 진행이 있거나 `--once`로 실행할 때 주기별 JSON을 표준 출력에 남긴다. 진행이 없어도 대기 작업이 있으면 최대 60초에 한 번 대기 상태를 기록한다. 큐가 비어 있을 때는 로그 없이 기본 2초마다 다시 확인한다. JSON 수치는 모두 **해당 주기** 값이다.

| 필드 | 뜻 |
|---|---|
| `enumerated` / `rollout_pages` | 현재 기준 후보에 등록한 이력 수와 처리한 rollout 페이지 수 |
| `claimed` / `work_outcome` | 재계산 한 건 임대 여부와 `succeeded`, `terminal`, `retry`, `lost_lease` 결과 |
| `cutovers` | 모든 정확한 결과가 준비되어 원자 전환한 기준 후보 수 |
| `expired_attempts` | 수신 또는 처리 기한이 지나 이번 주기에 정리한 manifest 시도 수. 워커 작업 임대 회수 건수는 아니다 |
| `expired_lease_takeovers` | 만료된 재계산 임대를 새 세대·토큰으로 실제 인수한 수. 새 pending 임대, 인프라 재시도, 현재 입력이 아니어서 superseded된 후보는 세지 않는다 |
| `oldest_pending_seconds` | 열거 직후 임대 직전에 관측한 가장 오래된 pending 재계산의 대기 초. 현재 pending 상태가 기록된 `updated_at`부터 세며 예약된 재시도 대기도 포함하고, 음수 시계 차이는 0으로 제한한다. pending이 없으면 `null`이다 |

`expired_attempts`와 `expired_lease_takeovers`는 서로 다른 생명주기를 센다. 전자는 업로드 manifest 만료 정리, 후자는 후보 재계산 임대 인수다. 기본 워커 작업 임대는 60초, heartbeat는 15초, 인프라 오류 재시도 대기는 5초다. heartbeat는 임대를 연장한다. 워커가 강제 종료되면 진행 중이던 작업은 마지막 임대 만료 후 다시 임대될 수 있으므로 재시작 직후 최대 약 60초의 대기는 실패로 단정하지 않는다. 만료 후 다음 진행 주기에서 `expired_lease_takeovers`가 증가하는지 확인하며, 증가 없이 `oldest_pending_seconds`가 계속 커지면 워커 health와 SQLite 쓰기 잠금을 함께 조사한다. `heartbeat-seconds`는 항상 `lease-seconds`보다 작아야 한다. 정상 감독에서는 기본값을 유지하고 임의로 여러 워커를 늘리지 않는다.

웹의 **연구실 설정 → 계산 기준 판본**은 활성 확정 판본과 후보 판본의 `γ`, `λ`, 열거/재계산/실패 집계를 표시한다. **기기·채널 α 보정**은 판본에 고정된 채널별 α를 표시하며 미등록 채널은 α=1이다. 초기 판본 기본값은 γ=0.86, λ=1이지만 이후에는 화면의 활성 확정 판본이 권위 값이다. 후보는 워커의 전체 재계산과 원자 전환이 끝나기 전까지 활성 수치가 아니다. 워커 로그, 컨테이너 health, 이 화면을 함께 확인한다.

회사 하나만 격리 점검할 때는 운영 워커를 중지한 뒤 다음 일회성 명령을 사용할 수 있다. 이 명령도 임대·재계산·만료 정리를 수행하므로 읽기 전용 상태 조회가 아니다.

```bash
docker run --rm --mount type=bind,src=/srv/indexcal,dst=/data \
  indexcal:local basis-worker --once --owner operator-check --company-id COMPANY_ID
```

### 쓰기 중단 백업과 명시적 업그레이드

업그레이드에서는 웹과 워커를 모두 중지해 새 쓰기를 막고, **현재 배포 이미지로** 일관 백업을 만든 다음 새 이미지의 `upgrade`를 한 번 실행한다. 백업 명령은 대상 파일을 새로 만들며 기존 파일을 덮어쓰지 않고, SQLite backup API와 `integrity_check`를 사용한다. DB 안의 원본 LOG도 같은 스냅샷에 포함된다. `SECRET_KEY`와 컨테이너 설정은 DB 밖의 제한된 저장소에 별도로 보관한다.

아래 값은 승인된 실제 경로와 불변 이미지 태그/다이제스트로 먼저 치환한다. 이 절차 자체가 운영 배포 승인을 대신하지 않는다.

```bash
APPDATA=/srv/indexcal
OLD_IMAGE=indexcal:previous-approved
NEW_IMAGE=indexcal:candidate-approved
STAMP=$(date -u +%Y%m%dT%H%M%SZ)

docker stop IndexCalWorker IndexCal
docker run --rm --name indexcal-backup \
  --mount type=bind,src="$APPDATA",dst=/data \
  --entrypoint python "$OLD_IMAGE" \
  -m indexcal.admin backup "/data/pre-upgrade-$STAMP.sqlite3"
sha256sum "$APPDATA/pre-upgrade-$STAMP.sqlite3"
```

여기서 멈추고 백업 파일과 SHA-256을 Appdata와 다른 제한된 저장소에 복사해 보존한 사실을 확인한다. 확인한 뒤에만 같은 셸의 `APPDATA`·`NEW_IMAGE` 값으로 업그레이드를 계속한다.

```bash
docker run --rm --name indexcal-upgrade \
  --mount type=bind,src="$APPDATA",dst=/data \
  --entrypoint python "$NEW_IMAGE" \
  -m indexcal.admin upgrade
docker run --rm --name indexcal-check \
  --mount type=bind,src="$APPDATA",dst=/data \
  --entrypoint python "$NEW_IMAGE" \
  -m indexcal.admin check
```

`upgrade`는 기존 DB가 없으면 실패하고, 지원되는 이전 스키마만 순차 갱신한다. 현재 제품 스키마는 v12다. 웹 진입점과 워커는 기존 DB가 v12가 아니면 시작을 거부하므로 업그레이드 누락이 암묵적 마이그레이션으로 바뀌지 않는다.

그 다음 웹 컨테이너와 워커 컨테이너를 **동일한 `NEW_IMAGE`**로 교체한다. 웹을 먼저 시작해 `/healthz`와 `docker logs IndexCal`을 확인하고, 그 뒤 워커를 시작한다. 사후 점검은 다음을 포함한다.

1. `python -m indexcal.admin check`가 `schema 12, quick_check ok`를 보고한다.
2. `/healthz`가 성공하고 회사·배치·원본 다운로드와 기존 결과를 조회할 수 있다.
3. 연구노트, 공동 사본/비교, 활성 확정 기준 ID와 γ·λ, 채널별 α가 업그레이드 전 기록과 일치한다.
4. 워커가 healthy이고 후보 작업이 있으면 주기 JSON과 웹 진행 집계가 전진한다. 작업이 없으면 조용한 idle 상태를 정상으로 본다.
5. 새 합성 업로드 한 건의 원본 SHA-256과 계산 결과를 확인하되 운영 자료를 합성 자료와 혼합하지 않는다.

업그레이드된 DB를 이전 바이너리로 단순히 다시 열어 **다운그레이드하지 않는다**. 장애 시 기본 선택은 두 컨테이너를 중지한 채 `NEW_IMAGE` 또는 이를 고친 후속 이미지로 원인을 수정하고 `upgrade`·`check`를 다시 통과시키는 전진 복구다.

업그레이드 전 백업 복원은 전진 복구가 불가능하고 별도 운영 승인을 받은 경우에만 수행한다. 먼저 백업 생성 이후 운영 경로에 업로드·노트·공개 상태·공동 등록·설정 변경 등 새 쓰기가 있었는지 확인하고, 복원으로 사라지거나 별도로 재반영해야 할 항목과 사용자 영향을 승인 기록에 남긴다. 실패한 업그레이드 Appdata는 삭제하지 않고 별도 경로에 보존한다. 새 빈 Appdata에 업그레이드 전 백업을 `indexcal.sqlite3`라는 이름으로 복사하고 UID/GID를 맞춘 뒤 `OLD_IMAGE`로 격리 검증한다. 이때 `web`, `basis-worker`, `check` 등은 **복원 이미지가 실제로 제공하는 진입점만** 실행하며, 워커가 없는 구 이미지를 워커와 함께 시작하지 않는다. 무결성·조회·영향 확인이 끝난 뒤 접속 재개에 대한 별도 운영 승인을 받고 웹을 연결한다. 즉 복원 단위는 바이너리만이 아니라 **이전 이미지 + 이전 DB 백업 + 당시 비밀/설정** 전체다.

### 백업 복구 리허설과 Docker smoke

운영 백업을 처음부터 운영 경로에 덮어쓰지 않는다. 새 Appdata 또는 폐기 가능한 Docker volume에 `indexcal.sqlite3`로 복원하고, 백업을 만든 이미지와 비밀 설정으로 격리 검증한다. 복원 이미지가 지원하는 서비스에 한해 `check`, 웹 조회, 워커 상태를 확인하고 원본 SHA-256, 활성 기준·보정 이력과 결과 재조회를 대조한 뒤 복구 기록에 이미지 다이제스트와 백업 해시를 남긴다. 이 리허설의 성공만으로 운영 경로 복원이나 접속 재개를 승인하지 않는다.

저장소의 smoke 도구는 실행마다 `indexcal-smoke-<무작위 값>-data`와 `-restored`라는 격리된 임시 volume만 만들고 종료 시 제거한다. bind mount나 기존 volume을 받는 옵션이 없으므로 운영 Appdata를 지정할 수 없다. 기본 합성 LOG로 다음 계약을 순서대로 검사한다.

1. 현재 UI에서 분석 대상 `TnI`, 농도 `0`, 단위 `ng/mL`인 manifest를 접수하고 manifest의 대상과 슬롯의 파일 크기·SHA-256·농도·단위·완료 상태를 확인한다.
2. 네 지표가 유한한지 확인하고 원본 바이트, 결과 CSV, 지표 값, manifest를 no-loss 기준값으로 보관한다.
3. 같은 임시 volume에서 `basis-worker --once`의 idle 주기 JSON을 확인한 뒤 감독형 워커의 기동·상태 확인·안전한 재시작·상태 확인을 수행한다.
4. 관리 명령으로 DB를 검사하고 SQLite backup API 백업을 만든 뒤 웹을 재시작해 `/healthz`와 no-loss 기준을 다시 확인한다.
5. 백업을 두 번째 빈 volume의 `indexcal.sqlite3`로 복사하고 `check`와 워커 one-shot을 통과시킨다. 복구 웹의 `/healthz`, 네 지표의 동일성, 결과 CSV의 바이트 동일성, 원본 SHA-256 및 바이트 동일성, manifest 동일성을 확인한다.

```bash
.venv/bin/pip install pytest playwright
.venv/bin/playwright install chromium
docker build -t indexcal:candidate .
.venv/bin/python tools/smoke_docker.py --image indexcal:candidate
```

별도 파일을 점검할 때만 유효한 이름과 형식의 비식별 합성 LOG를 선택적 위치 인자로 준다.

```bash
.venv/bin/python tools/smoke_docker.py \
  /absolute/non-production/path/LOG_999_CH1_20261217_000000.csv \
  --image indexcal:candidate
```

이 절차는 로컬 후보 이미지와 폐기 가능한 volume만 대상으로 하며 실제 배포나 운영 복원을 수행하지 않는다. 운영 업그레이드의 쓰기 중단 백업과 별도 보관을 대체하지 않는다.

### 회사·공동 자료의 접근 권한

회사 공용 비밀번호로 잠금을 해제한 사람은 배치를 숨기거나 다시 공개할 수 있다. 숨긴 배치의 상세, 원본 다운로드, 내보내기는 해당 회사의 유효한 수정 권한이 있는 세션에서만 가능하다. 삭제는 웹 작업 이력 및 조회/내보내기에서 영구 제외하는 논리 삭제로, 원본과 계산 데이터는 백업용으로 DB에 남는다. 이미 다른 접속자가 다운로드한 자료나 과거 복사본까지 회수하는 것은 아니다. 메모는 결과 CSV/Excel의 `batch_memo` 열에 함께 저장된다.

- 해당 회사의 수정 권한으로 배치를 검토해 공동 사본을 등록·철회하고, 연구실의 γ·λ 또는 기기·채널 α 후보를 등록할 수 있다. 후보 등록은 연구실 전체 이력의 자동 재계산을 즉시 시작하며 별도의 설정 확정·수동 재계산 작업은 없다.
- 방문자는 원본 배치가 공개 상태인 활성 공동 사본만 읽을 수 있다. 공동 보관함의 **분석 대상 → 농도·단위 → 연구실** 필터는 목록과 그래프에 똑같이 적용되며, 그래프는 등록 당시 동결된 지표와 계산 기준만 사용한다.
- 별도 검증 화면, 저장 비교 작성, 보정 시나리오 작성과 공동 설정 확정 기능은 제공하지 않는다. 운영자 웹 권한만으로 다른 회사의 숨긴 배치 조회·수정이나 타사 사본 철회가 가능해지지 않는다.

폐지된 검증 기능이 남긴 기록은 기존 링크나 기록 ID를 알고 있을 때만 다음 GET 경로에서 읽을 수 있다.

- `/validation/records/<record_id>?analyte=<대상>&company_id=<회사 ID>`
- `/validation/records/<record_id>/export?analyte=<대상>&company_id=<회사 ID>&format=csv|xlsx`
- `/validation/jobs/<job_id>?analyte=<대상>&company_id=<회사 ID>`

`company_id`를 생략하면 공동 범위, 지정하면 해당 회사 범위다. 요청한 ID·분석 대상·범위가 모두 일치하고 기록의 모든 자료가 현재도 그 범위에서 보일 때만 응답한다. 따라서 숨긴 회사 자료는 그 회사의 유효한 수정 권한이 필요하고, 철회되거나 원본 배치가 비공개·삭제된 공동 자료는 읽을 수 없다. 이 경로는 과거 기록의 직접 조회·내보내기 전용이며 목록 탐색, 새 비교 저장, 설정 확정, 재계산 또는 시나리오 작성 API가 아니다.

분실한 회사 비밀번호는 운영자만 서버에서 재설정할 수 있다.

```bash
docker exec -it IndexCal python -m indexcal.admin reset-password COMPANY_ID
```

### 운영자 웹 권한

운영자 웹 권한은 회사별 수정 권한과 분리되어 있으며 기본값은 비활성이다. Unraid Docker Manager의 IndexCal 편집 화면에서 `OPERATOR_PASSWORD`(Variable, 비밀번호 마스킹) 값을 설정하고 Apply하면 웹 컨테이너 기동 시 비밀번호를 해시로 저장한다. 웹 우측 상단의 **설정(톱니) → 운영자 권한**에서 해당 비밀번호로 잠금을 해제하거나 다시 잠근다. 현재 웹은 이 인증으로 공동 설정 확정이나 공동 재계산 기능을 제공하지 않는다.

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

비활성화는 저장된 운영자 비밀번호 해시를 제거하고 기존 운영자 세션 권한을 무효화한다. 회사별 비밀번호와 수정 세션에는 영향을 주지 않는다. `OPERATOR_PASSWORD`가 설정되어 있으면 다음 웹 기동 시 그 값이 우선 적용되므로 환경변수로 관리할 때는 Docker 설정에서 변경한다.

공동 등록은 배치별 검토 완료 후 명시적으로 선택한 자료에만 적용된다. 등록 사본은 당시 지표·농도·단위·실효 α·γ·λ·계산법과 공개 `batch_memo`를 동결하며 현재 원본이나 연구실 기준으로 보충하지 않는다. 연구노트의 비공개 기록과 배치 결과 고찰은 공동 사본에 포함하지 않는다. 사본 철회 또는 원본 배치 숨김/삭제 시 해당 사본과 이를 포함한 과거 저장 비교가 공동 조회에서 제외된다. 원본 재공개만으로 철회된 사본이 다시 게시되지는 않는다. 계산 기준 후보와 재계산은 기존 분석 당시 값을 덮어쓰지 않으며, 전체 결과 준비 후 활성 확정 판본을 원자 전환한다. DB 백업은 연구노트·공동 사본·설정 및 과거 비교 판본·운영자 자격 정보를 함께 보관하므로 기존 백업과 동일하게 보호한다.

## 제품 검증 게이트

운영 배포 전에 부모 검증 환경에서 다음 게이트를 실행한다. 실측 자료는 저장소에 포함하지 않는다.

```bash
.venv/bin/pip install pytest playwright
.venv/bin/playwright install chromium
.venv/bin/pytest -q
INDEXCAL_SAMPLE_DIR=/path/to/local/samples .venv/bin/pytest -q
.venv/bin/python tools/reference/compare.py /path/to/local/samples --output data/verification.json
docker build -t indexcal:candidate .
.venv/bin/python tools/smoke_docker.py --image indexcal:candidate
```

`INDEXCAL_SAMPLE_DIR` 없이 실행하면 합성 자료 기반 테스트는 수행하되 실측 자료 전용 E2E·통합·standalone 테스트는 건너뛴다. 비교 스크립트는 제공받은 LOG/FIT 쌍과 알려진 UTC 글리치 행을 대상으로 기존 v6 수치를 독립 대조한다. 기기 FIT와의 차이는 로컬 JSON 보고서에 별도로 남긴다. [수치 검증 정책](numerics.md) 참고.
