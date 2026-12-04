import React, { useEffect, useState } from 'react'
import { api } from '../../../api'
import './IndexMacroNews.css'

export type NewsItem = { title: string; url: string; source: string; published_at: string | null; seen_at?: string | null }
export type IndexNewsFeed = {
  items: NewsItem[]
  unavailable_sources: string[]
  status: 'ok' | 'partial' | 'stale' | 'unavailable' | 'unconfigured'
  last_success_at?: string
}

const dateFormat = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' })
const marketFeeds = new Map<string, { promise: Promise<IndexNewsFeed>; expiresAt: number }>()

function marketFeed(market: string, media: boolean) {
  const key = '/api/market-news/' + encodeURIComponent(market === 'A' ? 'CN' : market) + (media ? '/media' : '/official')
  const cached = marketFeeds.get(key)
  if (cached && cached.expiresAt > Date.now()) return cached.promise
  const request = { expiresAt: Infinity, promise: api<IndexNewsFeed>(key) }
  marketFeeds.set(key, request)
  request.promise.then(
    feed => { request.expiresAt = Date.now() + (feed.status === 'ok' && !feed.unavailable_sources.length ? 300_000 : 60_000) },
    () => { if (marketFeeds.get(key) === request) marketFeeds.delete(key) },
  )
  return request.promise
}

function displayDate(date: string) {
  return date.length === 10 ? date : dateFormat.format(new Date(date))
}

function IndexMacroNews({ market, media = false }: { market: string; media?: boolean }) {
  const [feed, setFeed] = useState<IndexNewsFeed>()
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)

  useEffect(() => {
    let active = true
    marketFeed(market, media)
      .then(result => { if (active) setFeed(result) })
      .catch(err => { if (active) setError(err.message) })
    return () => { active = false }
  }, [market, media, attempt])

  function retry() {
    setError('')
    setFeed(undefined)
    setAttempt(value => value + 1)
  }

  return <section className="panel index-macro-news">
    <h2>{media ? '媒体报道' : '官方宏观消息'}</h2>
    {error ? <p role="alert">{error} <button className="secondary" onClick={retry}>重试</button></p>
      : !feed ? <p role="status">{media ? '正在读取媒体报道…' : '正在读取官方 RSS…'}</p>
      : feed.status === 'unconfigured' ? <p>{media ? '该市场暂无媒体报道来源。' : '该市场暂无已接入的官方 RSS。'}</p>
      : <>
        {feed.status === 'stale' ? <p role="status">采集更新延迟，正在显示已保存的报道。</p>
          : feed.status === 'partial' ? <p role="status">GDELT 新闻搜索暂不可用，当前只显示其最近 15 分钟收录的报道。</p>
          : feed.unavailable_sources.length > 0 && <p role="status">
          暂时无法读取：{feed.unavailable_sources.join('、')}。稍后重新打开可查看更新。
        </p>}
        {feed.last_success_at && <p className="index-macro-meta">最近采集于 {displayDate(feed.last_success_at)}</p>}
        {feed.items.length > 0 ? <ul>
          {feed.items.map(item => <li key={item.url}>
            <a href={item.url} target="_blank" rel="noopener noreferrer">{item.title}</a>
            <div className="index-macro-meta">
              <span>{item.source}</span>
              {item.published_at && <time dateTime={item.published_at}>{displayDate(item.published_at)}</time>}
              {item.seen_at && <time dateTime={item.seen_at}>GDELT 收录于 {displayDate(item.seen_at)}</time>}
            </div>
          </li>)}
        </ul> : feed.status === 'partial' ? <p>最近 15 分钟暂无匹配报道。</p>
          : (feed.status === 'ok' || feed.status === 'stale') && <p>{media ? '已采集的报道里暂无匹配。' : '官方来源暂无消息。'}</p>}
      </>}
  </section>
}

export function MarketNews({ market }: { market: string }) {
  const code = market === 'A' ? 'CN' : market
  const labels: Record<string, string> = {
    US: '美国', CN: '中国内地', HK: '中国香港', JP: '日本', KR: '韩国', EU: '欧洲', GB: '英国',
  }
  return <div role="region" aria-label="市场消息">
    <p>消息市场 · {labels[code] ?? code}</p>
    <IndexMacroNews key={code + ':official'} market={code} />
    <IndexMacroNews key={code + ':media'} market={code} media />
  </div>
}
