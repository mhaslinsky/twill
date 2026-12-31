'use client';

import { useEffect, useRef, useState } from 'react';
import { MessageCircle, X } from 'lucide-react';
import { useTranslations } from 'next-intl';

type Position = { left: number; top: number };
const POSITION_KEY = 'twill-chat-position';
const BUTTON_SIZE = 56;
const MARGIN = 8;
const DRAG_DISTANCE = 8;
const KEY_STEP = 20;

export function ChatButton({ onOpen }: { onOpen: () => void }) {
  const translate = useTranslations('dashboard.chat');
  const dock = useRef<HTMLDivElement>(null);
  const safeArea = useRef<HTMLDivElement>(null);
  const pointer = useRef<{ x: number; y: number; position: Position; moved: boolean } | null>(null);
  const suppressClick = useRef(false);
  const [position, setPosition] = useState<Position | null>(null);
  const [hidden, setHidden] = useState(false);

  function clamp(next: Position): Position {
    const insets = safeArea.current ? getComputedStyle(safeArea.current) : null;
    const top = parseFloat(insets?.paddingTop ?? '') || 0;
    const right = parseFloat(insets?.paddingRight ?? '') || 0;
    const bottomInset = parseFloat(insets?.paddingBottom ?? '') || 0;
    const left = parseFloat(insets?.paddingLeft ?? '') || 0;
    const bottom = Math.min(dock.current?.getBoundingClientRect().top ?? window.innerHeight, window.innerHeight - bottomInset);
    return {
      left: Math.max(left + 44 + MARGIN, Math.min(next.left, window.innerWidth - right - BUTTON_SIZE - MARGIN)),
      top: Math.max(top + MARGIN, Math.min(next.top, bottom - BUTTON_SIZE - MARGIN)),
    };
  }

  function move(next: Position, save: boolean) {
    const safe = clamp(next);
    setPosition(safe);
    if (save) {
      try { localStorage.setItem(POSITION_KEY, JSON.stringify(safe)); } catch { /* Storage may be unavailable. */ }
    }
  }

  useEffect(() => {
    let saved: Position | null = null;
    try {
      const value = JSON.parse(localStorage.getItem(POSITION_KEY) || 'null');
      if (value && Number.isFinite(value.left) && Number.isFinite(value.top)) saved = value;
    } catch { /* Use the initial position when storage is unavailable. */ }
    move(saved ?? { left: window.innerWidth - BUTTON_SIZE - 16, top: window.innerHeight }, false);
    const resize = () => setPosition((current) => {
      if (!current) return current;
      const next = clamp(current);
      return next.left === current.left && next.top === current.top ? current : next;
    });
    const observer = new MutationObserver(resize);
    observer.observe(document.body, { attributes: true, attributeFilter: ['class'], childList: true, subtree: true });
    window.addEventListener('resize', resize);
    window.visualViewport?.addEventListener('resize', resize);
    return () => {
      observer.disconnect();
      window.removeEventListener('resize', resize);
      window.visualViewport?.removeEventListener('resize', resize);
    };
  }, []);

  return (
    <>
      <div ref={dock} aria-hidden className="pointer-events-none fixed bottom-[var(--dock)]" />
      <div ref={safeArea} aria-hidden className="pointer-events-none fixed inset-0 p-[env(safe-area-inset-top)_env(safe-area-inset-right)_env(safe-area-inset-bottom)_env(safe-area-inset-left)]" />
      {!hidden && position && <div className="fixed z-40 h-14 w-14" style={{ left: position.left, top: position.top }}>
        <button
          type="button"
          aria-label={translate('open')}
          className="flex h-14 w-14 touch-none items-center justify-center rounded-full bg-highlight text-highlight-foreground shadow-lg focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2"
          onPointerDown={(event) => {
            if (event.button !== 0) return;
            suppressClick.current = false;
            event.currentTarget.setPointerCapture(event.pointerId);
            pointer.current = { x: event.clientX, y: event.clientY, position, moved: false };
          }}
          onPointerMove={(event) => {
            const start = pointer.current;
            if (!start) return;
            const dx = event.clientX - start.x;
            const dy = event.clientY - start.y;
            if (Math.hypot(dx, dy) >= DRAG_DISTANCE) start.moved = true;
            if (start.moved) move({ left: start.position.left + dx, top: start.position.top + dy }, false);
          }}
          onPointerUp={(event) => {
            const start = pointer.current;
            if (start?.moved) {
              suppressClick.current = true;
              move({ left: start.position.left + event.clientX - start.x, top: start.position.top + event.clientY - start.y }, true);
            }
            pointer.current = null;
          }}
          onPointerCancel={() => { pointer.current = null; }}
          onClick={() => {
            if (suppressClick.current) suppressClick.current = false;
            else onOpen();
          }}
          onKeyDown={(event) => {
            if (event.key === 'Enter' || event.key === ' ') suppressClick.current = false;
            if (event.altKey || event.ctrlKey || event.metaKey) return;
            const offsets: Record<string, Position> = {
              ArrowLeft: { left: -KEY_STEP, top: 0 }, ArrowRight: { left: KEY_STEP, top: 0 },
              ArrowUp: { left: 0, top: -KEY_STEP }, ArrowDown: { left: 0, top: KEY_STEP },
            };
            const offset = offsets[event.key];
            if (offset) {
              event.preventDefault();
              move({ left: position.left + offset.left, top: position.top + offset.top }, true);
            }
          }}
        ><MessageCircle aria-hidden className="h-6 w-6" /></button>
        <button type="button" aria-label={translate('hide')} onClick={() => setHidden(true)} className="absolute -left-11 top-0 flex h-11 w-11 items-start justify-end p-1">
          <span className="rounded-full border bg-background p-1 text-foreground shadow"><X aria-hidden className="h-3 w-3" /></span>
        </button>
      </div>}
    </>
  );
}
