// Browser-only API fixtures for the merged index and stock workflow.
module.exports = async page => {
  const counts = new Map()
  let reportRequest
  let searchMarket
  let chartTimeframe
  const rows = [{ date: '2026-12-03', open: 190, low: 189, high: 193, close: 192, volume: 100 }]
  const observations = [
    { market: 'US', market_name: '美股', kind: 'volatility', indicator: 'VIX', value: 21.67 },
    { market: 'KR', market_name: '韩股', kind: 'volatility', indicator: 'VKOSPI', value: 48.71 },
    { market: 'JP', market_name: '日股', kind: 'greed', indicator: 'Nikkei Fear & Greed', value: 26 },
  ].map(row => ({ ...row, date: '2026-12-04', source: 'Fixture', basis: '测试口径', url: 'https://example.org/sentiment' }))
  const item = { title: '美国宏观报道', url: 'https://example.org/story', source: 'example.org', published_at: null }
  await page.route('**/api/**', async route => {
    const url = new URL(route.request().url())
    const path = decodeURIComponent(url.pathname)
    counts.set(path, (counts.get(path) || 0) + 1)
    if (path === '/api/auth/me') return route.fulfill({ json: { username: 'fixture', role: 'admin' } })
    if (path === '/api/market-sentiment') return route.fulfill({ json: { observations } })
    if (path === '/api/indices') return route.fulfill({ json: [{ symbol: '^NDX', market: 'US', name: '美国 · 纳斯达克 100' }] })
    if (path === '/api/indices/^NDX') return route.fulfill({ json: { rows, momentum: 1, signal: '方向未确认' } })
    if (path === '/api/indices/^NDX/outlook') return route.fulfill({ json: null })
    if (path === '/api/stocks/search') {
      searchMarket = url.searchParams.get('market')
      return route.fulfill({ json: { results: [{ code: 'AAPL', name: 'Apple', market: 'US' }] } })
    }
    if (path === '/api/stock-terminal/US/AAPL/klines') {
      chartTimeframe = url.searchParams.get('timeframe')
      return route.fulfill({ json: { rows } })
    }
    if (path.startsWith('/api/market-news/')) {
      return route.fulfill({ json: { status: 'ok', items: path.endsWith('/media') ? [item] : [], unavailable_sources: [] } })
    }
    if (path === '/api/screening/single-stock') {
      reportRequest = route.request().postDataJSON()
      return route.fulfill({ json: { run_id: 'one', status: 'running' } })
    }
    if (path.endsWith('/one/progress')) return route.fulfill({
      contentType: 'text/event-stream', body: 'data: {"status":"completed","pct":100}\n\n',
    })
    if (path.endsWith('/one')) return route.fulfill({
      json: { status: 'completed', report: { status: 'stored', report_id: 'single_stock-one' } },
    })
    return route.fulfill({ json: { history: [] } })
  })

  await page.goto('http://127.0.0.1:5175/?page=indices')
  await page.getByRole('heading', { name: '市场分析' }).waitFor()
  const volatility = page.getByRole('region', { name: '恐慌指数', exact: true })
  const greed = page.getByRole('region', { name: '恐惧与贪婪指数', exact: true })
  await volatility.getByText('48.71%', { exact: true }).waitFor()
  await greed.getByText('26.00 分', { exact: true }).waitFor()
  if (await greed.getByText('韩股', { exact: true }).count()) throw new Error('Missing greed row should be omitted')
  await page.getByRole('heading', { name: /纳斯达克 100/ }).waitFor()
  if (await page.getByRole('button', { name: '全市场筛选', exact: true }).count()) throw new Error('Bulk entry is still visible')
  await page.getByRole('link', { name: item.title }).waitFor()
  if (await page.getByRole('link', { name: item.title }).getAttribute('href') !== item.url) throw new Error('Wrong article URL')
  const news = page.getByRole('region', { name: '市场消息' })
  const newsBeforeSwitch = await news.elementHandle()

  await page.getByRole('button', { name: '股票', exact: true }).click()
  await greed.getByText('26.00 分', { exact: true }).waitFor()
  if (counts.get('/api/market-sentiment') !== 1) throw new Error('Switching instrument type refetched market sentiment')
  await news.getByRole('heading', { name: '官方宏观消息', exact: true }).waitFor()
  await news.getByRole('link', { name: item.title }).waitFor()
  if (!(await news.evaluate((region, previous) => region === previous, newsBeforeSwitch))) {
    throw new Error('Switching instrument type remounted the shared news region')
  }
  if (await page.locator('#stock-analysis-form select').count()) throw new Error('The stock form still has dropdowns')
  await page.getByPlaceholder(/输入股票名称/).fill('Apple')
  await page.getByText('Apple', { exact: true }).click()
  await page.locator('.kline-panel-wrap canvas').first().waitFor()
  await page.getByRole('link', { name: item.title }).waitFor()
  for (const kind of ['official', 'media']) {
    if (counts.get('/api/market-news/US/' + kind) !== 1) throw new Error('Duplicated market ' + kind + ' request')
  }
  if (reportRequest || searchMarket !== 'ALL' || chartTimeframe !== '1d' || counts.has('/api/rules')) {
    throw new Error('Stock selection must search across markets and load the daily chart without fetching rules')
  }
  await page.getByRole('button', { name: '生成报告', exact: true }).click()
  await page.getByRole('link', { name: '查看报告', exact: true }).waitFor()
  if (reportRequest.market !== 'US' || reportRequest.timeframe !== '1d' ||
      !reportRequest.generate_report || 'chain_key' in reportRequest) {
    throw new Error('Report must use the selected market, daily bars, and the default rule chain')
  }
  await page.getByRole('button', { name: '指数', exact: true }).click()
  await page.getByRole('button', { name: '股票', exact: true }).click()
  if (await page.getByPlaceholder(/输入股票名称/).inputValue() !== 'Apple') throw new Error('Stock selection was lost')
  return 'PASS: news stays mounted before selecting a stock, shared market requests, selection survives switching'
}
