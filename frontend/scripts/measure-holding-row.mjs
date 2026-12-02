/**
 * 보유 목록 행의 **실제 열 폭**을 잰다 (모바일·데스크톱).
 *
 * 왜 재나: 2026-11-03 에 모바일 스파크라인을 접으면서 주석에
 * "실측(390px): 아바타 38 · 이름 94 · 스파크 40 · 값 124 · 액션 30" 이라고 적었다.
 * 2026-12-03 오너가 다시 켜 달라고 했는데, 그 숫자가 지금도 맞는지 알 수 없다.
 * **기억에 적힌 수치로 레이아웃을 설계하지 않는다** — 다시 잰다.
 *
 * 사용: node scripts/measure-holding-row.mjs [URL]
 */
import { chromium } from 'playwright-core'

const BASE = process.argv[2] || 'https://daonwealth.com'
const browser = await chromium.launch({ channel: 'chromium' })

async function measure(label, width, height, mobile) {
  const ctx = await browser.newContext({
    viewport: { width, height }, isMobile: mobile, hasTouch: mobile,
    userAgent: mobile
      ? 'Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36'
      : undefined,
  })
  const page = await ctx.newPage()
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await page.evaluate(async () => {
    const r = await fetch('/api/auth/demo', { method: 'POST' })
    const j = await r.json()
    localStorage.setItem('authToken', j.token)
  })
  await page.goto(BASE, { waitUntil: 'domcontentloaded' })
  await page.waitForSelector('.holding-row', { timeout: 30000 }).catch(() => {})

  const out = await page.evaluate(() => {
    const row = document.querySelector('.holding-row')
    if (!row) return null
    const cs = getComputedStyle(row)
    const cells = {}
    for (const k of ['h-avatar', 'h-identity', 'h-meta', 'h-spark', 'h-value', 'h-pnl', 'h-actions']) {
      const el = row.querySelector(':scope > .' + k)
      if (!el) { cells[k] = 'none'; continue }
      const d = getComputedStyle(el).display
      const r = el.getBoundingClientRect()
      cells[k] = d === 'none' ? 'hidden' : Math.round(r.width) + 'px'
    }
    // 이름이 몇 줄로 접히는지 — 두 줄이면 폭이 모자란 것이다
    const name = row.querySelector('.h-identity-name')
    const lines = name
      ? Math.round(name.getBoundingClientRect().height /
                   (parseFloat(getComputedStyle(name).lineHeight) || 18))
      : 0
    return {
      rowWidth: Math.round(row.getBoundingClientRect().width),
      columns: cs.gridTemplateColumns,
      gap: cs.columnGap,
      cells,
      nameLines: lines,
      appMode: document.body.className.includes('app-mode-app'),
    }
  })
  console.log(`\n── ${label} (${width}px) ──`)
  if (!out) { console.log('  보유 행을 찾지 못했다 (데모 계정에 보유 종목이 없나?)'); }
  else {
    console.log('  행 폭      :', out.rowWidth + 'px', out.appMode ? '· app-mode-app' : '')
    console.log('  grid 열    :', out.columns)
    console.log('  column-gap :', out.gap)
    for (const [k, v] of Object.entries(out.cells)) {
      console.log(`    ${k.padEnd(12)} ${v}`)
    }
    console.log('  종목명 줄수:', out.nameLines)
  }
  await ctx.close()
}

await measure('모바일', 390, 844, true)
await measure('좁은 모바일', 360, 780, true)
await measure('데스크톱', 1280, 900, false)
await browser.close()
