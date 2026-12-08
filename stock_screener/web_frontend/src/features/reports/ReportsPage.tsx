import React, { useEffect, useRef, useState } from 'react'
import { api } from '../../api'
import type { IndexNewsFeed, NewsItem } from '../marketAnalysis/components/IndexMacroNews'
import { ForecastTable, type PublishedForecast } from '../marketAnalysis/components/PublishedForecasts'
import './reports.css'

export type ReportAnalysis = {
  analysis_status?: string
  summary?: string
  reliability_score?: number | null
  confidence_score?: number | null
  signal_bias?: string
  positive_factors?: string[]
  risk_factors?: string[]
  macro_factors?: string[]
  company_events?: string[]
  market_hot_news?: string[]
  company_hot_news?: string[]
  news_impact?: string
  source_urls?: string[]
  data_gaps?: string[]
  factor_citations?: Record<string, { label?: string; url?: string }[]>
}
export type ReportStock = {
  code: string
  name: string
  instrument_type?: string
  screening?: { sector?: string; conditions_met?: string; pe_ratio?: string; market_cap?: string }
  score?: { final_score?: number; formula?: string }
  analysis?: ReportAnalysis
}
export type ReportMarket = {
  market: string
  market_label?: string
  task_date?: string
  timeframe?: string
  hot_sectors?: string[]
  stocks: ReportStock[]
}
type IndexOutlookContent = {
  direction: string
  base_date: string
  base_close: number
  sessions: string[]
  daily_forecasts?: {
    date: string; open: number; close: number; direction: '涨' | '跌' | '持平' | '方向不明'
    direction_evidence?: { method: string; validation_sessions: number; balanced_accuracy_pct: number; p_value: number
      direction_by_class: Record<'up' | 'down' | 'flat', DirectionRecall> } | null
  }[]
  calibration?: {
    selected_method: string
    window_count: number
    session_count: number
    from_date: string
    through_date: string
    selection_rule?: 'balanced_accuracy' | 'insufficient_directions'
    candidates: Record<string, { label: string; eligible: boolean; mae_pct: number; open_mae: number; close_mae: number;
      open_rmse: number; close_rmse: number; direction_hits: number; direction_accuracy_pct: number;
      balanced_accuracy_pct?: number | null; direction_by_class?: Record<'up' | 'down' | 'flat', DirectionRecall> }>
  } | null
  reference_close: number
  upper_level: number
  lower_level: number
  sample_count: number
  matching_count: number
  method: string
  history_start: string
  history_source?: string
  historical_up_share: number
  historical_down_share: number
  ma20: number
  ma60: number
  move5_pct: number
  atr_pct: number
  calendar_note?: string
  ndx_premarket?: {
    session: string; captured_at: string; checkpoint: string; previous_close: number
    close_direction: '涨' | '跌' | '持平'; close_change_pct: number; close_signal: boolean
  }
  ndx_premarket_pending?: boolean
  asia_next_session?: {
    market: 'SSE' | 'HSI'; session: string; status: 'pending' | 'reference' | 'ready'; model?: 'daily' | 'hsi_futures'
    previous_close?: number; close_direction?: '涨' | '跌' | '持平'; close_change_pct?: number; close_signal?: boolean
  }
}
type DirectionRecall = { hits: number; count: number; accuracy_pct: number | null }
type NextRangeContent = Pick<IndexOutlookContent, 'base_date' | 'base_close' | 'history_source' | 'calendar_note'> & {
  range_forecast: { date: string; high: number; low: number; lookback_sessions: number }
  range_backtest?: { sessions: number; from_date: string; through_date: string; high_mae: number; low_mae: number }
  completed_review?: { report_id: string; date: string; actual_high: number; actual_low: number;
    high_error: number; low_error: number }[]
}
type NewsTrialScore = {
  direction_by_class: Record<'up' | 'down' | 'flat', DirectionRecall>
  balanced_accuracy_pct: number | null
}
type IndexNewsTrial = {
  session: string
  cutoff_at: string
  baseline_direction: string
  adjusted?: { direction: string; reason: string; news_ids: string[] }
  news: (NewsItem & { id: string; kind: 'official' | 'media' })[]
  evaluation?: { session_count: number; baseline?: NewsTrialScore; adjusted?: NewsTrialScore }
}

function directionRecall(result?: DirectionRecall) {
  return result?.accuracy_pct == null ? '—' : `${result.hits}/${result.count}（${result.accuracy_pct.toFixed(1)}%）`
}

type PreviousReport = { report_id: string; task_date: string; summary: string; title?: string; match_reasons?: string[] }

