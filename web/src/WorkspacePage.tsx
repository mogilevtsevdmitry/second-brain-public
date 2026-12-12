import { useCallback, useEffect, useRef, useState } from "react";
import { api, dateTime, Status } from "./api";
import { ArrowUpRight, Check, Copy, Link2, RefreshCw, X } from "lucide-react";
import "./workspace.css";

type Evidence = {
  record_id: string;
  revision: string;
  position: number;
  quote: string;
  active: boolean;
  title: string;
  source: string;
  role: string;
  event_at: string;
  exclusion_reason?: string | null;
};
type Card = {
  id: string;
  version: string;
  suggested_status: string;
  project: string;
  project_id: string;
  kind: string;
  text: string;
  status: string;
  stale: boolean;
  stale_reason?: string;
  superseded: boolean;
  reviewed_at: string | null;
  due_date: string | null;
  due_date_ambiguous?: boolean;
  assignee?: string | null;
  assignee_ambiguous?: boolean;
  local_model_suggested?: boolean;
  evidence: Evidence[];
  keywords: string[];
};
type Cards = {
  cards: Card[];
  total: number;
  next_offset: number | null;
  relations: {
    id: string;
    source_id: string;
    target_id: string;
    kind: string;
    active: boolean;
  }[];
};
type Week = {
  scan_truncated?: boolean;
  start: string;
  end_exclusive: string;
  week: Card[];
  overdue: Card[];
  unscheduled: Card[];
  candidates: Card[];
};
const kinds: Record<string, string> = {
  decision: "Решение",
  task: "Задача",
  preference: "Предпочтение",
  hypothesis: "Гипотеза",
  status: "Проверка",
  note: "Заметка",
};
const states: Record<string, string> = {
  candidate: "Нужна проверка",
  confirmed: "Подтверждено",
  rejected: "Отклонено",
  open: "Открыта",
  done: "Выполнена",
  cancelled: "Отменена",
};
const relationNames: Record<string, string> = {
  supports: "Подтверждает",
  supersedes: "Заменяет решение",
  resolves: "Устраняет проблему",
  arose_from: "Возникло из",
};
export default function WorkspacePage({
  status,
  onRecord,
  onMessage,
}: {
  status: Status | null;
  onRecord: (id: string, position?: number, revision?: string) => void;
  onMessage: (s: string) => void;
}) {
  const [tab, setTab] = useState("cards");
  const [project, setProject] = useState("");
  const [kind, setKind] = useState("");
  const [filter, setFilter] = useState("");
  const [q, setQ] = useState("");
  const [history, setHistory] = useState(false);
  const [data, setData] = useState<Cards>({
    cards: [],
    total: 0,
    next_offset: null,
    relations: [],
  });
  const [week, setWeek] = useState<Week | null>(null);
  const [start, setStart] = useState("");
  const [context, setContext] = useState("");
  const [candidates, setCandidates] = useState(false);
  const [budget, setBudget] = useState(12000);
  const [progress, setProgress] = useState<{
    processed_records: number;
    total_records: number;
    pending_records: number;
  } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [offset, setOffset] = useState(0);
  const [selected, setSelected] = useState("");
  const [target, setTarget] = useState("");
  const [relation, setRelation] = useState("supports");
  const [projects, setProjects] = useState<
    { id: string; name: string; aliases: string[] }[]
  >([]);
  const [mergeExisting, setMergeExisting] = useState(false);
  const [alias, setAlias] = useState("");
  const request = useRef(0);
  const load = useCallback(async () => {
    const version = ++request.current;
    try {
      const params = new URLSearchParams({
        project,
        kind,
        status: filter,
        q,
        include_stale: String(history),
        offset: String(offset),
      });
      const [cards, registry, coverage] = await Promise.all([
        api<Cards>("/workspace?" + params),
        api<{ projects: typeof projects }>("/workspace/projects"),
        api<{
          processed_records: number;
          total_records: number;
          pending_records: number;
        }>("/workspace/progress"),
      ]);
      if (version !== request.current) return;
      setData(cards);
      setProgress(coverage);
      setProjects(registry.projects);
      setError("");
      if (tab === "week") {
        const week = await api<Week>(
          "/workspace/week?" +
            new URLSearchParams({ project, ...(start ? { start } : {}) }),
        );
        if (version === request.current) setWeek(week);
      }
    } catch (e) {
      if (version === request.current) setError((e as Error).message);
    }
  }, [project, kind, filter, q, history, offset, tab, start]);
  useEffect(() => {
    const timer = setTimeout(() => void load(), 200);
    const refresh = setInterval(() => void load(), 15000);
    return () => {
      clearTimeout(timer);
      clearInterval(refresh);
      request.current++;
    };
  }, [load]);
  useEffect(() => {
    setOffset(0);
    setContext("");
    setSelected("");
    setTarget("");
  }, [project, kind, filter, q, history]);
  async function action(fn: () => Promise<unknown>) {
    setBusy(true);
    setError("");
    try {
      await fn();
      await load();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const options = Array.from(
    new Set([
      ...(status?.projects.map((p) => p.project) || []),
      ...projects.map((p) => p.name),
    ]),
  );
  function tile(c: Card) {
    return (
      <article
        className={"knowledge-card " + (c.stale ? "is-stale" : "")}
        key={c.id}
      >
        <div className="knowledge-meta">
          {c.local_model_suggested && <span>Предложено моделью</span>}
          {c.assignee && <span>Ответственный: {c.assignee}</span>}
          {c.assignee_ambiguous && (
            <span>В источниках разные ответственные · нужна проверка</span>
          )}
          <span>{kinds[c.kind]}</span>
          <span>{c.project}</span>
          <span className={"knowledge-state " + c.status}>
            {c.stale ? "Архивная карточка" : states[c.status]}
            {c.superseded ? " · заменено" : ""}
          </span>
        </div>
        <p className="knowledge-quote">{c.text}</p>
        <div className="knowledge-meta">
          {c.due_date ? (
            <span>Срок: {c.due_date}</span>
          ) : c.kind === "task" ? (
            <span>
              {c.due_date_ambiguous
                ? "В источниках разные сроки · нужна проверка"
                : "Срок не указан"}
            </span>
          ) : null}
          <span>
            {c.reviewed_at && c.status !== "candidate"
              ? "Проверено " + dateTime(c.reviewed_at)
              : "Автоматическая карточка не подтверждает факт"}
          </span>
        </div>
        <details>
          <summary>Основания · {c.evidence.length}</summary>
          {c.evidence.map((e, i) => (
            <div className="knowledge-evidence" key={i}>
              <button
                className="text-button"
                onClick={() => onRecord(e.record_id, e.position, e.revision)}
              >
                {e.title || e.record_id}
                <ArrowUpRight size={13} />
              </button>
              <small>
                {e.source} · {e.role || "источник"} · сообщение {e.position + 1}{" "}
                ·{" "}
                {e.active
                  ? "текущая версия"
                  : e.exclusion_reason
                    ? "исключено новым обработчиком"
                    : "старая версия"}{" "}
                · {dateTime(e.event_at)}
              </small>
              <blockquote>{e.quote}</blockquote>
              <small>Ревизия {e.revision.slice(0, 12)}</small>
            </div>
          ))}
        </details>
        {!c.stale && (
          <div className="knowledge-actions">
            {c.status === "candidate" && (
              <>
                <button
                  className="button"
                  disabled={busy}
                  onClick={() =>
                    void action(() =>
                      api("/workspace/cards/" + c.id + "/review", {
                        method: "POST",
                        body: JSON.stringify({
                          expected_version: c.version,
                          status: c.suggested_status,
                        }),
                      }),
                    )
                  }
                >
                  <Check size={14} />
                  {c.suggested_status === "done"
                    ? "Подтвердить выполнение"
                    : "Подтвердить"}
                </button>
                <button
                  className="text-button"
                  disabled={busy}
                  onClick={() =>
                    void action(() =>
                      api("/workspace/cards/" + c.id + "/review", {
                        method: "POST",
                        body: JSON.stringify({
                          expected_version: c.version,
                          status: "rejected",
                        }),
                      }),
                    )
                  }
                >
                  <X size={14} />
                  Отклонить
                </button>
              </>
            )}
            {c.kind === "task" && c.status === "open" && (
              <>
                <button
                  className="button"
                  disabled={busy}
                  onClick={() =>
                    void action(() =>
                      api("/workspace/cards/" + c.id + "/review", {
                        method: "POST",
                        body: JSON.stringify({
                          expected_version: c.version,
                          status: "done",
                        }),
                      }),
                    )
                  }
                >
                  Выполнено
                </button>
                <button
                  className="text-button"
                  disabled={busy}
                  onClick={() =>
                    void action(() =>
                      api("/workspace/cards/" + c.id + "/review", {
                        method: "POST",
                        body: JSON.stringify({
                          expected_version: c.version,
                          status: "cancelled",
                        }),
                      }),
                    )
                  }
                >
                  Отменить
                </button>
              </>
            )}
            {c.status !== "candidate" && (
              <button
                className="text-button"
                disabled={busy}
                onClick={() =>
                  void action(() =>
                    api("/workspace/cards/" + c.id + "/review", {
                      method: "POST",
                      body: JSON.stringify({
                        expected_version: c.version,
                        status: "candidate",
                      }),
                    }),
                  )
                }
              >
                На повторную проверку
              </button>
            )}
            {["confirmed", "open", "done"].includes(c.status) && (
              <button
                className="text-button"
                onClick={() => {
                  setSelected(c.id);
                  setTab("relations");
                }}
              >
                <Link2 size={14} />
                Связать
              </button>
            )}
          </div>
        )}
      </article>
    );
  }
  return (
    <section className="knowledge-workspace">
      <div className="page-heading">
        <div className="eyebrow">ОТ ИСТОРИИ К РЕШЕНИЯМ</div>
        <h1>Знания и задачи</h1>
        <p>
          Проверяй основания, собирай контекст проекта и держи обязательства в
          одном месте.
        </p>
      </div>
      <div className="knowledge-toolbar">
        <label>
          Проект
          <select value={project} onChange={(e) => setProject(e.target.value)}>
            <option value="">Все проекты</option>
            {options.map((p) => (
              <option key={p}>{p}</option>
            ))}
          </select>
        </label>
        <button
          className="button"
          disabled={busy}
          onClick={() =>
            void action(async () => {
              await api("/workspace/extract", {
                method: "POST",
                body: '{"limit":8}',
              });
              onMessage(
                "Обработка запущена. Карточки обновятся после завершения.",
              );
            })
          }
        >
          <RefreshCw size={14} />
          Обработать новые записи
        </button>
        <button className="text-button" onClick={() => void load()}>
          Обновить
        </button>
      </div>
      {progress && (
        <p className="fine-print" role="status">
          Обработано записей:{" "}
          {progress.processed_records.toLocaleString("ru-RU")} /{" "}
          {progress.total_records.toLocaleString("ru-RU")}.{" "}
          {progress.pending_records
            ? `Осталось ${progress.pending_records.toLocaleString("ru-RU")}.`
            : "Вся загруженная история обработана."}{" "}
          Импорт внешних источников проверяется отдельно.
        </p>
      )}
      <div
        className="knowledge-tabs"
        role="tablist"
        aria-label="Знания проекта"
      >
        {[
          ["cards", "Карточки"],
          ["week", "Неделя"],
          ["context", "Контекст для агента"],
          ["relations", "Связи и проекты"],
        ].map(([id, label]) => (
          <button
            key={id}
            role="tab"
            aria-selected={tab === id}
            className={tab === id ? "active" : ""}
            onClick={() => setTab(id)}
          >
            {label}
          </button>
        ))}
      </div>
      {error && (
        <div className="error-banner" role="alert">
          {error}
        </div>
      )}
      {tab === "cards" && (
        <>
          <div className="knowledge-toolbar">
            <label>
              Поиск
              <input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder="Слова из карточки"
              />
            </label>
            <label>
              Тип
              <select value={kind} onChange={(e) => setKind(e.target.value)}>
                <option value="">Все типы</option>
                {Object.entries(kinds).map(([id, text]) => (
                  <option key={id} value={id}>
                    {text}
                  </option>
                ))}
              </select>
            </label>
            <label>
              Проверка
              <select
                value={filter}
                onChange={(e) => setFilter(e.target.value)}
              >
                <option value="">Все статусы</option>
                <option value="review_due">Пора перепроверить</option>
                {Object.entries(states).map(([id, text]) => (
                  <option key={id} value={id}>
                    {text}
                  </option>
                ))}
              </select>
            </label>
            <label className="knowledge-check">
              <input
                type="checkbox"
                checked={history}
                onChange={(e) => setHistory(e.target.checked)}
              />
              Показать старые основания
            </label>
          </div>
          <p className="fine-print">
            Найдено {data.total}. Совпадения слов не доказывают факт. Явные
            решения и задачи извлекаются локально, без внешней модели.
          </p>
          <div className="knowledge-list">{data.cards.map(tile)}</div>
          {!data.cards.length && (
            <p className="note">
              Пока нет карточек по выбранным условиям. Запусти обработку новых
              записей или измени фильтр.
            </p>
          )}
          <div className="knowledge-actions">
            <button
              className="button"
              disabled={!offset}
              onClick={() => setOffset(Math.max(0, offset - 50))}
            >
              Назад
            </button>
            <button
              className="button"
              disabled={data.next_offset === null}
              onClick={() => setOffset(data.next_offset || 0)}
            >
              Дальше
            </button>
          </div>
        </>
      )}
      {tab === "week" && (
        <>
          <label>
            Начало недели
            <input
              type="date"
              value={start}
              onChange={(e) => setStart(e.target.value)}
            />
          </label>
          <p className="fine-print">
            Обязательства появляются после подтверждения. Срок берётся только из
            явной даты; предложения ассистента требуют твоей проверки.
          </p>
          {week && (
            <>
              <p>
                {week.scan_truncated
                  ? "Показана ограниченная выборка. Уточни проект или открой карточки с фильтром задач. "
                  : ""}
                {week.start} — {week.end_exclusive} (последняя дата не включена)
              </p>
              {(
                [
                  ["overdue", "Просроченные"],
                  ["week", "На этой неделе"],
                  ["unscheduled", "Без срока"],
                  ["candidates", "Требуют подтверждения"],
                ] as const
              ).map(([key, label]) => (
                <section key={key}>
                  <h2>
                    {label} · {week[key].length}
                  </h2>
                  <div className="knowledge-list">{week[key].map(tile)}</div>
                </section>
              ))}
            </>
          )}
        </>
      )}
      {tab === "context" && (
        <>
          <div className="quiet-card">
            <h2>Компактная память для нового чата</h2>
            <p>
              По умолчанию — подтверждённые действующие решения и открытые
              задачи. Просмотри пакет перед передачей ассистенту.
            </p>
            <details>
              <summary>Подключить MCP только для этого проекта</summary>
              <p>
                Замени /path/to/home абсолютным путём к своей домашней папке.
                Выбранный проект определяет доступную область памяти.
              </p>
              <pre className="knowledge-context">
                {JSON.stringify(
                  {
                    mcpServers: {
                      "second-brain-project": {
                        command:
                          "/path/to/home/.local/share/second-brain/app/.venv/bin/second-brain-workspace-mcp",
                        args: ["--project", project || "ВЫБЕРИ ПРОЕКТ"],
                      },
                    },
                  },
                  null,
                  2,
                )}
              </pre>
            </details>
            <div className="knowledge-toolbar">
              <label>
                Размер, символов
                <input
                  type="number"
                  min={1000}
                  max={50000}
                  value={budget}
                  onChange={(e) => setBudget(Number(e.target.value))}
                />
              </label>
              <label className="knowledge-check">
                <input
                  type="checkbox"
                  checked={candidates}
                  onChange={(e) => setCandidates(e.target.checked)}
                />
                Включить неподтверждённое
              </label>
              <button
                className="button primary"
                disabled={!project || busy}
                onClick={() =>
                  void action(async () => {
                    const result = await api<{ markdown: string }>(
                      "/workspace/context?" +
                        new URLSearchParams({
                          project,
                          max_chars: String(budget),
                          include_candidates: String(candidates),
                        }),
                    );
                    setContext(result.markdown);
                  })
                }
              >
                Собрать контекст
              </button>
            </div>
            {!project && <p>Выбери проект вверху страницы.</p>}
          </div>
          {context && (
            <>
              <div className="knowledge-actions">
                <button
                  className="button"
                  onClick={() =>
                    void navigator.clipboard
                      .writeText(context)
                      .then(() => onMessage("Контекст скопирован"))
                      .catch(() => setError("Не удалось скопировать"))
                  }
                >
                  <Copy size={14} />
                  Скопировать
                </button>
                <button
                  className="button"
                  onClick={() => {
                    const blob = new Blob([context], {
                      type: "text/markdown;charset=utf-8",
                    });
                    const url = URL.createObjectURL(blob);
                    const a = document.createElement("a");
                    a.href = url;
                    a.download = "project-context.md";
                    a.click();
                    URL.revokeObjectURL(url);
                  }}
                >
                  Скачать Markdown
                </button>
              </div>
              <pre className="knowledge-context">{context}</pre>
            </>
          )}
        </>
      )}
      {tab === "relations" && (
        <>
          <div className="quiet-card">
            <h2>Связь с проверяемым основанием</h2>
            <p>
              Сначала подтверди карточки и выбери проект. «Заменяет решение»
              исключает прежнее решение из текущего контекста. Связь перестаёт
              действовать при изменении оснований.
            </p>
            <div className="knowledge-toolbar">
              <label>
                От карточки
                <select
                  value={selected}
                  onChange={(e) => setSelected(e.target.value)}
                >
                  <option value="">Выбрать</option>
                  {data.cards
                    .filter(
                      (c) =>
                        ["confirmed", "open", "done"].includes(c.status) &&
                        !c.stale,
                    )
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.text.slice(0, 90)}
                      </option>
                    ))}
                </select>
              </label>
              <label>
                Связь
                <select
                  value={relation}
                  onChange={(e) => setRelation(e.target.value)}
                >
                  {Object.entries(relationNames).map(([id, text]) => (
                    <option key={id} value={id}>
                      {text}
                    </option>
                  ))}
                </select>
              </label>
              <label>
                К карточке
                <select
                  value={target}
                  onChange={(e) => setTarget(e.target.value)}
                >
                  <option value="">Выбрать</option>
                  {data.cards
                    .filter(
                      (c) =>
                        c.id !== selected &&
                        ["confirmed", "open", "done"].includes(c.status) &&
                        !c.stale,
                    )
                    .map((c) => (
                      <option key={c.id} value={c.id}>
                        {c.text.slice(0, 90)}
                      </option>
                    ))}
                </select>
              </label>
              <button
                className="button"
                disabled={!selected || !target || busy}
                onClick={() =>
                  void action(() =>
                    api("/workspace/relations", {
                      method: "POST",
                      body: JSON.stringify({
                        source_id: selected,
                        target_id: target,
                        kind: relation,
                        source_version: data.cards.find(
                          (c) => c.id === selected,
                        )?.version,
                        target_version: data.cards.find((c) => c.id === target)
                          ?.version,
                      }),
                    }),
                  )
                }
              >
                Добавить связь
              </button>
            </div>
            {data.relations
              .filter((r) => data.cards.some((c) => c.id === r.source_id))
              .map((r) => (
                <p key={r.id}>
                  {data.cards
                    .find((c) => c.id === r.source_id)
                    ?.text.slice(0, 55)}{" "}
                  → {relationNames[r.kind]} →{" "}
                  {data.cards
                    .find((c) => c.id === r.target_id)
                    ?.text.slice(0, 55) || r.target_id}{" "}
                  · {r.active ? "действует" : "требует проверки"}
                </p>
              ))}
          </div>
          <div className="quiet-card">
            <h2>Имена одного проекта</h2>
            <p>
              Добавь другое название или путь. Если это уже известный проект,
              явно включи объединение. Исходники сохраняются, одинаковые
              карточки объединяют основания и требуют повторной проверки.
            </p>
            <div className="knowledge-toolbar">
              <label className="knowledge-check">
                <input
                  type="checkbox"
                  checked={mergeExisting}
                  onChange={(e) => setMergeExisting(e.target.checked)}
                />
                Объединить уже известное имя с выбранным проектом
              </label>
              <label>
                Другое имя
                <input
                  value={alias}
                  onChange={(e) => setAlias(e.target.value)}
                />
              </label>
              <button
                className="button"
                disabled={
                  !alias || !projects.some((p) => p.name === project) || busy
                }
                onClick={() =>
                  void action(async () => {
                    await api("/workspace/projects/aliases", {
                      method: "POST",
                      body: JSON.stringify({
                        project_id: projects.find((p) => p.name === project)
                          ?.id,
                        alias,
                        merge_existing: mergeExisting,
                      }),
                    });
                    setAlias("");
                  })
                }
              >
                Добавить к проекту
              </button>
            </div>
            {projects
              .filter((p) => !project || p.name === project)
              .map((p) => (
                <p key={p.id}>
                  {p.name}: {p.aliases.join(", ")}
                </p>
              ))}
          </div>
        </>
      )}
    </section>
  );
}
