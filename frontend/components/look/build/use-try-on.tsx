'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { useTranslations } from 'next-intl';

import { useDrawBox } from '@/components/draw-box';
import { api } from '@/lib/api';
import { previewErrorCode, useOutfitPreview, type OutfitPreview } from '@/lib/hooks/use-outfit-preview';
import { useSetTokenIfAvailable } from '@/lib/hooks/use-session-token';
import type { Outfit } from '@/lib/hooks/use-outfits';

export interface TryAnswer {
  outfit: Outfit;
  only_try: boolean;
  saved: boolean;
  small_pieces_differ: boolean;
}

const WAITING_KEY = 'try_on_waiting_v1';

/** The sets of pieces whose drawing was asked for in this tab and has not been seen to end. */
function waitingKeys(): string[] {
  try {
    const stored: unknown = JSON.parse(window.sessionStorage.getItem(WAITING_KEY) ?? '[]');
    return Array.isArray(stored) ? stored.filter((entry) => typeof entry === 'string') : [];
  } catch {
    return [];
  }
}

function setWaiting(key: string, waiting: boolean) {
  const others = waitingKeys().filter((entry) => entry !== key);
  try {
    window.sessionStorage.setItem(WAITING_KEY, JSON.stringify(waiting ? [...others, key] : others));
  } catch {
    // Storage is full or off: the drawing is then not found again after leaving.
  }
}

/** One tap on one set of pieces. */
interface Ask {
  run: number;
  /** Whether its picture takes the screen once there is one. */
  open: boolean;
  /** Whether the empty frame stands there until then. */
  waiting: boolean;
  /** Found again after leaving the page: looked up, never drawn. */
  resumed: boolean;
  answer?: TryAnswer;
  refused?: 'failed' | 'conflict';
}

interface Drawing {
  preview?: OutfitPreview | null;
  pending: boolean;
  drawing: boolean;
  failed: boolean;
  missingPhoto: boolean;
  piecesChanged: boolean;
  boxShown: boolean;
  redraw: () => void;
}

/** Holds one drawing for as long as the screen is open, whatever pieces it shows meanwhile. */
function Watcher({ id, piecesKey, answer, active, waiting, resumed, onChange, onSent, refresh }: {
  id: string; piecesKey: string; answer: TryAnswer; active: boolean; waiting: boolean;
  resumed: boolean; onChange: (id: string, drawing: Drawing) => void;
  onSent: () => void; refresh: () => Promise<TryAnswer | undefined>;
}) {
  const t = useTranslations('outfits.build');
  const [sent, setSent] = useState(false);
  const hook = useOutfitPreview(answer.outfit.id, answer.outfit.items.map((item) => item.id), () => {
    setWaiting(piecesKey, true);
    setSent(true);
    onSent();
  });
  const { preview, error, missingPhoto, piecesChanged } = hook;
  const draw: typeof hook.draw = async (...args) => {
    if (!piecesChanged) return hook.draw(...args);
    const updated = await refresh();
    if (updated) {
      hook.resetDraw();
      if (updated.outfit.id === answer.outfit.id) await hook.refreshPreview();
    }
    return false;
  };
  const { open, box, shown: boxShown } = useDrawBox({ ...hook, draw, error: error && !piecesChanged }, active, piecesChanged ? t('piecesChanged') : undefined);
  const started = useRef(resumed);
  const pending = hook.pending || (preview === undefined && !error && !piecesChanged);
  const drawing = hook.serverDrawing || (sent && hook.drawing);
  useEffect(() => {
    if (!hook.pending) setSent(false);
  }, [hook.pending]);
  useEffect(() => {
    if (!active || !waiting || started.current || pending) return;
    started.current = true;
    if (preview === null && !error && !piecesChanged) open();
  }, [active, waiting, pending, preview, error, piecesChanged, open]);
  useEffect(() => {
    onChange(id, { preview, pending, drawing, failed: error, missingPhoto, piecesChanged, boxShown, redraw: () => open({ redraw: true }) });
  }, [id, preview, pending, drawing, error, missingPhoto, piecesChanged, boxShown, open, onChange]);
  return box;
}

