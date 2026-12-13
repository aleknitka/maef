# MAEF Studio

The web interface for the MAEF control plane: browse the agent registry, read an agent's
definition files and preview a delegation. It is read-only today.

## Run

```bash
cd apps/studio
npm install
npm run dev        # http://127.0.0.1:5173, proxying /api and /health to 127.0.0.1:8000
```

Start the API first (`make api` from the repository root), or Studio shows its error state.
The proxy target is in `vite.config.ts`.

## Build and check

```bash
npm run build      # tsc -b && vite build
make studio-build  # the same, from the repository root (npm ci first)
```

There is no frontend test runner yet; the build is the check.

## Structure

```
src/main.tsx            the app: data fetching, the registry, the detail views, the preview
src/index.css           Tailwind import, the theme tokens, the base layer
src/style.css           the few content styles not covered by the primitives
src/components/ui/      shadcn primitives (checked in, owned by this repo)
src/lib/utils.ts        cn()
components.json         shadcn configuration (radix, nova preset, neutral, CSS variables)
```

## Design

- Dark by default (`<html class="dark">`).
- Every colour is a CSS variable in `src/index.css` (shadcn tokens: `--background`,
  `--card`, `--muted`, `--border`, `--sidebar`, ...). Use the Tailwind names
  (`bg-card`, `text-muted-foreground`) instead of raw values.
- The visual language is dense and quiet, after Rune/OpenCode: near-black surfaces, subtle
  borders, a small radius.

## Adding a component

```bash
cd apps/studio
npx shadcn@latest add <name>   # writes src/components/ui/<name>.tsx
```

Then import it as `@/components/ui/<name>`. The alias `@` points at `src` in both
`vite.config.ts` and `tsconfig.json`.
