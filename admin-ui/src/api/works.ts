import { apiGet, apiSend, qs } from './client'

export interface WorkRow {
  workId: number
  name: string
  type: string
  characterCount: number
  musicCount: number
  createdAt: string | null
  imageUrl: string | null
}

export interface WorkListResponse {
  items: WorkRow[]
  total: number
}

export interface WorkImportItem {
  name: string
  type: string
  image_url: string | null
}

export interface WorkImportResponse {
  create: WorkImportItem[]
  update: (WorkImportItem & { previous_type: string; previous_image_url: string | null })[]
  unchanged: WorkImportItem[]
  errors: { row: number; reason: string }[]
  applied: boolean
}

export async function importWorks(data: {
  content: string
  dry_run: boolean
}): Promise<WorkImportResponse> {
  return apiSend<WorkImportResponse>('/admin/works/import', 'POST', data)
}

export async function listWorks(params: {
  q?: string
  type?: string
  page?: number
  pageSize?: number
}): Promise<WorkListResponse> {
  return apiGet<WorkListResponse>(`/admin/works${qs(params)}`)
}

export async function createWork(data: { name: string; type: string; image_url?: string | null }): Promise<{ workId: number }> {
  return apiSend<{ workId: number }>('/admin/works', 'POST', data)
}

export async function updateWork(
  id: number,
  data: { name?: string; type?: string; image_url?: string | null },
): Promise<{ ok: boolean }> {
  return apiSend<{ ok: boolean }>(`/admin/works/${id}`, 'POST', data)
}

export async function deleteWork(id: number): Promise<{ ok: boolean }> {
  return apiSend<{ ok: boolean }>(`/admin/works/${id}`, 'DELETE')
}
