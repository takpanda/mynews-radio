import '@testing-library/jest-dom'

import { act, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import GenerateEpisodeButton from '../components/GenerateEpisodeButton'
import { fetchEpisode, GenerationError } from '../lib/api'
import { DISABLED_TTS_ENGINE_MESSAGE } from '../lib/admin-voice-settings'

const mockSearchEpisodesBySourceUrl = jest.fn()
const mockGenerateEpisode = jest.fn()
const mockFetchLlmProviders = jest.fn()
const mockFetchPrograms = jest.fn()

jest.mock('../lib/admin-programs', () => ({
  ...jest.requireActual('../lib/admin-programs'),
  fetchPrograms: (...args: unknown[]) => mockFetchPrograms(...args),
}))

const PROGRAMS = [
  { id: 'radio_tech_news', name: 'テックニュース', kind: 'radio', is_active: true },
  { id: 'commentary_solo', name: 'ひとり解説', kind: 'commentary', is_active: true },
]

jest.mock('../lib/api', () => ({
  ...jest.requireActual('../lib/api'),
  searchEpisodesBySourceUrl: (...args: unknown[]) => mockSearchEpisodesBySourceUrl(...args),
  generateEpisode: (...args: unknown[]) => mockGenerateEpisode(...args),
  fetchLlmProviders: (...args: unknown[]) => mockFetchLlmProviders(...args),
  fetchEpisode: jest.fn().mockResolvedValue(null),
}))

jest.mock('next/navigation', () => ({
  useRouter: () => ({ refresh: jest.fn() }),
}))

jest.mock('react-hot-toast', () => {
  const toast = Object.assign(jest.fn(), {
    success: jest.fn(),
    error: jest.fn(),
  })
  return { toast }
})

const urlInput = () => screen.getByPlaceholderText('https://example.com/article')
const radioButton = async () => {
  const button = screen.getByRole('button', { name: 'この設定で番組を生成する' })
  await waitFor(() => expect(button).toBeEnabled())
  return button
}
const selectCommentary = async (user: ReturnType<typeof userEvent.setup>, id = 'commentary_solo') => {
  await waitFor(() => expect(screen.getByLabelText('番組')).toBeInTheDocument())
  await user.selectOptions(screen.getByLabelText('番組'), id)
}
const submitButton = () => screen.getByRole('button', { name: /このURLで解説を生成する/ })

describe('GenerateEpisodeButton — 解説モード重複チェック', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b', 'llama3.2'], available: true },
      { provider: 'lm_studio', models: ['local-model'], available: true },
    ] })
    localStorage.clear()
  })

  it('プロバイダー変更時は所属モデルだけを表示する', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await waitFor(() => expect(screen.getByLabelText('LLMモデル')).toHaveValue('qwen3:8b'))
    expect(screen.getByRole('option', { name: 'qwen3:8b' })).toBeInTheDocument()
    expect(screen.getByRole('option', { name: 'llama3.2' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: 'local-model' })).toBeNull()

    await user.selectOptions(screen.getByLabelText('LLMプロバイダー'), 'lm_studio')
    expect(screen.getByLabelText('LLMモデル')).toHaveValue('local-model')
    expect(screen.queryByRole('option', { name: 'qwen3:8b' })).toBeNull()
  })

  it.each([
    ['空配列', { providers: [] }, '利用可能なプロバイダー・モデルがありません。'],
    ['取得失敗', new Error('upstream failed'), 'upstream failed'],
  ])('%s時は既定値フォールバックを表示する', async (_label, response, message) => {
    if (response instanceof Error) mockFetchLlmProviders.mockRejectedValue(response)
    else mockFetchLlmProviders.mockResolvedValue(response)
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByText(new RegExp(message))).toBeInTheDocument())
    expect(screen.queryByLabelText('LLMプロバイダー')).toBeNull()
  })

  it.each([
    ['timeout', '応答がタイムアウトしました'],
    ['connection_failed', '接続できませんでした'],
    ['invalid_response', '応答を確認できませんでした'],
  ] as const)('利用不可理由（%s）を安全な文言で表示する', async (error_code, message) => {
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b'], available: true, stale: true },
      { provider: 'vllm', models: [], available: false, error_code },
    ] })
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByText(/最新情報ではありません/)).toBeInTheDocument())
    expect(screen.getByRole('option', { name: `vllm（${message}）` })).toBeDisabled()
    expect(screen.getByText(new RegExp(`vllm: ${message}`))).toBeInTheDocument()
    expect(screen.getByText(/一部のプロバイダーは利用できない/)).toBeInTheDocument()
  })

  it('型外の利用不可理由は固定文言へフォールバックし、未知値を表示しない', async () => {
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b'], available: true },
      // APIの将来拡張や不正なレスポンスを想定した実行時値。
      { provider: 'vllm', models: [], available: false, error_code: 'internal_error' },
    ] })

    render(<GenerateEpisodeButton />)

    await waitFor(() => expect(screen.getByRole('option', { name: 'vllm（利用できません）' })).toBeDisabled())
    expect(screen.getByText('vllm: 利用できません')).toBeInTheDocument()
    expect(screen.queryByText(/internal_error/)).not.toBeInTheDocument()
  })

  it('取得失敗時はLLM項目を生成payloadへ送らない', async () => {
    mockFetchLlmProviders.mockResolvedValue({ providers: [] })
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByText(/利用可能なプロバイダー・モデルがありません/)).toBeInTheDocument())
    await user.click(await radioButton())
    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][10]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][11]).toBeUndefined()
  })

  it('重複確認後の続行でも選択したLLM値を維持する', async () => {
    mockSearchEpisodesBySourceUrl.mockResolvedValue([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/article', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByLabelText('LLMプロバイダー')).toHaveValue('ollama'))
    await user.selectOptions(screen.getByLabelText('LLMプロバイダー'), 'lm_studio')
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())
    await waitFor(() => expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument())
    await user.click(screen.getByText('生成を続行'))
    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][10]).toBe('lm_studio')
    expect(mockGenerateEpisode.mock.calls[0][11]).toBe('local-model')
  })

  it('重複なしで生成が開始される', async () => {
    mockSearchEpisodesBySourceUrl.mockResolvedValue([])
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await waitFor(() => {
      expect(mockSearchEpisodesBySourceUrl).toHaveBeenCalledWith('https://example.com/article')
    })
    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })
  })

  it('重複ありの場合、確認ダイアログが表示され「生成を続行」で生成が開始される', async () => {
    mockSearchEpisodesBySourceUrl.mockResolvedValue([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/article', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await waitFor(() => {
      expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument()
    })

    expect(mockGenerateEpisode).not.toHaveBeenCalled()

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })
  })

  it('重複ありの場合「中止」でダイアログが閉じ生成が開始されない', async () => {
    mockSearchEpisodesBySourceUrl.mockResolvedValue([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/article', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await waitFor(() => {
      expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument()
    })

    await user.click(screen.getByText('中止'))

    expect(mockGenerateEpisode).not.toHaveBeenCalled()
    expect(screen.queryByText('URLの重複を検出しました')).not.toBeInTheDocument()
  })

  it('検索失敗時にエラーダイアログが表示され「生成を続行」で生成が開始される', async () => {
    mockSearchEpisodesBySourceUrl.mockRejectedValue(new Error('Network error'))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await waitFor(() => {
      expect(screen.getByText('重複の確認に失敗しました')).toBeInTheDocument()
    })

    expect(mockGenerateEpisode).not.toHaveBeenCalled()

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })
  })

  it('検索失敗時に「中止」でダイアログが閉じ生成が開始されない', async () => {
    mockSearchEpisodesBySourceUrl.mockRejectedValue(new Error('Network error'))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await waitFor(() => {
      expect(screen.getByText('重複の確認に失敗しました')).toBeInTheDocument()
    })

    await user.click(screen.getByText('中止'))

    expect(mockGenerateEpisode).not.toHaveBeenCalled()
  })
})

