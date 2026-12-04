// 엔진 스냅샷(schema v2.0.0) → 캔버스 입력(`window.TOPO`) 파일. 프로토타입용 어댑터의 **CLI** 다.
// 변환 규칙은 전부 `adapt-core.js`(순수 함수 `NT_ADAPT`)에 있다 — 이 파일은 읽고, 그 함수에 넘기고, 굽고, 보고한다.
// 페이지의 이력 비교 화면(§3j J5)이 같은 함수를 쓰므로 규칙을 여기에 더하지 마라(두 번째 구현이 된다).
//
// 🔴 이 스크립트는 실계정 산출물을 다룬다 — 출력은 `out/` 로만 쓴다(리포 규칙: 스냅샷·다이어그램
//    자체가 민감 자료다. `renderer/` 안에는 실계정ID·CIDR 이 든 파일을 두지 마라).
// 🔴 경로는 모듈 기준 상대경로만 쓴다(검사 78: 이 폴더의 코드 줄에 절대경로 금지).
//
// 실행:
//   node adapt-engine-snapshot.mjs                        # IN=../out/live-run5.json
//   IN=../out/x.json IN2=../out/y.json OUT=../out/fixture-real.js node adapt-engine-snapshot.mjs
//   STRUCT=1 … node adapt-engine-snapshot.mjs              # 엔진 구조 문서도 같이 굽는다(배포 빌드 — §3j J2)
//
// 계약의 근거는 `adapt-core.js` 머리 주석에 있다.
import { readFileSync, writeFileSync } from 'node:fs'
import './adapt-core.js'

const IN = process.env.IN || '../out/live-run5.json'
const IN2 = process.env.IN2 || ''
// 관측 문서(`schema/observation.schema.json`) — 주면 `window.OBS` 를 같이 굽는다. 없으면 굽지 않고,
// 그때 화면은 「상태를 한 번도 읽지 않았다」로 서 있어야 한다(불변식 ④ · flow.js:221 의 주석).
// 🔴 구조와 짝이 아니면 굽지 않는다 — 아래 `bad` 참고.
const OBS = process.env.OBS || ''
const OUT = process.env.OUT || '../out/fixture-real.js'

const load = (f) => JSON.parse(readFileSync(new URL(f, import.meta.url), 'utf8'))
// 🔴 엔진 구조 문서를 **그대로** 굽는다(`window.NT_STRUCT` — 🔁 2026-12-02 수집 밖 계정 번호만 가린 사본 · 아래 「굽기 전에 가린다」) — 이력 비교 화면이 이 문서에서 「그때」를 되짚는다
//    (§3j J2). 없으면 화면은 없어진 것을 그리지 못하고 그 사실을 말한다. 기본은 끔 — 픽스처·하네스 산출물의
//    바이트를 바꾸지 않는다. 실계정 문서이므로 출력은 여전히 `out/` 로만 간다.
const STRUCT = process.env.STRUCT === '1'

// 🔴 수집하지 않은 계정 번호는 굽기 전에 가린다(§17.11 「HTML 에 넣지 않는 것」 · 사용자 승인 2026-12-02 · 검사 198) — 굽는 전역 **전부**가 한 번호표로:
//    `TOPO`(어댑터 결과) · `TOPO_T2` · `OBS`(관측 문서) · `NT_STRUCT`(엔진 구조 그대로 — 배포 빌드 STRUCT=1) · `NT_SNAPOBS`(수집 시각 상태).
//    입력 문서를 먼저 가리고 그 사본으로만 일한다 — 이력 비교가 페이지에서 `NT_STRUCT` 를 다시 어댑트해도 지금 칸과 같은 글자(결정론 · 정렬 순 번호표).
//    🔴 독립 점검 2026-12-02: 처음 판은 `TOPO` 만 가려 `NT_STRUCT`·`OBS` 에 원문 번호가 남았다(배포 빌드 = STRUCT=1).
//    수집한 계정(계정 노드 + 수집 범위)은 그대로 · 엔진이 내는 관측 문서 원본(S3)은 이 일이 아니다(구운 사본만 가린다)
const raw = load(IN)
const raw2 = IN2 ? load(IN2) : null
const SNAPOBS = process.env.SNAPOBS || ''
let soRaw = null; let soFail = false
if (SNAPOBS) { try { soRaw = load(SNAPOBS) } catch (e) { soFail = true } }
const [snap, snap2, obsDoc, soDoc] = globalThis.NT_ADAPT.maskDocs([raw, raw2, OBS ? load(OBS) : null, soRaw], globalThis.NT_ADAPT.collected(raw, raw2))
const r = globalThis.NT_ADAPT(snap, obsDoc)
const { bad, obsStat } = r
const { skipped, unknown, tierless, unknownKinds, flows } = r.stats

