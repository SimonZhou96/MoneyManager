import React, { useEffect, useState } from 'react'
import { api } from '../../api'
import { IndexOutlook } from './components/IndexOutlook'
import { IndexMacroNews } from './components/IndexMacroNews'
import { KlineChart } from './components/KlineChart'

type IndexItem = { symbol: string; name: string }
type Bar = { date: string; open: number; high: number; low: number; close: number }
type History = { rows: Bar[]; momentum: number | null; signal: string; source?: string }

function IndexHistory({ item }: { item: IndexItem }) {
  const [history, setHistory] = useState<History>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setError('')
    api<History>('/api/indices/' + encodeURIComponent(item.symbol), { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setHistory(data) })
      .catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [item.symbol, attempt])

  if (error) return <p role="alert">{error} <button onClick={() => setAttempt(n => n + 1)}>重试</button></p>
  if (!history) return <p role="status">正在获取 {item.name} 日线…</p>
  const last = history.rows[history.rows.length - 1]
  return <section className="panel">
    <h2>{item.name} · {history.signal}</h2>
    <p>截至 {last.date} 收盘　{last.close.toLocaleString('zh-CN', { maximumFractionDigits: 2 })} 点
     　｜　126 个交易日涨跌幅　{history.momentum == null ? '数据不足' : history.momentum.toFixed(2) + '%'}</p>
    <KlineChart rows={history.rows} timeframe="1d" symbol={item.symbol} loading={false} error="" showMA />
    <p>简单均线　<span style={{color: "#fbbf24"}}>5 日</span>　<span style={{color: "#f97316"}}>10 日</span>　<span style={{color: "#e879f9"}}>20 日</span>　<span style={{color: "#38bdf8"}}>60 日</span></p>
    <details><summary>指标口径与研究依据</summary>
      <p>日线来源为 {history.source ?? 'Yahoo Finance'}，以指数当地交易日为准。收盘价高于 20 日简单均线、20 日线高于 60 日线，且 126 个交易日涨跌幅为正，标记上升；三项反向时标记下降。条件冲突显示方向未确认，少于 127 条有效日线显示数据不足。</p>
      <p>均线用于识别趋势，半年价格动量用于核对方向。20、60、126 是本页采用的观察窗口，尚未验证其跨市场预测能力。</p>
      <a href="https://doi.org/10.1111/j.1540-6261.1992.tb04681.x">Brock 等，1992 · 均线规则</a>
      {' · '}<a href="https://doi.org/10.1016/j.jfineco.2011.11.003">Moskowitz 等，2012 · 时间序列动量</a>
    </details>
  </section>
}

export function IndexAnalysisPage() {
  const [items, setItems] = useState<IndexItem[]>([])
  const [symbol, setSymbol] = useState('^NDX')
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setError('')
    api<IndexItem[]>('/api/indices', { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setItems(data) })
      .catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [attempt])
  const item = items.find(entry => entry.symbol === symbol)
  return <>
    <h1>指数分析</h1>
    {error ? <p role="alert">{error} <button onClick={() => setAttempt(n => n + 1)}>重试</button></p>
      : !item ? <p role="status">正在加载指数列表…</p>
      : <><label>选择指数　<select value={symbol} onChange={e => setSymbol(e.target.value)}>
        {items.map(entry => <option key={entry.symbol} value={entry.symbol}>{entry.name}</option>)}
      </select></label><IndexHistory key={'IndexHistory:' + symbol} item={item} />
        <IndexMacroNews key={'IndexMacroNews:' + symbol} symbol={symbol} />
        <IndexOutlook key={'IndexOutlook:' + symbol} symbol={symbol} /></>}
  </>
}
