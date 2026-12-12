import AnswerPanel from "./AnswerPanel";
import {
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";
import {
  ArrowDownToLine,
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  Check,
  ChevronRight,
  Command,
  Copy,
  Database,
  FileText,
  Folder,
  GitBranch,
  HardDrive,
  Layers,
  LayoutDashboard,
  LoaderCircle,
  MessageSquare,
  Moon,
  Plus,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Sparkles,
  Sun,
  Upload,
  X,
  Mail,
  CalendarDays,
  NotebookText,
  CodeXml,
} from "lucide-react";
import {
  api,
  Conversation,
  date,
  dateTime,
  names,
  RecordItem,
  Result,
  Status,
  messageRole,
} from "./api";
import "./graph3d.css";
import { SourcesPanel, FullBackups } from "./SourcesPanel";
const WorkspacePage = lazy(() => import("./WorkspacePage"));
const GraphPage = lazy(() => import("./GraphPage"));

type Page =
  | "overview"
  | "search"
  | "library"
  | "sources"
  | "backups"
  | "graph"
  | "workspace";
const nav = [
  { id: "overview", name: "Обзор", icon: LayoutDashboard },
  { id: "graph", name: "Карта связей", icon: GitBranch },
  { id: "search", name: "Поиск", icon: Search },
  { id: "workspace", name: "Знания и задачи", icon: NotebookText },
  { id: "library", name: "Библиотека", icon: BookOpen },
  { id: "sources", name: "Источники", icon: Layers },
  { id: "backups", name: "Копии", icon: ShieldCheck },
] as const;
function Brand() {
  return (
    <svg viewBox="0 0 40 40" fill="none" aria-hidden="true">
      <path
        d="M12 29V11l16 18V11M7 20h26"
        stroke="currentColor"
        strokeWidth="1.5"
      />
      <circle cx="12" cy="11" r="3" fill="currentColor" />
      <circle cx="28" cy="29" r="3" fill="currentColor" />
      <circle cx="28" cy="11" r="3" fill="currentColor" />
      <circle cx="12" cy="29" r="3" fill="currentColor" />
    </svg>
  );
}
function SourceIcon({ source }: { source: string }) {
  return (
    <span className={"source-icon " + source}>
      {source === "codex" ? (
        <Command size={17} />
      ) : source === "claude" || source === "kimi" ? (
        <Sparkles size={17} />
      ) : ["gmail", "yandex_mail"].includes(source) ? (
        <Mail size={17} />
      ) : source === "calendar" ? (
        <CalendarDays size={17} />
      ) : source === "obsidian" ? (
        <NotebookText size={17} />
      ) : ["github", "gitlab", "opencode", "cursor"].includes(source) ? (
        <CodeXml size={17} />
      ) : (
        <MessageSquare size={17} />
      )}
    </span>
  );
}
function App() {
  const [page, setPage] = useState<Page>(() =>
    nav.some((n) => n.id === location.hash.slice(1).split("?")[0])
      ? (location.hash.slice(1).split("?")[0] as Page)
      : "overview",
  );
  useEffect(() => {
    if (location.hash.slice(1).split("?")[0] !== page)
      history.pushState(null, "", "#" + page);
  }, [page]);
  useEffect(() => {
    const sync = () =>
      setPage(
        nav.some((n) => n.id === location.hash.slice(1).split("?")[0])
          ? (location.hash.slice(1).split("?")[0] as Page)
          : "overview",
      );
    window.addEventListener("hashchange", sync);
    return () => window.removeEventListener("hashchange", sync);
  }, []);
  const [status, setStatus] = useState<Status | null>(null);
  const [storage, setStorage] = useState<"checking" | "connected" | "unavailable">("checking");
  const [error, setError] = useState("");
  const [toast, setToast] = useState("");
  const [query, setQuery] = useState("");
  const [source, setSource] = useState("");
  const [project, setProject] = useState("");
  const [mode, setMode] = useState<"hybrid" | "lexical">("hybrid");
  const [rerank, setRerank] = useState(false);
  const [results, setResults] = useState<Result[]>([]);
  const [recent, setRecent] = useState<RecordItem[]>([]);
  const [recentTotal, setRecentTotal] = useState(0);
  const [elapsed, setElapsed] = useState(0);
  const [searching, setSearching] = useState(false);
  const [semantic, setSemantic] = useState("");
  const [refinementStatus, setRefinementStatus] = useState("");
  const [reader, setReader] = useState<Conversation | null>(null);
  const [readerLoading, setReaderLoading] = useState(false);
  const [cardKind, setCardKind] = useState("note");
  const [target, setTarget] = useState<number | null>(null);
  const [pending, setPending] = useState(false);
  const [theme, setTheme] = useState(
    () => localStorage.getItem("brain-theme") || "light",
  );
  const searchInput = useRef<HTMLInputElement>(null);
  const fileInput = useRef<HTMLInputElement>(null);
  const version = useRef(0);
  const readerVersion = useRef(0);
  const busy =
    pending ||
    status?.job?.state === "running" ||
    status?.job?.state === "queued";
  const readerOpen = !!reader || readerLoading;
  useEffect(() => {
    if (!readerOpen) return;
    const previous = document.activeElement as HTMLElement | null;
    const overflow = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    const trap = (e: KeyboardEvent) => {
      if (e.key !== "Tab") return;
      const controls = [
        ...document.querySelectorAll<HTMLElement>(
          '.reader button:not(:disabled), .reader [tabindex="0"]',
        ),
      ];
      const first = controls[0],
        last = controls[controls.length - 1];
      if (e.shiftKey && document.activeElement === first) {
        e.preventDefault();
        last?.focus();
      } else if (!e.shiftKey && document.activeElement === last) {
        e.preventDefault();
        first?.focus();
      }
    };
    window.addEventListener("keydown", trap);
    return () => {
      document.body.style.overflow = overflow;
      window.removeEventListener("keydown", trap);
      previous?.focus();
    };
  }, [readerOpen]);
  useEffect(() => {
    document.documentElement.dataset.theme = theme;
    localStorage.setItem("brain-theme", theme);
  }, [theme]);
  const refreshing = useRef(false);
  const refresh = useCallback(async () => {
    if (refreshing.current) return;
    refreshing.current = true;
    try {
      setStatus(
        await api<Status>("/status", { signal: AbortSignal.timeout(180000) }),
      );
      setError("");
    } catch (e) {
      const error = e as Error;
      setError(
        error.name === "TimeoutError" || error.name === "AbortError"
          ? "Обновление состояния задержалось. Повторим автоматически."
          : error.message,
      );
    } finally {
      refreshing.current = false;
    }
  }, []);
  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), 10000);
    return () => clearInterval(timer);
  }, [refresh]);
  useEffect(() => {
    let active = true;
    async function checkStorage() {
      try {
        await api<Status["storage"]>("/storage", { signal: AbortSignal.timeout(8000) });
        if (active) setStorage("connected");
      } catch {
        if (active) setStorage("unavailable");
      }
    }
    void checkStorage();
    const timer = setInterval(() => void checkStorage(), 15000);
    return () => {
      active = false;
      clearInterval(timer);
    };
  }, []);
  useEffect(() => {
    if (!toast) return;
    const timer = setTimeout(() => setToast(""), 4500);
    return () => clearTimeout(timer);
  }, [toast]);
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "k") {
        e.preventDefault();
        setPage("search");
        searchInput.current?.focus();
      }
      if (e.key === "Escape") {
        readerVersion.current++;
        setReader(null);
        setReaderLoading(false);
      }
    };
    window.addEventListener("keydown", key);
    return () => window.removeEventListener("keydown", key);
  }, []);
  useEffect(() => {
    api<{ records: RecordItem[]; total: number }>(
      "/records?limit=50" + (source ? "&source=" + source : ""),
    )
      .then((r) => {
        setRecent(r.records);
        setRecentTotal(r.total);
      })
      .catch(() => {});
  }, [source, status?.records, status?.last_import?.at]);
  const indexRefresh = rerank ? undefined : status?.indexed;
  useEffect(() => {
    const current = ++version.current;
    if (query.trim().length < 2) {
      setResults([]);
      setSearching(false);
      return;
    }
    setSearching(true);
    const controller = new AbortController();
    const params = new URLSearchParams({
      q: query,
      source,
      project,
      rerank: String(rerank),
    });
    const run = async () => {
      try {
        const quick = await api<{
          results: Result[];
          elapsed_ms: number;
          semantic_status: string;
        }>("/search?" + params + "&mode=lexical", {
          signal: controller.signal,
        });
        if (version.current !== current) return;
        setResults(quick.results);
        setElapsed(quick.elapsed_ms);
        setSemantic("");
        setRefinementStatus("");
        if (mode === "hybrid") {
          const full = await api<{
            results: Result[];
            elapsed_ms: number;
            semantic_status: string;
            reranker_status?: string;
          }>("/search?" + params + "&mode=hybrid", {
            signal: controller.signal,
          });
          if (version.current !== current) return;
          setResults(full.results);
          setElapsed(full.elapsed_ms);
          setSemantic(full.semantic_status);
          setRefinementStatus(full.reranker_status || "unavailable");
        }
      } catch (e) {
        if ((e as Error).name !== "AbortError") setToast((e as Error).message);
      } finally {
        if (version.current === current) setSearching(false);
      }
    };
    const timer = setTimeout(() => void run(), rerank ? 900 : 220);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [query, source, project, mode, rerank, indexRefresh]);
  useEffect(() => {
    if (reader && target !== null)
      document
        .getElementById("message-" + target)
        ?.scrollIntoView({ block: "center", behavior: "smooth" });
  }, [reader, target]);
  async function openRecord(id: string, position = 0, revision = "") {
    const current = ++readerVersion.current;
    setReaderLoading(true);
    setTarget(position);
    try {
      const item = await api<Conversation>(
        `/records/${id}?offset=${Math.max(0, position - 4)}&revision=${revision}`,
      );
      if (current === readerVersion.current) setReader(item);
    } catch (e) {
      setToast((e as Error).message);
    } finally {
      if (current === readerVersion.current) setReaderLoading(false);
    }
  }
  useEffect(() => {
    const readLink = () => {
      const params = new URLSearchParams(location.hash.split("?")[1] || "");
      const rid = params.get("record");
      if (rid && /^[a-f0-9]{24}$/.test(rid))
        void openRecord(
          rid,
          Math.max(0, Number(params.get("position")) || 0),
          params.get("revision") || "",
        );
    };
    readLink();
    window.addEventListener("hashchange", readLink);
    return () => window.removeEventListener("hashchange", readLink);
  }, []);
  async function loadMore() {
    if (!reader || reader.next_offset === null) return;
    try {
      const more = await api<Conversation>(
        `/records/${reader.id}?offset=${reader.next_offset}&revision=${reader.revision}`,
      );
      setReader({ ...more, messages: [...reader.messages, ...more.messages] });
    } catch (e) {
      setToast((e as Error).message);
    }
  }
  async function job(path: string, body?: object) {
    setPending(true);
    try {
      await api(path, {
        method: "POST",
        body: body ? JSON.stringify(body) : undefined,
      });
      setToast("Задача запущена. Можно продолжать работу.");
      await refresh();
    } catch (e) {
      setToast((e as Error).message);
    } finally {
      setPending(false);
    }
  }
  async function upload(file?: File) {
    if (!file) return;
    setPending(true);
    try {
      const form = new FormData();
      form.append("file", file);
      await api("/uploads", { method: "POST", body: form });
      try {
        await api("/imports", {
          method: "POST",
          body: JSON.stringify({ source: "inbox" }),
        });
        setToast("Файл принят, импорт запущен");
      } catch {
        setToast("Файл сохранён. Автоимпорт повторится в следующем цикле.");
      }
      await refresh();
    } catch (e) {
      setToast((e as Error).message);
    } finally {
      setPending(false);
      if (fileInput.current) fileInput.current.value = "";
    }
  }
  const filtered = recent.filter((r) => !project || r.project === project);
  const cards = page === "overview" ? filtered.slice(0, 6) : filtered;
  async function moreRecords() {
    try {
      const next = await api<{ records: RecordItem[]; total: number }>(
        "/records?limit=50&offset=" +
          recent.length +
          (source ? "&source=" + source : ""),
      );
      setRecent((r) => [...r, ...next.records]);
      setRecentTotal(next.total);
    } catch (e) {
      setToast((e as Error).message);
    }
  }
  return (
    <div className="shell">
      <aside className="sidebar">
        <a
          className="brand"
          href="#"
          onClick={(e) => {
            e.preventDefault();
            setPage("overview");
          }}
        >
          <span className="brand-symbol">
            <Brand />
          </span>
          <span>
            second brain<small>ЛИЧНОЕ ПРОСТРАНСТВО</small>
          </span>
        </a>
        <button
          className="quick-search"
          onClick={() => {
            setPage("search");
            searchInput.current?.focus();
          }}
        >
          <Search size={16} />
          <span>Найти в памяти</span>
          <kbd>⌘ K</kbd>
        </button>
        <div className="nav-label">ПРОСТРАНСТВО</div>
        <nav aria-label="Основная навигация">
          {nav.map(({ id, name, icon: Icon }) => (
            <button
              key={id}
              aria-label={name}
              className={page === id ? "nav-item active" : "nav-item"}
              onClick={() => setPage(id)}
            >
              <Icon size={18} />
              <span>{name}</span>
              {id === "library" && status && <small>{status.records}</small>}
              {id === "backups" && status?.last_export?.verified && (
                <span className="tiny-dot" />
              )}
            </button>
          ))}
        </nav>
        <div className="nav-label projects-label">
          ПРОЕКТЫ <Folder size={13} />
        </div>
        <div className="project-nav">
          {status?.projects.slice(0, 6).map((p, i) => (
            <button
              key={p.project}
              onClick={() => {
                setProject(p.project);
                setQuery(p.project);
                setPage("search");
              }}
            >
              <span className={"project-dot dot-" + (i % 4)} />
              <span>{p.project}</span>
              <small>{p.records}</small>
            </button>
          ))}
          {status && !status.projects.length && (
            <p className="nav-hint">
              Проекты появятся после импорта разговоров
            </p>
          )}
        </div>
        <div className="sidebar-bottom">
          <div className="storage-indicator">
            <HardDrive size={17} />
            <div>
              <strong>Хранилище</strong>
              <small>
                {storage === "connected"
                  ? "Память подключена"
                  : storage === "checking"
                    ? "Проверяем хранилище"
                    : "Не удалось проверить хранилище"}
              </small>
            </div>
            <span className={"tiny-dot " + (storage !== "connected" ? "warning" : "")} />
          </div>
          <div className="profile">
            <span className="avatar">SB</span>
            <div>
              <strong>Личная память</strong>
              <small>На твоём устройстве</small>
            </div>
            <button
              className="icon-button"
              aria-label="Сменить тему"
              onClick={() => setTheme(theme === "light" ? "dark" : "light")}
            >
              {theme === "light" ? <Moon size={17} /> : <Sun size={17} />}
            </button>
          </div>
        </div>
      </aside>
      <div className="workspace">
        <header className="topbar">
          <div className="breadcrumb">
            Пространство <ChevronRight size={13} />
            <strong>{nav.find((n) => n.id === page)?.name}</strong>
          </div>
          <div className="top-actions">
            <span className="local-badge">
              <span className="tiny-dot" />
              Локально и приватно
            </span>
            <button
              className="button small"
              disabled={!!busy}
              onClick={() => void job("/imports", { source: "all" })}
            >
              {busy ? (
                <LoaderCircle className="spin" size={15} />
              ) : (
                <Plus size={15} />
              )}
              Импортировать
            </button>
          </div>
        </header>
        <main className={page === "graph" ? "graph-main" : ""}>
          {page === "graph" && (
            <Suspense
              fallback={
                <div className="graph3d-loading">Загружаем 3D-карту…</div>
              }
            >
              <GraphPage
                theme={theme}
                onRecord={(id, position) => void openRecord(id, position)}
                onProject={(p) => {
                  setProject(p);
                  setQuery(p);
                  setPage("search");
                }}
              />
            </Suspense>
          )}
          {error && (
            <div className="error-banner" role="alert">
              <HardDrive size={18} />
              <div>
                <strong>Память временно недоступна</strong>
                <p>{error}</p>
              </div>
            </div>
          )}
          {(page === "overview" || page === "search") && (
            <>
              <section
                className={"intro " + (page === "search" ? "compact" : "")}
              >
                <div className="eyebrow">
                  <span />
                  ТВОЯ ПАМЯТЬ. В ОДНОМ МЕСТЕ.
                </div>
                <h1>
                  {page === "overview" ? (
                    <>
                      Всё связано.
                      <br />
                      <span>Всё можно найти.</span>
                    </>
                  ) : (
                    "Что хочешь вспомнить?"
                  )}
                </h1>
                <p>Разговоры, решения и идеи — с контекстом, который важен.</p>
                <div className="orbit-art" aria-hidden="true">
                  <div className="orbit o1" />
                  <div className="orbit o2" />
                  <div className="orbit o3" />
                  <div className="orbit-center">
                    <Brand />
                  </div>
                  <span className="orbit-node n1">
                    <MessageSquare size={19} />
                  </span>
                  <span className="orbit-node n2">
                    <GitBranch size={17} />
                  </span>
                  <span className="orbit-node n3">
                    <FileText size={18} />
                  </span>
                </div>
              </section>
              <section className="search-box">
                <div className="search-field">
                  <Search size={22} />
                  <input
                    ref={searchInput}
                    aria-label="Поиск по памяти"
                    value={query}
                    onChange={(e) => setQuery(e.target.value)}
                    placeholder="Спроси о прошлом. Или найди точную деталь…"
                  />
                  {searching ? (
                    <LoaderCircle size={18} className="spin" />
                  ) : query ? (
                    <button
                      className="icon-button"
                      aria-label="Очистить поиск"
                      onClick={() => setQuery("")}
                    >
                      <X size={17} />
                    </button>
                  ) : (
                    <kbd>⌘ K</kbd>
                  )}
                </div>
                <div className="search-controls">
                  <span>
                    <Sparkles size={13} />
                    {mode === "hybrid"
                      ? "По словам и по смыслу"
                      : "Точное совпадение слов"}
                  </span>
                  <button
                    onClick={() =>
                      setMode(mode === "hybrid" ? "lexical" : "hybrid")
                    }
                    aria-pressed={mode === "hybrid"}
                  >
                    <SlidersHorizontal size={13} />
                    {mode === "hybrid" ? "Гибридный" : "По словам"}
                  </button>
                  {mode === "hybrid" && (
                    <button
                      aria-pressed={rerank}
                      onClick={() => setRerank(!rerank)}
                      title="Дополнительная локальная проверка найденных фрагментов; занимает больше времени"
                    >
                      {rerank ? "Уточнённый порядок" : "Уточнить порядок"}
                    </button>
                  )}
                </div>
              </section>
              {rerank &&
                mode === "hybrid" &&
                ["not_installed", "unavailable"].includes(refinementStatus) && (
                  <p className="note" role="status">
                    Уточнение порядка сейчас недоступно. Показан обычный
                    гибридный поиск.
                  </p>
                )}
              {query.trim() && (
                <AnswerPanel
                  question={query}
                  initialProject={project}
                  projects={status?.projects.map((p) => p.project) || []}
                  provider={status?.generation_provider}
                />
              )}
              <div className="filters">
                <button
                  className={!source ? "chip selected" : "chip"}
                  onClick={() => setSource("")}
                >
                  Все источники
                </button>
                {status?.sources.map((s) => (
                  <button
                    key={s.source}
                    className={source === s.source ? "chip selected" : "chip"}
                    onClick={() => setSource(s.source)}
                  >
                    {names[s.source] || s.source}
                    <small>{s.records}</small>
                  </button>
                ))}
                {project && (
                  <button
                    className="chip selected"
                    onClick={() => setProject("")}
                  >
                    <Folder size={12} />
                    {project}
                    <X size={12} />
                  </button>
                )}
              </div>
            </>
          )}
          {page === "overview" && !query && (
            <>
              {!status && storage === "connected" && (
                <p className="note" role="status">
                  Хранилище подключено. Загружаем статистику…
                </p>
              )}
              <div className="metrics" aria-busy={!status}>
                <Metric
                  label="Записей в памяти"
                  value={status?.records}
                  icon={<MessageSquare size={18} />}
                />
                <Metric
                  label="Проектов связано"
                  value={status?.projects.length}
                  icon={<Folder size={18} />}
                />
                <Metric
                  label="Фрагментов для поиска"
                  value={status?.chunks}
                  icon={<Database size={18} />}
                />
                <div className="metric">
                  <span className="metric-icon">
                    <Sparkles size={18} />
                  </span>
                  <span className="metric-value">
                    {status
                      ? status.chunks
                        ? Math.round((status.indexed / status.chunks) * 100)
                        : 0
                      : "—"}
                    {status && <small>%</small>}
                  </span>
                  <span className="metric-label">Готово к поиску по смыслу</span>
                  <div className="mini-progress">
                    <i
                      style={{
                        width: `${status?.chunks ? (status.indexed / status.chunks) * 100 : 0}%`,
                      }}
                    />
                  </div>
                </div>
              </div>
            </>
          )}
          {page === "overview" && !query && (
            <button className="graph-entry" onClick={() => setPage("graph")}>
              <span>
                <GitBranch size={20} />
              </span>
              <div>
                <strong>Карта твоей памяти — в 3D</strong>
                <small>
                  Вращай, приближай и исследуй связи между разговорами.
                </small>
              </div>
              <ArrowUpRight size={17} />
            </button>
          )}
          {(page === "overview" || page === "search" || page === "library") && (
            <section className="records-section">
              <div className="section-heading">
                <div>
                  {page === "library" && (
                    <div className="eyebrow">ЛИЧНАЯ БИБЛИОТЕКА</div>
                  )}
                  <h2>
                    {query
                      ? "Найдено в твоей памяти"
                      : page === "library"
                        ? "Библиотека"
                        : "Недавние записи"}
                    <small>{query ? results.length : cards.length}</small>
                  </h2>
                </div>
                {query ? (
                  <span className="timing">
                    {searching
                      ? "Уточняем по смыслу…"
                      : `${elapsed.toFixed(0)} мс`}
                  </span>
                ) : (
                  <button
                    className="text-button"
                    onClick={() => {
                      setPage(page === "library" ? "sources" : "library");
                      setQuery("");
                    }}
                  >
                    {page === "library"
                      ? "Добавить источник"
                      : "Вся библиотека"}
                    <ArrowUpRight size={14} />
                  </button>
                )}
              </div>
              {page === "library" && (
                <p className="section-description">
                  Оригинальные тексты сохранены полностью. Открой разговор,
                  чтобы прочитать его с контекстом.
                </p>
              )}
              {query && semantic === "index_pending" && (
                <div className="note">
                  <Sparkles size={15} />
                  Пока ищем по словам. Построй смысловой индекс в разделе
                  «Источники».
                </div>
              )}
              {query && semantic === "unavailable" && (
                <div className="note">
                  Смысловой поиск временно недоступен. Показаны совпадения по
                  словам.
                </div>
              )}
              <div className="record-list">
                {query
                  ? results.map((r) => (
                      <button
                        className="record-card result-card"
                        key={r.id}
                        onClick={() => void openRecord(r.record_id, r.position)}
                      >
                        <SourceIcon source={r.source} />
                        <div className="record-content">
                          <div className="record-meta">
                            <span>{names[r.source] || r.source}</span>
                            <span>·</span>
                            <span>{r.project || "Без проекта"}</span>
                            <span className="record-date">
                              {date(r.updated_at)}
                            </span>
                          </div>
                          <h3>{r.title}</h3>
                          <p className="excerpt">
                            {r.text.slice(0, 350)}
                            {r.text.length > 350 ? "…" : ""}
                          </p>
                          <div className="match-tags">
                            {r.via.includes("lexical") && (
                              <span>Совпадение слов</span>
                            )}
                            {r.via.includes("semantic") && (
                              <span className="semantic-tag">
                                <Sparkles size={10} />
                                Близко по смыслу
                              </span>
                            )}
                          </div>
                        </div>
                        <ArrowUpRight size={16} className="card-arrow" />
                      </button>
                    ))
                  : cards.map((r) => (
                      <button
                        className="record-card"
                        key={r.id}
                        onClick={() => void openRecord(r.id)}
                      >
                        <SourceIcon source={r.source} />
                        <div className="record-content">
                          <div className="record-meta">
                            <span>{names[r.source] || r.source}</span>
                            <span>·</span>
                            <span>{r.project || "Без проекта"}</span>
                          </div>
                          <h3>{r.title}</h3>
                          <div className="record-footer">
                            <span>
                              <MessageSquare size={12} />
                              {r.message_count} сообщений
                            </span>
                            <span>{date(r.updated_at)}</span>
                          </div>
                        </div>
                        <ArrowUpRight size={16} className="card-arrow" />
                      </button>
                    ))}
              </div>
              {page === "library" && recent.length < recentTotal && (
                <button
                  className="button load-more"
                  onClick={() => void moreRecords()}
                >
                  Ещё разговоры
                  <ArrowDownToLine size={14} />
                </button>
              )}
              {(query ? results.length === 0 : status && cards.length === 0) && (
                <div className="empty">
                  <div className="empty-symbol">
                    <Layers size={28} />
                  </div>
                  <h3>
                    {query
                      ? "Здесь пока нет совпадений"
                      : "Память начинается с первого разговора"}
                  </h3>
                  <p>
                    {query
                      ? "Попробуй другие слова или выбери все источники."
                      : "Импортируй локальные чаты Codex и Claude Code или загрузи файл экспорта."}
                  </p>
                  {!query && (
                    <button
                      className="button primary"
                      disabled={!!busy}
                      onClick={() => void job("/imports", { source: "all" })}
                    >
                      Импортировать разговоры
                      <ArrowRight size={16} />
                    </button>
                  )}
                </div>
              )}
            </section>
          )}
          {page === "overview" && !query && (
            <div className="bottom-grid">
              <div className="quiet-card">
                <span className="eyebrow">КОНТЕКСТ ОСТАЁТСЯ С ТОБОЙ</span>
                <h3>
                  Найди не только ответ.
                  <br />
                  Вспомни, как к нему пришли.
                </h3>
                <p>
                  Каждый результат ведёт к исходному разговору. Без потерянных
                  уточнений и обрезанных сообщений.
                </p>
                <button
                  className="text-button"
                  onClick={() => setPage("search")}
                >
                  Открыть поиск
                  <ArrowRight size={14} />
                </button>
              </div>
              <div className="quiet-card source-summary">
                <div className="section-heading">
                  <h3>Источники памяти</h3>
                  <button
                    className="icon-button"
                    aria-label="Открыть источники"
                    onClick={() => setPage("sources")}
                  >
                    <ArrowUpRight size={16} />
                  </button>
                </div>
                {status?.sources.map((s) => (
                  <div className="source-summary-row" key={s.source}>
                    <SourceIcon source={s.source} />
                    <span>{names[s.source] || s.source}</span>
                    <div className="source-bar">
                      <i
                        style={{
                          width: `${(s.records / Math.max(status.records, 1)) * 100}%`,
                        }}
                      />
                    </div>
                    <strong>{s.records}</strong>
                  </div>
                ))}
                {status && !status.sources.length && (
                  <p>Подключённые источники появятся после первого импорта.</p>
                )}
              </div>
            </div>
          )}
          {page === "workspace" && (
            <Suspense fallback={<p>Загружаем знания…</p>}>
              <WorkspacePage
                status={status}
                onRecord={(id, position, revision) =>
                  void openRecord(id, position, revision)
                }
                onMessage={setToast}
              />
            </Suspense>
          )}
          {page === "sources" && (
            <>
              <PageHeading
                eyebrow="ПОДКЛЮЧЕНИЯ"
                title="Источники памяти"
                description="Твои разговоры собираются локально. Для каждого источника — понятная история и состояние."
              />
              <SourcesPanel
                busy={!!busy}
                onImport={(source) => void job("/imports", { source })}
                onUpload={() => fileInput.current?.click()}
                onMessage={setToast}
              />
              <div className="index-panel">
                <div className="index-title">
                  <span className="index-orb">
                    <Sparkles size={24} />
                  </span>
                  <div>
                    <h2>Поиск, который понимает смысл</h2>
                    <p>
                      Эмбеддинги рассчитываются на этом устройстве. Тексты не
                      отправляются внешней модели.
                    </p>
                  </div>
                </div>
                <div className="index-details">
                  <div>
                    <span>Готово фрагментов</span>
                    <strong>
                      {status?.indexed.toLocaleString("ru-RU") || 0}{" "}
                      <small>
                        / {status?.chunks.toLocaleString("ru-RU") || 0}
                      </small>
                    </strong>
                  </div>
                  <button
                    className="button primary"
                    disabled={!!busy || !status?.chunks}
                    onClick={() => void job("/index")}
                  >
                    <Sparkles size={15} />
                    Обновить индекс
                  </button>
                </div>
                <div className="progress-track">
                  <i
                    style={{
                      width: `${status?.chunks ? (status.indexed / status.chunks) * 100 : 0}%`,
                    }}
                  />
                </div>
                <p className="fine-print">
                  Первый запуск загружает модель. Индекс строится порциями,
                  новые тексты доступны по словам сразу.
                </p>
              </div>
            </>
          )}
          {page === "backups" && (
            <>
              <PageHeading
                eyebrow="СОХРАННОСТЬ"
                title="Память, которую можно вернуть"
                description="Тексты в GitHub и полные зашифрованные снимки памяти."
              />
              <div className="backup-hero">
                <div className="backup-emblem">
                  <ShieldCheck size={40} />
                </div>
                <div>
                  <span className="eyebrow">GITHUB · ТОЛЬКО ТЕКСТЫ</span>
                  <h2>
                    {status?.last_export?.verified
                      ? "Отправка подтверждена"
                      : "Текстовая копия"}
                  </h2>
                  <p>{status?.github_repo || "Репозиторий ещё не настроен"}</p>
                  <span className="backup-date">
                    Последний снимок: {dateTime(status?.last_export?.at)}
                  </span>
                </div>
                <button
                  className="button primary"
                  disabled={!!busy || !status?.records}
                  onClick={() =>
                    void job("/exports", { push: !!status?.github_repo })
                  }
                >
                  <GitBranch size={16} />
                  Создать копию
                </button>
              </div>
              <div className="backup-facts">
                <div>
                  <FileText size={20} />
                  <h3>Читаемые тексты</h3>
                  <p>
                    Разговоры, их версии и список файлов. Секреты известных
                    форматов маскируются при экспорте.
                  </p>
                </div>
                <div>
                  <GitBranch size={20} />
                  <h3>Проверенная отправка</h3>
                  <p>
                    После отправки сравниваем локальный и удалённый коммиты.
                    Неотправленные изменения повторяются.
                  </p>
                </div>
                <div>
                  <HardDrive size={20} />
                  <h3>Без бинарных файлов</h3>
                  <p>
                    Вложения, ключи и поисковые индексы остаются вне GitHub.
                    Оригиналы включены в полные зашифрованные снимки ниже.
                  </p>
                </div>
              </div>
              <div className="note">
                <ShieldCheck size={16} />
                {status?.auto_push
                  ? `Автокопирование текстов включено: каждые ${Math.round(status.interval / 60)} минут при доступном диске и сети.`
                  : "Автоотправка пока выключена. Ручной экспорт доступен; настройка хранится локально."}
              </div>
              {status?.last_export && (
                <dl className="export-details">
                  <dt>Текстовых файлов</dt>
                  <dd>{status.last_export.files}</dd>
                  <dt>Коммит</dt>
                  <dd>{status.last_export.commit.slice(0, 12)}</dd>
                  <dt>Удалённая копия</dt>
                  <dd>
                    {status.last_export.verified
                      ? "Подтверждена"
                      : "Только локальный снимок"}
                  </dd>
                </dl>
              )}
              <FullBackups
                busy={!!busy}
                onBackup={() => void job("/backups")}
              />
            </>
          )}
          {page !== "graph" && status?.job && (
            <div
              className={
                "job-status " + (status.job.state === "error" ? "failed" : "")
              }
              role="status"
            >
              {busy ? (
                <LoaderCircle size={15} className="spin" />
              ) : status.job.state === "error" ? (
                <X size={15} />
              ) : (
                <Check size={15} />
              )}
              <span>
                {busy
                  ? {
                      import: "Обновляем память",
                      index: "Строим смысловой индекс",
                      export: "Сохраняем текстовую копию",
                      backup: "Создаём полные зашифрованные копии",
                    }[status.job.kind] || "Обрабатываем"
                  : status.job.state === "error"
                    ? "Последняя задача завершилась с ошибкой. Можно повторить."
                    : "Последняя задача завершена"}
                {busy && status.job.indexed !== undefined
                  ? ` · ${status.job.indexed} / ${status.job.total}`
                  : ""}
                {busy && status.job.scanned !== undefined
                  ? ` · проверено ${status.job.scanned}`
                  : ""}
              </span>
            </div>
          )}
          {page !== "graph" && (
            <footer>
              <span>
                second brain <span className="footer-dot">·</span> память с
                контекстом
              </span>
              <span>Локальное приложение · 0.4</span>
            </footer>
          )}
        </main>
      </div>
      <input
        type="file"
        ref={fileInput}
        accept=".json,.zip"
        className="visually-hidden"
        onChange={(e) => void upload(e.target.files?.[0])}
        aria-label="Файл экспорта чатов"
      />
      {(reader || readerLoading) && (
        <div
          className="reader-backdrop"
          onClick={() => {
            readerVersion.current++;
            setReader(null);
            setReaderLoading(false);
          }}
        >
          <aside
            className="reader"
            role="dialog"
            aria-modal="true"
            aria-label="Оригинал записи"
            onClick={(e) => e.stopPropagation()}
          >
            <div className="reader-top">
              <span>
                <BookOpen size={15} />
                ОРИГИНАЛ ЗАПИСИ
              </span>
              <button
                autoFocus
                className="icon-button"
                aria-label="Закрыть оригинал"
                onClick={() => {
                  readerVersion.current++;
                  setReader(null);
                  setReaderLoading(false);
                }}
              >
                <X size={20} />
              </button>
            </div>
            {readerLoading ? (
              <div className="empty">
                <LoaderCircle className="spin" />
              </div>
            ) : (
              reader && (
                <>
                  <div className="reader-heading">
                    <SourceIcon source={reader.source} />
                    <h2>{reader.title}</h2>
                    {reader.historical && (
                      <p className="note">
                        Историческая версия источника. Проверь актуальное
                        состояние перед действиями.
                      </p>
                    )}
                    <div className="record-meta">
                      <span>{names[reader.source] || reader.source}</span>
                      <span>·</span>
                      <span>{reader.project || "Без проекта"}</span>
                      <span>·</span>
                      <span>{reader.message_count} сообщений</span>
                    </div>
                  </div>
                  <div className="messages">
                    {reader.messages[0]?.position > 0 && (
                      <button
                        className="text-button"
                        onClick={() =>
                          void openRecord(reader.id, 0, reader.revision)
                        }
                      >
                        Прочитать с начала
                        <ArrowRight size={14} />
                      </button>
                    )}
                    {!reader.historical && (
                      <AnswerPanel
                        question=""
                        initialProject={reader.project}
                        recordId={reader.id}
                        recordRevision={reader.revision}
                        provider={status?.generation_provider}
                      />
                    )}
                    {reader.messages.map((m) => (
                      <article
                        key={m.position}
                        id={"message-" + m.position}
                        className={
                          "message " + (m.position === target ? "target" : "")
                        }
                      >
                        <div className="message-label">
                          <span>{messageRole(m.role)}</span>
                          <time>{date(m.timestamp)}</time>
                          <select
                            aria-label="Тип новой карточки"
                            value={cardKind}
                            onChange={(e) => setCardKind(e.target.value)}
                          >
                            <option value="note">Заметка</option>
                            <option value="decision">Решение</option>
                            <option value="task">Задача</option>
                            <option value="preference">Предпочтение</option>
                            <option value="hypothesis">Гипотеза</option>
                            <option value="status">Проверка</option>
                          </select>
                          <button
                            className="text-button"
                            onClick={async () => {
                              const selection =
                                window.getSelection()?.toString() || "";
                              const quote =
                                selection && m.text.includes(selection)
                                  ? selection
                                  : m.text;
                              if (quote.length > 4000) {
                                setToast(
                                  "Выдели нужную цитату до 4000 символов",
                                );
                                return;
                              }
                              try {
                                await api("/workspace/cards", {
                                  method: "POST",
                                  body: JSON.stringify({
                                    record_id: reader.id,
                                    revision: reader.revision,
                                    position: m.position,
                                    quote,
                                    kind: cardKind,
                                  }),
                                });
                                setToast(
                                  "Карточка создана. Проверь её в разделе «Знания и задачи».",
                                );
                              } catch (e) {
                                setToast((e as Error).message);
                              }
                            }}
                          >
                            В карточку
                          </button>
                          <button
                            className="icon-button"
                            aria-label="Скопировать сообщение"
                            onClick={() => {
                              void navigator.clipboard
                                .writeText(m.text)
                                .then(() => setToast("Сообщение скопировано"))
                                .catch(() =>
                                  setToast("Не удалось скопировать"),
                                );
                            }}
                          >
                            <Copy size={13} />
                          </button>
                        </div>
                        <pre>{m.text}</pre>
                      </article>
                    ))}
                    {reader.next_offset !== null && (
                      <button
                        className="button"
                        onClick={() => void loadMore()}
                      >
                        Читать дальше
                        <ArrowDownToLine size={15} />
                      </button>
                    )}
                  </div>
                </>
              )
            )}
          </aside>
        </div>
      )}
      {toast && (
        <div className="toast" role="status">
          {toast}
          <button
            className="icon-button"
            aria-label="Закрыть уведомление"
            onClick={() => setToast("")}
          >
            <X size={14} />
          </button>
        </div>
      )}
    </div>
  );
}
function Metric({
  label,
  value,
  icon,
}: {
  label: string;
  value?: number;
  icon: React.ReactNode;
}) {
  return (
    <div className="metric">
      <span className="metric-icon">{icon}</span>
      <span className="metric-value">{value?.toLocaleString("ru-RU") ?? "—"}</span>
      <span className="metric-label">{label}</span>
    </div>
  );
}
function PageHeading({
  eyebrow,
  title,
  description,
}: {
  eyebrow: string;
  title: string;
  description: string;
}) {
  return (
    <div className="page-heading">
      <div className="eyebrow">{eyebrow}</div>
      <h1>{title}</h1>
      <p>{description}</p>
    </div>
  );
}
export default App;
