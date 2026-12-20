import { DEFAULT_TTS_ENGINE } from './tts-engines'
export interface DuplicateEpisodeInfo {
  id: number
  status: string
  type: string
  source_url: string
  episode_date: string
  created_at: string
  title: string
  has_script: boolean
}

export interface EpisodeListItem {
  id: number
  title: string
  subtitle: string
  date: string
  duration: number
  audio_url: string
  status: string
  type?: string
  source_url?: string | null
  has_script?: boolean
  /** 保存順のエピソードカテゴリ。未設定の既存データでは省略／空配列。 */
  categories?: string[]
  /** 生成開始時刻（UTC）。未設定の既存データでは省略／空文字。 */
  generated_at?: string
  /** サムネイル配信URL。サムネイルが無い回は null／省略。 */
  thumbnail_url?: string | null
}

export interface Episode {
  id: number
  title: string
  subtitle: string
  date: string
  duration_seconds: number
  status: string
  type?: string
  source_url?: string | null
  article_count: number
  audio_url: string | null
  articles: EpisodeItem[]
  generation_phase?: string
  generation_message?: string
  generated_at?: string
  key_points?: string[]
  llm_model?: string | null
  llm_provider?: string | null
  mc_display_name?: string | null
  /** program_snapshot.cast 由来のMC一覧。写真未登録は photo_url が null。 */
  mc_cast?: McCastMember[]
  /** 保存順のエピソードカテゴリ。未設定の既存データでは省略／空配列。 */
  categories?: string[]
  /** サムネイル配信URL。サムネイルが無い回は null／省略。 */
  thumbnail_url?: string | null
  source_articles?: SourceArticle[]
  topics?: EpisodeTopic[]
  corrections?: EpisodeCorrection[]
}

export interface McCastMember {
  key: string
  mc_id: string
  name: string
  role: string | null
  photo_url: string | null
}

export interface SourceArticle {
  id: number
  title: string
  source: string | null
  url: string | null
  published_at: string | null
}

export interface EpisodeTopic {
  source_article_ids: number[]
}

export interface EpisodeCorrection {
  id: number
  corrected_at: string | null
  reason: string
  affected_article_ids: number[]
  affected_topic: string | null
}

export interface EpisodeItem {
  id: number
  episode_id: number
  article_id: number | null
  item_order: number
  segment_text: string
  audio_generation_id?: string | null
}

export interface Script {
  title: string
  date?: string
  lines: ScriptLine[]
  /** 生成時点の出演者・セグメント構成。旧台本には存在しない。 */
  segments?: ScriptSegment[]
}

export interface ScriptSegment {
  id: string
  label: string
}

export interface ScriptLine {
  /** 'male' / 'female' に加え、可変の出演者構成に対応する未知のキーも取り得る。 */
  speaker: string
  text: string
  article_id: number | null
  section: string
  /** このセリフが属するセグメントID。旧台本には存在しない。 */
  segment?: string
  start_time?: number
}

export interface Article {
  id: number
  title: string
  source: string | null
  url: string | null
  summary?: string | null
  published_at?: string | null
}

export type ProgramTheme = 'technology' | 'business' | 'society' | 'sports' | 'entertainment' | 'general'
export type DurationPreset = 'short' | 'normal' | 'long'

export type LlmProviderErrorCode = 'timeout' | 'connection_failed' | 'invalid_response'

export interface ProgramSettings {
  priority_themes: ProgramTheme[]
  excluded_themes: ProgramTheme[]
  duration_preset: DurationPreset
}

export interface LlmProvider {
  provider: string
  models: string[]
  available: boolean
  stale?: boolean
  error_code?: LlmProviderErrorCode
}

export interface LlmProvidersResponse {
  providers: LlmProvider[]
}

const SERVER_API_BASE = process.env.API_BASE ?? 'http://api:8010'
const CLIENT_API_BASE = process.env.NEXT_PUBLIC_API_BASE ?? '/api'