describe('GenerateEpisodeButton — LLMプロバイダー・モデルの既定選択', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['gemma4:26b-mlx', 'qwen3.8:27b-mlx'], available: true },
    ] })
    localStorage.clear()
  })

  it('未操作のまま生成すると、一覧の先頭に表示された値を明示送信せずバックエンドの既定モデルへ委ねる', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    // 表示上は一覧の先頭（gemma4:26b-mlx）が補完表示される
    await waitFor(() => expect(screen.getByLabelText('LLMモデル')).toHaveValue('gemma4:26b-mlx'))

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][10]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][11]).toBeUndefined()
  })

  it('モデルを明示的に選び直した場合は、その選択を生成APIへ送信する', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await waitFor(() => expect(screen.getByLabelText('LLMモデル')).toHaveValue('gemma4:26b-mlx'))
    await user.selectOptions(screen.getByLabelText('LLMモデル'), 'qwen3.8:27b-mlx')

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][10]).toBe('ollama')
    expect(mockGenerateEpisode.mock.calls[0][11]).toBe('qwen3.8:27b-mlx')
  })

  it('プロバイダー自体を選び直した場合は、新プロバイダーとその先頭モデルを生成APIへ送信する', async () => {
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['gemma4:26b-mlx', 'qwen3.8:27b-mlx'], available: true },
      { provider: 'lm_studio', models: ['local-model-a', 'local-model-b'], available: true },
    ] })
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await waitFor(() => expect(screen.getByLabelText('LLMプロバイダー')).toHaveValue('ollama'))
    await user.selectOptions(screen.getByLabelText('LLMプロバイダー'), 'lm_studio')
    await waitFor(() => expect(screen.getByLabelText('LLMモデル')).toHaveValue('local-model-a'))

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][10]).toBe('lm_studio')
    expect(mockGenerateEpisode.mock.calls[0][11]).toBe('local-model-a')
  })
})

