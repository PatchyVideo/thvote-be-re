import { apiGet, apiSend, qs } from './client'

export interface VoteableRow {
  id: number
  name: string
  nameJp: string
  type: string
  firstAppearance: string | null
  appearanceOrder?: number | null
  workId: number | null
  workName: string | null
  workType: string | null
  /** 资源类字段（0019 后端下发 / 本页编辑） */
  imageUrl: string | null
  representativeColor?: string | null
  aliases: string[]
  /** 仅 category=music */
  musicUrl?: string | null
  include?: string[]
}

export interface VoteableListResponse {
  items: VoteableRow[]
  total: number
}

export interface ResourceUpdatePayload {
  category: string
  image_url?: string | null
  representative_color?: string | null
  appearance_order?: number | null
  aliases?: string[]
  music_url?: string | null
  include?: string[]
}

export type VoteableCategory = 'character' | 'music'

export interface VoteableImportReport {
  create: Record<string, unknown>[]
  update: { voteable_id: number; diff: Record<string, unknown> }[]
  work_created: { name: string; type: string }[]
  conflicts: (Record<string, unknown> & { row: number; reason: string })[]
  candidate_upserts: number
  totals: {
    rows: number
    matched_by_id: number
    matched_by_old_id: number
    matched_by_name: number
    created: number
  }
}

export const voteablesApi = {
  list: (p: { category: string; q?: string; page: number; page_size: number }) =>
    apiGet<VoteableListResponse>('/admin/voteables' + qs(p)),

  importCatalog: (body: {
    category: VoteableCategory
    format: 'json' | 'csv'
    content: string
    dry_run: boolean
  }) =>
    apiSend<VoteableImportReport>('/admin/voteables/import', 'POST', {
      ...body,
      vote_year: null,
    }),

  updateResources: (id: number, body: ResourceUpdatePayload) =>
    apiSend<{ ok: boolean }>(`/admin/voteables/${id}/resources`, 'PUT', body),
}
