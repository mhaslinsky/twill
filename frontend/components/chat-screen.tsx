'use client';

import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useQuery, useQueryClient } from '@tanstack/react-query';
import Link from 'next/link';
import { useLocale, useTranslations } from 'next-intl';
import { api, ApiError } from '@/lib/api';
import { chatConnectionsQuery, newChatConnection, type ChatConnectionKind } from '@/lib/chat-connections';
import { useChatSends, type ChatSend } from '@/components/use-chat-sends';
import { Button } from '@/components/ui/button';
import { Dialog, DialogContent, DialogTitle } from '@/components/ui/dialog';
import { Textarea } from '@/components/ui/textarea';
import { ChatOutfitCard, isOutfitCard, type OutfitCard } from '@/components/chat-outfit-card';
import { ChatLogCard, isLogCard, type LogCard } from '@/components/chat-log-card';
import { ChatOutfitActionCard, isOutfitActionCard, type OutfitActionCard } from '@/components/chat-outfit-action-card';
import { ChatPreferenceCard, isPreferenceCard, type PreferenceCard } from '@/components/chat-preference-card';
import { ChatPieceActionCard, isPieceActionCard, type PieceActionCard } from '@/components/chat-piece-action-card';
import { ChatClearOutCard, isClearOutCard, type ClearOutCard } from '@/components/chat-clear-out-card';
import { ChatInspirationCard, isInspirationCard, type InspirationCard } from '@/components/chat-inspiration-card';
import { ChatPhotoEditCard, isPhotoEditCard, type PhotoEditCard } from '@/components/chat-photo-edit-card';
import { ChatPiecePhotoCard, isPiecePhotoCard, type PiecePhotoCard } from '@/components/chat-piece-photo-card';
import { ChatPictureCard, isPictureCard, type PictureCard } from '@/components/chat-picture-card';
import { ChatBuyCheckCard, isBuyCheckCard, type BuyCheckCard } from '@/components/chat-buy-check-card';
import { ChatDaySuggestionsCard, isDaySuggestionsCard, type DaySuggestionsCard } from '@/components/chat-day-suggestions-card';
import { ChatTripPlanCard, isTripPlanCard, type TripPlanCard } from '@/components/chat-trip-plan-card';
import { ChatWishlistCard, isWishlistCard, type WishlistCard } from '@/components/chat-wishlist-card';
import { ChatTripDeleteCard, isTripDeleteCard, type TripDeleteCard } from '@/components/chat-trip-delete-card';
import { ACCEPTED_IMAGE_INPUT } from '@/lib/image-types';
import { ImagePlus } from 'lucide-react';

type Status = 'queued' | 'running' | 'finished' | 'failed' | 'stopped' | 'interrupted';
const ERROR_CODES = [
  'not_configured', 'timed_out', 'person_wait_expired', 'connection_failed', 'limit_exceeded',
  'key_refused', 'quota_reached', 'model_unavailable', 'service_down', 'bad_reply', 'setup_missing', 'photos_unsupported',
  'harborwall_photos_disabled', 'harborwall_photo_chat_old', 'harborwall_photo_chat_full',
  'harborwall_photo_size', 'harborwall_photo_rejected', 'harborwall_photo_busy',
] as const;
type ErrorCode = typeof ERROR_CODES[number] | 'unknown';
type SendError =
  | { kind: 'request'; key: 'dailyLimit' | 'sendLater' | 'tooLong' | 'invalidPhoto' }
  | { kind: 'connection'; code: ErrorCode };