export type ReportContent = {
  index_forecast?: PublishedForecast
  index_outlook?: IndexOutlookContent | NextRangeContent
  index_news_trial?: IndexNewsTrial
  explanation?: string
  ai_note?: string
  news?: NewsItem[]
  unavailable_sources?: string[]
  media_news?: IndexNewsFeed
  previous_reports?: PreviousReport[]
  instrument_context?: {
    previous_reports: PreviousReport[]
    official_news: IndexNewsFeed
    media_news: IndexNewsFeed
    screening_passed: boolean
  }
  schema_version: number
  overview: { task_id: string; task_type: string; task_date: string; timeframe: string; passed_count: number }
  markets: ReportMarket[]
  disclaimer?: string
}

export type ReportDocument = {
  report_id: string
  task_id: string
  task_type: string
  title: string
  summary: string
  markets: string[]
  codes: string[]
  names: string[]
  passed_count: number
  generated_at: string
  task_date?: string
  timeframe?: string
  chain_key?: string
  content?: ReportContent
  highlights?: Record<string, { text: string; matched: boolean }[][]>
}
export type ReportList = { reports: ReportDocument[]; total: number; page: number; page_size: number }

const TASK_TYPES: Record<string, string> = {
  market: '全市场筛选', single_stock: '个股筛选', custom_list: '自定义名单', scheduled: '定时筛选', index_outlook: '指数分析',
}
const MARKETS: Record<string, string> = { HK: '港股', US: '美股', A: 'A股', CN: '中国内地', JP: '日本', KR: '韩国', EU: '欧洲', GB: '英国' }

function ReportHighlight({ text = '', parts }: { text?: string; parts?: { text: string; matched: boolean }[] }) {
  if (!parts?.length) return <>{text}</>
  return <>{parts.map((part, index) => part.matched
    ? <mark className="report-highlight" key={index}>{part.text}</mark>
    : <React.Fragment key={index}>{part.text}</React.Fragment>)}</>
}

function reportTime(value: string) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}

function TextList({ title, items }: { title: string; items?: string[] }) {
  if (!items?.length) return null
  return <div className="report-content-group"><h4>{title}</h4><ul>{items.map((item, index) => <li key={`${item}-${index}`}>{item}</li>)}</ul></div>
}

