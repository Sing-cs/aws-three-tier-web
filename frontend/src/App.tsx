import { useEffect, useState } from 'react'
import { ApiError, createTodo, deleteTodo, fetchHealth, fetchTodos, updateTodo } from './api'
import type { HealthStatus, Todo } from './api'
import AddTodoForm from './components/AddTodoForm'
import TodoItem from './components/TodoItem'
import StatusFooter from './components/StatusFooter'

function CheckMarkIcon() {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={3}
      strokeLinecap="round"
      strokeLinejoin="round"
      className="h-6 w-6"
    >
      <path d="M5 13l4 4L19 7" />
    </svg>
  )
}

function CheckCircleIcon() {
  return (
    <svg
      aria-hidden="true"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={1.5}
      strokeLinecap="round"
      strokeLinejoin="round"
      className="mx-auto h-12 w-12 text-slate-200"
    >
      <circle cx="12" cy="12" r="9" />
      <path d="M8.5 12.5l2.5 2.5 5-5.5" />
    </svg>
  )
}

export default function App() {
  const [todos, setTodos] = useState<Todo[]>([])
  const [todosLoading, setTodosLoading] = useState(true)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [healthStatus, setHealthStatus] = useState<HealthStatus>('loading')
  const [mutationError, setMutationError] = useState<string | null>(null)
  const [adding, setAdding] = useState(false)
  const [pendingIds, setPendingIds] = useState<Set<number>>(new Set())
  const [reloadToken, setReloadToken] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    let ignore = false

    async function load() {
      try {
        const data = await fetchTodos(controller.signal)
        if (!ignore) {
          setTodos(data)
          setLoadError(null)
        }
      } catch (err) {
        if (!ignore) {
          setLoadError(err instanceof Error ? err.message : 'Failed to load todos')
        }
      } finally {
        if (!ignore) {
          setTodosLoading(false)
        }
      }
    }

    void load()

    return () => {
      ignore = true
      controller.abort()
    }
  }, [reloadToken])

  useEffect(() => {
    const controller = new AbortController()
    let ignore = false

    async function load() {
      try {
        const data = await fetchHealth(controller.signal)
        if (!ignore) {
          setHealthStatus(
            data.status === 'ok' && data.db === 'connected' ? 'connected' : 'db-unavailable',
          )
        }
      } catch (err) {
        if (!ignore) {
          setHealthStatus(err instanceof ApiError && err.status === 503 ? 'db-unavailable' : 'unreachable')
        }
      }
    }

    void load()

    return () => {
      ignore = true
      controller.abort()
    }
  }, [])

  function handleRetry() {
    setTodosLoading(true)
    setLoadError(null)
    setReloadToken((n) => n + 1)
  }

  async function handleAdd(title: string): Promise<boolean> {
    setMutationError(null)
    setAdding(true)
    try {
      const created = await createTodo(title)
      setTodos((prev) => [created, ...prev])
      return true
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to add todo')
      return false
    } finally {
      setAdding(false)
    }
  }

  async function handleToggle(id: number, completed: boolean) {
    setMutationError(null)
    setPendingIds((prev) => new Set(prev).add(id))
    try {
      const updated = await updateTodo(id, completed)
      setTodos((prev) => prev.map((t) => (t.id === id ? updated : t)))
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to update todo')
    } finally {
      setPendingIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
    }
  }

  async function handleDelete(id: number) {
    setMutationError(null)
    setPendingIds((prev) => new Set(prev).add(id))
    try {
      await deleteTodo(id)
      setTodos((prev) => prev.filter((t) => t.id !== id))
    } catch (err) {
      setMutationError(err instanceof Error ? err.message : 'Failed to delete todo')
    } finally {
      setPendingIds((prev) => {
        const next = new Set(prev)
        next.delete(id)
        return next
      })
    }
  }

  const doneCount = todos.filter((t) => t.completed).length

  return (
    <div className="min-h-screen bg-slate-50">
      <div className="mx-auto max-w-xl px-4 py-10 sm:py-16">
        <header className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-indigo-600 text-white">
            <CheckMarkIcon />
          </div>
          <div>
            <h1 className="text-3xl font-semibold tracking-tight text-slate-900">Todos</h1>
            <p className="text-sm text-slate-500">Shared todo list</p>
          </div>
        </header>

        <div className="mt-6 space-y-5 rounded-2xl border border-slate-200 bg-white p-5 shadow-sm sm:p-6">
          <AddTodoForm pending={adding} onAdd={handleAdd} />

          {mutationError ? (
            <div
              role="alert"
              className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700"
            >
              {mutationError}
            </div>
          ) : null}

          {todosLoading ? (
            <div role="status" className="py-3">
              <span className="sr-only">Loading todos…</span>
              <div aria-hidden="true" className="space-y-3">
                <div className="h-4 w-full animate-pulse rounded bg-slate-100" />
                <div className="h-4 w-2/3 animate-pulse rounded bg-slate-100" />
              </div>
            </div>
          ) : loadError ? (
            <div
              role="alert"
              className="rounded-xl border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700"
            >
              <p>{loadError}</p>
              <button
                type="button"
                onClick={handleRetry}
                className="mt-2 rounded-lg border border-red-300 bg-white px-3 py-1 text-sm font-medium text-red-700 hover:bg-red-100 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-red-500"
              >
                Retry
              </button>
            </div>
          ) : todos.length === 0 ? (
            <div className="py-10 text-center">
              <CheckCircleIcon />
              <p className="mt-3 font-medium text-slate-900">No todos yet</p>
              <p className="text-sm text-slate-500">Add your first task above.</p>
            </div>
          ) : (
            <>
              <ul className="divide-y divide-slate-100">
                {todos.map((todo) => (
                  <TodoItem
                    key={todo.id}
                    todo={todo}
                    pending={pendingIds.has(todo.id)}
                    onToggle={handleToggle}
                    onDelete={handleDelete}
                  />
                ))}
              </ul>
              <p className="pt-1 text-sm text-slate-500">
                {doneCount} of {todos.length} done
              </p>
            </>
          )}
        </div>

        <StatusFooter status={healthStatus} />
      </div>
    </div>
  )
}
