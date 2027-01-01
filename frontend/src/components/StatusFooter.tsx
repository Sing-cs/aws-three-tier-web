import type { HealthStatus } from '../api'

type StatusFooterProps = {
  status: HealthStatus
}

const LABELS: Record<HealthStatus, string> = {
  loading: 'Checking status…',
  connected: 'API connected · DB connected',
  'db-unavailable': 'API connected · DB unavailable',
  unreachable: 'API unreachable',
}

const DOT_COLORS: Record<HealthStatus, string> = {
  loading: 'bg-slate-300',
  connected: 'bg-emerald-500',
  'db-unavailable': 'bg-amber-500',
  unreachable: 'bg-red-600',
}

export default function StatusFooter({ status }: StatusFooterProps) {
  return (
    <footer
      aria-live="polite"
      className="mt-6 flex items-center justify-center gap-2 text-xs text-slate-500"
    >
      <span aria-hidden="true" className={`h-2 w-2 rounded-full ${DOT_COLORS[status]}`} />
      <span>{LABELS[status]}</span>
    </footer>
  )
}