describe('GenerateEpisodeButton — 要約用/台本生成・レビュー用LLMの個別指定', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b', 'llama3.2'], available: true },
      { provider: 'lm_studio', models: ['local-model'], available: true },
    ] })
    localStorage.clear()
  })

  const openPhasePanel = async (user: ReturnType<typeof userEvent.setup>) => {
    await waitFor(() => expect(screen.getByLabelText('LLMプロバイダー')).toHaveValue('ollama'))
    await user.click(screen.getByRole('button', { name: /要約用・台本生成\/レビュー用を個別に指定する/ }))
  }

  it('未操作のまま生成すると、要約用/コンテンツ用のいずれも送信しない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await openPhasePanel(user)

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][12]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][13]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][14]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][15]).toBeUndefined()
  })

  it('要約用プロバイダー・モデルを選択すると、要約用フィールドのみ送信する', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await openPhasePanel(user)

    await user.selectOptions(screen.getByLabelText('要約用LLMプロバイダー'), 'lm_studio')
    await waitFor(() => expect(screen.getByLabelText('要約用LLMモデル')).toHaveValue('local-model'))

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][12]).toBe('lm_studio')
    expect(mockGenerateEpisode.mock.calls[0][13]).toBe('local-model')
    expect(mockGenerateEpisode.mock.calls[0][14]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][15]).toBeUndefined()
  })

  it('台本生成・レビュー用プロバイダー・モデルを選択すると、コンテンツ用フィールドのみ送信する', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await openPhasePanel(user)

    await user.selectOptions(screen.getByLabelText('コンテンツ用LLMプロバイダー'), 'lm_studio')
    await waitFor(() => expect(screen.getByLabelText('コンテンツ用LLMモデル')).toHaveValue('local-model'))

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][12]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][13]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][14]).toBe('lm_studio')
    expect(mockGenerateEpisode.mock.calls[0][15]).toBe('local-model')
  })

  it('要約用/コンテンツ用を両方選択すると両方のフィールドを送信する', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await openPhasePanel(user)

    await user.selectOptions(screen.getByLabelText('要約用LLMプロバイダー'), 'ollama')
    await user.selectOptions(screen.getByLabelText('要約用LLMモデル'), 'llama3.2')
    await user.selectOptions(screen.getByLabelText('コンテンツ用LLMプロバイダー'), 'lm_studio')

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][12]).toBe('ollama')
    expect(mockGenerateEpisode.mock.calls[0][13]).toBe('llama3.2')
    expect(mockGenerateEpisode.mock.calls[0][14]).toBe('lm_studio')
    expect(mockGenerateEpisode.mock.calls[0][15]).toBe('local-model')
  })

  it('プロバイダーを「未指定」へ戻すと、そのフェーズのフィールドを送信しない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await openPhasePanel(user)

    await user.selectOptions(screen.getByLabelText('要約用LLMプロバイダー'), 'lm_studio')
    await waitFor(() => expect(screen.getByLabelText('要約用LLMモデル')).toHaveValue('local-model'))
    await user.selectOptions(screen.getByLabelText('要約用LLMプロバイダー'), '')

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][12]).toBeUndefined()
    expect(mockGenerateEpisode.mock.calls[0][13]).toBeUndefined()
  })
})

