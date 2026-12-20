import '@testing-library/jest-dom'
import React from 'react'

import { fireEvent, render, screen } from '@testing-library/react'
import EpisodeDetailShell from '../components/EpisodeDetailShell'
import type { DetailEpisode } from '../components/EpisodeDetailShell'

jest.mock('../components/EpisodeAudioPlayer', () => {
  const MockEpisodeAudioPlayer = React.forwardRef(() => <div data-testid="mock-audio-player" />)
  MockEpisodeAudioPlayer.displayName = 'MockEpisodeAudioPlayer'
  return {
    __esModule: true,
    default: MockEpisodeAudioPlayer,
  }
})

jest.mock('../components/ScriptViewer', () => ({
  __esModule: true,
  default: () => <div data-testid="mock-script-viewer" />,
}))

jest.mock('../components/ArticleLinks', () => ({
  __esModule: true,
  default: () => <div data-testid="mock-article-links" />,
}))

jest.mock('../components/SynthesizeAudioButton', () => ({
  __esModule: true,
  default: () => <div data-testid="mock-synthesize-button" />,
}))

jest.mock('../components/MisreadingReportForm', () => ({
  __esModule: true,
  default: () => <div data-testid="mock-report-form" />,
}))

function createEpisode(overrides: Partial<DetailEpisode> = {}): DetailEpisode {
  return {
    id: 1,
    title: 'テストエピソード',
    subtitle: 'サブタイトル',
    date: '2026-07-23',
    dateLabel: '7月23日（木）',
    isCommentary: false,
    sourceUrl: null,
    audioUrl: '/audio/test.mp3',
    durationSeconds: 600,
    ...overrides,
  }
}

describe('EpisodeDetailShell generatedAtLabel 表示', () => {
  it('generatedAtLabel がある場合「生成」ラベルが表示される', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ generatedAtLabel: '2026/07/23 22:00' })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByText((c) => c.includes('生成 2026/07/23 22:00'))).toBeInTheDocument()
  })

  it('generatedAtLabel がない場合「生成」ラベルは表示されない', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode()}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByText((c) => c.includes('生成'))).not.toBeInTheDocument()
  })

  it('generatedAtLabel がない場合でも日付ラベルは表示される', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode()}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByText(/エピソード ・ 7月23日/)).toBeInTheDocument()
  })
})

describe('EpisodeDetailShell llmModel 表示', () => {
  it('llmModel がある場合にモデル名ラベルを表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ llmModel: 'qwen3:8b' })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    const label = screen.getByText('qwen3:8b')
    expect(label).toBeInTheDocument()
    expect(label).toHaveAttribute('aria-label', 'LLMモデル: qwen3:8b')
  })

  it.each([null, undefined, ''])('llmModel が %p の場合はラベルを表示しない', (llmModel) => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ llmModel })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByLabelText(/LLMモデル:/)).not.toBeInTheDocument()
  })

  it('長いモデル名でもラベルに収まり、タイトルと同じ行の表示を維持する', () => {
    const model = 'very-long-model-name-without-spaces-' + 'x'.repeat(80)
    render(
      <EpisodeDetailShell
        episode={createEpisode({ llmModel: model })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    const label = screen.getByText(model)
    expect(label).toHaveClass('max-w-full', 'break-all')
  })
})

