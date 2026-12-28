import { useSyncExternalStore } from 'react';

/** The place left for an outfit, and how many history entries back it is. */
export interface Trail {
  href: string;
  steps: number;
}

// One outfit's page, and the builder opened on an outfit: neither is a place to lead back to.
function onTheWay(url: URL): boolean {
  if (url.pathname === '/dashboard/outfits/new') return url.searchParams.has('edit') || url.searchParams.has('from');
  return /^\/dashboard\/outfits\/[^/]+$/.test(url.pathname);
}

const here = () => new URL(window.location.href);
const kept = (): Trail | undefined => window.history.state?.trail;

function fromHere(): Trail | undefined {
  const { pathname, search } = here();
  return /^\/dashboard(\/|$)/.test(pathname) ? { href: pathname + search, steps: 1 } : undefined;
}

function pushed(next: URL): Trail | undefined {
  if (!onTheWay(next)) return undefined;
  if (!onTheWay(here())) return fromHere();
  const trail = kept();
  return trail && { ...trail, steps: trail.steps + 1 };
}

// A place replaced by an outfit is the copy an open photo view adds, with the place still under it.
function replaced(next: URL): Trail | undefined {
  return onTheWay(next) && !onTheWay(here()) ? fromHere() : kept();
}

const listeners = new Set<() => void>();

// The trail rides in the history entry, so a reload keeps it and no storage is needed.
function watchHistory() {
  for (const method of ['pushState', 'replaceState'] as const) {
    const write = window.history[method].bind(window.history);
    const trailFor = method === 'pushState' ? pushed : replaced;
    window.history[method] = (data, unused, url) => {
      const trail = trailFor(url == null ? here() : new URL(url, window.location.href));
      write({ ...data, trail }, unused, url);
      // The router writes from an insertion effect, where React takes no updates.
      queueMicrotask(() => listeners.forEach((listener) => listener()));
    };
  }
}

if (typeof window !== 'undefined') watchHistory();

function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('popstate', listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('popstate', listener);
  };
}

/** The address an outfit was reached from, if the app saw it being left. */
export function useCameFrom(): string | null {
  return useSyncExternalStore(subscribe, () => kept()?.href ?? null, () => null);
}

export function goBackToWhereCameFrom() {
  const trail = kept();
  if (trail) window.history.go(-trail.steps);
}
