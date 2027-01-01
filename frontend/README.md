# Todos — Frontend

The React single-page app for the Todos three-tier AWS demo. It talks to the FastAPI backend through relative `/api/*` URLs, so it runs same-origin both in local development (via the Vite proxy) and in production (behind the web-tier nginx).

## Stack

- **React 19** + **Vite 8** + **TypeScript ~6**
- **Tailwind CSS v4** via `@tailwindcss/vite` — CSS-first `@theme` tokens in `src/index.css`, no `tailwind.config.js`
- **Vitest 5** + jsdom + Testing Library (`@testing-library/react`, `jest-dom`, `user-event`)
- Plain `fetch` through a small `src/api.ts` helper (no router, state library, or icon library; inline SVG only)
- ESLint (flat config) with `typescript-eslint`, `eslint-plugin-react-hooks`, `eslint-plugin-react-refresh`

## Scripts

Run from `frontend/`:

| Script | Command | What it does |
|---|---|---|
| `npm run dev` | `vite` | Start the dev server at <http://localhost:5173> with `/api` proxied to `http://127.0.0.1:8000` |
| `npm run build` | `tsc -b && vite build` | Type-check and build the production bundle to `dist/` |
| `npm run lint` | `eslint .` | Lint the project |
| `npm run preview` | `vite preview` | Serve the production build locally |
| `npm test` | `vitest run` | Run the test suite once |
| `npm run test:watch` | `vitest` | Run tests in watch mode |

Full local setup (including starting the backend on port 8000) is in the [root README](../README.md).

## Development proxy

`vite.config.ts` proxies requests starting with `/api` to the backend:

```ts
server: {
  port: 5173,
  proxy: {
    "/api": { target: "http://127.0.0.1:8000", changeOrigin: true },
  },
}
```

Start the backend with `uvicorn backend.app:app --reload --port 8000` in a separate terminal (with `DATABASE_URL` set and `python -m backend.init_db` run once). The UI calls `/api/todos` and `/api/health`; the dev server forwards them to FastAPI.

## Structure

```text
frontend/
├── index.html                  # Page shell (title "Todos", meta description)
├── public/favicon.svg          # Checkmark favicon
├── vite.config.ts              # React + Tailwind plugins, dev proxy, Vitest config
├── eslint.config.js
├── tsconfig.json / tsconfig.app.json / tsconfig.node.json
└── src/
    ├── main.tsx                # React root (StrictMode)
    ├── index.css               # Tailwind v4 import + @theme design tokens
    ├── App.tsx                 # Page layout and all app state (todos, loading/errors, health)
    ├── api.ts                  # Todo/Health types, ApiError, apiFetch, endpoint helpers
    ├── components/
    │   ├── AddTodoForm.tsx     # Controlled title input + Add button
    │   ├── TodoItem.tsx        # Row with controlled checkbox and delete button
    │   └── StatusFooter.tsx    # API/DB status indicator (text + colored dot)
    ├── test/setup.ts           # Loads @testing-library/jest-dom/vitest
    └── App.test.tsx            # Vitest + Testing Library tests (fetch mocked)
```

Key behaviors:

- **Pessimistic updates, no optimistic UI.** `POST` returns the new todo (prepended), `PATCH` returns the updated todo (replaced by id), `DELETE` returns `204` and the row is removed. The checkbox reflects server state and never flips on a failed `PATCH`; the input clears only on a successful add.
- **Independent states.** Todos and health load independently on mount; a health failure never blocks the list. Load errors (with a Retry button) and mutation errors (separate banner, cleared on the next action) are separate.
- **API errors** become an `ApiError` with a status code and a safe message; 204 responses are not parsed; a 15s timeout guards requests.

## UI design system

The UI is **light-only** and follows the design system in [`DESIGN.md`](../DESIGN.md) §5 — slate background, white card, indigo-600 accent, emerald success, amber warning, red danger. Read that section before adding or changing components (spacing, colors, typography, focus rings, accessible labels, and loading/empty/error states are all specified there).

## Production build

`npm run build` outputs static files to `dist/` (gitignored). In AWS, those files are copied to `/usr/share/nginx/html` on the web-tier EC2 instances and served by nginx with SPA fallback; nginx proxies `/api/` to the internal ALB.

- **No API base URL environment variable is needed.** The app always requests relative paths like `/api/todos`, so it is same-origin with the page both locally and in production — no CORS, no build-time backend URL.
- Any route other than `/api/*` is served `index.html`, with `/assets/*` content-hashed files cached immutably and `index.html` served `no-cache`.

See the [root README](../README.md) for architecture, API reference, and deployment, and [`DESIGN.md`](../DESIGN.md) for the full design source of truth.
