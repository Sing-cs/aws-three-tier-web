import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import App from './App'
import type { Todo } from './api'

type ResponseSpec = {
  status: number
  body?: unknown
  text?: () => Promise<string>
}

function toResponse(spec: ResponseSpec): Response {
  const text =
    spec.text ??
    (async () => {
      if (spec.body === undefined) return ''
      if (typeof spec.body === 'string') return spec.body
      return JSON.stringify(spec.body)
    })
  return { ok: spec.status >= 200 && spec.status < 300, status: spec.status, text } as unknown as Response
}

function installFetch(handler: (url: string, init: RequestInit | undefined) => ResponseSpec) {
  const fn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url =
      typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    return toResponse(handler(url, init))
  })
  vi.stubGlobal('fetch', fn)
  return fn
}

function todo(overrides: Partial<Todo> = {}): Todo {
  return {
    id: 1,
    title: 'Buy milk',
    completed: false,
    created_at: '2026-01-01T00:00:00Z',
    updated_at: '2026-01-01T00:00:00Z',
    ...overrides,
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  const promise = new Promise<T>((res) => {
    resolve = res
  })
  return { promise, resolve }
}

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('App', () => {
  it('shows a loading state then the list of todos', async () => {
    installFetch((url) => {
      if (url === '/api/todos') {
        return {
          status: 200,
          body: [todo({ id: 1, title: 'Buy milk' }), todo({ id: 2, title: 'Walk dog', completed: true })],
        }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(screen.getByRole('status')).toBeInTheDocument()

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()
    expect(screen.getByText('Walk dog')).toBeInTheDocument()
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByText('1 of 2 done')).toBeInTheDocument()
  })

  it('shows the empty state when there are no todos', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [] }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(await screen.findByText('No todos yet')).toBeInTheDocument()
    expect(screen.getByText('Add your first task above.')).toBeInTheDocument()
  })

  it('adds a todo via POST, prepends it, clears the input and refocuses', async () => {
    const fetchMock = installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') {
        return { status: 200, body: [todo({ id: 1, title: 'Existing' })] }
      }
      if (url === '/api/todos' && init?.method === 'POST') {
        const body = JSON.parse(String(init.body)) as { title: string }
        return { status: 201, body: todo({ id: 2, title: body.title }) }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('Existing')).toBeInTheDocument()

    const input = screen.getByLabelText('New todo')
    await user.type(input, 'Buy milk')
    await user.click(screen.getByRole('button', { name: 'Add' }))

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()
    const items = screen.getAllByRole('listitem')
    expect(items).toHaveLength(2)
    expect(within(items[0]).getByText('Buy milk')).toBeInTheDocument()
    expect(input).toHaveValue('')
    expect(input).toHaveFocus()

    const postCall = fetchMock.mock.calls.find(([, init]) => init?.method === 'POST')
    expect(postCall).toBeTruthy()
    expect(JSON.parse(String(postCall?.[1]?.body))).toEqual({ title: 'Buy milk' })
  })

  it('keeps Add disabled for whitespace-only input', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [] }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)
    const user = userEvent.setup()

    const addButton = screen.getByRole('button', { name: 'Add' })
    expect(addButton).toBeDisabled()

    await user.type(screen.getByLabelText('New todo'), '   ')
    expect(addButton).toBeDisabled()
  })

  it('toggles a todo via PATCH and applies the returned state', async () => {
    const fetchMock = installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') {
        return { status: 200, body: [todo({ id: 1, title: 'Buy milk', completed: false })] }
      }
      if (url === '/api/todos/1' && init?.method === 'PATCH') {
        return { status: 200, body: todo({ id: 1, title: 'Buy milk', completed: true }) }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()

    const checkbox = screen.getByRole('checkbox', { name: 'Buy milk' })
    await user.click(checkbox)

    await waitFor(() => expect(checkbox).toBeChecked())
    expect(screen.getByText('1 of 1 done')).toBeInTheDocument()

    const patchCall = fetchMock.mock.calls.find(([, init]) => init?.method === 'PATCH')
    expect(patchCall).toBeTruthy()
    expect(JSON.parse(String(patchCall?.[1]?.body))).toEqual({ completed: true })
  })

  it('deletes a todo via DELETE with no body and removes the row (204 not parsed)', async () => {
    const deleteText = vi.fn(async () => {
      throw new Error('204 body must not be parsed')
    })
    const fetchMock = installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') {
        return { status: 200, body: [todo({ id: 1, title: 'Buy milk' })] }
      }
      if (url === '/api/todos/1' && init?.method === 'DELETE') {
        return { status: 204, text: deleteText }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Delete "Buy milk"' }))

    await waitFor(() => expect(screen.queryByText('Buy milk')).not.toBeInTheDocument())
    expect(deleteText).not.toHaveBeenCalled()

    const deleteCall = fetchMock.mock.calls.find(([, init]) => init?.method === 'DELETE')
    expect(deleteCall).toBeTruthy()
    expect(deleteCall?.[1]?.body).toBeUndefined()
  })

  it('shows an error with Retry on load failure and refetches', async () => {
    let todosCalls = 0
    installFetch((url) => {
      if (url === '/api/todos') {
        todosCalls += 1
        if (todosCalls === 1) return { status: 503, body: { detail: 'Service unavailable' } }
        return { status: 200, body: [todo({ id: 1, title: 'Recovered' })] }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)
    const user = userEvent.setup()

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Service unavailable')

    await user.click(screen.getByRole('button', { name: 'Retry' }))

    expect(await screen.findByText('Recovered')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('keeps input text and shows a mutation error on failed add', async () => {
    installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') return { status: 200, body: [] }
      if (url === '/api/todos' && init?.method === 'POST') {
        return {
          status: 422,
          body: {
            detail: [
              { loc: ['body', 'title'], msg: 'String should have at least 1 character', type: 'string_too_short' },
            ],
          },
        }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('No todos yet')).toBeInTheDocument()

    const input = screen.getByLabelText('New todo')
    await user.type(input, 'Buy milk')
    await user.click(screen.getByRole('button', { name: 'Add' }))

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('String should have at least 1 character')
    expect(input).toHaveValue('Buy milk')
  })

  it('leaves the checkbox unchanged on a failed toggle', async () => {
    installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') {
        return { status: 200, body: [todo({ id: 1, title: 'Buy milk', completed: false })] }
      }
      if (url === '/api/todos/1' && init?.method === 'PATCH') {
        return { status: 500, body: { detail: 'Server error' } }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()

    const checkbox = screen.getByRole('checkbox', { name: 'Buy milk' })
    await user.click(checkbox)

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Server error')
    expect(checkbox).not.toBeChecked()
  })

  it('shows the connected footer state', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [] }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(screen.getByText('Checking status…')).toBeInTheDocument()
    expect(await screen.findByText('API connected · DB connected')).toBeInTheDocument()
  })

  it('shows the DB unavailable footer state on 503', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [] }
      if (url === '/api/health') return { status: 503, body: { status: 'unavailable' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(await screen.findByText('API connected · DB unavailable')).toBeInTheDocument()
  })

  it('shows the API unreachable footer state on network failure', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [] }
      if (url === '/api/health') throw new TypeError('Network error')
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(await screen.findByText('API unreachable')).toBeInTheDocument()
  })

  it('still loads todos when the health check fails', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 200, body: [todo({ id: 1, title: 'Buy milk' })] }
      if (url === '/api/health') return { status: 500, body: { detail: 'boom' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()
    expect(await screen.findByText('API unreachable')).toBeInTheDocument()
  })

  it('handles a non-JSON error body (502 HTML) without crashing', async () => {
    installFetch((url) => {
      if (url === '/api/todos') return { status: 502, body: '<html>Bad Gateway</html>' }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url}`)
    })

    render(<App />)

    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Request failed (502)')
  })

  it('keeps each row pending independently during concurrent mutations', async () => {
    const patchA = deferred<string>()

    installFetch((url, init) => {
      if (url === '/api/todos' && (init?.method ?? 'GET') === 'GET') {
        return {
          status: 200,
          body: [
            todo({ id: 1, title: 'Buy milk', completed: false }),
            todo({ id: 2, title: 'Walk dog', completed: false }),
          ],
        }
      }
      if (url === '/api/todos/1' && init?.method === 'PATCH') {
        return { status: 200, text: () => patchA.promise }
      }
      if (url === '/api/todos/2' && init?.method === 'PATCH') {
        return { status: 200, body: todo({ id: 2, title: 'Walk dog', completed: true }) }
      }
      if (url === '/api/health') return { status: 200, body: { status: 'ok', db: 'connected' } }
      throw new Error(`Unexpected request: ${url} ${init?.method ?? 'GET'}`)
    })

    render(<App />)
    const user = userEvent.setup()

    expect(await screen.findByText('Buy milk')).toBeInTheDocument()

    const checkboxA = screen.getByRole('checkbox', { name: 'Buy milk' })
    const checkboxB = screen.getByRole('checkbox', { name: 'Walk dog' })
    const deleteA = screen.getByRole('button', { name: 'Delete "Buy milk"' })
    const deleteB = screen.getByRole('button', { name: 'Delete "Walk dog"' })

    // Toggle A first: its PATCH hangs on the deferred promise.
    await user.click(checkboxA)
    // Toggle B while A is still in flight: B's PATCH resolves immediately.
    await user.click(checkboxB)

    // B applies its returned state and is re-enabled.
    await waitFor(() => expect(checkboxB).toBeChecked())
    expect(checkboxB).toBeEnabled()
    expect(deleteB).toBeEnabled()

    // A stays disabled until its own request resolves.
    expect(checkboxA).toBeDisabled()
    expect(deleteA).toBeDisabled()
    expect(checkboxA).not.toBeChecked()

    patchA.resolve(JSON.stringify(todo({ id: 1, title: 'Buy milk', completed: true })))

    await waitFor(() => expect(checkboxA).toBeChecked())
    expect(checkboxA).toBeEnabled()
    expect(deleteA).toBeEnabled()
  })
})
