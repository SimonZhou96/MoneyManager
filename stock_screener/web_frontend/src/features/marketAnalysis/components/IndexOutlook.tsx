import React, { useEffect, useState } from 'react'
import { api } from '../../../api'

type Job = {
  job_id: string
  status: 'queued' | 'running' | 'succeeded' | 'failed'
  report_id: string | null
  error_message: string | null
}

export function IndexOutlook({ symbol }: { symbol: string }) {
  const [job, setJob] = useState<Job | null>(null)
  const [loading, setLoading] = useState(true)
  const [submitting, setSubmitting] = useState(false)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)
  const path = '/api/indices/' + encodeURIComponent(symbol) + '/outlook'

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function refresh() {
      try {
        const current = await api<Job | null>(path, { signal: controller.signal })
        if (controller.signal.aborted) return
        setJob(current)
        if (current?.status === 'queued' || current?.status === 'running') timer = setTimeout(refresh, 2500)
      } catch (err) {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '无法读取任务状态')
      } finally {
        if (!controller.signal.aborted) setLoading(false)
      }
    }
    void refresh()
    return () => { controller.abort(); clearTimeout(timer) }
  }, [path, revision])

  async function submit() {
    setSubmitting(true)
    setError('')
    try {
      setJob(await api<Job>(path, { method: 'POST' }))
      setRevision(value => value + 1)
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法提交任务')
    } finally {
      setSubmitting(false)
    }
  }

  const active = job?.status === 'queued' || job?.status === 'running'
  const nextSession = symbol === '000001.SS' || symbol === '^HSI'
  const reportUrl = job?.report_id
    ? '?page=reports&report_id=' + encodeURIComponent(job.report_id)
    : ''

  return <section className="panel">
    <h2>AI 指数助手</h2>
    <p>{nextSession ? '预测下一交易日的开盘价、收盘价和收盘相对昨收的涨跌。' : '分析未来 5 个交易日的方向、参考收盘点位和盘中上下行点位。'}</p>
    <button className="primary" type="button" onClick={submit} disabled={loading || submitting || active}>
      {submitting ? '正在提交…' : job?.status === 'failed' ? '重试生成' : nextSession ? '生成次日预测' : '生成未来一周报告'}
    </button>
    <div role="status">
      {loading && <p>正在读取最近任务…</p>}
      {job?.status === 'queued' && <p>排队中，可以离开此页。</p>}
      {job?.status === 'running' && <p>分析中，完成后可在报告查询中查看。</p>}
      {job?.status === 'failed' && <p>{job.error_message || '任务失败，请重试。'}</p>}
      {reportUrl && <p><a href={reportUrl}>查看报告</a></p>}
    </div>
    {error && <p role="alert">{error}{' '}
      <button className="secondary" type="button" onClick={() => { setError(''); setRevision(n => n + 1) }}>
        刷新任务状态
      </button>
    </p>}
  </section>
}
