import { useEffect, useState } from 'react'
import { api } from '../../../api'
import './MarketSentiment.css'

type Observation = {
  market: string
  market_name: string
  kind: 'volatility' | 'greed'
  indicator: string
  basis: string
  value: number
  date: string
  source: string
  url: string
}

function SentimentChart({ rows, kind }: { rows: Observation[]; kind: Observation['kind'] }) {
  if (!rows.length) return null
  const isVolatility = kind === 'volatility'
  const max = isVolatility ? Math.max(25, Math.ceil(rows[0].value / 25) * 25) : 100
  const unit = isVolatility ? '%' : ' 分'
  return <section className={`sentiment-chart sentiment-${kind}`} aria-labelledby={`sentiment-${kind}-title`}>
    <h3 id={`sentiment-${kind}-title`}>{isVolatility ? '恐慌指数' : '恐惧与贪婪指数'}</h3>
    <p className="sentiment-meta">{isVolatility ? '年化隐含波动率' : '0–100 分 · 分数越高越偏贪婪'}</p>
    <ul className="sentiment-bars">
      {rows.map(row => <li key={row.market} className="sentiment-row">
        <div>
          <strong>{row.market_name}</strong>
          <span className="sentiment-meta">{row.indicator}{row.basis.includes('快照') ? ' · 快照' : ''}</span>
        </div>
        <span className="sentiment-track" aria-hidden="true">
          <span style={{ width: `${row.value / max * 100}%` }} />
        </span>
        <div className="sentiment-value">
          <strong>{row.value.toFixed(2)}{unit}</strong>
          <a className="sentiment-meta" href={row.url} target="_blank" rel="noreferrer"
            title={`${row.source} · ${row.basis}`}
            aria-label={`${row.market_name} ${row.date} · ${row.source} · ${row.basis}`}>{row.date}</a>
        </div>
      </li>)}
      <li className="sentiment-row" aria-hidden="true">
        <span />
        <div className="sentiment-scale sentiment-meta"><span>0</span><span>{max}{isVolatility ? '%' : ''}</span></div>
        <span />
      </li>
    </ul>
  </section>
}

export function MarketSentiment() {
  const [observations, setObservations] = useState<Observation[]>()

  useEffect(() => {
    const controller = new AbortController()
    api<{ observations: Observation[] }>('/api/market-sentiment', { signal: controller.signal })
      .then(data => { if (!controller.signal.aborted) setObservations(data.observations) })
      .catch(() => { if (!controller.signal.aborted) setObservations([]) })
    return () => controller.abort()
  }, [])

  const sorted = [...(observations ?? [])].sort((a, b) => b.value - a.value)
  return <section className="panel market-sentiment" aria-labelledby="market-sentiment-title">
    <h2 id="market-sentiment-title">全球市场情绪</h2>
    {observations === undefined ? <p className="sentiment-meta" role="status">正在获取市场情绪数据…</p>
      : observations.length === 0 ? <p className="sentiment-meta">暂无可用数据</p>
        : <>
          <div className="sentiment-charts">
            <SentimentChart rows={sorted.filter(row => row.kind === 'volatility')} kind="volatility" />
            <SentimentChart rows={sorted.filter(row => row.kind === 'greed')} kind="greed" />
          </div>
          <p className="sentiment-meta">
            以各行标注日期为准。A 股波动率采用沪深 300ETF 近月平值期权。
            恐惧与贪婪分数按各发布方口径计算。
          </p>
        </>}
  </section>
}
