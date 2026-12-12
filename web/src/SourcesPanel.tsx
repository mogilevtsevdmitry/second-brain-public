import { FormEvent, useEffect, useRef, useState } from "react";
import {
  ArrowDownToLine,
  BookOpen,
  CalendarDays,
  Check,
  Database,
  GitBranch,
  LoaderCircle,
  Mail,
  MessageSquare,
  Settings2,
  Upload,
  X,
} from "lucide-react";
import { api, date, dateTime } from "./api";
import "./connections.css";

type Health = {
  source: string;
  title: string;
  about: string;
  category: string;
  configured: boolean;
  status: string;
  last_success?: string;
  records: number;
  messages: number;
  error_code?: string;
  deferred: number;
  details: Record<string, unknown>;
};
const labels: Record<string, string> = {
  ok: "Обновлено",
  ready: "Готово к проверке",
  partial: "Частично",
  backfilling: "Загружаем историю",
  error: "Нужно внимание",
  not_configured: "Нужен доступ",
};
const explanations: Record<string, string> = {
  telegram_export_scope_unverified:
    "Нужно проверить, к какой истории относится Telegram-экспорт.",
  archive_integrity:
    "Не совпала проверочная сумма сохранённой версии. Нужна проверка копии.",
  source_timeout:
    "Источник не ответил вовремя. Повторим загрузку автоматически.",
  network_unavailable: "Источник сейчас недоступен по сети.",
  authentication_or_scope: "Проверьте доступ и разрешения аккаунта.",
  authentication_or_imap_error: "Нужен действующий пароль приложения.",
  authentication_required: "Подключите аккаунт.",
  rate_limited: "Лимит запросов. Повторим в следующем цикле.",
};
const icons: Record<string, typeof Mail> = {
  chat: MessageSquare,
  knowledge: BookOpen,
  code: GitBranch,
  mail: Mail,
  calendar: CalendarDays,
};
export function SourcesPanel({
  busy,
  onImport,
  onUpload,
  onMessage,
}: {
  busy: boolean;
  onImport: (source: string) => void;
  onUpload: () => void;
  onMessage: (message: string) => void;
}) {
  const [sources, setSources] = useState<Health[]>([]);
  const [target, setTarget] = useState<Health | null>(null);
  const [login, setLogin] = useState("");
  const [password, setPassword] = useState("");
  const [saving, setSaving] = useState(false);
  const dialog = useRef<HTMLDialogElement>(null);
  async function refresh() {
    try {
      setSources((await api<{ sources: Health[] }>("/sources")).sources);
    } catch (e) {
      onMessage((e as Error).message);
    }
  }
  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), 5000);
    return () => clearInterval(timer);
  }, []);
  useEffect(() => {
    if (target) {
      dialog.current?.showModal();
      setLogin("");
      setPassword("");
    } else dialog.current?.close();
  }, [target]);
  async function save(event: FormEvent) {
    event.preventDefault();
    if (!target) return;
    setSaving(true);
    try {
      const result = await api<{ queued: boolean }>(
        "/connections/" + target.source,
        { method: "PUT", body: JSON.stringify({ login, password }) },
      );
      setPassword("");
      setTarget(null);
      onMessage(
        result.queued
          ? "Доступ сохранён. Проверяем подключение."
          : "Доступ сохранён. Проверка пройдёт в следующем цикле.",
      );
      await refresh();
    } catch (e) {
      onMessage((e as Error).message);
    } finally {
      setSaving(false);
    }
  }
  return (
    <>
      <div className="source-tiles connected-sources">
        {sources.map((source) => {
          const Icon = icons[source.category] || Database;
          const connectable = ["gmail", "yandex_mail", "calendar"].includes(
            source.source,
          );
          return (
            <div className="source-tile" key={source.source}>
              <span className="source-icon">
                <Icon size={18} />
              </span>
              <span className={"connection-badge health-" + source.status}>
                {labels[source.status] || source.status}
              </span>
              <h2>{source.title}</h2>
              <p>{source.about}</p>
              {source.error_code && (
                <div className="source-warning">
                  {explanations[source.error_code] ||
                    "Проверка не завершена. Можно повторить."}
                </div>
              )}
              {Number(source.details.backfill_remaining) > 0 && (
                <div className="source-detail">
                  {source.category === "mail"
                    ? `В очереди истории: ${Number(source.details.backfill_remaining).toLocaleString("ru-RU")} писем`
                    : source.category === "knowledge"
                      ? `В очереди: ${Number(source.details.backfill_remaining).toLocaleString("ru-RU")} заметок`
                      : "Обход истории ещё продолжается"}
                </div>
              )}
              {Object.entries(source.details)
                .filter(
                  ([, v]) =>
                    typeof v === "object" && v !== null && "status" in v,
                )
                .map(([name, v]) => (
                  <div className="source-detail" key={name}>
                    {name}:{" "}
                    {(v as { status: string }).status === "error"
                      ? "недоступен"
                      : "обновляется"}
                  </div>
                ))}
              {Number(source.details.mailboxes_pending) > 0 && (
                <div className="source-detail">
                  Уточняем глубину истории: ещё{" "}
                  {Number(source.details.mailboxes_pending)} папок
                </div>
              )}
              {source.deferred > 0 && (
                <div className="source-warning">
                  Ожидают загрузки: {source.deferred}
                </div>
              )}
              <div className="source-updated">
                Обновление: {dateTime(source.last_success)}
              </div>
              <div className="tile-bottom">
                <span>{source.records.toLocaleString("ru-RU")} записей</span>
                <div className="source-actions">
                  {connectable && (
                    <button
                      className="icon-button"
                      aria-label={"Настроить " + source.title}
                      onClick={() => setTarget(source)}
                    >
                      <Settings2 size={15} />
                    </button>
                  )}
                  {source.source === "inbox" ? (
                    <button className="button small" onClick={onUpload}>
                      <Upload size={13} />
                      Файл
                    </button>
                  ) : (
                    <button
                      className="button small"
                      disabled={busy || !source.configured}
                      onClick={() => onImport(source.source)}
                    >
                      <ArrowDownToLine size={13} />
                      Обновить
                    </button>
                  )}
                </div>
              </div>
            </div>
          );
        })}
      </div>
      <div className="note">
        Telegram доступен через JSON-экспорт. Для постоянной синхронизации
        личного аккаунта потребуется отдельный вход. Статус «частично» означает,
        что часть источника ещё не загружена.
      </div>
      <dialog
        ref={dialog}
        onCancel={() => setTarget(null)}
        className="connection-dialog"
      >
        <form onSubmit={save}>
          <div className="dialog-title">
            <h2>Подключить {target?.title}</h2>
            <button
              type="button"
              className="icon-button"
              aria-label="Закрыть настройки подключения"
              onClick={() => setTarget(null)}
            >
              <X size={18} />
            </button>
          </div>
          <p>
            Укажи пароль приложения с доступом{" "}
            {target?.source === "calendar" ? "к календарю" : "к почте"}. Он
            сохранится только в защищённом хранилище этого Mac.
          </p>
          <label>
            Адрес почты
            <input
              required
              type="email"
              value={login}
              onChange={(e) => setLogin(e.target.value)}
              autoComplete="off"
            />
          </label>
          <label>
            Пароль приложения
            <input
              required
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete="off"
            />
          </label>
          <div className="note">
            Пароль не попадёт в GitHub, историю чатов или обычный экспорт.
          </div>
          <button disabled={saving} type="submit" className="button primary">
            {saving ? (
              <LoaderCircle className="spin" size={15} />
            ) : (
              <Check size={15} />
            )}
            Сохранить и проверить
          </button>
        </form>
      </dialog>
    </>
  );
}