export async function fetchProgramSettings(): Promise<ProgramSettings> {
  const res = await fetch(`${getApiBase()}/settings`, { cache: 'no-store' })
  if (!res.ok) throw new Error(res.status === 401 ? 'ログインが必要です。再度ログインしてください。' : '設定の読み込みに失敗しました')
  return res.json() as Promise<ProgramSettings>
}

export async function saveProgramSettings(settings: ProgramSettings): Promise<ProgramSettings> {
  const res = await fetch(`${getApiBase()}/settings`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(settings),
  })
  if (!res.ok) {
    const body = await res.text().catch(() => '')
    let detail = '設定を保存できませんでした'
    try { detail = JSON.parse(body).detail || detail } catch {}
    throw new Error(res.status === 401 ? 'ログインが必要です。再度ログインしてください。' : detail)
  }
  return res.json() as Promise<ProgramSettings>
}

export async function resetProgramSettings(): Promise<ProgramSettings> {
  const res = await fetch(`${getApiBase()}/settings`, { method: 'DELETE' })
  if (!res.ok) throw new Error(res.status === 401 ? 'ログインが必要です。再度ログインしてください。' : '設定を初期化できませんでした')
  return res.json() as Promise<ProgramSettings>
}

export type TopicWeight = 'high' | 'medium' | 'low'

export interface UserTopic {
  id: number
  name: string
  description: string
  weight: TopicWeight
  is_active: boolean
}

export interface UserTopicInput {
  name: string
  description: string
  weight: TopicWeight
  /** 省略するとAPI側で true になるため、更新時は取得値を必ず渡す */
  is_active?: boolean
}

export interface UserTopicLimits {
  max_topics: number
  name_max_length: number
  description_max_length: number
}

export interface UserTopicList {
  topics: UserTopic[]
  limits: UserTopicLimits
}

const AUTH_REQUIRED_MESSAGE = 'ログインが必要です。再度ログインしてください。'

async function topicErrorMessage(res: Response, fallback: string): Promise<string> {
  if (res.status === 401) return AUTH_REQUIRED_MESSAGE
  if (res.status === 409) return '同じ名前のトピックが既にあります'
  if (res.status === 404) return 'トピックが見つかりません。画面を再読み込みしてください。'
  const body = await res.text().catch(() => '')
  let detail: unknown
  try { detail = JSON.parse(body).detail } catch {}
  if (res.status === 422) {
    if (typeof detail === 'string' && detail) return detail
    return '入力内容が正しくありません。名前は1〜40文字、補足は200文字までです。'
  }
  if (res.status === 503 && typeof detail === 'string' && detail) return detail
  return fallback
}

export async function fetchUserTopics(): Promise<UserTopicList> {
  const res = await fetch(`${getApiBase()}/settings/topics`, { cache: 'no-store' })
  if (!res.ok) throw new Error(await topicErrorMessage(res, '関心トピックの読み込みに失敗しました'))
  return res.json() as Promise<UserTopicList>
}

export async function createUserTopic(input: UserTopicInput): Promise<UserTopic> {
  const res = await fetch(`${getApiBase()}/settings/topics`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  })
  if (!res.ok) throw new Error(await topicErrorMessage(res, '関心トピックを追加できませんでした'))
  return res.json() as Promise<UserTopic>
}