describe('GenerateEpisodeButton — パラメータすり替え防止', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    localStorage.clear()
  })

  it('検索中にURLが変更されても続行時は検索開始時のURLで生成される', async () => {
    let resolveSearch!: (value: unknown) => void
    mockSearchEpisodesBySourceUrl.mockReturnValue(new Promise((resolve) => { resolveSearch = resolve }))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/original')
    await user.click(submitButton())

    await user.clear(urlInput())
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/changed')

    resolveSearch([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/original', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])

    await waitFor(() => {
      expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument()
    })

    expect(screen.getByText('https://example.com/original')).toBeInTheDocument()
    expect(screen.queryByText('https://example.com/changed')).not.toBeInTheDocument()

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })

    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[5]).toBe('https://example.com/original')
  })

  it('検索中にURLを空にしても、続行時は解説モードのパラメータが維持される（通常モードに切り替わらない）', async () => {
    let resolveSearch!: (value: unknown) => void
    mockSearchEpisodesBySourceUrl.mockReturnValue(new Promise((resolve) => { resolveSearch = resolve }))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await user.clear(urlInput())

    resolveSearch([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/article', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])

    await waitFor(() => {
      expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument()
    })

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })

    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[5]).toBe('https://example.com/article')
  })

  it('検索失敗後も続行時は検索開始時のパラメータが使われる', async () => {
    let rejectSearch!: (reason: unknown) => void
    mockSearchEpisodesBySourceUrl.mockReturnValue(new Promise((_, reject) => { rejectSearch = reject }))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())

    await user.clear(urlInput())
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/different')

    rejectSearch(new Error('Network error'))

    await waitFor(() => {
      expect(screen.getByText('重複の確認に失敗しました')).toBeInTheDocument()
    })

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })

    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[5]).toBe('https://example.com/article')
  })

  it('検索中に全パラメータを変更しても続行時はスナップショット値が固定される（番組含む）', async () => {
    let resolveSearch!: (value: unknown) => void
    mockSearchEpisodesBySourceUrl.mockReturnValue(new Promise((resolve) => { resolveSearch = resolve }))
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/original')
    await user.click(submitButton())

    await user.clear(urlInput())
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/changed')
    await user.selectOptions(screen.getByLabelText('番組'), 'radio_tech_news')
    await user.click(screen.getByText('VOICEVOX'))

    resolveSearch([
      { id: 42, title: '既存解説', status: 'completed', type: 'commentary', source_url: 'https://example.com/original', episode_date: '2026-07-15', created_at: '', has_script: true },
    ])

    await waitFor(() => {
      expect(screen.getByText('URLの重複を検出しました')).toBeInTheDocument()
    })

    await user.click(screen.getByText('生成を続行'))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })

    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[0]).toBeDefined()
    expect(args[1]).toBe(5)
    expect(args[2]).toBeUndefined()
    expect(args[3]).toBe('drama3')
    expect(args[4]).toBe(false)
    expect(args[5]).toBe('https://example.com/original')
    expect(args[6]).toBeUndefined()
    expect(args[7]).toBeUndefined()
    expect(args[16]).toBe('commentary_solo')
  })
})

describe('GenerateEpisodeButton — 通常ラジオ生成（回帰）', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    localStorage.clear()
  })

  it('URL未入力の通常モードでは重複チェックを行わず生成を開始する', async () => {
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    const radioButton = screen.getByText('この設定で番組を生成する')
    await user.click(radioButton)

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalled()
    })
    expect(mockSearchEpisodesBySourceUrl).not.toHaveBeenCalled()
  })

  it('初期状態でDrama 3が選択されており、Fish S2 Proも選択可能。既定のまま生成するとdrama3を生成APIへ送信する', async () => {
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    expect(screen.getByRole('radio', { name: /^Drama 3/ })).toBeChecked()
    expect(screen.getByRole('radio', { name: /^Drama 3/ })).not.toBeDisabled()
    expect(screen.getByRole('radio', { name: /^Fish S2 Pro/ })).not.toBeChecked()
    expect(screen.getByRole('radio', { name: /^Fish S2 Pro/ })).not.toBeDisabled()
    expect(screen.getByRole('radio', { name: /^VOICEVOX/ })).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: /^AivisSpeech/ })).toBeInTheDocument()

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][3]).toBe('drama3')
  })

  it('Fish S2 Proを明示選択して生成するとfishs2proを生成APIへ送信する', async () => {
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await user.click(screen.getByRole('radio', { name: /^Fish S2 Pro/ }))
    expect(screen.getByRole('radio', { name: /^Fish S2 Pro/ })).toBeChecked()
    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][3]).toBe('fishs2pro')
  })

  it('VOICEVOX・AivisSpeechはグレーアウトされ選択できず、生成すると常にdrama3を生成APIへ送信する', async () => {
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    const voicevoxRadio = screen.getByRole('radio', { name: /VOICEVOX/ }) as HTMLInputElement
    const aivisRadio = screen.getByRole('radio', { name: /AivisSpeech/ }) as HTMLInputElement
    expect(voicevoxRadio).toBeDisabled()
    expect(voicevoxRadio).toHaveAttribute('title', DISABLED_TTS_ENGINE_MESSAGE)
    expect(aivisRadio).toBeDisabled()
    expect(aivisRadio).toHaveAttribute('title', DISABLED_TTS_ENGINE_MESSAGE)

    await user.click(voicevoxRadio)
    expect(voicevoxRadio.checked).toBe(false)

    await user.click(await radioButton())

    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][3]).toBe('drama3')
  })
})

