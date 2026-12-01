export type Source = {
  source: string;
  records: number;
  messages: number;
  updated_at: string;
};
export type Job = {
  kind: string;
  state: string;
  error?: string;
  indexed?: number;
  total?: number;
  scanned?: number;
  imported?: number;
};
export type Status = {
  records: number;
  chunks: number;
  indexed: number;
  sources: Source[];
  projects: { project: string; records: number }[];
  job: Job | null;
  last_import: { at: string; errors: number } | null;
  last_export: {
    at: string;
    files: number;
    commit: string;
    pushed: boolean;
    verified: boolean;
  } | null;
  model: string;
  model_ready: boolean;
  generation_provider: { name: string; external: boolean; enabled: boolean };
  storage: { connected: boolean; path: string; managed_volume: boolean };
  github_repo: string | null;
  auto_push: boolean;
  interval: number;
};
export type RecordItem = {
  id: string;
  title: string;
  source: string;
  project: string;
  updated_at: string;
  message_count: number;
  location: string;
};
export type Result = {
  id: string;
  record_id: string;
  title: string;
  source: string;
  project: string;
  updated_at: string;
  text: string;
  position: number;
  via: string[];
};
export type Message = {
  position: number;
  role: string;
  text: string;
  timestamp: string | null;
};
export type Conversation = RecordItem & {
  revision: string;
  historical?: boolean;
  messages: Message[];
  next_offset: number | null;
};
export async function api<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch("/api" + path, {
    ...options,
    headers: {
      "X-Second-Brain": "local",
      ...(options.body instanceof FormData
        ? {}
        : { "Content-Type": "application/json" }),
      ...options.headers,
    },
  });
  if (!response.ok) {
    const error = await response
      .json()
      .catch(() => ({ detail: "Сервис недоступен" }));
    throw new Error(
      typeof error.detail === "string"
        ? error.detail
        : "Проверьте параметры запроса",
    );
  }
  return response.json();
}
export const names: Record<string, string> = {
  codex: "Codex",
  claude: "Claude",
  chatgpt: "ChatGPT",
  export: "Экспорт чатов",
  kimi: "Kimi",
  opencode: "OpenCode",
  cursor: "Cursor",
  obsidian: "Obsidian",
  github: "GitHub",
  gitlab: "GitLab",
  gmail: "Gmail",
  yandex_mail: "Яндекс.Почта",
  calendar: "Календарь",
  telegram: "Telegram",
};
export function messageRole(role: string) {
  return (
    (
      {
        user: "Ты",
        assistant: "Ассистент",
        document: "Документ",
        comment: "Обсуждение",
        email: "Письмо",
        event: "Событие",
      } as Record<string, string>
    )[role] || "Сообщение"
  );
}
export function date(value?: string | null) {
  if (!value) return "Ещё не запускалось";
  const d = new Date(value);
  if (!Number.isFinite(d.getTime()) || value.startsWith("1970-01-01"))
    return "Дата не указана";
  return d.toLocaleDateString("ru-RU", { day: "numeric", month: "short" });
}

export function dateTime(value?: string | null) {
  if (!value) return "Ещё не запускалось";
  const d = new Date(value);
  return Number.isFinite(d.getTime())
    ? d.toLocaleString("ru-RU", {
        day: "numeric",
        month: "short",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "Дата не указана";
}
