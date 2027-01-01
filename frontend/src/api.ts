export type Todo = {
  id: number
  title: string
  completed: boolean
  created_at: string
  updated_at: string
}

export type Health = {
  status: string
  db: string
}

export type HealthStatus = 'loading' | 'connected' | 'db-unavailable' | 'unreachable'

export class ApiError extends Error {
  readonly status: number | null

  constructor(status: number | null, message: string) {
    super(message)
    this.name = 'ApiError'
    this.status = status
  }
}

type FetchInit = Omit<RequestInit, 'signal'> & { signal?: AbortSignal }

function combineSignal(signal?: AbortSignal): AbortSignal {
  const timeout = AbortSignal.timeout(15000)
  if (!signal) return timeout
  return AbortSignal.any([signal, timeout])
}

function detailMessage(body: unknown): string | null {
  if (typeof body !== 'object' || body === null) return null
  const detail = (body as { detail?: unknown }).detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail)) {
    for (const item of detail) {
      if (typeof item === 'object' && item !== null) {
        const msg = (item as { msg?: unknown }).msg
        if (typeof msg === 'string') return msg
      }
    }
  }
  return null
}

async function apiFetch<T>(path: string, init?: FetchInit): Promise<T> {
  const { signal, ...rest } = init ?? {}
  const headers = new Headers(rest.headers)
  if (rest.body !== undefined && rest.body !== null && !headers.has('Content-Type')) {
    headers.set('Content-Type', 'application/json')
  }

  let response: Response
  try {
    response = await fetch(path, { ...rest, headers, signal: combineSignal(signal) })
  } catch {
    throw new ApiError(null, 'Unable to reach the API')
  }

  if (response.status === 204) {
    return undefined as T
  }

  let body: unknown
  try {
    const text = await response.text()
    body = text === '' ? undefined : (JSON.parse(text) as unknown)
  } catch {
    body = undefined
  }

  if (!response.ok) {
    throw new ApiError(
      response.status,
      detailMessage(body) ?? `Request failed (${response.status})`,
    )
  }

  return body as T
}

export function fetchTodos(signal?: AbortSignal): Promise<Todo[]> {
  return apiFetch<Todo[]>('/api/todos', { signal })
}

export function createTodo(title: string): Promise<Todo> {
  return apiFetch<Todo>('/api/todos', {
    method: 'POST',
    body: JSON.stringify({ title }),
  })
}

export function updateTodo(id: number, completed: boolean): Promise<Todo> {
  return apiFetch<Todo>(`/api/todos/${id}`, {
    method: 'PATCH',
    body: JSON.stringify({ completed }),
  })
}

export function deleteTodo(id: number): Promise<void> {
  return apiFetch<void>(`/api/todos/${id}`, { method: 'DELETE' })
}

export function fetchHealth(signal?: AbortSignal): Promise<Health> {
  return apiFetch<Health>('/api/health', { signal })
}
