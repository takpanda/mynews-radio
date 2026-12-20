import { DEFAULT_TTS_ENGINE, DISABLED_TTS_ENGINES, isTtsDisabled } from '../tts-engines'

describe('isTtsDisabled', () => {
  it('aivispeech / voicevox は無効、fishs2pro は有効', () => {
    expect(isTtsDisabled('aivispeech')).toBe(true)
    expect(isTtsDisabled('voicevox')).toBe(true)
    expect(isTtsDisabled('fishs2pro')).toBe(false)
    expect(isTtsDisabled('drama3' as never)).toBe(false)
  })

  it('DISABLED_TTS_ENGINES が定義されている', () => {
    expect(Array.isArray(DISABLED_TTS_ENGINES)).toBe(true)
  })
})

describe('DEFAULT_TTS_ENGINE', () => {
  it('既定エンジンは drama3', () => {
    expect(DEFAULT_TTS_ENGINE).toBe('drama3')
  })
})
