import React, { useEffect, useState } from 'react'
import { api } from '../../../api'

export type PublishedForecast = {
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

type ForecastRow = { symbol: string; name: string; session: string; report_id: string | null; forecast: PublishedForecast | null }

function points(value: number) {
  return value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
}

export function ForecastTable({ rows }: { rows: ForecastRow[] }) {
  return <div className="table-wrap"><table aria-label="指数次日预测">
    <thead><tr><th scope="col">指数</th><th scope="col">预测交易日</th><th scope="col">预计开盘</th>
      <th scope="col">预计收盘</th><th scope="col">收盘较昨收</th><th scope="col">数据状态</th></tr></thead>
    <tbody>{rows.map(({ symbol, name, session, report_id, forecast }) => <tr key={symbol}>
      <th scope="row">{report_id ? <a href={'?page=reports&report_id=' + encodeURIComponent(report_id)}>{name}</a> : name}</th>
      <td>{session}</td>
      <td>{forecast ? points(forecast.open) : '—'}</td>
      <td>{forecast ? points(forecast.close) : '—'}</td>
      <td>{forecast ? <>
        {forecast.close_direction} {Math.abs(forecast.close_change_pct).toFixed(2)}%
        {!forecast.close_signal && <small>（未达信号门槛）</small>}
      </> : '—'}</td>
      <td>{!forecast ? '等待预测' : forecast.status === 'reference' ? '日线参考'
        : forecast.model === 'nq' ? 'NQ 盘前预测' : forecast.model === 'hsi_futures' ? '恒指期货盘前预测'
          : symbol === '000001.SS' ? '日线盘前预测' : '日线盘前预测（期货数据缺失）'}</td>
    </tr>)}</tbody>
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
