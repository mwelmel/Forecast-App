import { useCallback, useEffect, useState } from 'react'
import { CheckCircle2, Loader2, X, XCircle } from 'lucide-react'
import { apiRequest } from '../utils/api'
import { MODEL_SELECT_STARTED_EVENT, MODEL_SELECT_STATUS_EVENT } from './modelSelectStatus'
import type { ModelSelectStatus } from './modelSelectStatus'
import './RetrainNotifier.css'

const ACK_KEY = 'model_select_ack_job_id'
const POLL_INTERVAL_MS = 2000

function isSuperUser() {
  const userData = localStorage.getItem('user') ?? sessionStorage.getItem('user')
  const token = localStorage.getItem('access_token') ?? sessionStorage.getItem('access_token')
  if (!userData || !token) return false
  try {
    const role = JSON.parse(userData)?.role
    return role === 'super_user' || role === 'admin'
  } catch {
    return false
  }
}

function ModelSelectNotifier() {
  const [status, setStatus] = useState<ModelSelectStatus | null>(null)
  const [visible, setVisible] = useState(false)

  const fetchStatus = useCallback(async () => {
    if (!isSuperUser()) return null
    try {
      const result = await apiRequest<ModelSelectStatus>('/model/pilih-utama/status')
      setStatus(result)
      window.dispatchEvent(new CustomEvent(MODEL_SELECT_STATUS_EVENT, { detail: result }))

      if (result.status === 'running') {
        setVisible(true)
      } else if ((result.status === 'success' || result.status === 'failed') && result.job_id) {
        if (localStorage.getItem(ACK_KEY) !== result.job_id) {
          localStorage.setItem(ACK_KEY, result.job_id)
          setVisible(true)
        }
      }
      return result
    } catch {
      return null
    }
  }, [])

  // Cek status saat aplikasi dibuka (misal user pindah halaman atau refresh saat pemilihan berlangsung)
  useEffect(() => {
    let active = true
    queueMicrotask(() => {
      if (active) void fetchStatus()
    })
    return () => { active = false }
  }, [fetchStatus])

  // Polling berkala selama pemilihan model utama masih diproses di backend
  useEffect(() => {
    if (status?.status !== 'running') return
    const id = window.setInterval(() => { void fetchStatus() }, POLL_INTERVAL_MS)
    return () => window.clearInterval(id)
  }, [status?.status, fetchStatus])

  // Dengar event saat user mengklik opsi Pilih Model Utama (termasuk jika gagal langsung sebelum job mulai)
  useEffect(() => {
    const handleStarted = (event: Event) => {
      const detail = (event as CustomEvent<ModelSelectStatus>).detail
      if (detail) {
        setStatus(detail)
        setVisible(true)
        if (detail.status === 'running') {
          void fetchStatus()
        }
      }
    }
    window.addEventListener(MODEL_SELECT_STARTED_EVENT, handleStarted)
    return () => window.removeEventListener(MODEL_SELECT_STARTED_EVENT, handleStarted)
  }, [fetchStatus])

  // Tutup otomatis notifikasi berhasil / gagal setelah 12 detik
  useEffect(() => {
    if (!visible || !status || status.status === 'running') return
    const id = window.setTimeout(() => setVisible(false), 12000)
    return () => window.clearTimeout(id)
  }, [visible, status])

  if (!visible || !status || status.status === 'idle') return null

  const isRunning = status.status === 'running'
  const isSuccess = status.status === 'success'

  return (
    <div className={`retrain-toast ${status.status}`} role={isRunning ? 'status' : 'alert'} aria-live="polite">
      <span className="retrain-toast-icon">
        {isRunning ? <Loader2 className="spin" aria-hidden="true" /> : isSuccess ? <CheckCircle2 aria-hidden="true" /> : <XCircle aria-hidden="true" />}
      </span>
      <div className="retrain-toast-body">
        <strong>
          {isRunning
            ? 'Sedang memilih model utama'
            : isSuccess
              ? 'Model utama berhasil diperbarui'
              : 'Pemilihan model utama gagal'}
        </strong>
        {isRunning ? (
          <p>
            Mengaktifkan <b>{status.algorithm_name || 'model terpilih'}</b> dan menyinkronkan prediksi.
            <br />Anda tetap dapat beraktivitas atau berpindah halaman.
          </p>
        ) : isSuccess ? (
          <p>{status.message || `Model '${status.algorithm_name ?? ''}' sekarang aktif.`}</p>
        ) : (
          <p>{status.message || 'Terjadi kesalahan saat memperbarui model utama.'}</p>
        )}
      </div>
      {!isRunning && (
        <button type="button" className="retrain-toast-close" aria-label="Tutup notifikasi" onClick={() => setVisible(false)}>
          <X aria-hidden="true" />
        </button>
      )}
    </div>
  )
}

export default ModelSelectNotifier
