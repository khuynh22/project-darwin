'use client';

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import dynamic from 'next/dynamic';
import { useParams } from 'next/navigation';
import {
  Check,
  ChevronsRight,
  CircleStop,
  Download,
  Eye,
  EyeOff,
  Play,
  RotateCcw,
  ScanEye,
  Settings2,
  Share2,
  Square,
  StepForward,
} from 'lucide-react';
import Sidebar from '@/components/Sidebar';
import ThoughtLog from '@/components/ThoughtLog';
import PublicLog from '@/components/PublicLog';
import ConfigPanel from '@/components/ConfigPanel';
import TriplePanel from '@/components/three/TriplePanel';
import type { ViewMode } from '@/components/three/WorldScene';
import { toBeats } from '@/lib/clock';
import { buildFrameFromSnapshot } from '@/lib/frame';
import { VENUES_BY_ID } from '@/lib/town';
import { actionsAt } from '@/lib/worldData';
import { hasWebGL } from '@/lib/world3d';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog';
import {
  connectOracle,
  ORACLE_HTTP,
  type PausedEvent,
  type WorldSnapshot,
} from '@/lib/ws';

// Auto-play tick must be >= walk duration so movement completes before next turn.
const AUTO_PLAY_DELAY_MS = 3700;

// three.js has no business in the server bundle, and no business loading at
// all for a viewer that cannot render it.
const WorldScene = dynamic(() => import('@/components/three/WorldScene'), {
  ssr: false,
  loading: () => null,
});

