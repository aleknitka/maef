import { useMemo, useState } from "react"
import type { Api, ExperimentListItem } from "./api.ts"
import { oneLine, pad } from "./text.ts"
import { C, type ScreenProps, usePoll } from "./ui.tsx"

/** Slots whose latest attempt has an agent ending (the detail's `progress.done` counts the same). */
export const finished = (counts: Record<string, number>): number =>
  (counts.succeeded ?? 0) + (counts.failed ?? 0) + (counts.cancelled ?? 0) + (counts.infrastructure_loss ?? 0)
export const size = (counts: Record<string, number>): number => Object.values(counts).reduce((a, b) => a + b, 0)

const row = (e: ExperimentListItem) =>
  `${pad(oneLine(e.id.slice(0, 8)), 9)}${pad(oneLine(e.status, 10), 11)}` +
  `${pad(`${finished(e.counts)}/${e.run_count || size(e.counts)}`, 8)}${pad(e.ceiling_usd == null ? "-" : `$${e.ceiling_usd}`, 9)}` +
  oneLine(e.question, 48)

export function Experiments({ api, onOpen, onError, clearError, pollMs, retry, active }: ScreenProps & { api: Api; onOpen: (id: string) => void; active: boolean }) {
  const [experiments, setExperiments] = useState<ExperimentListItem[] | null>(null)
  const [sig, setSig] = useState("")
  usePoll(async (alive) => {
    try {
      const list = await api.experiments()
      if (!alive()) return
      const next = JSON.stringify(list)
      setSig((prev) => { if (prev !== next) setExperiments(list); return next })
      clearError()
    } catch (e) { if (alive()) onError(e) }
  }, pollMs, [retry])

  const options = useMemo(() => (experiments ?? []).map((e) => ({ name: row(e), description: "", value: e.id })), [experiments])
  if (!experiments) return <text fg={C.dim}>Loading experiments…</text>
  return (
    <box flexDirection="column" flexGrow={1}>
      <text fg={C.dim}>{`${pad("ID", 9)}${pad("STATUS", 11)}${pad("DONE", 8)}${pad("CEILING", 9)}QUESTION`}</text>
      {experiments.length === 0 ? <text fg={C.dim}>No experiments yet.</text> : (
        <select
          flexGrow={1}
          options={options}
          focused={active}
          showDescription={false}
          onSelect={(i) => { const e = experiments[i]; if (e) onOpen(e.id) }}
        />
      )}
    </box>
  )
}