type Event = { id: number; turn_id: string } & (
  | { kind: 'user_message' | 'text' | 'question' | 'status'; payload: { text: string; photo_ids?: string[] } }
  | { kind: 'tool_call'; payload: { name: string; call_id: string } }
  | { kind: 'error'; payload: { code: string } }
  | { kind: 'turn_done'; payload: { status: Status } }
  | { kind: 'card'; payload: { card: Record<string, unknown> } }
);
type Page = { events: Event[]; next_after: number; has_more: boolean; latest_turn: { id: string; status: Status } | null };
type Chat = { id: string; first_message: string | null; last_message_at: string | null; connection_kind?: ChatConnectionKind };
type Turn = {
  id: string;
  user: string;
  photos: string[];
  answer: string;
  question: string;
  tools: string[];
  outcome: 'stopped' | 'interrupted' | null;
  error: ErrorCode | null;
  cards: { id: number; card: OutfitCard | LogCard | OutfitActionCard | PreferenceCard | PieceActionCard | ClearOutCard | InspirationCard | WishlistCard | PictureCard | TripDeleteCard | PiecePhotoCard | PhotoEditCard | DaySuggestionsCard | TripPlanCard | BuyCheckCard }[];
};
const ACTIVE: Status[] = ['queued', 'running'];
const POLL_INTERVAL_MS = 1000;
const HIDDEN_POLL_INTERVAL_MS = 5000;
const MAX_POLL_RETRY_MS = 30000;
const SCROLL_END_TOLERANCE = 48;
const PHONE_WIDTH_PX = 640;
// The server owns MAX_EVENT_BYTES in app/services/chat_store.py.
const MAX_MESSAGE_BYTES = 16_384;
// The server owns MAX_PHOTOS in app/services/chat_photos.py.
const MAX_PHOTOS = 4;
const PHOTO_NEEDS_NEW_CHAT: readonly ErrorCode[] = ['harborwall_photo_chat_old', 'harborwall_photo_chat_full'];
const PHOTO_NEEDS_EDIT: readonly ErrorCode[] = ['harborwall_photo_size', 'harborwall_photo_rejected', 'harborwall_photos_disabled'];
const CHECK_SETTINGS: readonly ErrorCode[] = ['not_configured', 'key_refused', 'model_unavailable', 'setup_missing'];

type PhotoProps =
  | { kind: 'draft'; file: File; remove?: () => void }
  | { kind: 'saved'; path: string; open: (url: string) => void };

function Photo(props: PhotoProps) {
  const translate = useTranslations('dashboard.chat');
  const [url, setUrl] = useState('');
  const [attempt, setAttempt] = useState(0);
  const source = props.kind === 'draft' ? props.file : props.path;
  useEffect(() => {
    const controller = new AbortController();
    let objectUrl = '';
    const load = async () => {
      try {
        const blob = typeof source === 'string' ? await api.blob(source, controller.signal) : source;
        if (!controller.signal.aborted) {
          objectUrl = URL.createObjectURL(blob);
          setUrl(objectUrl);
        }
      } catch { if (!controller.signal.aborted) setUrl(''); }
    };
    void load();
    return () => {
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
    };
  }, [source, attempt]);
  return <div className="relative" data-posthog-secret>
    {props.kind === 'saved' ? (
      <button type="button" className="h-24 w-24 rounded bg-muted" onClick={() => {
        if (url) props.open(url);
        else setAttempt((previous) => previous + 1);
      }} aria-label={translate('openPhoto')}>
        {url && <img src={url} alt="" className="h-24 w-24 rounded object-cover" />}
      </button>
    ) : url && <img src={url} alt="" className="h-20 w-20 rounded object-cover" />}
    {props.kind === 'draft' && props.remove && <button type="button" onClick={props.remove} aria-label={translate('removePhoto')}
      className="absolute right-0 top-0 min-h-11 min-w-11 rounded bg-background/80">×</button>}
  </div>;
}