export default function SessionPage() {
  const { sessionId } = useParams<{ sessionId: string }>();
  const base = `${ORACLE_HTTP}/sessions/${sessionId}`;

  const [snapshot, setSnapshot] = useState<WorldSnapshot | null>(null);
  const [pauseInfo, setPauseInfo] = useState<PausedEvent | null>(null);
  const [configOpen, setConfigOpen] = useState(false);
  const [running, setRunning] = useState(false);
  const [retryError, setRetryError] = useState(false);
  const [autoPlay, setAutoPlay] = useState(false);
  const [copied, setCopied] = useState(false);
  const autoPlayRef = useRef(false);
  const runPending = useRef(false);

  useEffect(() => {
    if (!sessionId) return;
    const close = connectOracle(
      sessionId,
      (snap) => {
        setSnapshot(snap);
        if (snap.agents.length === 0) setConfigOpen(true);
      },
      (evt) => {
        setPauseInfo(evt);
        setRetryError(false);
        autoPlayRef.current = false;
        setAutoPlay(false);
      },
    );
    return close;
  }, [sessionId]);

  const hasAgents = (snapshot?.agents?.length ?? 0) > 0;
  const [webgl, setWebgl] = useState<boolean | null>(null);
  useEffect(() => setWebgl(hasWebGL()), []);
  const frame = useMemo(() => buildFrameFromSnapshot(snapshot), [snapshot]);
  const [mode, setMode] = useState<ViewMode>('walk');
  const [locked, setLocked] = useState(false);
  const [hud, setHud] = useState(true);
  const [focusedId, setFocusedId] = useState<string | null>(null);
  const [venueId, setVenueId] = useState<string | null>(null);
  const venue = venueId ? VENUES_BY_ID[venueId] : undefined;
  const venueActions = venue ? actionsAt(venue.id, frame.bankBuyouts === true) : [];
  const focused = useMemo(
    () => frame.agents.find((a) => a.agentId === focusedId) ?? null,
    [frame, focusedId],
  );

  const step = useCallback(
    async (turns = 1, resumePaused = false) => {
      if (!snapshot?.agents.length || runPending.current) return;
      runPending.current = true;
      setRunning(true);
      try {
        if (resumePaused) {
          setRetryError(false);
          const resume = await fetch(`${base}/simulation/resume`, { method: 'POST' }).catch(() => null);
          if (!resume?.ok) {
            setRetryError(true);
            return;
          }
          setPauseInfo(null);
        }
        const res = await fetch(`${base}/run?turns=${turns}`, { method: 'POST' });
        const data = await res.json();
        if (data.finished) {
          autoPlayRef.current = false;
          setAutoPlay(false);
        }
        if (data.paused) {
          setRetryError(false);
          setPauseInfo({
            event: 'simulation_paused',
            turn: data.final_turn ?? data.turn,
            agent_id: data.agent_id,
            reason: data.reason,
            remaining_turns: data.remaining_turns,
            snapshot,
          });
          autoPlayRef.current = false;
          setAutoPlay(false);
        }
      } finally {
        runPending.current = false;
        setRunning(false);
      }
    },
    [base, snapshot],
  );

  useEffect(() => {
    autoPlayRef.current = autoPlay;
  }, [autoPlay]);

  useEffect(() => {
    if (!autoPlay || running || !hasAgents) return;
    const timer = setTimeout(() => {
      if (autoPlayRef.current) step(1);
    }, AUTO_PLAY_DELAY_MS);
    return () => clearTimeout(timer);
  }, [autoPlay, running, hasAgents, snapshot?.turn, step]);

  function toggleAutoPlay() {
    autoPlayRef.current = !autoPlay;
    setAutoPlay(!autoPlay);
  }

  // Force-stop: halt auto-play and break any in-flight multi-turn run server-side.
  async function stopRun() {
    autoPlayRef.current = false;
    setAutoPlay(false);
    try {
      await fetch(`${base}/stop`, { method: 'POST' });
    } catch {
      /* best-effort */
    }
  }

  async function shareLink() {
    try {
      await navigator.clipboard.writeText(window.location.href);
      setCopied(true);
      setTimeout(() => setCopied(false), 1600);
    } catch {
      /* clipboard unavailable */
    }
  }

  async function recoverAgent(agentId: string, action: 'retry' | 'remove') {
    const id = encodeURIComponent(agentId);
    const path = action === 'retry' ? `simulation/resume?agent_id=${id}` : `agents/${id}/remove`;
    const response = await fetch(`${base}/${path}`, { method: 'POST' }).catch(() => null);
    return response?.ok === true;
  }

  async function removeAgent(agentId: string) {
    if (await recoverAgent(agentId, 'remove')) setPauseInfo(null);
    else setRetryError(true);
  }

  async function resetSim() {
    if (!confirm('Reset this simulation? Its agents and history will be cleared.')) return;
    autoPlayRef.current = false;
    setAutoPlay(false);
    await fetch(`${base}/reset`, { method: 'POST' });
    setConfigOpen(true);
  }

  // Keyboard shortcuts: S = Step, Space = Auto, R = Reset, H = overlay
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA') return;
      if (e.key === ' ' || e.key === 'Spacebar') {
        e.preventDefault();
        if (hasAgents) toggleAutoPlay();
      } else if (e.key === 's' || e.key === 'S') {
        if (hasAgents && !running && !autoPlay) step(1);
      } else if (e.key === 'r' || e.key === 'R') {
        resetSim();
      } else if (e.key === 'h' || e.key === 'H') {
        setHud((v) => !v);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [autoPlay, running, hasAgents]);

  const turn = snapshot?.turn ?? 0;
  const selfPaced = snapshot?.clock_mode === 'self_paced';
  const aliveCount = snapshot?.agents.filter((a) => a.alive).length ?? 0;
  const totalAgents = snapshot?.agents.length ?? 0;
  const treasury = snapshot?.agents.reduce((sum, a) => sum + a.balance, 0) ?? 0;
  const vis = snapshot?.balance_visibility;

  const header = (
        <header className="flex items-center justify-between gap-6 bg-cozy-card border-[1.5px] border-cozy-card-edge rounded-[22px] px-4 py-[10px] shadow-cozy mb-3">
          <div className="flex items-center gap-3">
            <div
              className="w-[38px] h-[38px] rounded-[12px] grid place-items-center text-[20px]"
              style={{ background: '#FFC089', boxShadow: '0 2px 0 rgba(74,58,46,0.08)' }}
            >
              🌱
            </div>
            <div>
              <h1 className="font-display font-semibold text-[19px] leading-none text-cozy-ink">
                Project Darwin
              </h1>
              <div className="text-[11px] font-bold uppercase tracking-[0.06em] text-cozy-ink-soft mt-[3px]">
                A tiny town of LLM critters
              </div>
            </div>
          </div>

          <div className="flex items-center gap-[10px]">
            <StatPill label={selfPaced ? 'Event' : 'Turn'} value={String(turn).padStart(2, '0')} mono />
            {selfPaced && <StatPill label="Beat" value={toBeats(snapshot?.tick ?? 0).toFixed(2)} mono />}
            <StatPill label="Alive" value={`${aliveCount}/${totalAgents}`} />
            <StatPill label="Treasury" value={`$${treasury.toFixed(2)}`} mono />
            {vis && hasAgents && <VisPill vis={vis} />}
            {running && (
              <span className="flex items-center gap-1.5 text-[11px] font-semibold text-cozy-accent">
                <span className="inline-block w-1.5 h-1.5 rounded-full bg-cozy-accent animate-pulse" />
                thinking…
              </span>
            )}
          </div>

          <div className="flex items-center gap-[10px]">
            <Button
              variant="default"
              onClick={() => step(1)}
              disabled={running || !hasAgents || autoPlay}
            >
              <StepForward size={14} /> Step
            </Button>
            <Button
              variant="default"
              onClick={() => step(10)}
              disabled={running || !hasAgents || autoPlay}
            >
              <ChevronsRight size={14} /> +10
            </Button>
            <Button
              variant={autoPlay ? 'success' : 'primary'}
              onClick={toggleAutoPlay}
              disabled={!hasAgents}
            >
              <span className="dot" />
              {autoPlay ? (
                <>
                  <Square size={12} /> Auto · ON
                </>
              ) : (
                <>
                  <Play size={12} /> Auto
                </>
              )}
            </Button>
            {(running || autoPlay) && (
              <Button variant="danger" onClick={stopRun}>
                <CircleStop size={14} /> Stop
              </Button>
            )}
            <div className="w-px h-6 bg-cozy-card-edge mx-1" />
            <Button variant="ghost" onClick={shareLink}>
              {copied ? <Check size={14} /> : <Share2 size={14} />} {copied ? 'Copied' : 'Share'}
            </Button>
            <Button
              variant="ghost"
              onClick={() => window.open(`${base}/export/thoughts`, '_blank')}
            >
              <Download size={14} /> Export
            </Button>
            <Button variant="ghost" onClick={() => setConfigOpen(true)}>
              <Settings2 size={14} /> Config
            </Button>
            <Button variant="ghost" onClick={resetSim}>
              <RotateCcw size={14} /> Reset
            </Button>
          </div>
        </header>
  );

  return (
    <main className="fixed inset-0 z-[1] overflow-hidden bg-cozy-bg1">
      {/* Header */}

      {/* The world is the page. Everything else floats on it, and the overlay
          layer takes no pointer events except on its own controls — the click
          that grabs the mouse has to reach the canvas underneath. */}
      <div className="absolute inset-0">
        {!hasAgents ? (
          <div className="h-full grid place-items-center px-6 text-center">
            <div className="max-w-sm">
              <div className="text-3xl mb-2">🌱</div>
              <div className="font-display font-semibold text-[15px] text-cozy-ink mb-1">
                No critters yet
              </div>
              <p className="text-[13px] text-cozy-ink-soft leading-snug">
                Configure a roster to populate the town.
              </p>
            </div>
          </div>
        ) : webgl === false ? (
          <div className="h-full grid place-items-center px-6">
            <div className="max-w-md bg-cozy-card border-[1.5px] border-cozy-card-edge rounded-[18px] p-5 shadow-cozy">
              <div className="font-display font-semibold text-[15px] text-cozy-ink mb-1">
                This browser cannot render the world
              </div>
              <p className="text-[13px] text-cozy-ink-soft leading-snug">
                WebGL is unavailable or disabled, and the world is drawn with it. The
                run itself is unaffected — it is still being recorded, and the roster,
                the public feed and the private monologues are all live.
              </p>
              <p className="text-[13px] text-cozy-ink-soft leading-snug mt-2">
                Read it as data instead:{' '}
                <a
                  href={`${base}/trace/${selfPaced ? 'events' : 'turns'}?offset=0&limit=200`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-cozy-accent hover:underline"
                >
                  this run&apos;s trace
                </a>{' '}
                or{' '}
                <a
                  href={`${base}/export/thoughts`}
                  target="_blank"
                  rel="noreferrer"
                  className="text-cozy-accent hover:underline"
                >
                  the private monologues
                </a>
                .
              </p>
            </div>
          </div>
        ) : (
          webgl && (
            <WorldScene
              frame={frame}
              mode={mode}
              selectedId={focusedId}
              onSelect={(id) => setFocusedId(id || null)}
              onLockChange={setLocked}
              onVenueFocus={setVenueId}
            />
          )
        )}
      </div>

      {webgl && hasAgents && mode === 'walk' && !locked && (
        <div className="absolute inset-0 grid place-items-center pointer-events-none">
          <div className="px-4 py-2 rounded-pill bg-cozy-card/90 border-[1.5px] border-cozy-card-edge text-[12px] text-cozy-ink shadow-cozy">
            Click to look around
          </div>
        </div>
      )}

      <div className="absolute inset-0 pointer-events-none flex flex-col gap-2 p-3">
        {hud && (
          <div className="pointer-events-auto shrink-0 flex flex-col gap-2">
            {header}
            <div className="flex items-center gap-2 flex-wrap">
              {webgl && hasAgents && (
                <button
                  type="button"
                  onClick={() => setMode((m) => (m === 'walk' ? 'overview' : 'walk'))}
                  className="text-[11px] px-2.5 py-1 rounded-pill border-[1.5px] border-cozy-card-edge bg-cozy-card/90 text-cozy-ink"
                >
                  {mode === 'walk' ? '↑ overview' : '↓ walk the town'}
                </button>
              )}
              <button
                type="button"
                onClick={() => setHud(false)}
                className="text-[11px] px-2.5 py-1 rounded-pill border-[1.5px] border-cozy-card-edge bg-cozy-card/90 text-cozy-ink"
                title="Hide the overlay (H)"
              >
                hide overlay
              </button>
              <span className="text-[10px] text-cozy-ink-faint bg-cozy-card/80 rounded-pill px-2 py-1">
                {webgl && hasAgents && mode === 'walk'
                  ? 'click to look · WASD to walk · shift to run · esc to let go'
                  : 'drag to orbit · scroll to zoom'}
              </span>
              <span className="text-[10px] font-semibold text-cozy-ink-soft bg-cozy-card/80 rounded-pill px-2 py-1">
                <Kbd>S</Kbd> Step&nbsp; <Kbd>Space</Kbd> Auto&nbsp; <Kbd>R</Kbd> Reset&nbsp;{' '}
                <Kbd>H</Kbd> Overlay
              </span>
            </div>
          </div>
        )}

        {!hud && (
          <button
            type="button"
            onClick={() => setHud(true)}
            className="self-start pointer-events-auto text-[12px] px-3 py-1 rounded-pill border-[1.5px] border-cozy-card-edge bg-cozy-card/90 text-cozy-ink"
          >
            show overlay
          </button>
        )}

        <div className="flex-1 min-h-0 flex gap-2 justify-between items-start">
          {/* Only while you are standing in front of someone: a caption on what
              you are looking at, not a panel permanently covering the world. */}
          <div className="w-[340px] max-w-[45vw] self-end pointer-events-auto space-y-2">
            {/* The building you are standing at, listing exactly what the
                agents standing here are offered. Same strings, one table. */}
            {hud && webgl && mode === 'walk' && venue && !focused && (
              <div className="max-h-[46vh] overflow-y-auto rounded-cozy bg-cozy-card/95 border-[1.5px] border-cozy-card-edge shadow-cozy p-3">
                <h3 className="font-display text-[15px] text-cozy-ink">
                  {venue.icon} {venue.label}
                </h3>
                {venueActions.length === 0 ? (
                  <p className="mt-1 text-[12px] text-cozy-ink/70">
                    Open ground. Anything said here is heard across the town.
                  </p>
                ) : (
                  <ul className="mt-2 space-y-1.5">
                    {venueActions.map(({ id, summary }) => (
                      <li key={id} className="text-[12px] leading-snug text-cozy-ink/80">
                        <span className="font-mono text-cozy-ink">{id}</span>{' '}
                        {summary}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {hud && webgl && mode === 'walk' && focused && (
              <div className="max-h-[46vh] overflow-y-auto">
                <TriplePanel agent={focused} turn={frame.turn} />
              </div>
            )}
          </div>

          {hud && (
            <div className="w-[340px] max-w-[45vw] max-h-full overflow-y-auto pointer-events-auto">
              <Sidebar snapshot={snapshot} onRecover={recoverAgent} />
            </div>
          )}
        </div>

        {hud && (
          <div className="shrink-0 grid grid-cols-2 gap-2 pointer-events-auto" style={{ maxHeight: '27vh' }}>
            <PublicLog snapshot={snapshot} />
            <ThoughtLog snapshot={snapshot} />
          </div>
        )}
      </div>


      <ConfigPanel
        sessionId={sessionId}
        open={configOpen}
        onClose={() => setConfigOpen(false)}
        defaultClockMode={hasAgents ? snapshot?.clock_mode ?? 'rounds' : 'self_paced'}
      />

      <Dialog
        open={pauseInfo !== null}
        onOpenChange={(open) => {
          if (!open) setPauseInfo(null);
        }}
      >
        <DialogContent size="sm">
          <DialogHeader>
            <DialogTitle className="!text-[#B14848]">A critter got stuck</DialogTitle>
            <DialogDescription>
              {pauseInfo?.agent_id ? (
                <>Agent <span className="font-display font-semibold text-cozy-ink">{pauseInfo.agent_id}</span> ran into an error.</>
              ) : 'The simulation is paused.'}
            </DialogDescription>
          </DialogHeader>
          <DialogBody>
            <p className="text-[12px] font-mono leading-relaxed bg-[#FFF6E6] border border-cozy-card-edge p-3 rounded-xl break-words text-cozy-ink-soft">
              {pauseInfo?.reason}
            </p>
            {retryError && <p role="alert" className="text-sm text-[#B14848]">Could not clear the pause.</p>}
          </DialogBody>
          <DialogFooter>
            <Button variant="ghost" onClick={() => setPauseInfo(null)}>
              Dismiss
            </Button>
            {pauseInfo?.agent_id && (
              <Button
                variant="outline"
                disabled={running}
                onClick={() => pauseInfo.agent_id && removeAgent(pauseInfo.agent_id)}
              >
                Remove agent
              </Button>
            )}
            <Button
              variant="primary"
              disabled={running}
              onClick={() => step(pauseInfo?.remaining_turns ?? 1, true)}
            >
              Retry
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </main>
  );
}

function StatPill({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div
      className="flex flex-col gap-[2px] px-3 py-[6px] rounded-[14px] border-[1.5px] border-cozy-card-edge"
      style={{ background: '#FFF6E6', minWidth: 76 }}
    >
      <span className="text-[9px] font-bold uppercase tracking-[0.1em] text-cozy-ink-soft">
        {label}
      </span>
      <span
        className={`font-display font-semibold text-[18px] leading-none text-cozy-ink ${
          mono ? 'font-mono' : ''
        }`}
      >
        {value}
      </span>
    </div>
  );
}

function VisPill({ vis }: { vis: 'public' | 'fuzzy' | 'hidden' }) {
  const Icon = vis === 'public' ? Eye : vis === 'hidden' ? EyeOff : ScanEye;
  return (
    <span
      title={`Balance visibility for this run: ${vis}`}
      className="flex items-center gap-1 text-[10px] uppercase tracking-wider font-bold text-cozy-ink-soft px-2 py-1 rounded-lg border border-cozy-card-edge bg-[#FFF6E6]"
    >
      <Icon size={11} /> {vis}
    </span>
  );
}

function Kbd({ children }: { children: React.ReactNode }) {
  return (
    <kbd className="font-mono bg-cozy-card border border-cozy-card-edge rounded-md px-[6px] py-[1px] text-[10px] shadow-[0_2px_0_rgba(74,58,46,0.08)] text-cozy-ink">
      {children}
    </kbd>
  );
}