describe('GenerateEpisodeButton — 存在しない生成エピソードの終端処理', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    localStorage.clear()
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
  })

  it('再読込時に対象エピソードが見つからなければ生成状態を解除する', async () => {
    localStorage.setItem('generating_episode_id', '999')
    jest.mocked(fetchEpisode).mockResolvedValueOnce(null)

    render(<GenerateEpisodeButton />)

    await waitFor(() => {
      expect(fetchEpisode).toHaveBeenCalledWith(999)
      expect(localStorage.getItem('generating_episode_id')).toBeNull()
    })
    expect(await screen.findByText('生成の確認に失敗しました。ページを再読み込みしてください。')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '再試行' })).toBeEnabled()
    expect(screen.getByRole('button', { name: 'この設定で番組を生成する' })).toBeEnabled()
  })

  it('null終端後に再試行すると新しい生成を開始できる', async () => {
    localStorage.setItem('generating_episode_id', '999')
    jest.mocked(fetchEpisode).mockResolvedValue(null)
    const user = userEvent.setup()

    render(<GenerateEpisodeButton />)

    await user.click(await screen.findByRole('button', { name: '再試行' }))

    await waitFor(() => {
      expect(mockGenerateEpisode).toHaveBeenCalledTimes(1)
    })
    expect(mockGenerateEpisode).toHaveBeenCalled()
  })

  it('ポーリング中に対象エピソードが見つからなければポーリングを停止する', async () => {
    jest.useFakeTimers()
    localStorage.setItem('generating_episode_id', '100')
    jest.mocked(fetchEpisode)
      .mockResolvedValueOnce({ id: 100, status: 'generating' } as Awaited<ReturnType<typeof fetchEpisode>>)
      .mockResolvedValueOnce(null)

    try {
      render(<GenerateEpisodeButton />)

      await act(async () => {
        await Promise.resolve()
        await Promise.resolve()
        await Promise.resolve()
      })

      expect(fetchEpisode).toHaveBeenCalledTimes(2)
      expect(localStorage.getItem('generating_episode_id')).toBeNull()
      expect(screen.getByText('生成の確認に失敗しました。ページを再読み込みしてください。')).toBeInTheDocument()
      expect(screen.getByRole('button', { name: '再試行' })).toBeEnabled()
      expect(screen.getByRole('button', { name: 'この設定で番組を生成する' })).toBeEnabled()

      await act(async () => {
        jest.advanceTimersByTime(10000)
        await Promise.resolve()
      })
      expect(fetchEpisode).toHaveBeenCalledTimes(2)
    } finally {
      jest.useRealTimers()
    }
  })
})

describe('GenerateEpisodeButton — URLクリアボタン', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    localStorage.clear()
  })

  const clearButton = () => screen.queryByRole('button', { name: 'URLをクリア' })

  it('URL入力時にクリアボタンが表示される', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    expect(clearButton()).not.toBeInTheDocument()

    await selectCommentary(user)
    await user.type(screen.getByPlaceholderText('https://example.com/article'), 'https://example.com/test')

    expect(clearButton()).toBeInTheDocument()
  })

  it('空白のみのURLではクリアボタンが表示されない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(screen.getByPlaceholderText('https://example.com/article'), '   ')

    expect(clearButton()).not.toBeInTheDocument()
  })

  it('URL空欄ではクリアボタンが表示されない', () => {
    render(<GenerateEpisodeButton />)

    expect(clearButton()).not.toBeInTheDocument()
  })

  it('生成中はクリアボタンが表示されない', async () => {
    let resolveGenerate!: (value: unknown) => void
    mockGenerateEpisode.mockReturnValue(new Promise((resolve) => { resolveGenerate = resolve }))
    mockSearchEpisodesBySourceUrl.mockResolvedValue([])
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(screen.getByPlaceholderText('https://example.com/article'), 'https://example.com/test')
    await user.click(screen.getByRole('button', { name: /このURLで解説を生成する/ }))

    await waitFor(() => {
      expect(clearButton()).not.toBeInTheDocument()
    })

    resolveGenerate({ episode_id: 100 })
  })

  it('クリアボタンクリックでurlInputが空になりurlErrorが消える', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    const input = screen.getByPlaceholderText('https://example.com/article')
    await user.type(input, 'invalid-url')

    input.blur()
    await waitFor(() => {
      expect(screen.getByText('「http(s)://...」の形式で入力してください')).toBeInTheDocument()
    })

    await user.click(clearButton()!)

    expect(input).toHaveValue('')
    expect(screen.queryByText('「http(s)://...」の形式で入力してください')).not.toBeInTheDocument()
  })

  it('クリアボタンにaria-labelが付与されている', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await selectCommentary(user)
    await user.type(screen.getByPlaceholderText('https://example.com/article'), 'https://example.com/test')

    const btn = clearButton()
    expect(btn).toBeInTheDocument()
    expect(btn).toHaveAttribute('aria-label', 'URLをクリア')
  })
})