function IndexReportNews({ title, items, unavailable, partial = false, stale = false }: {
  title: string; items?: NewsItem[]; unavailable?: string[]; partial?: boolean; stale?: boolean
}) {
  return <section className="report-content-section">
    <h3>{title}</h3>
    {stale && <p>生成报告时采集有延迟，下方是当时已保存的报道。</p>}
    {partial ? <p>GDELT 新闻搜索暂不可用，分析时只查到了其最近 15 分钟的收录窗口。</p>
      : !!unavailable?.length && <p>暂不可读：{unavailable.join('、')}</p>}
    {items?.length ? <ul>{items.map(item => <li key={item.url}>
      <a href={/^https?:\/\//i.test(item.url) ? item.url : undefined} target="_blank" rel="noopener noreferrer">{item.title}</a>
      {' · '}{item.source}{item.published_at && ' · ' + (item.published_at.length === 10 ? item.published_at : reportTime(item.published_at))}
      {item.seen_at && ' · GDELT 收录于 ' + reportTime(item.seen_at)}
    </li>)}</ul> : !unavailable?.length && <p>暂无可用消息。</p>}
  </section>
}

function PreviousReports({ reports }: { reports?: PreviousReport[] }) {
  if (!reports?.length) return null
  return <section className="report-content-section">
    <h3>本次参考的历史报告</h3>
    <ul>{reports.map(item => <li key={item.report_id}>
      <a href={'?page=reports&report_id=' + encodeURIComponent(item.report_id)}>{item.task_date} · {item.title || item.summary || '查看报告'}</a>
      {!!item.match_reasons?.length && <small> · {item.match_reasons.join(' · ')}</small>}
    </li>)}</ul>
  </section>
}

function IndexNewsComparison({ trial }: { trial: IndexNewsTrial }) {
  const score = trial.evaluation
  const balanced = (result?: NewsTrialScore) =>
    result?.balanced_accuracy_pct == null ? '—' : `${result.balanced_accuracy_pct.toFixed(1)}%`
  return <section className="report-content-section">
    <h3>下一交易日方向对照</h3>
    <p>{trial.session} · 日内收盘相对开盘 · 点位由行情模型计算</p>
    <div className="table-wrap"><table aria-label="下一交易日方向对照">
      <thead><tr><th scope="col">仅行情</th><th scope="col">行情加当天新闻</th></tr></thead>
      <tbody><tr><td>{trial.baseline_direction}</td><td>{trial.adjusted?.direction || '暂无判断'}</td></tr></tbody>
    </table></div>
    {trial.adjusted && <p>{trial.adjusted.reason}</p>}
    <details>
      <summary>查看当天新闻快照</summary>
      <p>截至 {reportTime(trial.cutoff_at)}，按纽约当日筛选。</p>
      {trial.news.length ? <ul>{trial.news.map(item => <li key={item.id}>
        {item.kind === 'official' ? '官方 · ' : '媒体 · '}
        <a href={/^https?:\/\//i.test(item.url) ? item.url : undefined} target="_blank" rel="noopener noreferrer">{item.title}</a>
        {' · '}{item.source}
        {item.published_at && ' · ' + (item.published_at.length === 10 ? item.published_at : reportTime(item.published_at))}
        {item.seen_at && ' · GDELT 收录于 ' + (item.seen_at.length === 10 ? item.seen_at : reportTime(item.seen_at))}
        {trial.adjusted?.news_ids.includes(item.id) && ' · 判断已引用'}
      </li>)}</ul> : <p>当天暂无符合时间条件的消息。</p>}
    </details>
    <h4>截至生成时的已收盘对照</h4>
    {score?.session_count ? <>
      <p>{score.session_count} 个交易日，每日只计最早发出的有效对照。</p>
      <div className="table-wrap"><table aria-label="新闻方向平衡准确率">
        <thead><tr><th scope="col">指标</th><th scope="col">仅行情</th><th scope="col">行情加当天新闻</th></tr></thead>
        <tbody>
          <tr><th scope="row">上涨命中</th><td>{directionRecall(score.baseline?.direction_by_class.up)}</td><td>{directionRecall(score.adjusted?.direction_by_class.up)}</td></tr>
          <tr><th scope="row">下跌命中</th><td>{directionRecall(score.baseline?.direction_by_class.down)}</td><td>{directionRecall(score.adjusted?.direction_by_class.down)}</td></tr>
          <tr><th scope="row">平衡准确率</th><td>{balanced(score.baseline)}</td><td>{balanced(score.adjusted)}</td></tr>
        </tbody>
      </table></div>
    </> : <p>{score ? '暂无已收盘的有效对照。' : '暂时无法读取历史对照。'}</p>}
  </section>
}

function IndexOutlookReport({ content, outlook }: { content: ReportContent; outlook: IndexOutlookContent }) {
  const points = (value: number) => value.toLocaleString('zh-CN', { maximumFractionDigits: 2 }) + ' 点'
  const days = outlook.daily_forecasts
  const hasIndependentDirection = days?.some(day => day.direction_evidence !== undefined)
  const premarket = outlook.ndx_premarket
  const showNqColumn = Boolean(premarket || outlook.ndx_premarket_pending)
  const backtest = outlook.calibration
  const next = outlook.asia_next_session
  const nextPoints = days?.[0]
  const figures = [
    ['五日整体方向', outlook.direction],
    ...(days?.length ? [] : [['第 5 日参考收盘', points(outlook.reference_close)]]),
    ['盘中上行参考位', points(outlook.upper_level)], ['盘中下行参考位', points(outlook.lower_level)],
  ]
  return <div className="report-structured">
    {next ? <section className="report-content-section">
      <h3>下一交易日预测</h3>
      <p>基准收盘 {outlook.base_date} · {points(outlook.base_close)}</p>
      {nextPoints && next.close_change_pct !== undefined ? <>
        <div className="table-wrap"><table aria-label="下一交易日预计点位">
          <thead><tr><th scope="col">交易日</th><th scope="col">预计开盘</th><th scope="col">预计收盘</th>
            <th scope="col">收盘相对昨收</th></tr></thead>
          <tbody><tr><td>{next.session}</td><td>{points(nextPoints.open)}</td><td>{points(nextPoints.close)}</td>
            <td>{next.close_direction} {Math.abs(next.close_change_pct).toFixed(2)}%{next.close_signal ? '' : '（未达信号门槛）'}</td>
          </tr></tbody>
        </table></div>
        <p>{next.status === 'reference' ? '日线参考 · 盘前预测完成后可重新生成报告。'
          : next.model === 'hsi_futures' ? '日线模型＋恒指期货盘前修正。'
          : next.market === 'HSI'
            ? '恒指期货盘前数据缺失，本次采用日线模型。' : '日线模型。'}</p>
      </> : <p>{next.session} 的预测点位尚未生成。</p>}
    </section> : <section className="report-content-section">
      <h3>未来 5 个交易日量化展望</h3>
      <p>基准收盘 {outlook.base_date} · {points(outlook.base_close)}</p>
      {days?.length ? <>
        <div className="table-wrap">
          <table aria-label="未来 5 个交易日预计点位">
            <thead><tr><th scope="col">交易日</th><th scope="col">{hasIndependentDirection ? '参考开盘' : '预计开盘'}</th>
              <th scope="col">{hasIndependentDirection ? '参考收盘' : '预计收盘'}</th><th scope="col">日内涨跌</th>
              {showNqColumn && <th scope="col">收盘相对昨收</th>}</tr></thead>
            <tbody>{days.map(day => <tr key={day.date}>
              <td>{day.date}{premarket?.session === day.date && ' · NQ 盘前'}</td>
              <td>{points(day.open)}</td><td>{points(day.close)}</td><td>{day.direction}</td>
              {showNqColumn && <td>{premarket?.session === day.date
                ? `${premarket.close_direction} ${Math.abs(premarket.close_change_pct).toFixed(2)}%${premarket.close_signal ? '' : '（未达信号门槛）'}`
                : '—'}</td>}
            </tr>)}</tbody>
          </table>
        </div>
        {premarket && <p>首日 NQ 盘前预测以昨收 {points(premarket.previous_close)} 为基准，日内涨跌按预计收盘和预计开盘比较。</p>}
        {outlook.ndx_premarket_pending && <p>首日 NQ 盘前快照尚不可用，当前显示日线参考点位。</p>}
        <p>{hasIndependentDirection
          ? `${premarket ? '其余交易日的日内方向' : '日内方向'}由单独的模型判断。点位是参考估计。验证证据不足时，方向显示为不明。`
          : '日内涨跌按当天预计收盘和预计开盘比较。'}</p>
        {hasIndependentDirection && <details>
          <summary>查看日内方向验证</summary>
          <ul>{days.map(({ date, direction_evidence: evidence }) => <li key={date}>{date} · {evidence
            ? `${evidence.method} · ${evidence.validation_sessions} 个验证日 · 平衡准确率 ${evidence.balanced_accuracy_pct.toFixed(1)}% · 上涨命中 ${directionRecall(evidence.direction_by_class.up)} · 下跌命中 ${directionRecall(evidence.direction_by_class.down)} · 单侧检验 p 值 ${evidence.p_value.toFixed(3)}`
            : premarket?.session === date ? '按 NQ 盘前参考点位比较' : '验证样本不足'}</li>)}</ul>
        </details>}
      </> : <p>覆盖交易日 {outlook.sessions.join('、')}</p>}
      {outlook.calendar_note && <p>{outlook.calendar_note}</p>}
      <dl className="report-facts">{figures.map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    </section>}
    {content.index_news_trial && <IndexNewsComparison trial={content.index_news_trial} />}
    <section className="report-content-section">
      <h3>AI 市场解读</h3>
      {content.explanation && <p style={{ whiteSpace: 'pre-wrap' }}>{content.explanation}</p>}
      {content.ai_note && <p>{content.ai_note}</p>}
      <details>
        <summary>查看计算依据</summary>
        <p>20 日均线 {points(outlook.ma20)} · 60 日均线 {points(outlook.ma60)} · 近 5 日涨跌 {outlook.move5_pct}% · ATR(14) 占收盘价 {outlook.atr_pct}%</p>
        {!next && <><p>{outlook.method} · 使用 {outlook.sample_count} 个历史窗口，匹配 {outlook.matching_count} 个，历史数据始于 {outlook.history_start}。{outlook.history_source && '行情来源为 ' + outlook.history_source + '。'}</p>
          <p>这批历史窗口第 5 日收盘上涨占 {outlook.historical_up_share}%，下跌占 {outlook.historical_down_share}%。预计点位参考历史中位数。盘中上行参考位取历史高点的第 80 百分位，下行参考位取历史低点的第 20 百分位。</p></>}
      </details>
    </section>
    {backtest && <section className="report-content-section">
      <h3>{hasIndependentDirection ? '参考点位模型回测' : '回测与方法选择'}</h3>
      <p>本次采用{backtest.candidates[backtest.selected_method].label}。{backtest.selection_rule === 'balanced_accuracy'
        ? '先比较平衡准确率（上涨命中率和下跌命中率的平均值），同分时选点位误差更小的方法。'
        : backtest.selection_rule === 'insufficient_directions'
          ? '回测没有同时覆盖上涨日和下跌日，本次沿用近期走势基准。'
          : '方向命中需达到近期走势基准，再按开收盘点位误差选方法。'}</p>
      <p>{backtest.from_date} 至 {backtest.through_date} · {backtest.window_count} 个五日窗口 · {backtest.session_count} 个交易日</p>
      <div className="table-wrap">
        <table aria-label="各方法滚动回测结果">
          <thead><tr><th scope="col">方法</th><th scope="col">平均点位误差</th><th scope="col">开盘 MAE</th><th scope="col">收盘 MAE</th><th scope="col">日内方向命中</th>
            {backtest.selection_rule && <><th scope="col">上涨命中</th><th scope="col">下跌命中</th><th scope="col">平衡准确率</th></>}
          </tr></thead>
          <tbody>{Object.entries(backtest.candidates).map(([key, result]) => <tr key={key}>
            <td>{result.label}{key === backtest.selected_method ? '（本次采用）' : !result.eligible ? '（未达到选用条件）' : ''}</td>
            <td>{result.mae_pct}%</td><td>{points(result.open_mae)}</td><td>{points(result.close_mae)}</td>
            <td>{result.direction_hits}/{backtest.session_count}（{result.direction_accuracy_pct}%）</td>
            {backtest.selection_rule && <><td>{directionRecall(result.direction_by_class?.up)}</td>
              <td>{directionRecall(result.direction_by_class?.down)}</td>
              <td>{result.balanced_accuracy_pct == null ? '—' : `${result.balanced_accuracy_pct.toFixed(1)}%`}</td></>}
          </tr>)}</tbody>
        </table>
      </div>
      <p>这些成绩用于本次选方法。已发布预测的表现要与对应日期的实际行情核对。</p>
    </section>}
    <IndexReportSources content={content} />
  </div>
}

function IndexReportSources({ content }: { content: ReportContent }) {
  return <>
    <IndexReportNews title="分析时的官方宏观消息" items={content.news} unavailable={content.unavailable_sources} />
    {content.media_news && <IndexReportNews title="分析时的媒体报道" items={content.media_news.items}
      unavailable={content.media_news.unavailable_sources} partial={content.media_news.status === 'partial'} stale={content.media_news.status === 'stale'} />}
    <PreviousReports reports={content.previous_reports} />
  </>
}

function NextRangeReport({ content, outlook }: { content: ReportContent; outlook: NextRangeContent }) {
  const forecast = outlook.range_forecast
  const backtest = outlook.range_backtest
  const points = (value: number) => value.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + ' 点'
  return <div className="report-structured">
    <section className="report-content-section">
      <h3>下一交易日高低价预测</h3>
      <p>{forecast.date} · 基准收盘 {outlook.base_date} · {points(outlook.base_close)}</p>
      <dl className="report-facts">
        <div><dt>预计最高价</dt><dd>{points(forecast.high)}</dd></div>
        <div><dt>预计最低价</dt><dd>{points(forecast.low)}</dd></div>
      </dl>
      <p>取最近 {forecast.lookback_sessions} 个有效交易日的高低价相对基准收盘的变动中位数。{outlook.history_source && '行情来源为 ' + outlook.history_source + '。'}</p>
      {outlook.calendar_note && <p>{outlook.calendar_note}</p>}
    </section>
    {backtest && <section className="report-content-section">
      <h3>历史滚动误差</h3>
      <p>{backtest.from_date} 至 {backtest.through_date} · {backtest.sessions} 个交易日</p>
      <dl className="report-facts">
        <div><dt>最高价平均绝对误差</dt><dd>{points(backtest.high_mae)}</dd></div>
        <div><dt>最低价平均绝对误差</dt><dd>{points(backtest.low_mae)}</dd></div>
      </dl>
    </section>}
    {!!outlook.completed_review?.length && <section className="report-content-section">
      <h3>已发预测与实际行情</h3>
      <p>误差为预测值减去实际值。</p>
      <div className="table-wrap"><table aria-label="已发预测与实际高低价">
        <thead><tr><th scope="col">交易日</th><th scope="col">实际最高价</th><th scope="col">最高价误差</th>
          <th scope="col">实际最低价</th><th scope="col">最低价误差</th></tr></thead>
        <tbody>{outlook.completed_review.map(row => <tr key={row.date}>
          <td>{row.date}</td><td>{points(row.actual_high)}</td><td>{points(row.high_error)}</td>
          <td>{points(row.actual_low)}</td><td>{points(row.low_error)}</td>
        </tr>)}</tbody>
      </table></div>
    </section>}
    {content.index_news_trial && <IndexNewsComparison trial={content.index_news_trial} />}
    {(content.explanation || content.ai_note) && <section className="report-content-section">
      <h3>AI 市场解读</h3>
      {content.explanation && <p style={{ whiteSpace: 'pre-wrap' }}>{content.explanation}</p>}
      {content.ai_note && <p>{content.ai_note}</p>}
    </section>}
    <IndexReportSources content={content} />
  </div>
}

function ReportContentView({ content, report }: { content?: ReportContent; report: ReportDocument }) {
  if (!content) return <div className="report-content-empty">该报告暂无结构化正文。</div>
  if (content.index_forecast) {
    const forecast = content.index_forecast
    return <section className="report-content-section">
      <h3>指数次日预测</h3>
      <p>基准收盘 {forecast.base_date} · {forecast.previous_close.toLocaleString('zh-CN')} 点</p>
      <ForecastTable rows={[{ name: report.names[0], symbol: report.codes[0], report_id: null,
                              session: forecast.session, forecast }]} />
    </section>
  }
  if (content.index_outlook) return 'range_forecast' in content.index_outlook
    ? <NextRangeReport content={content} outlook={content.index_outlook} />
    : <IndexOutlookReport content={content} outlook={content.index_outlook} />
  const context = content.instrument_context
  return <div className="report-structured">
    <section className="report-content-section"><h3>任务概况</h3>
      <dl className="report-facts"><div><dt>任务日期</dt><dd>{content.overview?.task_date || '—'}</dd></div>
        <div><dt>分析周期</dt><dd>{content.overview?.timeframe || '—'}</dd></div>
        {context ? <div><dt>规则结果</dt><dd>{context.screening_passed ? '通过筛选' : '未通过筛选'}</dd></div>
          : <div><dt>入选数量</dt><dd>{content.overview?.passed_count ?? 0} 只</dd></div>}</dl>
      {content.ai_note && <p>{content.ai_note}</p>}
    </section>
    {(content.markets || []).map(market => <section className="report-content-section" key={market.market}>
      <h3>{market.market_label || market.market} · {context ? '个股分析' : '入选分析'}</h3>
      {!!market.hot_sectors?.length && <p className="report-market-hot">热点方向：{market.hot_sectors.join('、')}</p>}
      <div className="report-stock-list">{market.stocks.map(stock => <article className="report-stock-card" key={stock.code}>
        <header><div><h4>{stock.name}</h4><span className="report-stock-code">{stock.code}</span></div>
          <div className="report-stock-score">综合评分 {stock.score?.final_score ?? '—'}</div></header>
        <p className="report-stock-meta">{stock.instrument_type || '股票'}{stock.screening?.sector ? ` · ${stock.screening.sector}` : ''}
          {stock.screening?.conditions_met ? ` · 命中：${stock.screening.conditions_met}` : ''}</p>
        {stock.analysis?.summary && <p className="report-stock-summary">{stock.analysis.summary}</p>}
        <div className="report-stock-tags"><span>信号可靠性 {stock.analysis?.reliability_score ?? '—'}</span>
          <span>模型置信度 {stock.analysis?.confidence_score ?? '—'}</span><span>方向 {stock.analysis?.signal_bias || '—'}</span></div>
        <TextList title="支撑因素" items={stock.analysis?.positive_factors} />
        <TextList title="风险因素" items={stock.analysis?.risk_factors} />
        <TextList title="宏观与政策" items={stock.analysis?.macro_factors} />
        <TextList title="公司事件" items={stock.analysis?.company_events} />
        <TextList title="市场热点新闻" items={stock.analysis?.market_hot_news} />
        <TextList title="公司热点新闻" items={stock.analysis?.company_hot_news} />
        <TextList title="数据缺失" items={stock.analysis?.data_gaps} />
        {!!stock.analysis?.source_urls?.length && <div className="report-content-group"><h4>信息来源</h4><ul>
          {stock.analysis.source_urls.map((url, index) => <li key={`${url}-${index}`}><a href={/^https?:\/\//i.test(url) ? url : undefined} target="_blank" rel="noopener noreferrer">{url}</a></li>)}
        </ul></div>}
      </article>)}</div>
    </section>)}
    {context && <>
      <IndexReportNews title="分析时的官方宏观消息" items={context.official_news.items}
        unavailable={context.official_news.unavailable_sources} />
      <IndexReportNews title="分析时的媒体报道" items={context.media_news.items}
        unavailable={context.media_news.unavailable_sources} partial={context.media_news.status === 'partial'} stale={context.media_news.status === 'stale'} />
      <PreviousReports reports={context.previous_reports} />
    </>}
    {content.disclaimer && <p className="report-content-disclaimer">{content.disclaimer}</p>}
  </div>
}

export function ReportsPage() {
  const pageRef = useRef<HTMLElement>(null)
  const [location, setLocation] = useState(() => {
    const params = new URLSearchParams(window.location.search)
    return { q: params.get('q') || '', page: Math.max(1, parseInt(params.get('report_page') || '1') || 1), reportId: params.get('report_id') || '', type: params.get('report_type') || '', date: params.get('report_date') || '' }
  })
  const [keyword, setKeyword] = useState(location.q)
  const [type, setType] = useState(location.type)
  const [date, setDate] = useState(location.date)
  const [list, setList] = useState<ReportList | null>(null)
  const [report, setReport] = useState<ReportDocument | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [revision, setRevision] = useState(0)

  useEffect(() => {
    const onBack = () => {
      const params = new URLSearchParams(window.location.search)
      setLocation({ q: params.get('q') || '', page: Math.max(1, parseInt(params.get('report_page') || '1') || 1), reportId: params.get('report_id') || '', type: params.get('report_type') || '', date: params.get('report_date') || '' })
    }
    window.addEventListener('popstate', onBack)
    return () => window.removeEventListener('popstate', onBack)
  }, [])

  useEffect(() => { setKeyword(location.q); setType(location.type); setDate(location.date) }, [location.q, location.type, location.date])

  useEffect(() => { pageRef.current?.scrollIntoView({ block: 'start', behavior: 'auto' }) }, [location.q, location.page, location.reportId])

  useEffect(() => {
    const controller = new AbortController()
    setLoading(true)
    setError('')
    setReport(null)
    async function load() {
      try {
        const params = new URLSearchParams({ q: location.q, page: String(location.page), page_size: '20' })
        if (location.type) params.set('task_type', location.type)
        if (location.date) params.set('generated_date', location.date)
        if (location.reportId) {
          const detail = await api<ReportDocument>(`/api/reports/${encodeURIComponent(location.reportId)}`, { signal: controller.signal })
          if (!controller.signal.aborted) setReport(detail)
        } else {
          const result = await api<ReportList>(`/api/reports?${params}`, { signal: controller.signal })
          if (!controller.signal.aborted) setList(result)
        }
      } catch (err) {
        if (!controller.signal.aborted) setError(err instanceof Error ? err.message : '报告加载失败，请重试')
      } finally {
        if (!controller.signal.aborted) setLoading(false)
      }
    }
    void load()
    return () => controller.abort()
  }, [location.q, location.page, location.reportId, location.type, location.date, revision])

  function navigateReports(next: typeof location) {
    const url = new URL(window.location.href)
    url.searchParams.set('page', 'reports')
    if (next.type) url.searchParams.set('report_type', next.type)
    else url.searchParams.delete('report_type')
    if (next.date) url.searchParams.set('report_date', next.date)
    else url.searchParams.delete('report_date')
    if (next.q) url.searchParams.set('q', next.q)
    else url.searchParams.delete('q')
    if (next.page > 1) url.searchParams.set('report_page', String(next.page))
    else url.searchParams.delete('report_page')
    if (next.reportId) url.searchParams.set('report_id', next.reportId)
    else url.searchParams.delete('report_id')
    window.history.pushState(null, '', url)
    setLocation(next)
    if (next.q === location.q && next.page === location.page && next.reportId === location.reportId) setRevision(value => value + 1)
  }

  function reportLink(id: string) {
    const url = new URL(window.location.href)
    url.searchParams.set('page', 'reports')
    url.searchParams.set('report_id', id)
    return url.pathname + url.search
  }

  const totalPages = Math.max(1, Math.ceil((list?.total || 0) / 20))

  return <section className="reports-page" ref={pageRef}>
    <header className="page-header reports-header">
      <div><p className="eyebrow">RESEARCH LIBRARY</p><h1>报告查询</h1><p>汇集每次任务的 AI 分析，回看宏观背景、公司信息与技术依据。</p></div>
      <span className="reports-mode">MySQL · 任务报告</span>
    </header>

    {location.reportId ? <button className="secondary-button reports-back" aria-label="返回报告列表" onClick={() => navigateReports({ ...location, reportId: '' })}>← 返回报告列表</button>
      : <form className="panel reports-search" onSubmit={event => { event.preventDefault(); navigateReports({ q: keyword.trim(), page: 1, reportId: '', type, date }) }}>
        <div className="report-tags">
          <label>报告类型 <select value={type} onChange={event => setType(event.target.value)}>
            <option value="">全部</option><option value="index_outlook">指数分析</option><option value="single_stock">个股分析</option>
          </select></label>
          <label>生成日期 <input type="date" value={date} onChange={event => setDate(event.target.value)} /></label>
        </div>
        <label htmlFor="report-keyword">报告关键词</label>
        <div className="reports-search-row"><input id="report-keyword" value={keyword} maxLength={500} onChange={event => setKeyword(event.target.value)} placeholder="搜索指数、公司、代码、任务 ID 或报告内容" />
          <button className="primary" type="submit" disabled={loading}>搜索报告</button>
          <button className="secondary-button" type="button" disabled={loading} onClick={() => setRevision(value => value + 1)} aria-label="刷新报告">{loading ? '刷新中…' : '↻ 刷新'}</button>
        </div>
      </form>}

    {loading ? <div className="panel reports-state" role="status" aria-live="polite"><span className="reports-spinner" /><h2>正在加载报告</h2><p>正在读取{location.reportId ? '完整报告' : '归档列表'}，请稍候…</p></div>
      : error ? <div className="panel reports-state" role="alert"><span className="reports-state-icon">!</span><h2>报告暂时无法加载</h2><p>{error}</p><button className="secondary-button" onClick={() => setRevision(value => value + 1)}>重试</button></div>
      : location.reportId && report ? <article className="panel report-document">
        <header className="report-document-header"><div className="report-tags"><span className="report-type">{TASK_TYPES[report.task_type] || report.task_type}</span>{report.markets.map(market => <span key={market} className="report-market">{MARKETS[market] || market}</span>)}</div>
          <h2>{report.title}</h2><p className="report-document-summary">{report.summary}</p>
          <dl className="report-facts"><div><dt>生成时间 · 上海</dt><dd>{reportTime(report.generated_at)}</dd></div>{report.task_type !== 'index_outlook' && <div><dt>入选数量</dt><dd>{report.passed_count} 只</dd></div>}<div><dt>任务 ID</dt><dd className="report-task-id">{report.task_id}</dd></div><div><dt>报告 ID</dt><dd className="report-task-id">{report.report_id}</dd></div></dl>
          <p className="report-symbols">{report.names.join(' · ')}{report.codes.length > 0 && <span>{report.codes.join(' / ')}</span>}</p>
        </header>
        <ReportContentView content={report.content} report={report} />
      </article>
      : !list?.reports.length ? <div className="panel reports-state"><span className="reports-state-icon">⌕</span><h2>{(location.q || location.type || location.date) ? '没有找到相关报告' : '还没有归档报告'}</h2><p>{(location.q || location.type || location.date) ? '试试调整关键词或筛选条件。' : '任务报告保存后会出现在这里。'}</p>{(location.q || location.type || location.date) && <button className="secondary-button" onClick={() => navigateReports({ q: '', page: 1, reportId: '', type: '', date: '' })}>查看全部报告</button>}</div>
      : <><div className="reports-list-heading"><h2>报告列表 <span>{list.total} 篇</span></h2><span>{location.q ? `“${location.q}”的搜索结果 · 相关性优先` : '最近生成优先'}</span></div>
        <div className="reports-grid">{list.reports.map(item => <article className="panel report-card" key={item.report_id}>
          <div className="report-card-top"><span className="report-type">{TASK_TYPES[item.task_type] || item.task_type}</span><time dateTime={item.generated_at}>{reportTime(item.generated_at)}</time></div>
          <h3><a href={reportLink(item.report_id)} onClick={event => { event.preventDefault(); navigateReports({ ...location, reportId: item.report_id }) }}><ReportHighlight text={item.title} parts={item.highlights?.title?.[0]} /></a></h3>
          <p className="report-card-summary"><ReportHighlight text={item.summary} parts={item.highlights?.summary?.[0]} /></p>
          {!!item.highlights?.content_text?.length && <div className="report-content-matches"><span>正文命中</span>{item.highlights.content_text.map((parts, index) => <p className="report-match-snippet" key={index}>…<ReportHighlight parts={parts} />…</p>)}</div>}
          {(['company_names', 'codes'] as const).map(field => item.highlights?.[field]?.map((parts, index) => <p className="report-match-metadata" key={`${field}-${index}`}><span>{field === 'codes' ? '代码命中' : '公司命中'}</span><ReportHighlight parts={parts} /></p>))}
          <div className="report-tags">{item.markets.map(market => <span key={market} className="report-market">{MARKETS[market] || market}</span>)}{item.task_type !== 'index_outlook' && <span className="report-count">入选 {item.passed_count} 只</span>}</div>
          <div className="report-card-bottom"><span className="report-task-id" title={item.task_id}>任务 <ReportHighlight text={item.task_id} parts={item.highlights?.task_id?.[0]} /></span><a href={reportLink(item.report_id)} aria-label={`查看报告：${item.title}`} onClick={event => { event.preventDefault(); navigateReports({ ...location, reportId: item.report_id }) }}>阅读全文 →</a></div>
        </article>)}</div>
        <nav className="reports-pagination" aria-label="报告分页"><span>第 {location.page} / {totalPages} 页 · 共 {list.total} 篇</span><div><button className="secondary-button" disabled={location.page <= 1} onClick={() => navigateReports({ ...location, page: location.page - 1 })}>上一页</button><button className="secondary-button" disabled={location.page >= totalPages} onClick={() => navigateReports({ ...location, page: location.page + 1 })}>下一页</button></div></nav>
      </>}
  </section>
}
