import React, { useEffect, useState } from 'react'
import { api } from '../../../api'
import './IndexMacroNews.css'

type NewsItem = { title: string; url: string; source: string; published_at: string | null }
type Feed = {
  items: NewsItem[]
  unavailable_sources: string[]
  status: 'ok' | 'unavailable' | 'unconfigured'
}

const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })

function displayDate(date: string) {
  return date.length === 10 ? date : dateFormat.format(new Date(date))
}

export function IndexMacroNews({ symbol }: { symbol: string }) {
  const [feed, setFeed] = useState<Feed>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    api<Feed>('/api/indices/' + encodeURIComponent(symbol) + '/macro-news', { signal: controller.signal })
      .then(result => { if (!controller.signal.aborted) setFeed(result) })
      .catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [symbol, attempt])

  function retry() {
    setError('')
    setFeed(undefined)
    setAttempt(value => value + 1)
  }

  return <section className="panel index-macro-news">
    <h2>官方宏观消息</h2>
    {error ? <p role="alert">{error} <button className="secondary" onClick={retry}>重试</button></p>
      : !feed ? <p role="status">正在读取官方 RSS…</p>
      : feed.status === 'unconfigured' ? <p>该市场暂无已接入的官方 RSS。</p>
      : <>
        {feed.unavailable_sources.length > 0 && <p role="status">
          暂时无法读取：{feed.unavailable_sources.join('、')}。稍后重新打开可查看更新。
        </p>}
        {feed.items.length > 0 ? <ul>
          {feed.items.map(item => <li key={item.url}>
            <a href={item.url} target="_blank" rel="noopener noreferrer">{item.title}</a>
            <div className="index-macro-meta">
              <span>{item.source}</span>
              {item.published_at && <time dateTime={item.published_at}>{displayDate(item.published_at)}</time>}
            </div>
          </li>)}
        </ul> : feed.status === 'ok' && <p>官方来源暂无消息。</p>}
      </>}
  </section>
}