describe('GenerateEpisodeButton — 生成エラー表示と再試行導線', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    localStorage.clear()
  })

  const radioSubmit = () => screen.getByRole('button', { name: 'この設定で番組を生成する' })

  it('401はログイン導線を表示し再試行ボタンを出さない', async () => {
    mockGenerateEpisode.mockRejectedValue(
      new GenerationError('ログインが必要です。再度ログインしてください。', 401),
    )
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText('ログインが必要です。再度ログインしてください。')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'ログインする' })).toHaveAttribute('href', '/admin/login')
    expect(screen.queryByRole('button', { name: '再試行' })).not.toBeInTheDocument()
    expect(screen.queryByText('生成できませんでした。再試行できます')).not.toBeInTheDocument()
  })

  it('403は権限エラーメッセージを表示し再試行ボタンを出さない', async () => {
    mockGenerateEpisode.mockRejectedValue(
      new GenerationError('この操作を実行する権限がありません。', 403),
    )
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText('この操作を実行する権限がありません。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '再試行' })).not.toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'ログインする' })).not.toBeInTheDocument()
    expect(screen.queryByText('生成できませんでした。再試行できます')).not.toBeInTheDocument()
  })

  it('409（同一キーの入力不一致）は競合メッセージを表示し再試行ボタンを出さない', async () => {
    mockGenerateEpisode.mockRejectedValue(
      new GenerationError('同じ操作が競合しています。入力内容を確認して再試行してください。', 409),
    )
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText('同じ操作が競合しています。入力内容を確認して再試行してください。')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: '再試行' })).not.toBeInTheDocument()
    expect(screen.queryByText('生成できませんでした。再試行できます')).not.toBeInTheDocument()
  })

  it('400（無効なtts_engineなど）はAPIのdetailメッセージを表示し再試行ボタンを出す', async () => {
    mockGenerateEpisode.mockRejectedValue(
      new GenerationError('指定されたTTSエンジンは無効です。', 400),
    )
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText('指定されたTTSエンジンは無効です。')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '再試行' })).toBeInTheDocument()
  })

  it('429はRetry-Afterの待機時間を表示し再試行ボタンを出す', async () => {
    mockGenerateEpisode.mockRejectedValue(
      new GenerationError('利用制限に達しました。約2分後に再試行できます。', 429),
    )
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText('利用制限に達しました。約2分後に再試行できます。')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '再試行' })).toBeInTheDocument()
  })

  it.each([
    ['LM Studio にモデルがロードされていません。モデルをロードしてから再実行してください。'],
    ['指定したモデルが LM Studio に見つかりません。モデル設定を確認してください。'],
    ['LM Studio に接続できません。起動状態と接続先を確認してください。'],
  ])('LM Studio固有エラー（%s）は専用メッセージと再試行ボタンを表示する', async (message) => {
    mockGenerateEpisode.mockRejectedValue(new GenerationError(message, 422))
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByText(message)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: '再試行' })).toBeInTheDocument()
  })

  it('429後の再試行では同じ冪等キーを送信する', async () => {
    mockGenerateEpisode
      .mockRejectedValueOnce(new GenerationError('利用制限に達しました。約1分後に再試行できます。', 429))
      .mockResolvedValueOnce({ episode_id: 100 })
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())
    expect(await screen.findByRole('button', { name: '再試行' })).toBeInTheDocument()
    const firstKey = mockGenerateEpisode.mock.calls[0][9]

    await user.click(screen.getByRole('button', { name: '再試行' }))

    await waitFor(() => {
      expect(mockGenerateEpisode.mock.calls.length).toBe(2)
    })
    expect(mockGenerateEpisode.mock.calls[1][9]).toBe(firstKey)
  })
})

