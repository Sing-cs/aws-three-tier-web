import { useEffect, useState, type FormEvent } from "react";

interface HealthResponse {
  status: string;
  db: string;
  host: string;
}

interface Note {
  id: number;
  body: string;
}

export default function App() {
  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [notes, setNotes] = useState<Note[]>([]);
  const [body, setBody] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  async function loadData() {
    setError(null);
    const [healthRes, notesRes] = await Promise.all([
      fetch("/api/health"),
      fetch("/api/notes"),
    ]);

    if (!healthRes.ok) {
      throw new Error(`Health check failed (${healthRes.status})`);
    }
    if (!notesRes.ok) {
      throw new Error(`Failed to load notes (${notesRes.status})`);
    }

    const healthData: HealthResponse = await healthRes.json();
    const notesData: Note[] = await notesRes.json();
    setHealth(healthData);
    setNotes(notesData);
  }

  useEffect(() => {
    loadData().catch((err: unknown) => {
      setError(err instanceof Error ? err.message : "Failed to load data");
    });
  }, []);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    const trimmed = body.trim();
    if (!trimmed) return;

    setSubmitting(true);
    setError(null);
    try {
      const res = await fetch("/api/notes", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ body: trimmed }),
      });
      if (!res.ok) {
        throw new Error(`Save failed (${res.status})`);
      }
      setBody("");
      await loadData();
    } catch (err: unknown) {
      setError(err instanceof Error ? err.message : "Failed to save note");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <main style={{ maxWidth: 640, margin: "2rem auto", fontFamily: "system-ui" }}>
      <h1>3-Tier Demo (React)</h1>

      {health ? (
        <p>
          DB: <strong>{health.db}</strong> | Host: <code>{health.host}</code>
        </p>
      ) : (
        <p>Checking API...</p>
      )}

      {error && <p style={{ color: "#b91c1c" }}>{error}</p>}

      <form onSubmit={handleSubmit} style={{ display: "flex", gap: 8, marginBottom: 16 }}>
        <input
          type="text"
          value={body}
          onChange={(e) => setBody(e.target.value)}
          placeholder="Add a note"
          required
          style={{ flex: 1, padding: 8 }}
        />
        <button type="submit" disabled={submitting}>
          {submitting ? "Saving..." : "Save"}
        </button>
      </form>

      <ul>
        {notes.map((n) => (
          <li key={n.id}>
            #{n.id}: {n.body}
          </li>
        ))}
      </ul>
    </main>
  );
}