export async function updateUserTopic(id: number, input: UserTopicInput): Promise<UserTopic> {
  const res = await fetch(`${getApiBase()}/settings/topics/${id}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(input),
  })
  if (!res.ok) throw new Error(await topicErrorMessage(res, '関心トピックを更新できませんでした'))
  return res.json() as Promise<UserTopic>
}

export async function deleteUserTopic(id: number): Promise<void> {
  const res = await fetch(`${getApiBase()}/settings/topics/${id}`, { method: 'DELETE' })
  if (!res.ok) throw new Error(await topicErrorMessage(res, '関心トピックを削除できませんでした'))
}

export async function fetchLlmProviders(): Promise<LlmProvidersResponse> {
  const res = await fetch('/api/llm/providers', { cache: 'no-store' })
  if (!res.ok) {
    throw new Error(res.status === 401 ? 'ログインが必要です。再度ログインしてください。' : 'プロバイダー一覧の読み込みに失敗しました')
  }
  return res.json() as Promise<LlmProvidersResponse>
}

function getApiBase(): string {
  return typeof window === 'undefined' ? SERVER_API_BASE : CLIENT_API_BASE
}

export function buildAudioUrl(audioPath: string): string {
  if (!audioPath) return ''
  // 絶対URLはそのまま返す（後方互換）
  if (audioPath.startsWith('http')) return audioPath
  // 相対パス（/audio/...）はNext.jsのrewriteでプロキシされるためそのまま返す
  return audioPath
}

export function formatDate(dateStr: string): string {
  const d = new Date(dateStr)
  return d.toLocaleDateString('ja-JP', {
    year: 'numeric',
    month: 'long',
    day: 'numeric',
  })
}

const WEEKDAYS = ['日', '月', '火', '水', '木', '金', '土']

// 「7月4日（土）」形式。タイムゾーンに依存しないよう日付文字列から直接組み立てる
export function formatDateWithWeekday(dateStr: string): string {
  const [y, m, d] = dateStr.slice(0, 10).split('-').map(Number)
  if (!y || !m || !d) return dateStr
  const weekday = WEEKDAYS[new Date(Date.UTC(y, m - 1, d)).getUTCDay()]
  return `${m}月${d}日（${weekday}）`
}

// 生成時刻の表示形式（管理画面の日付表記と統一）。Asia/Tokyo 固定
export function formatGeneratedAt(dateStr: string): string {
  const d = new Date(dateStr)
  return d.toLocaleDateString('ja-JP', {
    timeZone: 'Asia/Tokyo',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  })
}

// episodes.created_at はUTCで保存されるが、タイムゾーン情報を含まない
// "2026-09-18 21:34:59" 形式（SQLiteのCURRENT_TIMESTAMP）で返る。`new Date()` に
// そのまま渡すと実行環境のローカルタイムゾーンとして解釈されズレるため、明示的にUTCとして扱う。
function parseUtcDateTime(dateStr: string): Date {
  const trimmed = dateStr.trim()
  const hasTimezone = /(Z|[+-]\d{2}:?\d{2})$/.test(trimmed)
  const normalized = hasTimezone ? trimmed : `${trimmed.replace(' ', 'T')}Z`
  return new Date(normalized)
}

// 生成時刻を時刻のみで表示する（例: 「6:34」）。Asia/Tokyo 固定・時の先頭ゼロなし
export function formatGeneratedTime(dateStr: string): string {
  const d = parseUtcDateTime(dateStr)
  if (Number.isNaN(d.getTime())) return ''
  return new Intl.DateTimeFormat('ja-JP', {
    timeZone: 'Asia/Tokyo',
    hour: 'numeric',
    minute: '2-digit',
    hourCycle: 'h23',
  }).format(d)
}

/** 原記事の日時を画面表示用に整形する。日付だけの値は時刻を付与しない。 */
export function formatPublishedAt(dateStr: string): string {
  const d = new Date(dateStr)
  if (Number.isNaN(d.getTime())) return dateStr
  const options: Intl.DateTimeFormatOptions = {
    timeZone: 'Asia/Tokyo',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
  }
  if (/T\d{2}:\d{2}/.test(dateStr)) {
    options.hour = '2-digit'
    options.minute = '2-digit'
  }
  return d.toLocaleString('ja-JP', options)
}

export async function fetchLatestEpisode(): Promise<Episode | null> {
  const res = await fetch(`${getApiBase()}/episodes/latest`, { cache: 'no-store' })
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`Failed to fetch latest episode: ${res.status}`)
  return res.json() as Promise<Episode>
}

export interface PaginatedEpisodesResponse {
  items: EpisodeListItem[]
  total: number
  has_next: boolean
}

export async function fetchEpisodes(): Promise<EpisodeListItem[]>
export async function fetchEpisodes(limit: number, offset: number, signal?: AbortSignal, category?: string): Promise<PaginatedEpisodesResponse>
export async function fetchEpisodes(limit?: number, offset?: number, signal?: AbortSignal, category?: string): Promise<EpisodeListItem[] | PaginatedEpisodesResponse> {
  let url = `${getApiBase()}/episodes`
  if (limit !== undefined && offset !== undefined) {
    url += `?limit=${limit}&offset=${offset}`
    if (category) url += `&category=${encodeURIComponent(category)}`
  }
  const res = await fetch(url, { cache: 'no-store', signal })
  if (!res.ok) throw new Error(`Failed to fetch episodes: ${res.status}`)
  return res.json()
}

export async function fetchEpisode(id: number): Promise<Episode | null> {
  const res = await fetch(`${getApiBase()}/episodes/${id}?_t=${Date.now()}`, { cache: 'no-store' })
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`Failed to fetch episode: ${res.status}`)
  return res.json() as Promise<Episode>
}

export async function fetchEpisodeScript(id: number): Promise<Script | null> {
  const res = await fetch(`${getApiBase()}/episodes/${id}/script`, { cache: 'no-store' })
  if (res.status === 404) return null
  if (!res.ok) throw new Error(`Failed to fetch script: ${res.status}`)
  return res.json() as Promise<Script>
}

export interface GenerateResponse {
  episode_id: number
}

/** APIの失敗理由をUIが再試行可否まで判断できる形で保持する。 */
export class GenerationError extends Error {
  readonly status: number
  readonly retryable: boolean

  constructor(message: string, status: number, retryable = status !== 401 && status !== 403 && status !== 409) {
    super(message)
    this.name = 'GenerationError'
    this.status = status
    this.retryable = retryable
  }
}

function retryAfterMessage(value: string | null): string {
  if (!value) return ''
  const seconds = Number(value)
  if (Number.isFinite(seconds)) {
    if (seconds < 60) return `約${Math.max(1, Math.ceil(seconds))}秒後に再試行できます。`
    return `約${Math.ceil(seconds / 60)}分後に再試行できます。`
  }
  const retryAt = Date.parse(value)
  if (Number.isFinite(retryAt)) {
    const secondsUntilRetry = Math.max(1, Math.ceil((retryAt - Date.now()) / 1000))
    return retryAfterMessage(String(secondsUntilRetry))
  }
  return ''
}

/** BEE-923で確定したLM Studio固有エラーコードのうち、専用文言で案内する対象。 */
const LLM_ERROR_MESSAGES: Record<string, string> = {
  llm_model_not_loaded: 'LM Studio にモデルがロードされていません。モデルをロードしてから再実行してください。',
  llm_model_not_found: '指定したモデルが LM Studio に見つかりません。モデル設定を確認してください。',
  llm_provider_unavailable: 'LM Studio に接続できません。起動状態と接続先を確認してください。',
}

export function describeGenerationError(status: number, body: string, retryAfter: string | null = null): string {
  if (status === 401) return 'ログインが必要です。再度ログインしてください。'
  if (status === 403) return 'この操作を実行する権限がありません。'
  if (status === 409) return '同じ操作が競合しています。入力内容を確認して再試行してください。'
  if (status === 429) {
    const waitMessage = retryAfterMessage(retryAfter)
    return waitMessage
      ? `利用制限に達しました。${waitMessage}`
      : '利用制限に達しました。しばらく待ってから再試行してください。'
  }
  const errorCode = parseErrorCode(body)
  if (errorCode && errorCode in LLM_ERROR_MESSAGES) {
    return LLM_ERROR_MESSAGES[errorCode]
  }
  return parseErrorDetail(body) || `生成に失敗しました（${status}）。`
}

function parseErrorDetail(body: string): string {
  try {
    const parsed = JSON.parse(body)
    if (typeof parsed.detail === 'string') return parsed.detail
  } catch {}
  return body
}

function parseErrorCode(body: string): string | undefined {
  try {
    const parsed = JSON.parse(body)
    if (typeof parsed.error_code === 'string') return parsed.error_code
  } catch {}
  return undefined
}

export async function generateEpisode(date: string, maxArticles = 5, newsSource = 'hatena_bookmark', ttsEngine: string = DEFAULT_TTS_ENGINE, recreateSummary = false, url?: string, style?: 'solo' | 'dialogue', mcGender?: 'male' | 'female', settingsSnapshot?: ProgramSettings, idempotencyKey?: string, llmProvider?: string, llmModel?: string, summarizeProvider?: string, summarizeModel?: string, contentProvider?: string, contentModel?: string, programId?: string): Promise<GenerateResponse> {
  const res = await fetch('/api/generate', {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'Idempotency-Key': idempotencyKey ?? crypto.randomUUID(),
    },
    body: JSON.stringify({
      date,
      max_articles: maxArticles,
      // 番組指定時は番組定義がソース・スタイル・MCを決めるため、個別指定は送らない
      ...(programId ? { program_id: programId } : { news_source: newsSource }),
      tts_engine: ttsEngine,
      recreate_summary: recreateSummary,
      ...(url ? { url } : {}),
      ...(!programId && style ? { style } : {}),
      ...(!programId && style === 'solo' && mcGender ? { mc_gender: mcGender } : {}),
      ...(settingsSnapshot ? { settings_snapshot: settingsSnapshot } : {}),
      ...(llmProvider && llmModel ? { llm_provider: llmProvider, llm_model: llmModel } : {}),
      ...(summarizeProvider && summarizeModel ? { summarize_provider: summarizeProvider, summarize_model: summarizeModel } : {}),
      ...(contentProvider && contentModel ? { content_provider: contentProvider, content_model: contentModel } : {}),
    }),
  })
  if (!res.ok) {
    const errorBody = await res.text().catch(() => '')
    if (res.status === 409 && parseErrorDetail(errorBody).includes('already running')) {
      throw new Error('既に生成中のタスクがあります')
    }
    throw new GenerationError(
      describeGenerationError(res.status, errorBody, res.headers.get('Retry-After')),
      res.status,
    )
  }
  return res.json() as Promise<GenerateResponse>
}

export async function fetchEpisodeStatus(id: number): Promise<Episode> {
  const res = await fetch(`${getApiBase()}/episodes/${id}`, { cache: 'no-store' })
  if (!res.ok) throw new Error(`Failed to fetch episode status: ${res.status}`)
  return res.json() as Promise<Episode>
}

export async function searchEpisodesBySourceUrl(sourceUrl: string): Promise<DuplicateEpisodeInfo[]> {
  const res = await fetch(`/api/episodes/search/by-source-url?source_url=${encodeURIComponent(sourceUrl)}`, {
    cache: 'no-store',
  })
  if (!res.ok) throw new Error('重複の確認に失敗しました')
  return res.json() as Promise<DuplicateEpisodeInfo[]>
}

export async function synthesizeEpisodeStream(episodeId: number, ttsEngine: string = DEFAULT_TTS_ENGINE, idempotencyKey?: string): Promise<Response> {
  return fetch(`/api/episodes/${episodeId}/synthesize`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream',
      'Idempotency-Key': idempotencyKey ?? crypto.randomUUID(),
    },
    body: JSON.stringify({ tts_engine: ttsEngine }),
  })
}
