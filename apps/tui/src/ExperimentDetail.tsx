import { useState } from "react"
import { useKeyboard } from "@opentui/react"
import type { Api, ExperimentDetail as Detail } from "./api.ts"
import { oneLine, pad } from "./text.ts"
import { C, type ScreenProps, usePoll } from "./ui.tsx"

/** `90` -> `1m30s`, `45` -> `45s`, `3700` -> `1h01m`; null/undefined -> `-`. */
export function etaText(seconds: number | null | undefined): string {
  if (seconds == null) return "-"
  const s = Math.max(0, Math.round(seconds))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, "0")}s`
  return `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, "0")}m`
}

export const usd = (v: number | null | undefined): string => (v == null ? "-" : `$${v.toFixed(2)}`)

export function ExperimentDetail({ api, experimentId, onError, clearError, pollMs, retry, active, onBack }: ScreenProps & { api: Api; experimentId: string; active: boolean; onBack: () => void }) {
  const [exp, setExp] = useState<Detail | null>(null)
  const [confirming, setConfirming] = useState(false)
  const [notice, setNotice] = useState("")
  const terminal = exp ? ["finished", "stopped"].includes(exp.status) : false

  usePoll(async (alive) => {
    if (terminal) return
    try {
      const e = await api.experiment(experimentId)
      if (alive()) { setExp(e); clearError() }
    } catch (e) { if (alive()) onError(e) }
  }, pollMs, [experimentId, terminal, retry])

  async function doStop() {
    setConfirming(false)
    try {
      const r = await api.stopExperiment(experimentId)
      clearError()
      setNotice(r.status === "stopped" ? "Experiment stopped." : `Stop requested (status ${r.status}).`)
      api.experiment(experimentId).then(setExp).catch(() => {})
    } catch (e) { onError(e) }
  }

  useKeyboard((key) => {
    if (!active) return
    if (confirming) {
      if (key.name === "y") void doStop()
      else if (key.name === "n" || key.name === "escape") setConfirming(false)
    } else if (key.name === "s" && !terminal) setConfirming(true)
    else if (key.name === "escape" || key.name === "b") onBack()
  })

  if (!exp) return <text fg={C.dim}>Loading experiment…</text>
  const arms = Object.entries(exp.progress.by_arm)
  return (
    <box flexDirection="column" flexGrow={1}>
      <text>
        <span fg={C.accent}>{`experiment ${oneLine(experimentId, 24)} `}</span>
        <span fg={C.accent}>{oneLine(exp.status, 10)}</span>
        {exp.stop_reason ? `  stopped: ${oneLine(exp.stop_reason, 60)}` : ""}
      </text>
      <text fg={C.dim}>{oneLine(exp.question, 160)}</text>
      <text>
        {`progress ${exp.progress.done}/${exp.progress.total}  spend ${usd(exp.spend.spent_usd)} / ${usd(exp.spend.ceiling_usd ?? exp.ceiling_usd)}` +
          `${exp.spend.reserved_usd ? ` (+${usd(exp.spend.reserved_usd)} reserved)` : ""}  eta ${etaText(exp.eta_seconds)}`}
      </text>
      {notice ? <text fg={C.ok}>{oneLine(notice, 200)}</text> : null}
      {confirming ? <text fg={C.warn}>Stop this experiment? y = yes, n = no</text> : null}
      <text fg={C.dim}>{`${pad("ARM", 24)}${pad("DONE", 6)}${pad("IN FLIGHT", 11)}${pad("QUEUED", 8)}${pad("LOST", 6)}ABANDONED`}</text>
      {arms.length === 0 ? <text fg={C.dim}>No arms recorded.</text> : arms.map(([arm, p]) => (
        <text key={arm}>{`${pad(oneLine(arm, 23), 24)}${pad(String(p.done), 6)}${pad(String(p.in_flight), 11)}${pad(String(p.queued), 8)}${pad(String(p.lost), 6)}${p.abandoned}`}</text>
      ))}
    </box>
  )
}