describe('EpisodeDetailShell mcDisplayName 表示', () => {
  it('mcDisplayName がある場合にMCバッジを表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ mcDisplayName: '秋元優里' })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )
    const label = screen.getByText('MC: 秋元優里')
    expect(label).toBeInTheDocument()
    expect(label).toHaveAttribute('title', 'MC')
    expect(label).toHaveAttribute('aria-label', 'MC: 秋元優里')
    expect(label).toHaveClass('bg-slate-100', 'text-slate-600')
  })

  it.each([null, undefined, ''])('mcDisplayName が %p の場合はバッジを表示しない', (mcDisplayName) => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ mcDisplayName })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )
    expect(screen.queryByLabelText(/^MC:/)).not.toBeInTheDocument()
  })

  it('解説バッジの右かつLLMモデルバッジの左にMCバッジを表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({
          isCommentary: true,
          mcDisplayName: '秋元優里',
          llmModel: 'qwen3:8b',
        })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )
    const commentaryBadge = screen.getByText('解説')
    const mcBadge = screen.getByText('MC: 秋元優里')
    const llmBadge = screen.getByText('qwen3:8b')
    const container = commentaryBadge.parentElement!
    const children = Array.from(container.children)
    expect(children.indexOf(commentaryBadge)).toBeLessThan(children.indexOf(mcBadge))
    expect(children.indexOf(mcBadge)).toBeLessThan(children.indexOf(llmBadge))
  })
})

describe('EpisodeDetailShell この回で分かること 表示', () => {
  it('keyPoints が1件の場合に表示される', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ keyPoints: ['AIの最新動向が分かります'] })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByText('この回で分かること')).toBeInTheDocument()
    expect(screen.getByText('AIの最新動向が分かります')).toBeInTheDocument()
  })

  it('keyPoints が3件の場合に全て表示される', () => {
    const points = ['ポイントA', 'ポイントB', 'ポイントC']
    render(
      <EpisodeDetailShell
        episode={createEpisode({ keyPoints: points })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByText('この回で分かること')).toBeInTheDocument()
    points.forEach((p) => expect(screen.getByText(p)).toBeInTheDocument())
  })

  it('keyPoints が空配列の場合に非表示', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ keyPoints: [] })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByText('この回で分かること')).not.toBeInTheDocument()
  })

  it('keyPoints が undefined の場合に非表示', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ keyPoints: undefined })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByText('この回で分かること')).not.toBeInTheDocument()
  })

  it('アンカーリンク（台本）より前に「この回で分かること」が表示される', () => {
    const script = { title: 't', lines: [{ speaker: 'male' as const, text: 'hello', article_id: null, section: 'intro' }] }
    render(
      <EpisodeDetailShell
        episode={createEpisode({ keyPoints: ['ポイント'] })}
        script={script}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    const overview = screen.getByText('この回で分かること').closest('section')!
    const keyPointsEl = screen.getByText('ポイント').closest('div')!
    const anchorEl = screen.getByRole('link', { name: '台本' }).closest('div')!
    const keyPointsPos = Array.from(overview.children).indexOf(keyPointsEl)
    const anchorPos = Array.from(overview.children).indexOf(anchorEl)
    expect(keyPointsPos).toBeLessThan(anchorPos)
  })
})

describe('EpisodeDetailShell 元記事見出し', () => {
  it('通常回では見出しが「元記事」になる', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ isCommentary: false, sourceUrl: null })}
        script={null}
        articles={[{ id: 1, title: 'A', source: null, url: 'https://example.com/a' }]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByRole('heading', { name: '元記事' })).toBeInTheDocument()
    expect(screen.queryByText('解説の元記事')).not.toBeInTheDocument()
  })

  it('単一URLの解説回では見出しが「解説の元記事」になる', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ isCommentary: true, sourceUrl: 'https://example.com/source' })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByRole('heading', { name: '解説の元記事' })).toBeInTheDocument()
  })

  it('解説回でも記事一覧が別途ある場合は見出しが「元記事」のままになる', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ isCommentary: true, sourceUrl: 'https://example.com/source' })}
        script={null}
        articles={[{ id: 1, title: 'A', source: null, url: 'https://example.com/a' }]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.getByRole('heading', { name: '元記事' })).toBeInTheDocument()
  })
})

