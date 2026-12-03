export type ModelSelectStatus = {
  job_id: string | null
  status: 'idle' | 'running' | 'success' | 'failed'
  metric_id: number | null
  algorithm_name: string | null
  started_at: string | null
  finished_at: string | null
  message: string | null
  model_aktif: unknown | null
}

export const MODEL_SELECT_STARTED_EVENT = 'model-select:started'
export const MODEL_SELECT_STATUS_EVENT = 'model-select:status'