let body = 'window.TOPO=' + JSON.stringify(r.topo) + ';\n'
if (IN2) {
  // 하네스의 라이브/스냅샷 게이트(검사 63 · 실계정 축 R17)는 **두 시각의 같은 계정**을 요구한다.
  // 🔴 델타가 0 이면 그 검사는 여전히 미측정이다 — 두 수집 사이에 실제 변화가 있어야 한다.
  // 🔴 둘째 시각도 **같은 어댑터로** 굽는다(W4 2026-10-02). 그 전까지는 첫 시각의 노드를 그대로 베끼고
  //    `collected_at` 만 바꿔서 델타가 **늘 0** 이었다 — 실계정 두 시각을 넣어도 잴 수 없는 질문이었다.
  body += 'window.TOPO_T2=' + JSON.stringify(globalThis.NT_ADAPT(snap2, null).topo) + ';\n'
}

// 관측 문서는 짝일 때만 `r.obs` 로 돌아온다(짝 규칙·자리 세기 = `adapt-core.js` 「관측 문서」 절).
// 🔴 **문서를 그대로 굽는다 — 고치지 않는다**(화면이 나중에 `fetch` 로 같은 모양을 받아 같은 코드로 소비한다).
//    🔁 2026-12-02: 예외 하나 — 수집 밖 계정 번호만 앞4…뒤4(위 「굽기 전에 가린다」 · 모양·키는 그대로)
if (r.obs) body += 'window.OBS=' + JSON.stringify(r.obs) + ';\n'
if (STRUCT) body += 'window.NT_STRUCT=' + JSON.stringify(snap) + ';\n'
// 「수집 시각 기준」 터널 상태(`NT_ADAPT.snapObs` · 사용자 결정 2026-10-24) — 배포 빌드가 `collect` 직후 1층 `observe` 를 돌려 준다.
//   🔴 SNAPOBS 를 줬는데 파일이 없다 = 그 observe 가 실패했다(빌드는 `|| rm -f` 로 구조 화면을 살린다) → `ok:false` 를 굽는다
//      (굽지 않으면 화면은 「이 기능이 없는 수집본」과 「읽다가 실패」를 가르지 못한다 · 불변식 ④). 주지 않으면 굽지 않는다(픽스처 바이트 그대로).
if (SNAPOBS) {
  let so
  try { if (soFail) throw new Error('no file'); so = globalThis.NT_ADAPT.snapObs(snap, soDoc) } catch (e) { so = globalThis.NT_ADAPT.snapObs(snap, null, '구조 수집 직후 상태 읽기에 실패했습니다') }
  body += 'window.NT_SNAPOBS=' + JSON.stringify(so) + ';\n'
  console.log(`  수집 시각 기준 상태 — ${so.ok ? `VPN 연결 ${Object.keys(so.tunnels).length}개의 터널` : '없음: ' + so.why}`)
}
writeFileSync(new URL(OUT, import.meta.url), body)

