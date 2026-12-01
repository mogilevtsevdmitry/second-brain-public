import { useEffect, useRef, useState } from "react";
import { api, type Status } from "./api";
import { LoaderCircle, Sparkles } from "lucide-react";
import "./answers.css";

type Answer = {
  status: string;
  generated: boolean;
  verified: boolean;
  warning: string;
  statements: { text: string; sources: { id: string; quote: string }[] }[];
  citations: { id: string; title: string; url: string; text: string }[];
  coverage: {
    truncated?: boolean;
    excerpts_truncated?: boolean;
    total_parts?: number;
    evidence_parts_included?: number;
  };
};
export default function AnswerPanel({
  question,
  initialProject,
  projects = [],
  recordId,
  recordRevision,
  provider,
}: {
  question: string;
  initialProject: string;
  projects?: string[];
  recordId?: string;
  recordRevision?: string;
  provider?: Status["generation_provider"];
}) {
  const [project, setProject] = useState(initialProject);
  const [local, setLocal] = useState(false);
  const [result, setResult] = useState<Answer | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [knowledge, setKnowledge] = useState("");
  const sequence = useRef(0);
  useEffect(() => {
    setProject(initialProject);
  }, [initialProject]);
  useEffect(() => {
    sequence.current++;
    setResult(null);
    setError("");
    setKnowledge("");
    setBusy(false);
  }, [question, project, recordId, local]);
  async function run() {
    const version = ++sequence.current;
    setBusy(true);
    setError("");
    try {
      const data = await api<Answer>(
        recordId ? `/records/${recordId}/summary` : "/answers",
        {
          method: "POST",
          body: JSON.stringify({
            project,
            mode: local ? "local" : "quotes",
            ...(recordId
              ? { expected_revision: recordRevision || "" }
              : { question }),
          }),
          signal: AbortSignal.timeout(150000),
        },
      );
      if (sequence.current === version) setResult(data);
    } catch (e) {
      if (sequence.current === version) setError((e as Error).message);
    } finally {
      if (sequence.current === version) setBusy(false);
    }
  }
  async function suggestKnowledge() {
    const version = ++sequence.current;
    setBusy(true);
    setError("");
    setKnowledge("");
    try {
      const data = await api<{
        card_ids: string[];
        coverage: { truncated: boolean };
      }>(`/records/${recordId}/knowledge`, {
        method: "POST",
        body: JSON.stringify({
          project,
          expected_revision: recordRevision || "",
        }),
        signal: AbortSignal.timeout(150000),
      });
      if (sequence.current === version)
        setKnowledge(
          `Карточек на рассмотрение: ${data.card_ids.length}. Они доступны в разделе «Знания и задачи» и требуют проверки.` +
            (data.coverage.truncated
              ? " Использована ограниченная выборка фрагментов."
              : ""),
        );
    } catch (e) {
      if (sequence.current === version) setError((e as Error).message);
    } finally {
      if (sequence.current === version) setBusy(false);
    }
  }
  return (
    <section
      className="answer-panel"
      aria-label={recordId ? "Сводка записи" : "Ответ с источниками"}
    >
      <div className="answer-actions">
        {!recordId && (
          <select
            aria-label="Проект для ответа"
            value={project}
            onChange={(e) => setProject(e.target.value)}
          >
            <option value="">Выбери проект</option>
            {[...new Set([initialProject, ...projects].filter(Boolean))]
              .sort()
              .map((name) => (
                <option key={name}>{name}</option>
              ))}
          </select>
        )}
        <label>
          <input
            type="checkbox"
            checked={local}
            disabled={!provider?.enabled}
            onChange={(e) => setLocal(e.target.checked)}
          />{" "}
          {provider?.enabled
            ? `Сформулировать с помощью ${provider.name}`
            : "Генерация отключена"}
        </label>
        <button
          className="button"
          disabled={busy || !project.trim() || (!recordId && !question.trim())}
          onClick={() => void run()}
        >
          {busy ? (
            <LoaderCircle size={14} className="spin" />
          ) : (
            <Sparkles size={14} />
          )}
          {busy
            ? "Читаем источники…"
            : recordId
              ? "Краткая сводка"
              : local
                ? "Ответить по памяти"
                : "Собрать основания"}
        </button>
      </div>
      {provider?.enabled && provider.external && (local || recordId) && (
        <p>Выбранная модель получит текст запроса и фрагменты разрешённых источников.</p>
      )}
      {recordId && provider?.enabled && (
        <button
          className="button"
          disabled={busy || !project.trim()}
          onClick={() => void suggestKnowledge()}
        >
          Предложить карточки · {provider.name}
        </button>
      )}
      {knowledge && <p role="status">{knowledge}</p>}
      {error && <p role="alert">{error}</p>}
      {result && (
        <div className="answer-result" aria-live="polite">
          <strong>
            {result.generated
              ? "Черновик ответа · нужна проверка"
              : "Подборка цитат из источников"}
          </strong>
          {result.status === "insufficient_evidence" && (
            <p>Недостаточно оснований для ответа. Попробуй уточнить вопрос.</p>
          )}
          {result.statements.map((statement, i) => (
            <article key={i}>
              <p>{statement.text}</p>
              {statement.sources.map((ref, j) => {
                const citation = result.citations.find((c) => c.id === ref.id);
                return (
                  citation && (
                    <blockquote key={j}>
                      <p>{ref.quote}</p>
                      <a href={citation.url}>{citation.title}</a>
                    </blockquote>
                  )
                );
              })}
            </article>
          ))}
          {recordId && result.coverage.truncated && (
            <p>
              Для сводки отобрано {result.coverage.evidence_parts_included} из{" "}
              {result.coverage.total_parts} частей. Весь текст просмотрен при
              отборе; подробности читай в оригинале.{" "}
              {result.coverage.excerpts_truncated &&
                "Отрывки дополнительно сокращены."}
            </p>
          )}
          <small>{result.warning} Тексты обрабатываются на этом Mac.</small>
        </div>
      )}
    </section>
  );
}
