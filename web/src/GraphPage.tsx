import {
  Component,
  ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import ForceGraph3D, {
  ForceGraphMethods,
  LinkObject,
  NodeObject,
} from "react-force-graph-3d";
import {
  Group,
  Mesh,
  MeshBasicMaterial,
  Object3D,
  Quaternion,
  SphereGeometry,
  Sprite,
  Vector3,
} from "three";
import type { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";
import SpriteText from "three-spritetext";
import {
  ArrowUpRight,
  Expand,
  Focus,
  GitBranch,
  LoaderCircle,
  Pause,
  Play,
  Search,
  SlidersHorizontal,
  X,
} from "lucide-react";
import { api, names } from "./api";
import "./graph3d.css";

type NodeData = {
  id: string;
  kind: "project" | "source" | "record" | "card";
  label: string;
  count?: number;
  project?: string;
  source?: string;
  record_id?: string;
  project_id?: string;
  color?: string;
  status?: string;
  knowledge_kind?: string;
  position?: number;
};
type LinkData = { kind: string; confirmed?: boolean; similarity?: number };
type Node = NodeObject<NodeData>;
type Link = LinkObject<NodeData, LinkData>;
type Data = {
  nodes: Node[];
  links: Link[];
  total_records?: number;
  shown_records: number;
  truncated?: boolean;
  next_offset?: number | null;
  similarity?: { status: string; checked_records: number; threshold: number };
  preview?: boolean;
};
const PAGE_SIZE = 400;
const colors = [
  "#8e9ce9",
  "#6fbfa8",
  "#d3a480",
  "#ac96ce",
  "#7fb4d4",
  "#c8b375",
  "#d39eb7",
  "#8cbdba",
];

class WebGLBoundary extends Component<
  { children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };
  static getDerivedStateFromError() {
    return { failed: true };
  }
  render() {
    return this.state.failed ? (
      <div className="graph3d-error">
        <h2>Не удалось запустить 3D</h2>
        <p>
          Для объёмной карты нужен доступный WebGL. Поиск и библиотека
          продолжают работать.
        </p>
      </div>
    ) : (
      this.props.children
    );
  }
}

export default function GraphPage(props: {
  theme: string;
  onRecord: (id: string, position?: number) => void;
  onProject: (name: string) => void;
}) {
  return (
    <WebGLBoundary>
      <GraphScene {...props} />
    </WebGLBoundary>
  );
}

function GraphScene({
  theme,
  onRecord,
  onProject,
}: {
  theme: string;
  onRecord: (id: string, position?: number) => void;
  onProject: (name: string) => void;
}) {
  const graph = useRef<ForceGraphMethods<Node, Link> | undefined>(undefined);
  const host = useRef<HTMLDivElement>(null);
  const objects = useRef(new Map<string, Group>());
  const [size, setSize] = useState({ width: 900, height: 650 });
  const [raw, setRaw] = useState<Data | null>(null);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Node | null>(null);
  const [hover, setHover] = useState<Node | null>(null);
  const [sources, setSources] = useState(true);
  const [projectFilter, setProjectFilter] = useState("");
  const [sourceFilter, setSourceFilter] = useState("");
  const [similarity, setSimilarity] = useState(false);
  const [threshold, setThreshold] = useState("0.85");
  const [offset, setOffset] = useState(0);
  const [anchor, setAnchor] = useState("");
  const [projectNames, setProjectNames] = useState<string[]>([]);
  const [labels, setLabels] = useState(true);
  const [settled, setSettled] = useState(false);
  const interacted = useRef(false);
  const rotatingGraph = useRef<Object3D | null>(null);
  const navigating = useRef(false);
  const resumeAt = useRef(0);
  const orbitPhase = useRef(0);
  const selectedRef = useRef<Node | null>(null);
  const [autoOrbit, setAutoOrbit] = useState(
    () =>
      !window.matchMedia("(prefers-reduced-motion: reduce)").matches &&
      localStorage.getItem("brain-graph-orbit") !== "off",
  );
  const pauseForNavigation = useCallback(() => {
    interacted.current = true;
    resumeAt.current = performance.now() + 7000;
  }, []);
  const dark = theme === "dark";
  const colorText = dark ? "#b8c3d8" : "#515f77";
  useEffect(() => {
    selectedRef.current = selected;
  }, [selected]);
  useEffect(() => {
    localStorage.setItem("brain-graph-orbit", autoOrbit ? "on" : "off");
  }, [autoOrbit]);
  useEffect(() => {
    const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
    const change = () => {
      if (preference.matches) setAutoOrbit(false);
    };
    preference.addEventListener("change", change);
    return () => preference.removeEventListener("change", change);
  }, []);
  useEffect(() => {
    api<{ projects: { name: string }[] }>("/workspace/projects")
      .then((data) => setProjectNames(data.projects.map((p) => p.name)))
      .catch(() => {});
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(async () => {
      const params = new URLSearchParams({
        limit: String(PAGE_SIZE),
        offset: String(offset),
        project: projectFilter,
        source: sourceFilter,
        q: query,
        similarity: String(similarity),
        min_similarity: threshold,
        record_id: anchor,
      });
      setError("");
      function showGraph(data: Data) {
        if (controller.signal.aborted) return;
        objects.current.clear();
        setRaw(data);
        setSelected(null);
        setSettled(false);
      }
      if (!offset && !projectFilter && !sourceFilter && !query && !similarity && !anchor) {
        try {
          showGraph(await api<Data>("/graph/preview", {
            signal: AbortSignal.any([controller.signal, AbortSignal.timeout(20000)]),
          }));
        } catch {
          if (controller.signal.aborted) return;
        }
      }
      try {
        showGraph(await api<Data>("/graph?" + params, {
          signal: AbortSignal.any([controller.signal, AbortSignal.timeout(300000)]),
        }));
      } catch (e) {
        if (controller.signal.aborted) return;
        setError(
          e instanceof Error && e.name !== "TimeoutError"
            ? e.message
            : "Данные основной карты не успели загрузиться. Можно выбрать один проект.",
        );
      }
    }, 300);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [
    offset,
    projectFilter,
    sourceFilter,
    query,
    similarity,
    threshold,
    anchor,
  ]);
  useEffect(() => {
    if (!host.current) return;
    const observer = new ResizeObserver(([entry]) =>
      setSize({
        width: entry.contentRect.width,
        height: entry.contentRect.height,
      }),
    );
    observer.observe(host.current);
    return () => observer.disconnect();
  }, []);
  const data = useMemo(() => {
    if (!raw) return { nodes: [], links: [] };
    const projects = raw.nodes.filter((n) => n.kind === "project");
    const positions = new Map<
      string,
      { x: number; y: number; z: number; color: string }
    >();
    projects.forEach((node, i) => {
      const y = 1 - (2 * (i + 0.5)) / projects.length;
      const r = Math.sqrt(1 - y * y);
      const angle = i * 2.399963;
      positions.set(node.id, {
        x: Math.cos(angle) * r * 285,
        y: y * 245,
        z: Math.sin(angle) * r * 285,
        color: colors[i % colors.length],
      });
    });
    const nodes = raw.nodes
      .filter((n) => sources || n.kind !== "source")
      .map((node, i) => {
        const pos = positions.get(
          node.kind === "project" ? node.id : node.project_id || "",
        );
        const angle = i * 2.399963;
        const jitter = 22 + (i % 11) * 3;
        if (node.kind === "project" && pos)
          return { ...node, ...pos, fx: pos.x, fy: pos.y, fz: pos.z };
        if (node.kind === "source")
          return {
            ...node,
            x: 0,
            y: i % 2 ? 95 : -95,
            z: 0,
            fx: 0,
            fy: i % 2 ? 95 : -95,
            fz: 0,
            color: "#889bb6",
          };
        return {
          ...node,
          x: (pos?.x || 0) + Math.cos(angle) * jitter,
          y: (pos?.y || 0) + Math.sin(angle) * jitter,
          z: (pos?.z || 0) + Math.cos(angle * 0.7) * jitter,
          color:
            node.kind === "card"
              ? node.status === "candidate"
                ? "#d3a480"
                : "#6fbfa8"
              : pos?.color || colors[0],
        };
      });
    return {
      nodes,
      links: raw.links
        .filter((l) => sources || l.kind !== "source_membership")
        .map((l) => ({ ...l })),
    };
  }, [raw, sources]);
  useEffect(() => {
    let controls: OrbitControls | undefined;
    const start = () => {
      navigating.current = true;
      pauseForNavigation();
    };
    const end = () => {
      navigating.current = false;
      pauseForNavigation();
    };
    const timer = setTimeout(() => {
      const g = graph.current;
      if (!g) return;
      g.d3Force("charge")?.strength(-18);
      g.d3Force("link")
        ?.distance((l: Link) => (l.kind === "source_membership" ? 280 : 35))
        .strength((l: Link) => (l.kind === "source_membership" ? 0.008 : 0.16));
      controls = g.controls() as OrbitControls;
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;
      controls.minDistance = 7;
      controls.maxDistance = 2400;
      controls.addEventListener("start", start);
      controls.addEventListener("end", end);
      // Rotate the graph's public Three.js object, keeping the camera horizon
      // and manual orbit controls stable. Sprite labels remain billboards.
      rotatingGraph.current =
        g
          .scene()
          .children.find(
            (object) =>
              typeof (object as Object3D & { graphData?: unknown })
                .graphData === "function",
          ) || null;
      g.cameraPosition({ x: 0, y: 50, z: 880 }, { x: 0, y: 0, z: 0 });
      g.d3ReheatSimulation();
    }, 80);
    window.addEventListener("blur", end);
    return () => {
      clearTimeout(timer);
      controls?.removeEventListener("start", start);
      controls?.removeEventListener("end", end);
      window.removeEventListener("blur", end);
      navigating.current = false;
    };
  }, [data, pauseForNavigation]);
  useEffect(() => {
    if (!autoOrbit || !raw || !settled) return;
    let frame = 0;
    let previous = performance.now();
    const readyAt = previous + 1300;
    let ease = 0;
    const axis = new Vector3();
    const turn = new Quaternion();
    const animate = (now: number) => {
      const dt = Math.min(0.1, Math.max(0, (now - previous) / 1000));
      previous = now;
      const paused =
        document.hidden ||
        navigating.current ||
        selectedRef.current !== null ||
        now < readyAt ||
        now < resumeAt.current ||
        !!document.activeElement?.closest(".graph3d-search");
      if (paused) {
        ease = 0;
      } else if (rotatingGraph.current) {
        // Different, slowly varying rates give a free spatial tumble instead
        // of a fixed tilted axis. Integrating small quaternions avoids gimbal flips.
        ease += (1 - ease) * (1 - Math.exp(-dt / 1.8));
        orbitPhase.current += dt * ease;
        const t = orbitPhase.current;
        axis.set(
          0.008 + 0.006 * Math.sin(t * 0.037),
          0.014 + 0.004 * Math.sin(t * 0.023 + 0.8),
          0.006 * Math.cos(t * 0.029),
        );
        const speed = axis.length();
        turn.setFromAxisAngle(axis.normalize(), speed * dt * ease);
        rotatingGraph.current.quaternion.premultiply(turn).normalize();
      }
      frame = requestAnimationFrame(animate);
    };
    const visible = () => {
      previous = performance.now();
      ease = 0;
    };
    document.addEventListener("visibilitychange", visible);
    frame = requestAnimationFrame(animate);
    return () => {
      cancelAnimationFrame(frame);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [autoOrbit, raw, settled]);
  const makeObject = useCallback(
    (node: Node) => {
      const group = new Group();
      const radius =
        node.kind === "record"
          ? 1.6
          : node.kind === "source"
            ? 7
            : 4.5 + Math.min(5, Math.sqrt(node.count || 1) / 3);
      const material = new MeshBasicMaterial({
        color: node.color || colors[0],
        transparent: true,
        opacity: node.kind === "record" ? 0.85 : 1,
      });
      group.add(
        new Mesh(
          new SphereGeometry(radius, node.kind === "record" ? 8 : 20, 12),
          material,
        ),
      );
      if (node.kind !== "record") {
        const halo = new Mesh(
          new SphereGeometry(radius * 1.8, 16, 12),
          new MeshBasicMaterial({
            color: node.color || colors[0],
            transparent: true,
            opacity: 0.05,
            depthWrite: false,
          }),
        );
        group.add(halo);
      }
      const label = new SpriteText(
        node.label.length > 38 ? node.label.slice(0, 37) + "…" : node.label,
      );
      label.color = colorText;
      label.fontFace = "Manrope";
      label.fontSize = 45;
      label.textHeight = node.kind === "record" ? 3.8 : 7;
      label.position.set(0, radius + 7, 0);
      label.material.depthWrite = false;
      label.visible = node.kind !== "record";
      group.add(label);
      group.userData.label = label;
      group.userData.kind = node.kind;
      objects.current.set(node.id, group);
      return group;
    },
    [colorText],
  );
  useEffect(() => {
    const timer = setInterval(() => {
      const camera = graph.current?.camera();
      if (!camera) return;
      const distances = new Map<string, number>();
      const candidates = data.nodes
        .filter((n) => Number.isFinite(n.x))
        .map((n) => {
          const point =
            objects.current.get(n.id)?.getWorldPosition(new Vector3()) ||
            new Vector3(n.x || 0, n.y || 0, n.z || 0);
          const distance = camera.position.distanceTo(point);
          distances.set(n.id, distance);
          const screen = point.project(camera);
          return {
            n,
            distance,
            inView:
              Math.abs(screen.x) < 1.05 &&
              Math.abs(screen.y) < 1.05 &&
              screen.z > -1 &&
              screen.z < 1,
          };
        })
        .filter((x) => x.inView && x.distance > 12)
        .sort((a, b) => a.distance - b.distance);
      const records = candidates
        .filter(
          (x) =>
            x.n.kind === "record" &&
            x.distance < 400 &&
            (!selected ||
              selected.kind !== "project" ||
              x.n.project_id === selected.id),
        )
        .slice(0, 8);
      const projects = candidates
        .filter(
          (x) => x.n.kind !== "record" && (!selected || x.n.id === selected.id),
        )
        .slice(0, 22);
      const visible = new Set([...records, ...projects].map((x) => x.n.id));
      for (const node of data.nodes) {
        const obj = objects.current.get(node.id);
        if (!obj) continue;
        const label = obj.userData.label as Sprite;
        label.visible =
          labels &&
          (visible.has(node.id) ||
            node.id === selected?.id ||
            node.id === hover?.id);
        if (label.visible) {
          const distance = distances.get(node.id) || 300;
          const fov = (camera as unknown as { fov?: number }).fov || 50;
          const height =
            ((2 * distance * Math.tan((fov * Math.PI) / 360)) / size.height) *
            (node.kind === "record" ? 10 : 12);
          const aspect = label.scale.x / label.scale.y;
          label.scale.set(height * aspect, height, 1);
        }
        const material = (obj.children[0] as Mesh)
          .material as MeshBasicMaterial;
        material.opacity =
          selected?.kind === "project" &&
          node.id !== selected.id &&
          node.project_id !== selected.id &&
          node.kind === "record"
            ? 0.15
            : node.kind === "record"
              ? 0.85
              : 1;
      }
    }, 250);
    return () => clearInterval(timer);
  }, [data, selected, hover, labels, size.height]);
  useEffect(
    () => () => {
      for (const object of objects.current.values())
        object.traverse((child) => {
          if (child instanceof Mesh) {
            child.geometry.dispose();
            const material = child.material;
            if (Array.isArray(material)) material.forEach((m) => m.dispose());
            else material.dispose();
          }
          if (child instanceof Sprite) {
            child.material.map?.dispose();
            child.material.dispose();
          }
        });
      objects.current.clear();
    },
    [],
  );
  const focus = useCallback(
    (node: Node) => {
      pauseForNavigation();
      setSelected(node);
      setQuery("");
      const g = graph.current;
      if (!g) return;
      const target =
        objects.current.get(node.id)?.getWorldPosition(new Vector3()) ||
        new Vector3(node.x || 0, node.y || 0, node.z || 0);
      const direction = g
        .camera()
        .position.clone()
        .sub(new Vector3(target.x, target.y, target.z));
      if (direction.length() < 1) direction.set(0, 0, 1);
      direction.normalize().multiplyScalar(node.kind === "record" ? 100 : 260);
      g.cameraPosition(
        {
          x: target.x + direction.x,
          y: target.y + direction.y,
          z: target.z + direction.z,
        },
        target,
        window.matchMedia("(prefers-reduced-motion: reduce)").matches
          ? 0
          : 1100,
      );
    },
    [pauseForNavigation],
  );
  const suggestions = query.trim()
    ? data.nodes
        .filter((n) => n.label.toLowerCase().includes(query.toLowerCase()))
        .slice(0, 7)
    : [];
  return (
    <div
      ref={host}
      className={"graph3d " + (dark ? "night" : "day")}
      onPointerDownCapture={pauseForNavigation}
      onWheelCapture={pauseForNavigation}
    >
      {error && !raw?.preview ? (
        <div className="graph3d-error">{error}</div>
      ) : !raw ? (
        <div className="graph3d-loading">
          <LoaderCircle className="spin" />
          Собираем карту твоей памяти…
        </div>
      ) : (
        <ForceGraph3D<NodeData, LinkData>
          ref={graph}
          graphData={data}
          width={size.width}
          height={size.height}
          backgroundColor={dark ? "#101622" : "#f4f6fa"}
          controlType="orbit"
          numDimensions={3}
          showNavInfo={false}
          nodeThreeObject={makeObject}
          nodeLabel={(node) =>
            node.label
              .replaceAll("&", "&amp;")
              .replaceAll("<", "&lt;")
              .replaceAll(">", "&gt;")
              .replaceAll('"', "&quot;")
              .replaceAll("'", "&#39;")
          }
          linkColor={(link) =>
            link.kind === "similarity"
              ? "#44a9c0"
              : link.kind === "evidence"
                ? link.confirmed
                  ? "#6fbfa8"
                  : "#d3a480"
                : ["supersedes", "resolves", "supports", "arose_from"].includes(
                      link.kind,
                    )
                  ? link.confirmed
                    ? "#b295e8"
                    : "#a4a7ad"
                  : link.kind === "source_membership"
                    ? dark
                      ? "#394960"
                      : "#b9c8da"
                    : dark
                      ? "#607590"
                      : "#9aadc7"
          }
          linkDirectionalArrowLength={(link) =>
            ["supersedes", "resolves", "supports", "arose_from"].includes(
              link.kind,
            )
              ? 3
              : 0
          }
          linkLabel={(link) =>
            (({
              supersedes: "Заменяет решение",
              resolves: "Устраняет проблему",
              supports: "Подтверждает",
              arose_from: "Возникло из",
              similarity:
                "Сходство текстов · " +
                Math.round((link.similarity || 0) * 100) +
                "% · предположение",
              evidence: "Основание карточки",
              project_membership: "Проект",
              source_membership: "Источник",
            })[link.kind] || link.kind) +
            (link.confirmed === false ? " · требует проверки" : "")
          }
          linkOpacity={0.18}
          linkWidth={(link) =>
            link.kind === "evidence"
              ? 0.6
              : ["supersedes", "resolves", "supports", "arose_from"].includes(
                    link.kind,
                  )
                ? 1.4
                : 0.28
          }
          linkResolution={3}
          enableNodeDrag={false}
          warmupTicks={20}
          cooldownTicks={100}
          d3VelocityDecay={0.45}
          onNodeClick={focus}
          onNodeHover={(node) => setHover(node)}
          onBackgroundClick={() => setSelected(null)}
          onEngineStop={() => {
            if (!settled) {
              setSettled(true);
              if (!interacted.current) graph.current?.zoomToFit(900, 70);
            }
          }}
        />
      )}
      <div className="graph3d-top">
        <div className="graph3d-title">
          <span>
            <GitBranch size={12} />
            ПРОСТРАНСТВО СВЯЗЕЙ
          </span>
          <h1>
            Карта памяти<small>3D</small>
          </h1>
          <p>
            {raw
              ? `${data.nodes.length.toLocaleString("ru-RU")} узлов · ${data.links.length.toLocaleString("ru-RU")} связей`
              : "Загрузка"}
            {raw?.truncated ? " · показана часть истории" : ""}
            {raw?.preview && !error ? " · загружаем основную карту" : ""}
          </p>
          {raw?.preview && error && <p role="status">{error}</p>}
        </div>
        <div className="graph3d-search">
          <Search size={15} />
          <input
            aria-label="Найти узел в графе"
            placeholder="Найти по названию во всей базе…"
            value={query}
            onChange={(e) => {
              setQuery(e.target.value);
              setOffset(0);
              setAnchor("");
            }}
          />
          {query && (
            <button
              aria-label="Очистить поиск узлов"
              onClick={() => setQuery("")}
            >
              <X size={13} />
            </button>
          )}
          {query && (
            <div className="graph3d-suggestions">
              {suggestions.map((node) => (
                <button key={node.id} onClick={() => focus(node)}>
                  <i style={{ background: node.color }} />
                  <span>{node.label}</span>
                  <small>
                    {node.kind === "project"
                      ? "Проект"
                      : node.kind === "source"
                        ? "Источник"
                        : "Запись"}
                  </small>
                </button>
              ))}
              {!suggestions.length && <p>Узел не найден</p>}
            </div>
          )}
        </div>
      </div>
      <div className="graph3d-options">
        <SlidersHorizontal size={13} />
        <select
          aria-label="Проект на карте"
          value={projectFilter}
          onChange={(e) => {
            setProjectFilter(e.target.value);
            setOffset(0);
            setAnchor("");
          }}
        >
          <option value="">Все проекты</option>
          {projectNames.map((name) => (
            <option key={name}>{name}</option>
          ))}
        </select>
        <select
          aria-label="Источник на карте"
          value={sourceFilter}
          onChange={(e) => {
            setSourceFilter(e.target.value);
            setOffset(0);
            setAnchor("");
          }}
        >
          <option value="">Все источники</option>
          {Object.entries(names).map(([key, name]) => (
            <option key={key} value={key}>
              {name}
            </option>
          ))}
        </select>
        <label>
          <input
            type="checkbox"
            checked={similarity}
            onChange={(e) => setSimilarity(e.target.checked)}
          />{" "}
          Сходство текстов
        </label>
        {similarity && (
          <select
            aria-label="Порог сходства"
            value={threshold}
            onChange={(e) => setThreshold(e.target.value)}
          >
            <option value="0.8">От 80%</option>
            <option value="0.85">От 85%</option>
            <option value="0.9">От 90%</option>
          </select>
        )}
        <label>
          <input
            type="checkbox"
            checked={labels}
            onChange={(e) => setLabels(e.target.checked)}
          />
          Подписи
        </label>
        <label>
          <input
            type="checkbox"
            checked={sources}
            onChange={(e) => {
              setSources(e.target.checked);
              setSelected(null);
            }}
          />
          Источники
        </label>
      </div>
      {selected && (
        <div className="graph3d-selection">
          <button
            className="graph3d-close"
            aria-label="Снять выделение узла"
            onClick={() => setSelected(null)}
          >
            <X size={15} />
          </button>
          <span>
            {selected.kind === "project"
              ? "ПРОЕКТ"
              : selected.kind === "source"
                ? "ИСТОЧНИК"
                : selected.kind === "card"
                  ? "КАРТОЧКА · " +
                    (selected.status === "candidate"
                      ? "НУЖНА ПРОВЕРКА"
                      : "ПРОВЕРЕНО")
                  : "РАЗГОВОР"}
          </span>
          <h2>{selected.label}</h2>
          <p>
            {selected.kind === "record" || selected.kind === "card"
              ? selected.project
              : `${selected.count || 0} записей`}
            {selected.source
              ? " · " + (names[selected.source] || selected.source)
              : ""}
          </p>
          {selected.kind === "record" && (
            <button
              className="graph3d-open"
              onClick={() => {
                setQuery("");
                setOffset(0);
                setAnchor(selected.record_id || "");
                setSimilarity(true);
              }}
            >
              Сходные записи во всей базе
            </button>
          )}
          {selected.kind === "project" && (
            <button
              className="graph3d-open"
              onClick={() => {
                setProjectFilter(selected.label);
                setQuery("");
                setOffset(0);
                setAnchor("");
              }}
            >
              Показать проект на карте
            </button>
          )}
          {(selected.kind === "record" || selected.kind === "card") && (
            <button
              className="graph3d-open"
              onClick={() => onRecord(selected.record_id!, selected.position)}
            >
              Открыть оригинал
              <ArrowUpRight size={13} />
            </button>
          )}
          {selected.kind === "project" && (
            <button
              className="graph3d-open"
              onClick={() => onProject(selected.label)}
            >
              Записи проекта
              <ArrowUpRight size={13} />
            </button>
          )}
        </div>
      )}
      <div className="graph3d-bottom">
        <div className="graph3d-hint">
          <span>Вращай</span>
          <i />
          Приближай
          <i />
          {raw?.preview
            ? `Недавно добавленные записи · ${raw.shown_records}`
            : raw
              ? raw.shown_records
                ? `${offset + 1}–${offset + raw.shown_records} из ${raw.total_records} записей`
                : `0 из ${raw.total_records} записей`
              : "Нажми на узел, чтобы погрузиться"}
          {similarity &&
            ` · сходство: ${raw?.similarity?.checked_records || 0} записей · не подтверждённая связь`}
          {anchor && (
            <button onClick={() => setAnchor("")}>Вернуться к карте</button>
          )}
          {!anchor && offset > 0 && (
            <button onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
              Предыдущие
            </button>
          )}
          {!anchor && raw?.next_offset != null && (
            <button onClick={() => setOffset(raw.next_offset!)}>
              Следующие
            </button>
          )}
        </div>
        <div className="graph3d-controls">
          <button
            onClick={() => {
              if (!autoOrbit) {
                setSelected(null);
                resumeAt.current = performance.now() + 300;
              }
              setAutoOrbit((value) => !value);
            }}
            aria-label={
              autoOrbit ? "Остановить автовращение" : "Включить автовращение"
            }
            aria-pressed={autoOrbit}
            title={
              autoOrbit ? "Остановить автовращение" : "Включить автовращение"
            }
          >
            {autoOrbit ? <Pause size={16} /> : <Play size={16} />}
          </button>
          <button
            onClick={() => {
              setSelected(null);
              graph.current?.zoomToFit(900, 70);
            }}
            aria-label="Показать весь граф"
          >
            <Expand size={16} />
          </button>
          <button
            onClick={() => {
              rotatingGraph.current?.quaternion.identity();
              graph.current?.cameraPosition(
                { x: 0, y: 50, z: 880 },
                { x: 0, y: 0, z: 0 },
                900,
              );
              setSelected(null);
            }}
            aria-label="Исходный вид графа"
          >
            <Focus size={16} />
          </button>
        </div>
      </div>
      <div className="graph3d-edge-note">
        Проекты и источники · зелёный: проверенные основания · охра: кандидаты ·
        фиолетовый: явные связи карточек
      </div>
    </div>
  );
}
