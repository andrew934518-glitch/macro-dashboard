# Macro Research Center — Institutional Playbook Pack (v2.0)

9권의 거시경제·중앙은행·자산배분·교차자산·신용/부채 사이클·변동성 원서를 기관 매크로 데스크 실무 규격으로 모듈화한 **6+1 플레이북 아키텍처**입니다.

## 1. 파일 구성
| 파일명 | 도메인 | 원서 기반 |
| :--- | :--- | :--- |
| `00_desk_protocol_and_fallacies.md` | 기관 데스크 분석 프로토콜 · 금지 상투어 · 반증 규칙 | 9권 공통 통합 규범 |
| `01_macro_indicators_and_surprises.md` | 11대 거시지표 서브컴포넌트 · 상충신호 · 서프라이즈 반응 | Bernard Baumohl, Ben Bernanke, Antti Ilmanen |
| `02_fed_plumbing_and_monetary.md` | 연준 지준 배관 · 딜러/레포/FX스왑 · R* · QE(Stock) · 커브 | Joseph Wang, Ben Bernanke |
| `03_risk_premia_and_regimes.md` | 3D 큐브 · 빌딩블록 · 채권방패 · 4사분면 · OAS 누수 · 4대 스파이럴 | Antti Ilmanen (2권) |
| `04_intermarket_and_sectors.md` | Old/New Normal · 4대 자산 선행순서 · 5단계 섹터 로테이션 · KR 전이 | John J. Murphy, Antti Ilmanen |
| `05_credit_and_big_debt_cycles.md` | 시장 온도계 · 신용 창구 · 캘리브레이션 · 장기 부채 7단계 · MP1~3 | Howard Marks, Ray Dalio |
| `06_volatility_vrp_and_throttle.md` | IV PCA · VIX 구간별 VRP 역전 · IVTS · 이벤트 변동성 · 위성 스로틀 | Euan Sinclair, Antti Ilmanen |

## 2. 동적 라우팅 설계 (`daily_macro_report.py` 연동)
- **Daily:** `00` + `01` + `02` + `06` *(어제 대비 1일 변화 Δ · 당일 촉매 · 배관 · 변동성/스로틀)*
- **Weekly:** `00` + `01` + `04` + `06` *(주간 교차자산·섹터 승패 · 차주 지표 양방향 시나리오)*
- **Monthly:** `00` + `03` + `04` + `05` *(20일 4사분면 궤적 · 채권방패 · 신용 캘리브레이션 · 코어 리밸런싱)*
- **Quarterly:** `00` + `02` + `03` + `05` *(60일 레짐 전환 · R*/커브 · 기대수익률 빌딩블록 · 부채 사이클)*
- **Yearly:** `00` + `03` + `05` *(장기 부채 대사이클 좌표 · 장기 기대수익률 · 연간 마켓 사이클 포지셔닝)*

### 이상 신호 자동 오버라이드 (Event Overrides)
- `HY OAS >= 4.0%` 또는 `SOFR - IORB >= +10bp` → `03`(4대 유동성 스파이럴) + `05`(신용 창구 경색) 강제 주입
- `XLE(에너지)`와 `XLP(필수소비재)` 동시 섹터 상위권 → `04`(머피 천장 전환 경보) 강제 주입
- `IVTS(VIX/VIX3M) >= 0.95` 또는 `KR VRP < 0` → `06`(변동성 스트레스·위성 스로틀) 강제 주입

## 3. GitHub 반영 방법
압축을 해제해 `macro-dashboard` 저장소 루트에 `playbooks/` 폴더 통째로 업로드(커밋)합니다.