export function useTryOn(itemIds: string[], occasion: string | null) {
  useSetTokenIfAvailable();
  const key = [...itemIds].sort().join();
  const [asks, setAsks] = useState<Record<string, Ask>>({});
  const [drawings, setDrawings] = useState<Record<string, Drawing>>({});
  const asking = useRef(new Set<string>());
  const runs = useRef(0);
  const lookup = (items: string[]) => api.post<TryAnswer>('/outfits/try', { items, ...(occasion ? { occasion } : {}) });
  const report = useCallback((id: string, drawing: Drawing) => setDrawings((previous) => ({ ...previous, [id]: drawing })), []);

  const ask = asks[key];
  const drawing = ask?.answer ? drawings[`${key}:${ask.run}`] : undefined;
  const pending = !!ask && !ask.refused && (!ask.answer || !drawing || drawing.pending);

  // A picture left behind waits for another tap; one still being drawn is shown when it lands.
  const state = useRef({ asks, drawings });
  state.current = { asks, drawings };
  useEffect(() => {
    setAsks((previous) => Object.fromEntries(Object.entries(previous).map(([other, entry]) => {
      const current = state.current.drawings[`${other}:${entry.run}`];
      return [other, { ...entry, waiting: false, open: other === key && (!current || current.pending) }];
    })));
  }, [key]);
  // A finished drawing can go unless its box still holds a note.
  useEffect(() => {
    setAsks((previous) => {
      const kept = Object.entries(previous).filter(([other, entry]) => {
        const current = drawings[`${other}:${entry.run}`];
        return other === key || (!entry.refused && (!current || current.pending || current.boxShown));
      });
      return kept.length === Object.keys(previous).length ? previous : Object.fromEntries(kept);
    });
  }, [key, drawings, asks]);

  const start = (resumed: boolean) => {
    if (!key || asking.current.has(key)) return;
    asking.current.add(key);
    const run = ++runs.current;
    setAsks((previous) => ({ ...previous, [key]: { run, open: true, waiting: true, resumed } }));
    const settle = (result: Partial<Ask>) => setAsks((previous) => (
      previous[key]?.run === run ? { ...previous, [key]: { ...previous[key], ...result } } : previous
    ));
    void lookup(itemIds)
      .then(
        (answer) => settle({ answer }),
        (error) => settle({ refused: previewErrorCode(error) === 'PREVIEW_IN_PROGRESS' ? 'conflict' : 'failed' })
      )
      .finally(() => asking.current.delete(key));
  };
  const markSent = (piecesKey: string, run: number) => setAsks((previous) => {
    const entry = previous[piecesKey];
    return entry?.run === run ? { ...previous, [piecesKey]: { ...entry, open: true, waiting: true } } : previous;
  });
  const refresh = async (piecesKey: string, run: number) => {
    if (asking.current.has(piecesKey)) return;
    asking.current.add(piecesKey);
    try {
      const answer = await lookup(piecesKey.split(','));
      setAsks((previous) => {
        const entry = previous[piecesKey];
        return entry?.run === run ? { ...previous, [piecesKey]: { ...entry, answer } } : previous;
      });
      return answer;
    } catch {
      // The next tap can retry the free lookup without losing the note.
    } finally { asking.current.delete(piecesKey); }
  };
  const see = () => {
    if (!pending) start(false);
    else setAsks((previous) => (previous[key] ? { ...previous, [key]: { ...previous[key], open: true, waiting: true } } : previous));
  };
  const resume = useRef(start);
  resume.current = start;
  useEffect(() => {
    if (key && !state.current.asks[key] && waitingKeys().includes(key)) resume.current(true);
  }, [key]);
  useEffect(() => {
    for (const [other, entry] of Object.entries(asks)) {
      if ((entry.refused || drawings[`${other}:${entry.run}`]?.pending === false) && waitingKeys().includes(other)) setWaiting(other, false);
    }
  }, [asks, drawings]);

  const preview = drawing && !drawing.piecesChanged ? drawing.preview : null;
  return {
    see,
    pending,
    drawing: !!drawing?.drawing,
    answer: ask?.answer,
    preview,
    shown: !!(ask?.open && preview) || !!(ask?.waiting && pending),
    failed: (ask?.refused === 'failed' && !ask.resumed) || !!(drawing?.failed && !drawing.piecesChanged),
    conflict: ask?.refused === 'conflict' && !ask.resumed,
    missingPhoto: !!drawing?.missingPhoto,
    piecesChanged: !!drawing?.piecesChanged,
    boxShown: !!drawing?.boxShown,
    redraw: () => drawing?.redraw(),
    // Without a picture yet, only the empty frame closes: the picture still opens when it lands.
    close: () => setAsks((previous) => (previous[key] ? { ...previous, [key]: { ...previous[key], waiting: false, open: !preview && previous[key].open } } : previous)),
    reset: () => { setAsks({}); setDrawings({}); },
    watchers: Object.entries(asks).map(([other, entry]) => entry.answer && (
      <Watcher key={`${other}:${entry.run}`} id={`${other}:${entry.run}`} piecesKey={other} answer={entry.answer}
        active={other === key} waiting={entry.waiting} resumed={entry.resumed} onChange={report}
        onSent={() => markSent(other, entry.run)} refresh={() => refresh(other, entry.run)} />
    )),
  };
}