console.log(`${OUT} — 캔버스 노드 ${r.stats.nodes} · 엣지 ${r.stats.edges}(그중 flow 재투영 ${flows}) · ` +
  `표 ${r.stats.list} · 부분실패 ${r.stats.partial}`)
console.log('  선을 그리지 않은 엔진 엣지:', JSON.stringify(skipped))
if (obsStat) {
  console.log(`  관측 — 카드에 앉음 ${obsStat.card} · 표로 뺀 자원 ${obsStat.listOnly} · ` +
    `선에 앉음 ${obsStat.edge}(그중 live ${obsStat.edgeLive} · 못 앉은 선 ${obsStat.edgeMiss}) · ` +
    `어디에도 못 앉음 ${obsStat.miss}`)
  console.log('  관측 판정 분포:', JSON.stringify(obsStat.byStatus))
}
console.log('  티어 분포:', JSON.stringify(r.stats.tiers))
// 규칙은 있고 옛 티어만 없는 종류(`tierless`) — 새 도식이 아이콘·묶음·정보창 줄로 세운다. 할 일이 아니므로 **평범한 정보 줄**이다.
//   지우지 않고 남기는 까닭: 옛 빨간 줄이 세던 수(실측 M 541개)가 어디로 갔는지 `빨간 줄 + 이 줄 = fallback 노드 수` 로 맞춰 볼 수 있다.
if (tierless.length) {
  console.log(`  티어 없이 넘긴 리소스 ${tierless.length}개(${new Set(tierless).size}가지) — 도식 규칙이 있는 종류다(새 도식이 자리를 정한다) · 할 일 없음`)
}
// 🔴 미지 타입은 **죽이지 않지만 조용히 넘어가지도 않는다.** 이 줄이 개발자에게 「할 일이 생겼다」를
//    말하고, 페이지에서는 왼쪽 아래 「!」 목록이 사용자에게 같은 사실을 말한다(같은 값, 두 청중).
// 🔴 빨간 줄은 `unknown`(= `adapt-core.js` 의 `default` 분기 · 도식 규칙이 정말 없는 종류)**만** 센다. `tierless` 를 섞으면
//    고객 빌드(`buildspec.yml`)마다 수백 개를 「규칙이 없다」고 거짓 신고하고(2026-12-02 이전 · 실측 M 541개 · default 분기 0개),
//    읽는 사람이 이 줄을 무시하는 법을 배워 진짜 새 종류가 묻힌다. 수가 0 이면 찍지 않는다(검사 = 실계정 축 R10).
if (unknown.length) {
  const byType = Object.entries(unknown.reduce((m, t) => ((m[t] = (m[t] || 0) + 1), m), {}))
    .sort((x, y) => x[0].localeCompare(y[0])).map(([t, c]) => `${t} ${c}`)
  console.log(`  🔴 도식 규칙이 없는 새 종류 ${byType.length}가지 · 리소스 ${unknown.length}개(${byType.join(' · ')})` +
    ' — 그림 대신 「!」 목록에 나온다 · adapt-core.js 의 switch 에 규칙을 더해라(이음매 1).')
}
if (unknownKinds.length) {
  const byKind = Object.entries(unknownKinds.reduce((m, t) => ((m[t] = (m[t] || 0) + 1), m), {}))
    .sort((x, y) => x[0].localeCompare(y[0])).map(([t, c]) => `${t} ${c}`)
  console.log(`  🔴 규칙을 모르는 엣지 종류 ${unknownKinds.length}개(${byKind.join(' · ')}) — 잔차로 넘겼다` +
    ' (그리지 않고 표·배너에 신고한다). 이 파일의 EDGE_KIND 에 규칙을 더해라(이음매 1).')
}
if (bad.length) {
  console.error('FAIL: 계약 위반 ' + bad.length + '건')
  for (const b of bad.slice(0, 20)) console.error('  ' + b)
  process.exit(1)
}
console.log('  자기검사 OK — 사라진 노드 0 · 부모·티어·az·attachedTo·표 계수 일치')