describe('GenerateEpisodeButton — 生成状態バッジの表示分岐', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    localStorage.clear()
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b'], available: true },
    ] })
  })

  const radioSubmit = () => screen.getByRole('button', { name: 'この設定で番組を生成する' })

  it('生成中は準備中バッジを表示する', async () => {
    let resolveGenerate!: (value: unknown) => void
    mockGenerateEpisode.mockReturnValue(new Promise((resolve) => { resolveGenerate = resolve }))
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByRole('status')).toHaveTextContent('生成中・音声を準備しています')

    resolveGenerate({ episode_id: 100 })
  })

  it('生成完了時は再生可能バッジを表示する', async () => {
    jest.mocked(fetchEpisode).mockResolvedValue({ id: 100, status: 'completed' } as Awaited<ReturnType<typeof fetchEpisode>>)
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByRole('status')).toHaveTextContent('完了・再生できます')
  })

  it('status: waiting のときは「生成待ち」バッジを表示し、工程の進み具合は表示しない', async () => {
    // 実バックエンドはwaitingへのエンキュー時もphaseカラムを"start"のまま返すため、
    // generation_phaseが併存するケースを再現してmapStatusToPhaseの優先順位を検証する。
    jest.mocked(fetchEpisode).mockResolvedValue({ id: 100, status: 'waiting', generation_phase: 'start' } as Awaited<ReturnType<typeof fetchEpisode>>)
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByRole('status')).toHaveTextContent('生成待ち・順番にご案内します')
    expect(screen.queryByText('工程の進み具合')).not.toBeInTheDocument()
    expect(screen.getByText('前の生成が終わり次第、自動的に開始します。しばらくお待ちください。')).toBeInTheDocument()
  })

  it('waiting から generating に変わるとポーリングを継続し、進捗表示へ切り替わる', async () => {
    localStorage.setItem('generating_episode_id', '100')
    jest.mocked(fetchEpisode)
      .mockResolvedValueOnce({ id: 100, status: 'waiting', generation_phase: 'start' } as Awaited<ReturnType<typeof fetchEpisode>>)
      .mockResolvedValue({ id: 100, status: 'generating', generation_phase: 'start' } as Awaited<ReturnType<typeof fetchEpisode>>)

    render(<GenerateEpisodeButton />)

    // 最初のfetchEpisode呼び出し（checkAndResume）がwaitingを受け取ってもポーリングは止まらず、
    // 後続の呼び出しでgeneratingに変わると進捗表示へ遷移する。
    await waitFor(() => {
      expect(screen.getByRole('status')).toHaveTextContent('生成中・音声を準備しています')
    })
    expect(jest.mocked(fetchEpisode).mock.calls.length).toBeGreaterThanOrEqual(2)
    expect(screen.getByText('工程の進み具合')).toBeInTheDocument()
  })

  it('再試行可能な生成失敗（status: failed）は失敗バッジと再試行ボタンを表示する', async () => {
    jest.mocked(fetchEpisode).mockResolvedValue({ id: 100, status: 'failed' } as Awaited<ReturnType<typeof fetchEpisode>>)
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    expect(await screen.findByRole('status')).toHaveTextContent('生成できませんでした。再試行できます')
    expect(screen.getByRole('button', { name: '再試行' })).toBeEnabled()
  })

  it.each([
    [401, 'ログインが必要です。再度ログインしてください。'],
    [403, 'この操作を実行する権限がありません。'],
    [409, '同じ操作が競合しています。入力内容を確認して再試行してください。'],
  ])('%i（再試行不可）では失敗バッジの文言を出さず従来のエラー表示を維持する', async (status, message) => {
    mockGenerateEpisode.mockRejectedValue(new GenerationError(message, status))
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)

    await user.click(await radioButton())

    await screen.findByText(message)
    expect(screen.queryByText('生成できませんでした。再試行できます')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent('確認が必要')
  })
})

describe('GenerateEpisodeButton — 新規生成の排他ブロック時のメッセージ分岐', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    localStorage.clear()
  })

  const radioSubmit = () => screen.getByRole('button', { name: 'この設定で番組を生成する' })

  it('他エピソードがgeneratingのときは「生成中」の文言でブロックする', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton episodes={[{ id: 1, title: '', subtitle: '', date: '2026-09-18', duration: 0, audio_url: '', status: 'generating' }]} />)

    await user.click(await radioButton())

    expect(await screen.findByText('先に生成中のタスクがあります。完了をお待ちください。')).toBeInTheDocument()
    expect(mockGenerateEpisode).not.toHaveBeenCalled()
  })

  it('他エピソードがwaitingのときは「生成待ち」の文言でブロックする', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton episodes={[{ id: 1, title: '', subtitle: '', date: '2026-09-18', duration: 0, audio_url: '', status: 'waiting' }]} />)

    await user.click(await radioButton())

    expect(await screen.findByText('先に生成待ちのタスクがあります。開始までお待ちください。')).toBeInTheDocument()
    expect(mockGenerateEpisode).not.toHaveBeenCalled()
  })
})