describe('EpisodeDetailShell sourceUrl 全文表示防止', () => {
  it('単一URLの解説回でもsourceUrl全文がカード上部に表示されない', () => {
    const sourceUrl = 'https://www.commentary-source.example.com/2026/08/13/deep-dive-article'
    render(
      <EpisodeDetailShell
        episode={createEpisode({ isCommentary: true, sourceUrl })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByText(sourceUrl)).not.toBeInTheDocument()
    expect(screen.queryByText((content) => content.includes(sourceUrl))).not.toBeInTheDocument()
  })

  it('通常回でもsourceUrlが設定されていれば全文表示されない', () => {
    const sourceUrl = 'https://example.com/normal-episode-source'
    render(
      <EpisodeDetailShell
        episode={createEpisode({ isCommentary: false, sourceUrl })}
        script={null}
        articles={[{ id: 1, title: 'A', source: null, url: 'https://example.com/a' }]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByText(sourceUrl)).not.toBeInTheDocument()
  })
})

describe('EpisodeDetailShell 生成詳細ログへの導線', () => {
  it('isAuthenticatedがtrueの場合、対象エピソードの管理ログページへのリンクを表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ id: 42 })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )
    const link = screen.getByRole('link', { name: '生成詳細ログ' })
    expect(link).toHaveAttribute('href', '/admin/episodes/42/logs')
  })

  it('isAuthenticatedがfalseの場合、リンクを表示しない', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode()}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated={false}
      />
    )
    expect(screen.queryByRole('link', { name: '生成詳細ログ' })).not.toBeInTheDocument()
  })

  it('isAuthenticatedを省略した場合(デフォルトfalse)、リンクを表示しない', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode()}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByRole('link', { name: '生成詳細ログ' })).not.toBeInTheDocument()
  })
})

describe('EpisodeDetailShell 出典・訂正表示', () => {
  it('この回の情報カードに生成日時と利用元記事数を表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({
          generatedAtLabel: '2026/09/01 19:00',
          sourceArticles: [
            { id: 1, title: '記事A', source: '媒体A', url: 'https://example.com/a', published_at: null },
            { id: 2, title: '記事B', source: '媒体B', url: null, published_at: null },
          ],
        })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )

    expect(screen.getByRole('heading', { name: 'この回の情報' })).toBeInTheDocument()
    expect(screen.getByText(/番組作成日時 2026\/09\/01 19:00/)).toBeInTheDocument()
    expect(screen.getByText(/利用元記事 2件/)).toBeInTheDocument()
    expect(screen.getByText(/AIによる要約・構成/)).toBeInTheDocument()
  })

  it('訂正がない場合は訂正カードを表示しない', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({ corrections: [] })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )
    expect(screen.queryByRole('heading', { name: '訂正済み' })).not.toBeInTheDocument()
  })

  it('公開済み訂正と記事タイトルによる影響トピックを表示する', () => {
    render(
      <EpisodeDetailShell
        episode={createEpisode({
          sourceArticles: [
            { id: 10, title: '影響を受ける記事', source: '媒体', url: null, published_at: null },
          ],
          corrections: [{
            id: 3,
            corrected_at: '2026-09-02T01:00:00Z',
            reason: '内容を訂正しました',
            affected_article_ids: [10],
            affected_topic: null,
          }],
        })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
      />
    )

    expect(screen.getByRole('heading', { name: '訂正済み' })).toBeInTheDocument()
    expect(screen.getByText('内容を訂正しました')).toBeInTheDocument()
    expect(screen.getByText(/影響トピック: 影響を受ける記事/)).toBeInTheDocument()
    expect(screen.queryByText(/記事10/)).not.toBeInTheDocument()
  })
})

