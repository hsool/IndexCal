(() => {
  const labels = {
    REF_VOLUME_CHECK: ['Ref 측정 확인', '기존 지표와 시간 기반 지표의 차이가 큽니다. Ref 분주 및 원본 곡선을 확인하세요.'],
    INDEX_DIRECTION_MISMATCH: ['지표 방향 불일치', '한 지표가 0.99 미만이고 다른 지표가 1.05 이상입니다. 기준선 대비 방향이 불일치하는 참고 경고이며 농도별 역전의 확정 판정은 아닙니다.'],
    K_DIFF_HIGH: ['K 편차 > 5% (참고)', 'TEST/Ref 반응 속도 상수의 상대 차이 |(K_TEST/K_Ref−1)×100|가 5%를 넘었습니다. 임시 검토 기준이며 분석 실패나 원인 확정은 아닙니다.'],
    RAW_VIEW_UNAVAILABLE: ['미보정값 계산 불가', '기존 분석에 필요한 중간값이 없거나 유효하지 않습니다. 저장값으로 전환하여 확인하세요.'],
    HIGH_SIGNAL_AGREEMENT: ['두 지표 상승', '기존 지표와 시간 기반 지표가 모두 기준선보다 높습니다.'],
    TEST_VOLUME_OR_SIGNAL_CHECK: ['TEST 측정 확인', '기존 지표는 기준선 부근이지만 시간 기반 지표는 높습니다. TEST 분주 및 곡선을 확인하세요.'],
    BASELINE_RANGE: ['기준선 범위', '두 지표가 설정된 기준선 부근 범위에 있습니다.'],
    REVIEW_RANGE: ['지표 비교 필요', '정해진 비교 범위 중 어느 하나에 해당하지 않습니다. 원본 곡선과 계산값을 확인하세요.'],
    PEAK_NOT_REACHED: ['최대 신호 미도달 의심', '측정 종료 시 신호가 충분히 안정화되지 않았을 수 있습니다.'],
    FIT_R2_LOW: ['피팅 적합도 낮음', 'TEST 또는 Ref의 4PL 피팅 R²가 0.999 미만이거나 유효하지 않습니다.'],
    CALIBRATION_MISSING: ['채널 보정치 없음', '등록된 채널 보정치가 없어 α=1로 계산했습니다.'],
    NONMONOTONIC_SIGNAL: ['Peak 이전 신호 감소 (참고)', '최대 신호 도달 전 연속 측정점 사이에 감소가 한 번 이상 있습니다. 크기나 횟수 기준은 없어 미세 지터도 포함합니다. 분석 실패를 의미하지 않으며, 상세 화면에서 위치와 크기를 확인할 수 있습니다.'],
  };
  function badge(code) {
    const known = Object.hasOwn(labels, code);
    const [label, explanation] = known ? labels[code] : [String(code), '등록된 설명이 없는 품질 코드입니다.'];
    const span = document.createElement('span');
    span.className = 'qc-tag' + (['BASELINE_RANGE', 'HIGH_SIGNAL_AGREEMENT'].includes(code) ? ' qc-neutral' : '');
    span.append(document.createTextNode(label));
    const help = document.createElement('span');
    help.className = 'qc-help'; help.tabIndex = 0; help.textContent = '?';
    help.title = `${explanation} (${code})`;
    help.setAttribute('aria-label', help.title);
    span.append(help);
    return span;
  }
  window.IndexCalQC = Object.freeze({badge});
  for (const element of document.querySelectorAll('[data-qc-code]')) {
    element.replaceChildren(badge(element.dataset.qcCode));
  }
})();
