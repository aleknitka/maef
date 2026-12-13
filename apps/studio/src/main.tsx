import React, { useEffect, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Accordion, AccordionContent, AccordionItem, AccordionTrigger } from '@/components/ui/accordion';
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ScrollArea } from '@/components/ui/scroll-area';
import { Skeleton } from '@/components/ui/skeleton';
import { Toaster } from '@/components/ui/sonner';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs';
import { Textarea } from '@/components/ui/textarea';
import { toast } from 'sonner';
import './index.css';
import './style.css';

type Budget = { max_tokens: number; max_duration_seconds: number; max_turns: number };
type Agent = { id: string; version: string; display_name: string; description: string; capabilities: string[]; skills: string[]; mcp_servers: string[]; runtime: { model_profile: string; sandbox_profile: string }; budget: Budget; outputs: string[] };
type AgentFile = { path: string; content: string };

function SectionLabel({ children }: { children: React.ReactNode }) {
  return <div className="mb-2 mt-5 text-[11px] font-bold uppercase tracking-[0.15em] text-muted-foreground first:mt-0">{children}</div>;
}

function AgentRegistry({ agents, selected, onSelect }: { agents: Agent[]; selected: string; onSelect: (id: string) => void }) {
  if (!agents.length) return <p className="px-2 text-xs text-muted-foreground">No agents yet.</p>;
  return agents.map(a => (
    <button
      key={a.id}
      aria-current={selected === a.id ? 'true' : undefined}
      className={'mb-1.5 w-full rounded-md border px-3 py-2.5 text-left text-sm transition-colors ' + (selected === a.id ? 'border-border bg-sidebar-accent text-sidebar-accent-foreground' : 'border-transparent text-sidebar-foreground/80 hover:bg-sidebar-accent/60')}
      onClick={() => onSelect(a.id)}
    >
      <span className="block font-medium">{a.display_name}</span>
      <small className="mt-1 block text-xs text-muted-foreground">{a.id}</small>
    </button>
  ));
}