describe('EpisodeDetailShell MCアバター表示', () => {
  const renderShell = (overrides: Partial<DetailEpisode>) =>
    render(
      <EpisodeDetailShell
        episode={createEpisode({ mcDisplayName: '秋元優里', ...overrides })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )

  it('写真のあるMCだけをアバター表示し、MCバッジは従来のまま', () => {
    renderShell({
      mcCast: [
        { key: 'male', mc_id: 'radio_male', name: '田村', role: 'male', photo_url: '/api/mcs/radio_male/photo?v=abcd1234' },
        { key: 'female', mc_id: 'radio_female', name: '山口', role: 'female', photo_url: null },
      ],
    })
    const img = screen.getByAltText('田村')
    expect(img).toHaveAttribute('src', '/api/mcs/radio_male/photo?v=abcd1234')
    expect(img).toHaveAttribute('title', '田村')
    expect(img).toHaveClass('h-5', 'w-5', 'rounded-full')
    expect(screen.queryByAltText('山口')).not.toBeInTheDocument()
    expect(screen.getByText('MC: 秋元優里')).toBeInTheDocument()
  })

  it('name が空の場合は role を alt に使う', () => {
    renderShell({
      mcCast: [{ key: 'male', mc_id: 'm', name: '', role: 'anchor', photo_url: '/p.webp' }],
    })
    expect(screen.getByAltText('anchor')).toBeInTheDocument()
  })

  it.each([undefined, []])('mcCast が %p の場合は画像を表示しない', (mcCast) => {
    renderShell({ mcCast })
    expect(screen.queryByRole('img')).not.toBeInTheDocument()
    expect(screen.getByText('MC: 秋元優里')).toBeInTheDocument()
  })

  it('画像の読み込みに失敗したらアバターを取り除く', () => {
    renderShell({
      mcCast: [{ key: 'male', mc_id: 'm', name: '田村', role: null, photo_url: '/broken.webp' }],
    })
    fireEvent.error(screen.getByAltText('田村'))
    expect(screen.queryByAltText('田村')).not.toBeInTheDocument()
    expect(screen.getByText('MC: 秋元優里')).toBeInTheDocument()
  })

  it('画像エラー後に同じMCの photo_url が更新されたら新しい画像を表示する', () => {
    const member = { key: 'male', mc_id: 'm', name: '田村', role: null, photo_url: '/old.webp' }
    const ui = (photoUrl: string) => (
      <EpisodeDetailShell
        episode={createEpisode({ mcCast: [{ ...member, photo_url: photoUrl }] })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        isAuthenticated
      />
    )
    const { rerender } = render(ui('/old.webp'))
    fireEvent.error(screen.getByAltText('田村'))
    expect(screen.queryByAltText('田村')).not.toBeInTheDocument()
    rerender(ui('/new.webp'))
    expect(screen.getByAltText('田村')).toHaveAttribute('src', '/new.webp')
  })
})

describe('EpisodeDetailShell MC表示のログイン制御', () => {
  const mcCast = [{ key: 'male', mc_id: 'radio_male', name: '田村', role: 'male', photo_url: '/p.webp' }]
  const renderShell = (isAuthenticated?: boolean) =>
    render(
      <EpisodeDetailShell
        episode={createEpisode({ mcDisplayName: '秋元優里', mcCast, llmModel: 'qwen3:8b' })}
        script={null}
        articles={[]}
        episodeItems={[]}
        summary={null}
        {...(isAuthenticated === undefined ? {} : { isAuthenticated })}
      />
    )

  it.each([undefined, false])('isAuthenticated が %p の場合はMCバッジとアバターを表示せず、LLMモデルは表示する', (v) => {
    renderShell(v)
    expect(screen.queryByText('MC: 秋元優里')).not.toBeInTheDocument()
    expect(screen.queryByLabelText(/^MC:/)).not.toBeInTheDocument()
    expect(screen.queryByAltText('田村')).not.toBeInTheDocument()
    expect(screen.getByText('qwen3:8b')).toBeInTheDocument()
  })

  it('isAuthenticated が true の場合はMCバッジとアバターを表示する', () => {
    renderShell(true)
    expect(screen.getByText('MC: 秋元優里')).toBeInTheDocument()
    expect(screen.getByAltText('田村')).toBeInTheDocument()
    expect(screen.getByText('qwen3:8b')).toBeInTheDocument()
  })
})