export function ChatScreen({ open, onOpenChange }: { open: boolean; onOpenChange: (open: boolean) => void }) {
  const translate = useTranslations('dashboard.chat');
  const common = useTranslations('common');
  const locale = useLocale();
  const [mobile, setMobile] = useState(true);
  const [viewport, setViewport] = useState<{ top: number; height: number } | null>(null);
  const { data: connections, isError: connectionsFailed, refetch: reloadConnections } = useQuery({ ...chatConnectionsQuery, enabled: open });
  const queryClient = useQueryClient();
  const [chats, setChats] = useState<Chat[]>([]);
  const [localChats, setLocalChats] = useState(new Map<string, Chat>());
  const [chatId, setChatId] = useState<string | null>(null);
  const [events, setEvents] = useState<Event[]>([]);
  const [latest, setLatest] = useState<Page['latest_turn']>(null);
  const [drafts, setDrafts] = useState(new Map<string | null, string>());
  const [photoDrafts, setPhotoDrafts] = useState(new Map<string | null, File[]>());
  const [largePhoto, setLargePhoto] = useState<string | null>(null);
  const [sendErrors, setSendErrors] = useState(new Map<string, SendError>());
  const [error, setError] = useState(false);
  const [history, setHistory] = useState(false);
  const [deleting, setDeleting] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [preparingChat, setPreparingChat] = useState<string | null>(null);
  const currentChat = useRef<string | null>(null);
  const retryDownload = useRef<{ chatId: string; controller: AbortController } | null>(null);
  const createdChats = useRef(new Set<string>());
  const messagesRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const composing = useRef(false);
  const followMessages = useRef(true);
  const wasOpen = useRef(false);
  const draft = drafts.get(chatId) ?? '';
  const draftPhotos = photoDrafts.get(chatId) ?? [];
  const sendError = chatId ? sendErrors.get(chatId) : undefined;

  function setDraftFor(id: string | null, text: string) {
    setDrafts((previous) => new Map(previous).set(id, text));
  }

  function restore(send: Pick<ChatSend, 'text' | 'photos'> & { chatId: string | null }) {
    setPhotoDrafts((previous) => new Map(previous).set(send.chatId, [...send.photos, ...(previous.get(send.chatId) ?? [])]));
    setDrafts((previous) => {
      const existing = previous.get(send.chatId) ?? '';
      return new Map(previous).set(send.chatId, existing ? `${send.text}\n${existing}` : send.text);
    });
  }

  function startWithDraft() {
    if (chatId) {
      restore({ chatId: null, text: draft, photos: draftPhotos });
      setDraftFor(chatId, '');
      setPhotoDrafts((previous) => new Map(previous).set(chatId, []));
      setSendErrors((previous) => { const next = new Map(previous); next.delete(chatId); return next; });
    }
    selectChat(null);
  }

  const { sends, send: queueSend, cancel: cancelSend, received } = useChatSends({
    created: (id) => { createdChats.current.add(id); },
    changed: (id) => { if (currentChat.current === id) setRefresh((value) => value + 1); },
    accepted: () => { void loadLists(); },
    restore,
    refused: (send, failure, creating, connectionKind) => {
      restore(send);
      if (creating && failure instanceof ApiError && failure.status === 409 && failure.message === 'not_configured') {
        void queryClient.cancelQueries(chatConnectionsQuery);
        queryClient.setQueryData(chatConnectionsQuery.queryKey, (previous) => previous?.filter((connection) => connection.kind !== connectionKind));
      } else {
        const detail = failure instanceof ApiError ? failure.message : undefined;
        const code = connectionKind === 'harborwall' && send.photos.length
          ? ERROR_CODES.find((candidate) => candidate === detail) ?? (detail === 'harborwall_unreachable' ? 'service_down' : undefined)
          : undefined;
        const reason: SendError = code ? { kind: 'connection', code } : { kind: 'request', key:
          !creating && failure instanceof ApiError && failure.status === 429 ? 'dailyLimit'
            : failure instanceof ApiError && failure.status === 422 && new TextEncoder().encode(send.text).length > MAX_MESSAGE_BYTES ? 'tooLong'
            : failure instanceof ApiError && [413, 422].includes(failure.status) && send.photos.length ? 'invalidPhoto' : 'sendLater' };
        setSendErrors((previous) => new Map(previous).set(send.chatId, reason));
      }
    },
  });
  const pending = sends.find((send) => send.chatId === chatId);
  const preparingRetry = preparingChat !== null && preparingChat === chatId;

  useEffect(() => () => {
    retryDownload.current?.controller.abort();
    retryDownload.current = null;
  }, []);

  useEffect(() => {
    const query = window.matchMedia(`(max-width: ${PHONE_WIDTH_PX - 1}px), (max-height: ${PHONE_WIDTH_PX - 1}px) and (pointer: coarse)`);
    const update = () => setMobile(query.matches);
    update();
    query.addEventListener('change', update);
    return () => query.removeEventListener('change', update);
  }, []);

  useEffect(() => {
    const visual = window.visualViewport;
    if (!visual) return;
    const update = () => setViewport({ top: visual.offsetTop, height: visual.height });
    update();
    visual.addEventListener('resize', update);
    visual.addEventListener('scroll', update);
    return () => {
      visual.removeEventListener('resize', update);
      visual.removeEventListener('scroll', update);
    };
  }, []);

  async function loadLists() {
    try {
      setChats(await api.get<Chat[]>('/chats'));
      setError(false);
    } catch { setError(true); }
  }

  useEffect(() => {
    if (open) void loadLists();
    else { composing.current = false; setDeleting(null); }
  }, [open]);

  function selectChat(id: string | null, exists = true) {
    if (id !== currentChat.current && retryDownload.current) {
      retryDownload.current.controller.abort();
      retryDownload.current = null;
      setPreparingChat(null);
    }
    if (id && currentChat.current === id) setRefresh((value) => value + 1);
    if (id && exists) createdChats.current.add(id);
    currentChat.current = id;
    followMessages.current = true;
    setChatId(id);
    setEvents([]);
    setLatest(null);
    setHistory(false);
    setDeleting(null);
    setError(false);
  }

  useLayoutEffect(() => {
    const opening = open && !wasOpen.current;
    wasOpen.current = open;
    if (!open || history || !messagesRef.current) return;
    if (opening) followMessages.current = true;
    if (followMessages.current) messagesRef.current.scrollTop = messagesRef.current.scrollHeight;
  }, [open, history, chatId, events, pending]);

  useLayoutEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    input.style.height = 'auto';
    input.style.height = `${input.scrollHeight}px`;
  }, [draft, open, history, viewport]);

  useEffect(() => {
    if (!open || !chatId || !createdChats.current.has(chatId)) return;
    let stopped = false;
    let loading = false;
    let visibleAgain = false;
    let cursor = 0;
    let retryDelay = POLL_INTERVAL_MS;
    let timer: ReturnType<typeof setTimeout>;
    const poll = async () => {
      if (loading || stopped) return;
      loading = true;
      try {
        const page = await api.get<Page>(`/chats/${chatId}/events`, { params: { after: String(cursor) } });
        if (stopped) return;
        cursor = page.next_after;
        retryDelay = POLL_INTERVAL_MS;
        received(chatId, new Set(page.events.filter((event) => event.kind === 'user_message').map((event) => event.turn_id)));
        setEvents((previous) => {
          const seen = new Set(previous.map((event) => event.id));
          return [...previous, ...page.events.filter((event) => !seen.has(event.id))];
        });
        setLatest(page.latest_turn);
        setError(false);
        if (page.has_more || (page.latest_turn && ACTIVE.includes(page.latest_turn.status))) {
          timer = setTimeout(poll, document.hidden ? HIDDEN_POLL_INTERVAL_MS : page.has_more ? 0 : POLL_INTERVAL_MS);
        }
      } catch (failure) {
        if (!stopped) {
          if (failure instanceof ApiError && failure.status === 404) {
            stopped = true;
            void cancelSend(chatId, false);
            createdChats.current.delete(chatId);
            setLocalChats((previous) => { const next = new Map(previous); next.delete(chatId); return next; });
            selectChat(null);
            void loadLists();
            return;
          }
          setError(true);
          const minimumDelay = document.hidden ? HIDDEN_POLL_INTERVAL_MS : POLL_INTERVAL_MS;
          retryDelay = Math.min(MAX_POLL_RETRY_MS, Math.max(retryDelay, minimumDelay) * 2);
          timer = setTimeout(poll, retryDelay);
        }
      } finally {
        loading = false;
        if (visibleAgain && !stopped) { visibleAgain = false; clearTimeout(timer); void poll(); }
      }
    };
    const visible = () => {
      if (!document.hidden) {
        clearTimeout(timer);
        if (loading) visibleAgain = true;
        else void poll();
      }
    };
    document.addEventListener('visibilitychange', visible);
    void poll();
    return () => { stopped = true; clearTimeout(timer); document.removeEventListener('visibilitychange', visible); };
  }, [chatId, refresh, open, received, cancelSend]);

  function send(text: string, fromDraft = false, retryPhotos: File[] = []) {
    const photos = fromDraft ? draftPhotos : retryPhotos;
    if (
      (!text.trim() && !photos.length) || photos.length > MAX_PHOTOS || !connectionKind ||
      !configured || pending || retryDownload.current?.chatId === chatId || composing.current ||
      (latest && ACTIVE.includes(latest.status))
    ) return;
    const id = chatId ?? crypto.randomUUID();
    if (!chatId) {
      setLocalChats((previous) => new Map(previous).set(id, { id, first_message: text, last_message_at: null, connection_kind: connectionKind }));
      selectChat(id, false);
    }
    if (fromDraft) {
      setDraftFor(chatId, '');
      setPhotoDrafts((previous) => new Map(previous).set(chatId, []));
    }
    setError(false);
    setSendErrors((previous) => { const next = new Map(previous); next.delete(id); return next; });
    queueSend(id, text, photos, createdChats.current.has(id), connectionKind);
  }

  async function retry(turn: Turn, action: 'send' | 'edit' | 'new' = 'send') {
    if (retryDownload.current?.chatId === chatId) return;
    if (!turn.photos.length) {
      send(turn.user);
      return;
    }
    if (!chatId) return;
    const attempt = { chatId, controller: new AbortController() };
    retryDownload.current = attempt;
    setPreparingChat(chatId);
    try {
      const photos = await Promise.all(turn.photos.map(async (photoId) => {
        const blob = await api.blob(`/chats/${chatId}/photos/${photoId}`, attempt.controller.signal);
        return new File([blob], 'photo.jpg', { type: 'image/jpeg' });
      }));
      if (retryDownload.current === attempt && currentChat.current === chatId) {
        retryDownload.current = null;
        setPreparingChat(null);
        if (action === 'send') {
          send(turn.user, false, photos);
        } else {
          restore({ chatId: action === 'new' ? null : chatId, text: turn.user, photos });
          if (action === 'new') selectChat(null);
          inputRef.current?.focus();
        }
      }
    } catch {
      attempt.controller.abort();
      if (retryDownload.current === attempt && currentChat.current === chatId) setError(true);
    } finally {
      if (retryDownload.current === attempt) {
        retryDownload.current = null;
        setPreparingChat(null);
      }
    }
  }

  const turns = useMemo(() => {
    const result: Turn[] = [];
    for (const event of events) {
      let turn = result.find((item) => item.id === event.turn_id);
      if (!turn) {
        turn = { id: event.turn_id, user: '', photos: [], answer: '', question: '', tools: [], outcome: null, error: null, cards: [] };
        result.push(turn);
      }
      if (event.kind === 'user_message') { turn.user = event.payload.text; turn.photos = event.payload.photo_ids ?? []; }
      if (event.kind === 'text') turn.answer += event.payload.text;
      if (event.kind === 'question') turn.question += event.payload.text;
      if (event.kind === 'tool_call' && turn.tools.at(-1) !== event.payload.name) turn.tools.push(event.payload.name);
      if (event.kind === 'card' && (isOutfitCard(event.payload.card) || isLogCard(event.payload.card) || isOutfitActionCard(event.payload.card) || isPreferenceCard(event.payload.card) || isPieceActionCard(event.payload.card) || isClearOutCard(event.payload.card) || isInspirationCard(event.payload.card) || isWishlistCard(event.payload.card) || isPictureCard(event.payload.card) || isTripDeleteCard(event.payload.card) || isPhotoEditCard(event.payload.card) || isPiecePhotoCard(event.payload.card) || isDaySuggestionsCard(event.payload.card) || isTripPlanCard(event.payload.card) || isBuyCheckCard(event.payload.card))) {
        turn.cards.push({ id: event.id, card: event.payload.card });
      }
      if (event.kind === 'error') turn.error = ERROR_CODES.find((code) => code === event.payload.code) ?? 'unknown';
      if (event.kind === 'turn_done' && (event.payload.status === 'stopped' || event.payload.status === 'interrupted')) turn.outcome = event.payload.status;
    }
    return result;
  }, [events]);

  const active = latest && ACTIVE.includes(latest.status);
  const pinnedConnection = chatId && (localChats.get(chatId) ?? chats.find(({ id }) => id === chatId))?.connection_kind;
  const connectionKind = pinnedConnection || newChatConnection(connections ?? []);
  const configured = connections?.some(({ kind, key_status }) => kind === connectionKind && (kind === 'own_key' || key_status === 'saved')) ?? false;
  const { data: harborwallCapabilities } = useQuery({
    queryKey: ['chat-harborwall-capabilities'],
    queryFn: ({ signal }) => api.get<{ images: boolean }>('/chats/harborwall-capabilities', { signal, cache: 'no-store' }),
    enabled: open && configured && connectionKind === 'harborwall',
    retry: false,
    meta: { toastsOwnErrors: true },
  });
  const canAddPhoto = connectionKind === 'own_key' || (
    connectionKind === 'harborwall' && harborwallCapabilities?.images === true
  );
  const errorCode = (code: ErrorCode) => translate(`errors.${connectionKind === 'harborwall' && code === 'service_down' ? 'harborwall_unreachable' : code}`);
  const configureLink = () => translate.rich('configure', {
    settings: (label) => <Link className="underline" href="/dashboard/settings/account" onClick={() => onOpenChange(false)}>{label}</Link>,
  });
  const toolStatus = (name: string) => {
    switch (name) {
      case 'search_closet': return translate('closet');
      case 'weather': return translate('weather');
      case 'recent_wears': return translate('recentWears');
      case 'suggestions_for_day': return translate('suggestions');
      case 'trips':
      case 'find_trips': return translate('trips');
      case 'my_rules': return translate('rules');
      default: return translate('looking');
    }
  };

  return <Dialog open={open} onOpenChange={onOpenChange} modal={mobile}>
    <DialogContent
      className={`left-0 top-0 flex h-[100dvh] w-full max-w-none translate-x-0 translate-y-0 flex-col gap-0 rounded-none p-0 ${mobile ? '' : 'left-auto right-0 w-[28rem]'} [&>button]:top-[calc(env(safe-area-inset-top)+0.625rem)] [&>button]:flex [&>button]:h-11 [&>button]:w-11 [&>button]:items-center [&>button]:justify-center`}
      style={mobile && viewport ? { top: viewport.top, height: viewport.height } : undefined}
      onInteractOutside={(event) => { if (!mobile) event.preventDefault(); }}
      aria-describedby={undefined}
      closeLabel={common('close')}
    >
      <header className="flex min-h-[calc(4rem+env(safe-area-inset-top))] items-center gap-2 border-b px-4 pr-16 pt-[env(safe-area-inset-top)]">
        <DialogTitle className="mr-auto">{translate('title')}</DialogTitle>
        <Button variant="ghost" onClick={() => selectChat(null)}>
          {translate('new')}
        </Button>
        <Button variant="ghost" onClick={() => { setHistory(!history); setDeleting(null); }}>
          {translate('history')}
        </Button>
      </header>
      {history ? <div className="flex-1 overflow-y-auto p-4" data-posthog-secret>
        {[...Array.from(localChats.values()).filter((chat) => !chats.some((saved) => saved.id === chat.id)), ...chats].map((chat) => <div key={chat.id} className="flex items-center border-b">
          <button type="button" className="min-h-11 flex-1 py-2 text-left" onClick={() => selectChat(chat.id, createdChats.current.has(chat.id) || chats.some((saved) => saved.id === chat.id))}>
            <span className="block truncate">{chat.first_message || translate('empty')}</span>
            {chat.last_message_at && <time className="text-sm text-muted-foreground">{new Date(chat.last_message_at).toLocaleString(locale)}</time>}
          </button>
          <Button variant="ghost" onClick={() => setDeleting(chat.id)}>{common('delete')}</Button>
        </div>)}
      </div> : <div
        ref={messagesRef}
        className="min-h-0 flex-1 space-y-4 overflow-y-auto p-4"
        data-posthog-secret
        onScroll={(event) => {
          const list = event.currentTarget;
          followMessages.current = list.scrollHeight - list.scrollTop - list.clientHeight <= SCROLL_END_TOLERANCE;
        }}
      >
        {turns.map((turn) => <div key={turn.id} className="space-y-2 whitespace-pre-wrap break-words">
          <div className="flex flex-wrap justify-end gap-2">{turn.photos.map((photoId) => <Photo key={photoId} kind="saved" path={`/chats/${chatId}/photos/${photoId}`} open={setLargePhoto} />)}</div>
          {turn.user && <p className="ml-auto w-fit max-w-[85%] rounded-2xl bg-muted px-4 py-2">{turn.user}</p>}
          {turn.answer && <p>{turn.answer}</p>}
          {turn.question && <p>{turn.question}</p>}
          {turn.cards.map(({ id, card }) => card.kind === 'photo_edit' ? <ChatPhotoEditCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'buy_check' ? <ChatBuyCheckCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'trip_plan' ? <ChatTripPlanCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'day_suggestions' ? <ChatDaySuggestionsCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'piece_photo_create' || card.kind === 'piece_photo_attach' || card.kind === 'wishlist_photo_create' ? <ChatPiecePhotoCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} photo={<Photo kind="saved" path={`/chats/${chatId}/photos/${card.photo_id}`} open={setLargePhoto} />} /> : card.kind === 'picture' ? <ChatPictureCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'outfit' ? <ChatOutfitCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'outfit_action' ? <ChatOutfitActionCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'preference_change' ? <ChatPreferenceCard key={id} id={id} card={card} /> : card.kind === 'piece_action' ? <ChatPieceActionCard key={id} id={id} card={card} /> : card.kind === 'clear_out' ? <ChatClearOutCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} /> : card.kind === 'inspiration_add' || card.kind === 'inspiration_delete' ? <ChatInspirationCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} photo={card.kind === 'inspiration_add' ? <Photo kind="saved" path={`/chats/${chatId}/photos/${card.photo_id}`} open={setLargePhoto} /> : undefined} /> : card.kind === 'wishlist_action' ? <ChatWishlistCard key={id} id={id} card={card} /> : card.kind === 'trip_delete' ? <ChatTripDeleteCard key={id} id={id} card={card} /> : <ChatLogCard key={id} id={id} card={card} onClose={() => onOpenChange(false)} />)}
          {active && latest?.id === turn.id && turn.tools.map((name, index) => (
            <p key={index} className="text-sm text-muted-foreground">{toolStatus(name)}</p>
          ))}
          {active && latest?.id === turn.id && <p role="status" className="text-sm text-muted-foreground">{translate('thinking')}</p>}
          {turn.outcome && <div>
            <p role="status" className="text-sm text-muted-foreground">{translate(turn.outcome)}</p>
            {turn.outcome === 'interrupted' && <Button variant="link" disabled={!configured || !!active || !!pending || preparingRetry} onClick={() => { void retry(turn); }}>{common('tryAgain')}</Button>}
          </div>}
          {turn.error && <div>
            <p role="alert">{errorCode(turn.error)}</p>
            {CHECK_SETTINGS.includes(turn.error) && <p>{configureLink()}</p>}
            {turn.error === 'not_configured' ? (
              <Button variant="link" onClick={() => selectChat(null)}>{translate('new')}</Button>
            ) : PHOTO_NEEDS_NEW_CHAT.includes(turn.error) && turn.photos.length > 0 ? (
              <Button variant="link" disabled={preparingRetry} onClick={() => { void retry(turn, 'new'); }}>{translate('new')}</Button>
            ) : turn.photos.length > 0 && PHOTO_NEEDS_EDIT.includes(turn.error) ? (
              <Button variant="link" disabled={!!active || !!pending || preparingRetry} onClick={() => { void retry(turn, 'edit'); }}>{common('edit')}</Button>
            ) : (
              <Button variant="link" disabled={!configured || !!active || !!pending || preparingRetry} onClick={() => { void retry(turn); }}>{common('tryAgain')}</Button>
            )}
          </div>}
        </div>)}
        {pending && !(pending.status === 'accepted' && turns.some((turn) => turn.id === pending.turnId)) && <div>
          <div className="flex flex-wrap justify-end gap-2">{pending.photos.map((photo, index) => <Photo key={index} kind="draft" file={photo} />)}</div>
          <p className="ml-auto w-fit max-w-[85%] whitespace-pre-wrap rounded-2xl bg-muted px-4 py-2">{pending.text}</p>
          <p role="status" className="text-sm text-muted-foreground">{translate('thinking')}</p>
          {pending.status === 'retrying' && <Button variant="link" onClick={() => cancelSend(pending.chatId, true)}>{common('cancel')}</Button>}
        </div>}
      </div>}
      {deleting && <div className="border-t p-4">
        <p>{translate('deleteQuestion')}</p>
        <div className="flex gap-2">
          <Button variant="destructive" onClick={async () => {
            const id = deleting;
            try {
              await cancelSend(id, false);
              try { await api.delete(`/chats/${id}`); }
              catch (failure) { if (!(failure instanceof ApiError && failure.status === 404)) throw failure; }
              createdChats.current.delete(id);
              setLocalChats((previous) => { const next = new Map(previous); next.delete(id); return next; });
              setDrafts((previous) => { const next = new Map(previous); next.delete(id); return next; });
              setPhotoDrafts((previous) => { const next = new Map(previous); next.delete(id); return next; });
              setSendErrors((previous) => { const next = new Map(previous); next.delete(id); return next; });
              if (currentChat.current === id) selectChat(null);
              setDeleting((current) => current === id ? null : current);
              void loadLists();
            } catch { setError(true); }
          }}>{common('delete')}</Button>
          <Button variant="ghost" onClick={() => setDeleting(null)}>{common('cancel')}</Button>
        </div>
      </div>}
      {(error || connectionsFailed) && <p role="alert" className="px-4 text-sm text-danger">{translate('networkError')}</p>}
      {sendError && <p role="alert" className="px-4 text-sm text-danger">
        {sendError.kind === 'connection' ? errorCode(sendError.code) : translate(sendError.key)}
      </p>}
      {sendError?.kind === 'connection' && PHOTO_NEEDS_NEW_CHAT.includes(sendError.code) && (
        <Button variant="link" onClick={startWithDraft}>{translate('new')}</Button>
      )}
      {sendError?.kind === 'connection' && CHECK_SETTINGS.includes(sendError.code) && (
        <p className="px-4">{configureLink()}</p>
      )}
      {(error || connectionsFailed) && !connections && <Button variant="link" onClick={() => { void reloadConnections(); void loadLists(); }}>{common('tryAgain')}</Button>}
      {connections && !configured && (
        <p className="p-4 pb-[max(1rem,env(safe-area-inset-bottom))]">
          {configureLink()}
        </p>
      )}
      {connectionKind === 'harborwall' && harborwallCapabilities?.images === false && <p className="px-4 text-sm text-muted-foreground">{translate('photosOwnKey')}</p>}
      {!!draftPhotos.length && <div className="flex flex-wrap gap-2 px-4" data-posthog-secret>
        {draftPhotos.map((photo, index) => <Photo key={index} kind="draft" file={photo} remove={() => {
          setPhotoDrafts((previous) => new Map(previous).set(chatId,
            draftPhotos.filter((_photo, position) => position !== index)));
        }} />)}
      </div>}
      {draftPhotos.length > MAX_PHOTOS && <p role="alert" className="px-4 text-sm text-danger">{translate('photoLimit')}</p>}
      {(!connections || configured || draft !== '' || draftPhotos.length > 0) && <form className="flex items-end gap-2 border-t p-4 pb-[max(1rem,env(safe-area-inset-bottom))]" onSubmit={(event) => { event.preventDefault(); send(draft, true); }}>
        {canAddPhoto && <label className="flex min-h-11 min-w-11 cursor-pointer items-center justify-center">
          <ImagePlus aria-hidden="true" />
          <input type="file" accept={`image/*,${ACCEPTED_IMAGE_INPUT}`} multiple className="sr-only"
            aria-label={translate('addPhoto')} disabled={!!pending || !!active || draftPhotos.length >= MAX_PHOTOS}
            onChange={(event) => {
              const files = Array.from(event.target.files ?? []);
              setPhotoDrafts((previous) => new Map(previous).set(chatId, [...draftPhotos, ...files].slice(0, MAX_PHOTOS)));
              event.target.value = '';
            }} />
        </label>}
        <Textarea
          ref={inputRef}
          rows={1}
          className="min-h-11 max-h-32 resize-none"
          aria-label={translate('message')}
          data-posthog-secret
          value={draft}
          onChange={(event) => setDraftFor(chatId, event.target.value)}
          onCompositionStart={() => { composing.current = true; }}
          onCompositionEnd={() => { composing.current = false; }}
          onKeyDown={(event) => {
            const phone = /iPhone|iPod|Android.+Mobile/i.test(navigator.userAgent)
              || (navigator.maxTouchPoints > 0 && Math.min(screen.width, screen.height) < PHONE_WIDTH_PX);
            if (!phone && event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing && !composing.current && event.keyCode !== 229) {
              event.preventDefault();
              send(draft, true);
            }
          }}
          disabled={!connections || !!pending || !!active}
        />
        {active ? (
          <Button type="button" onClick={async () => {
            try { await api.post(`/chats/${chatId}/turns/${latest.id}/stop`); }
            catch { setError(true); }
          }}>{translate('stop')}</Button>
        ) : <Button type="submit" disabled={!configured || !!pending || preparingRetry || draftPhotos.length > MAX_PHOTOS || (!draft.trim() && !draftPhotos.length)}>{translate('send')}</Button>}
      </form>}
      <Dialog open={!!largePhoto} onOpenChange={(value) => { if (!value) setLargePhoto(null); }}>
        <DialogContent data-posthog-secret aria-describedby={undefined}>
          <DialogTitle className="sr-only">{translate('openPhoto')}</DialogTitle>
          {largePhoto && <img src={largePhoto} alt="" className="max-h-[80dvh] w-full object-contain" />}
        </DialogContent>
      </Dialog>
    </DialogContent>
  </Dialog>;
}