function App() {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [selected, setSelected] = useState<string>('');
  const [files, setFiles] = useState<AgentFile[]>([]);
  const [instruction, setInstruction] = useState('Create a 12-second introduction animation using an existing project logo.');
  const [preview, setPreview] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string>('');
  const [reload, setReload] = useState(0);
  const [loadingAgents, setLoadingAgents] = useState(true);
  const [loadingFiles, setLoadingFiles] = useState(false);

  useEffect(() => {
    let live = true;
    setLoadingAgents(true);
    fetch('/api/v1/agents')
      .then(r => { if (!r.ok) throw new Error(`API returned ${r.status}`); return r.json(); })
      .then((data: Agent[]) => {
        if (!live) return;
        setAgents(data);
        setError('');
        setSelected(prev => (data.some(a => a.id === prev) ? prev : data[0]?.id ?? ''));
      })
      .catch(e => live && setError(String(e)))
      .finally(() => live && setLoadingAgents(false));
    return () => { live = false; };
  }, [reload]);
  useEffect(() => {
    if (!selected) { setFiles([]); return; }
    let live = true;
    setLoadingFiles(true);
    fetch(`/api/v1/agents/${selected}/files`)
      .then(r => { if (!r.ok) throw new Error(`API returned ${r.status}`); return r.json(); })
      .then((data: AgentFile[]) => { if (!live) return; setFiles(data); setError(''); })
      .catch(e => live && setError(String(e)))
      .finally(() => live && setLoadingFiles(false));
    return () => { live = false; };
  }, [selected, reload]);
  useEffect(() => { setFiles([]); }, [selected]);
  const agent = agents.find(a => a.id === selected);
  async function createPreview() {
    if (!agent || busy) return;
    setError(''); setPreview(null); setBusy(true);
    try {
      const response = await fetch('/api/v1/runs/preview', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ agent_id: agent.id, instruction }) });
      const result = await response.json();
      if (!response.ok) throw new Error(typeof result?.detail === 'string' ? result.detail : JSON.stringify(result));
      setPreview(result);
      toast.success('Preview generated');
    } catch (e) { setError(String(e)); toast.error('Preview failed'); }
    finally { setBusy(false); }
  }
  const profileRows: [string, string][] = agent ? [
    ['Model', agent.runtime.model_profile],
    ['Sandbox', agent.runtime.sandbox_profile],
    ['Maximum tokens', agent.budget.max_tokens.toLocaleString()],
    ['Time limit', `${agent.budget.max_duration_seconds}s`],
    ['Maximum turns', String(agent.budget.max_turns)],
  ] : [];

  return (
    <div className="flex h-screen overflow-hidden bg-background text-foreground max-sm:flex-col">
      <aside className="flex w-[270px] shrink-0 flex-col border-r border-sidebar-border bg-sidebar px-4 py-6 max-sm:w-full max-sm:border-b max-sm:border-r-0 max-sm:py-4">
        <div className="text-2xl font-extrabold tracking-wide">MAEF <span className="text-[13px] font-medium tracking-[0.2em] text-muted-foreground">STUDIO</span></div>
        <div className="mt-2 text-[9px] uppercase tracking-[0.15em] text-muted-foreground">Modular Agent Execution Framework</div>
        <div className="mb-4 mt-12 px-2 text-[11px] font-bold uppercase tracking-[0.15em] text-muted-foreground max-sm:mt-6">Agent Registry</div>
        {loadingAgents && agents.length === 0 ? (
          <div className="space-y-2 px-1">{[0, 1, 2].map(i => <Skeleton key={i} className="h-[52px] w-full rounded-md" />)}</div>
        ) : (
          <AgentRegistry agents={agents} selected={selected} onSelect={id => { setSelected(id); setPreview(null); setError(''); }} />
        )}
        <div className="mt-auto px-2 pt-5 text-xs text-muted-foreground">Bootstrap v0.1 · Local mode</div>
      </aside>

      <ScrollArea className="h-full flex-1">
        <main className="mx-auto w-full max-w-[1250px] px-12 py-10 max-sm:px-5">
          <header className="mb-8 flex items-start justify-between gap-6 max-sm:block">
            <div>
              <div className="eyebrow">CONTROL PLANE / AGENTS</div>
              <h1>Agent workspace</h1>
              <p>Review Git-managed agent definitions, their tools and execution constraints.</p>
            </div>
            <div className="status max-sm:mt-4 max-sm:inline-block">● EXECUTION DISABLED</div>
          </header>

          {error && (
            <Alert variant="destructive" className="mb-5">
              <AlertTitle>Request failed</AlertTitle>
              <AlertDescription className="flex items-center justify-between gap-4">
                <span>{error}</span>
                <Button variant="outline" size="sm" onClick={() => setReload(n => n + 1)}>Retry</Button>
              </AlertDescription>
            </Alert>
          )}

          {agent ? (
            <>
              <section className="mb-5 flex items-start justify-between gap-6 rounded-lg border bg-card p-6 max-sm:block">
                <div>
                  <div className="eyebrow">SPECIALIST / v{agent.version}</div>
                  <h2 className="mt-2 text-2xl font-semibold">{agent.display_name}</h2>
                  <p className="muted mt-1 max-w-[650px]">{agent.description}</p>
                  <div className="mt-4 flex flex-wrap gap-2">{agent.capabilities.map(c => <Badge key={c} variant="secondary">{c}</Badge>)}</div>
                </div>
                <div className="id whitespace-nowrap">{agent.id}</div>
              </section>

              <div className="mb-5 grid gap-5 md:grid-cols-2">
                <Card>
                  <CardHeader><CardTitle>Execution profile</CardTitle></CardHeader>
                  <CardContent className="space-y-3 text-sm">
                    {profileRows.map(([label, value]) => (
                      <div key={label} className="flex items-center justify-between gap-4 border-b pb-2 last:border-0 last:pb-0">
                        <span className="text-muted-foreground">{label}</span>
                        <strong className="text-right font-semibold">{value}</strong>
                      </div>
                    ))}
                  </CardContent>
                </Card>
                <Card>
                  <CardHeader><CardTitle>Allocated capabilities</CardTitle></CardHeader>
                  <CardContent>
                    <SectionLabel>Skills</SectionLabel>
                    <div className="flex flex-wrap gap-1.5">{agent.skills.length ? agent.skills.map(s => <Badge key={s} variant="outline">{s}</Badge>) : <p className="muted text-sm">No skills attached</p>}</div>
                    <SectionLabel>MCP servers</SectionLabel>
                    <div className="flex flex-wrap gap-1.5">{agent.mcp_servers.length ? agent.mcp_servers.map(s => <Badge key={s} variant="outline">{s}</Badge>) : <p className="muted text-sm">No MCP servers attached</p>}</div>
                    <SectionLabel>Expected outputs</SectionLabel>
                    <div className="flex flex-wrap gap-1.5">{agent.outputs.map(s => <Badge key={s} variant="secondary">{s}</Badge>)}</div>
                  </CardContent>
                </Card>
              </div>

              <Card className="mb-5">
                <CardHeader><CardTitle>Source files <span className="text-xs font-normal text-muted-foreground">read-only</span></CardTitle></CardHeader>
                <CardContent>
                  {loadingFiles && files.length === 0 ? (
                    <div className="space-y-2">{[0, 1, 2].map(i => <Skeleton key={i} className="h-9 w-full" />)}</div>
                  ) : files.length ? (
                    <Accordion type="multiple">
                      {files.map(f => (
                        <AccordionItem key={f.path} value={f.path}>
                          <AccordionTrigger className="font-mono text-xs">{f.path}</AccordionTrigger>
                          <AccordionContent><pre className="max-h-96 overflow-auto">{f.content}</pre></AccordionContent>
                        </AccordionItem>
                      ))}
                    </Accordion>
                  ) : <p className="muted text-sm">No source files.</p>}
                </CardContent>
              </Card>

              <Card>
                <CardHeader><CardTitle>Task preview <span className="text-xs font-normal text-muted-foreground">no execution</span></CardTitle></CardHeader>
                <CardContent className="space-y-4">
                  <p className="muted text-sm">Validate delegation parameters against agent defaults. This does not call a model or launch a sandbox.</p>
                  <div className="space-y-1.5">
                    <label htmlFor="instruction" className="text-sm font-medium">Instruction</label>
                    <Textarea id="instruction" value={instruction} onChange={e => setInstruction(e.target.value)} placeholder="Describe the task to run..." />
                  </div>
                  <Button disabled={!instruction.trim() || busy} onClick={createPreview}>
                    {busy ? 'Generating...' : 'Generate execution preview'}
                  </Button>
                  {preview !== null && (
                    <div aria-live="polite">
                    <Tabs defaultValue="pretty">
                      <TabsList>
                        <TabsTrigger value="pretty">Pretty</TabsTrigger>
                        <TabsTrigger value="raw">Raw</TabsTrigger>
                      </TabsList>
                      <TabsContent value="pretty"><pre>{JSON.stringify(preview, null, 2)}</pre></TabsContent>
                      <TabsContent value="raw"><pre>{JSON.stringify(preview)}</pre></TabsContent>
                    </Tabs>
                    </div>
                  )}
                </CardContent>
              </Card>
            </>
          ) : loadingAgents ? (
            <Card>
              <CardContent className="space-y-3 py-8">
                <Skeleton className="h-6 w-1/3" />
                <Skeleton className="h-4 w-2/3" />
                <Skeleton className="h-4 w-1/2" />
              </CardContent>
            </Card>
          ) : (
            <Card>
              <CardContent className="py-12 text-center text-sm text-muted-foreground">
                No agents found. Check the API connection.
              </CardContent>
            </Card>
          )}
        </main>
      </ScrollArea>
      <Toaster />
    </div>
  );
}

createRoot(document.getElementById('root')!).render(<React.StrictMode><App /></React.StrictMode>);
