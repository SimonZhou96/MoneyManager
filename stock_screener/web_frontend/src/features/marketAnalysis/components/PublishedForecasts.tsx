import React, { useEffect, useState } from 'react'
import { api } from '../../../api'

type LegacyForecast = {
  session: string
  status: 'reference' | 'ready'
  model: 'daily' | 'hsi_futures' | 'nq'
  base_date: string
  previous_close: number
  open: number
  close: number
  close_direction: '涨' | '跌' | '持平'
  close_change_pct: number
  close_signal: boolean
}

type RangePoints = {
  session: string
  base_date: string
  previous_close: number
  high: number
  low: number
}
type RangeForecast = RangePoints & ({ model: 'next-session-range-v1' } | {
  model: 'next-session-range-v2'
  expected_high: number
  expected_low: number
  interval_80: { low: number; high: number }
  sigma_forecast: number
  coverage_252: number | null
})
export type PublishedForecast = LegacyForecast | RangeForecast

type ForecastRow = { symbol: string; name: string; session: string; report_id: string | null; forecast: PublishedForecast | null }

function points(value: number) {
  return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function ForecastTable({ rows }: { rows: ForecastRow[] }) {
  const legacy = rows.some(row => row.forecast && 'open' in row.forecast)
  const showInterval = rows.some(row => row.forecast?.model === 'next-session-range-v2')
  return <div className="table-wrap"><table aria-label="指数次日预测">
    <thead><tr><th scope="col">指数</th><th scope="col">预测交易日</th>
      <th scope="col">{legacy ? '预计开盘' : '预计最高价'}</th>
      <th scope="col">{legacy ? '预计收盘' : '预计最低价'}</th>
      {legacy && <><th scope="col">收盘较昨收</th><th scope="col">数据状态</th></>}
      {showInterval && <><th scope="col">80% 预测区间</th><th scope="col">近期覆盖率</th></>}
    </tr></thead>
    <tbody>{rows.map(({ symbol, name, session, report_id, forecast }) => {
      const archived = forecast && 'open' in forecast ? forecast : null
      const range = forecast && 'high' in forecast ? forecast : null
      const har = range?.model === 'next-session-range-v2' ? range : null
      return <tr key={symbol}>
        <th scope="row">{report_id ? <a href={'?page=reports&report_id=' + encodeURIComponent(report_id)}>{name}</a> : name}</th>
        <td>{session}</td>
        {forecast ? <>
          <td>{range ? points(har?.expected_high ?? range.high) : archived ? points(archived.open) : '—'}</td>
          <td>{range ? points(har?.expected_low ?? range.low) : archived ? points(archived.close) : '—'}</td>
          {legacy && <>
            <td>{archived ? <>
              {archived.close_direction} {Math.abs(archived.close_change_pct).toFixed(2)}%
              {!archived.close_signal && <small>（未达信号门槛）</small>}
            </> : '—'}</td>
            <td>{archived?.status === 'reference' ? '日线参考'
              : archived?.model === 'nq' ? 'NQ 盘前预测'
                : archived?.model === 'hsi_futures' ? '恒指期货盘前预测' : '日线预测'}</td>
          </>}
          {showInterval && <>
            <td>{har ? `${points(har.interval_80.low)}–${points(har.interval_80.high)}` : '—'}</td>
            <td>{har?.coverage_252 == null ? '—' : `${(100 * har.coverage_252).toFixed(1)}%`}</td>
          </>}
        </> : <td colSpan={2 + (legacy ? 2 : 0) + (showInterval ? 2 : 0)}>等待预测</td>}
      </tr>
    })}</tbody>
  </table></div>
}

export function PublishedForecasts() {
  const [rows, setRows] = useState<ForecastRow[]>()
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function load() {
      try {
        const data = await api<ForecastRow[]>('/api/indices/next-session-forecasts', { signal: controller.signal })
        if (controller.signal.aborted) return
        setRows(data)
        setError('')
      } catch (err) {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '暂时无法读取预测')
      } finally {
        if (!controller.signal.aborted) timer = setTimeout(load, 60_000)
      }
    }
    void load()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [])
  return <section className="panel">
    <h2>指数次日预测</h2>
    {rows ? <ForecastTable rows={rows} /> : !error && <p role="status">正在读取预测…</p>}
    {error && <p role="status">{error}</p>}
  </section>
}
