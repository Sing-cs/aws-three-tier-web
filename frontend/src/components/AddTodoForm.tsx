import { useRef, useState, type FormEvent } from 'react'

type AddTodoFormProps = {
  pending: boolean
  onAdd: (title: string) => Promise<boolean>
}

export default function AddTodoForm({ pending, onAdd }: AddTodoFormProps) {
  const [title, setTitle] = useState('')
  const inputRef = useRef<HTMLInputElement>(null)

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const trimmed = title.trim()
    if (!trimmed || pending) return
    const ok = await onAdd(trimmed)
    if (ok) {
      setTitle('')
      inputRef.current?.focus()
    }
  }

  const canSubmit = title.trim().length > 0 && !pending

  return (
    <form onSubmit={handleSubmit} className="flex items-center gap-3">
      <label htmlFor="new-todo" className="sr-only">
        New todo
      </label>
      <input
        id="new-todo"
        ref={inputRef}
        type="text"
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        placeholder="What needs to be done?"
        maxLength={255}
        className="h-11 flex-1 rounded-xl border border-slate-300 bg-white px-3 text-base text-slate-900 placeholder:text-slate-400 focus:outline-none focus-visible:ring-2 focus-visible:ring-indigo-500"
      />
      <button
        type="submit"
        disabled={!canSubmit}
        className="h-11 rounded-xl bg-indigo-600 px-5 font-medium text-white hover:bg-indigo-700 disabled:cursor-not-allowed disabled:opacity-50"
      >
        Add
      </button>
    </form>
  )
}