type Backup = {
  target: string;
  status: string;
  at?: string;
  records?: number;
  files?: number;
  snapshot?: string;
  verified_remote: boolean;
  client_upload_confirmed?: boolean;
  restore?: { verified_restore: boolean; verified_catalog?: boolean; snapshot?: string; at: string };
  restore_error?: { remote: boolean };
  error_code?: string;
};
export function FullBackups({
  busy,
  onBackup,
}: {
  busy: boolean;
  onBackup: () => void;
}) {
  const [data, setData] = useState<{ targets: Backup[]; configured: boolean }>({
    targets: [],
    configured: false,
  });
  useEffect(() => {
    const refresh = () =>
      api<typeof data>("/backups")
        .then(setData)
        .catch(() => {});
    void refresh();
    const timer = setInterval(() => void refresh(), 5000);
    return () => clearInterval(timer);
  }, []);
  return (
    <section className="full-backups">
      <div className="section-heading">
        <div>
          <span className="eyebrow">ПОЛНЫЕ ЗАШИФРОВАННЫЕ КОПИИ</span>
          <h2>Архив, вложения и поисковая база</h2>
        </div>
        <button
          className="button small"
          disabled={busy || !data.configured}
          onClick={onBackup}
        >
          Создать снимки
        </button>
      </div>
      <div className="backup-targets">
        {data.targets.map((target) => (
          <div className="backup-target" key={target.target}>
            <div className="section-heading">
              <h3>{target.target === "icloud" ? "iCloud" : "Яндекс.Диск"}</h3>
              <span className={"backup-state " + target.status}>
                {target.status === "prepared"
                  ? "Снимок подготовлен"
                  : target.status === "error"
                    ? "Нужно внимание"
                    : "Ещё не запускалось"}
              </span>
            </div>
            <p>
              {target.error_code === "destination_low_space"
                ? "Недостаточно места на диске для новой копии. Предыдущие снимки сохранены."
                : target.status === "prepared"
                  ? "Зашифрованный снимок сохранён в папку облачного клиента."
                  : target.status === "error"
                    ? "Копирование не завершено. Предыдущие снимки сохранены."
                    : "Автокопирование будет запускаться вместе с обновлением памяти."}
            </p>
            <dl>
              <dt>Последний снимок</dt>
              <dd>{target.snapshot ? dateTime(target.at) : "Ещё нет"}</dd>
              <dt>Облачная загрузка</dt>
              <dd>
                {target.restore_error?.remote
                  ? "Проверка из облака не завершилась"
                  : target.verified_remote
                  ? "Проверена независимо"
                  : target.client_upload_confirmed
                    ? "Подтверждена клиентом"
                    : "Ожидает подтверждения"}
              </dd>
              <dt>Восстановление</dt>
              <dd>
                {target.restore_error && !target.restore_error.remote
                  ? "Последняя проверка не завершилась"
                  : target.snapshot && target.restore?.snapshot === target.snapshot && target.restore?.verified_catalog
                  ? target.restore.verified_restore
                    ? "Каталог и смысловой поиск проверены"
                    : "Каталог проверен, смысловой поиск ещё не готов"
                  : "Требуется проверка"}
              </dd>
              {target.snapshot && (
                <>
                  <dt>Версия</dt>
                  <dd>{target.snapshot.slice(0, 12)}</dd>
                </>
              )}
            </dl>
          </div>
        ))}
      </div>
      {!data.configured && (
        <div className="note">
          Папки облачных клиентов ещё не настроены для полных копий.
        </div>
      )}
      <p className="fine-print">
        Копии зашифрованы. Ключ восстановления хранится отдельно в защищённой
        папке Mac; для восстановления на другом устройстве потребуется его
        независимая копия.
      </p>
    </section>
  );
}