describe('GenerateEpisodeButton — 番組選択式の生成UI', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
    mockGenerateEpisode.mockResolvedValue({ episode_id: 100 })
    mockSearchEpisodesBySourceUrl.mockResolvedValue([])
    mockFetchLlmProviders.mockResolvedValue({ providers: [] })
    localStorage.clear()
  })

  it('有効な番組のみ一覧に表示し、個別のソース・MC・スタイル選択は表示しない', async () => {
    mockFetchPrograms.mockResolvedValue([...PROGRAMS, { id: 'old', name: '無効番組', kind: 'radio', is_active: false }])
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByRole('option', { name: 'テックニュース' })).toBeInTheDocument())
    expect(screen.getByRole('option', { name: 'ひとり解説（解説）' })).toBeInTheDocument()
    expect(screen.queryByRole('option', { name: /無効番組/ })).toBeNull()
    expect(mockFetchPrograms).toHaveBeenCalledWith(false, expect.anything())
    expect(screen.queryByText('ニュースソース')).toBeNull()
    expect(screen.queryByText('解説スタイル')).toBeNull()
    expect(screen.queryByText('MCの性別')).toBeNull()
  })

  it('番組を選んで生成するとprogram_idを送り、ソース・スタイル・MC性別は渡さない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await user.click(await radioButton())
    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[16]).toBe('radio_tech_news')
    expect(args[2]).toBeUndefined()
    expect(args[5]).toBeUndefined()
    expect(args[6]).toBeUndefined()
    expect(args[7]).toBeUndefined()
    expect(args[3]).toBe('drama3')
  })

  it('解説番組を選んだ時だけURL入力が表示される', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByLabelText('番組')).toBeInTheDocument())
    expect(screen.queryByPlaceholderText('https://example.com/article')).toBeNull()
    await selectCommentary(user)
    expect(urlInput()).toBeInTheDocument()
    await user.selectOptions(screen.getByLabelText('番組'), 'radio_tech_news')
    expect(screen.queryByPlaceholderText('https://example.com/article')).toBeNull()
  })

  it('解説番組でURL未入力のまま生成するとエラーを表示し生成しない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await selectCommentary(user)
    await user.click(submitButton())
    expect(screen.getByText('解説する記事のURLを入力してください')).toBeInTheDocument()
    expect(mockGenerateEpisode).not.toHaveBeenCalled()
    expect(mockSearchEpisodesBySourceUrl).not.toHaveBeenCalled()
  })

  it.each(['https://?q=1', 'https://#frag', 'ftp://example.com/a', 'example.com'])(
    '不正なURL（%s）ではエラーを表示し、検索・生成APIを呼ばない',
    async (value) => {
      const user = userEvent.setup()
      render(<GenerateEpisodeButton />)
      await selectCommentary(user)
      await user.type(urlInput(), value)
      await user.click(submitButton())
      expect(screen.getByText('「http(s)://...」の形式で有効なURLを入力してください')).toBeInTheDocument()
      expect(mockSearchEpisodesBySourceUrl).not.toHaveBeenCalled()
      expect(mockGenerateEpisode).not.toHaveBeenCalled()
    },
  )

  it('解説番組でURLを入力して生成するとurlとprogram_idを送る', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.click(submitButton())
    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    const args = mockGenerateEpisode.mock.calls[0]
    expect(args[5]).toBe('https://example.com/article')
    expect(args[16]).toBe('commentary_solo')
    expect(args[6]).toBeUndefined()
  })

  it('解説番組でURLを入力後にラジオ番組へ切り替えるとURLは送らない', async () => {
    const user = userEvent.setup()
    render(<GenerateEpisodeButton />)
    await selectCommentary(user)
    await user.type(urlInput(), 'https://example.com/article')
    await user.selectOptions(screen.getByLabelText('番組'), 'radio_tech_news')
    await user.click(await radioButton())
    await waitFor(() => expect(mockGenerateEpisode).toHaveBeenCalled())
    expect(mockGenerateEpisode.mock.calls[0][5]).toBeUndefined()
    expect(mockSearchEpisodesBySourceUrl).not.toHaveBeenCalled()
  })

  it('有効な番組が無い場合は案内を表示し生成ボタンを無効にする', async () => {
    mockFetchPrograms.mockResolvedValue([{ id: 'old', name: '無効番組', kind: 'radio', is_active: false }])
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByText(/有効な番組がありません/)).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'この設定で番組を生成する' })).toBeDisabled()
  })

  it('番組一覧の取得に失敗した場合はエラーを表示し生成ボタンを無効にする', async () => {
    mockFetchPrograms.mockRejectedValue(new Error('boom'))
    render(<GenerateEpisodeButton />)
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('番組一覧を読み込めません: boom'))
    expect(screen.getByRole('button', { name: 'この設定で番組を生成する' })).toBeDisabled()
  })
})

describe('GenerateEpisodeButton — ログイン状態とLLM一覧取得', () => {
  beforeEach(() => {
    jest.clearAllMocks()
    mockFetchPrograms.mockResolvedValue(PROGRAMS)
  })

  it('未ログイン時はLLM一覧を取得しない', () => {
    render(<GenerateEpisodeButton isAuthenticated={false} />)
    expect(mockFetchLlmProviders).not.toHaveBeenCalled()
  })

  it('未ログインで表示後にログイン済みになると、LLM一覧を取得して警告を出さない', async () => {
    mockFetchLlmProviders.mockResolvedValue({ providers: [
      { provider: 'ollama', models: ['qwen3:8b'], available: true },
    ] })
    const { rerender } = render(<GenerateEpisodeButton isAuthenticated={false} />)
    rerender(<GenerateEpisodeButton isAuthenticated />)
    await waitFor(() => expect(screen.getByLabelText('LLMプロバイダー')).toBeInTheDocument())
    expect(mockFetchLlmProviders).toHaveBeenCalledTimes(1)
    expect(screen.queryByText(/ログインが必要です/)).toBeNull()
  })

  it('ログイン済みでも401ならログイン警告を表示する', async () => {
    mockFetchLlmProviders.mockRejectedValue(new Error('ログインが必要です。再度ログインしてください。'))
    render(<GenerateEpisodeButton isAuthenticated />)
    await waitFor(() => expect(screen.getByText(/ログインが必要です/)).toBeInTheDocument())
  })
})
