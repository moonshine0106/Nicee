import { Fragment, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { ChevronDown, Clock, PinTack, Search, X } from "reicon-react";
import { historyFilters, historyRows, type HistoryFilter } from "../../shared/missionHistory";
import type { MissionSummaryDto } from "../../shared/types";
import { NiceIcon } from "../ui/NiceIcon";

interface HistoryProps {
  missions: MissionSummaryDto[];
  repo: string;
  selected: string | null;
  attention: Set<string>;
  disabled: boolean;
  onSelect: (handle: string) => Promise<void>;
}

function readPins(key: string) {
  try {
    const ids: unknown = key && JSON.parse(localStorage.getItem(key) ?? "[]");
    if (Array.isArray(ids)) return new Set<string>(ids.filter(id => typeof id === "string"));
  } catch { /* Local preferences may be unavailable. */ }
  return new Set<string>();
}

function highlight(goal: string, query: string) {
  const term = query.trim();
  if (!term) return goal;
  const index = goal.toLowerCase().indexOf(term.toLowerCase());
  if (index < 0) return goal;
  return <>{goal.slice(0, index)}<mark>{goal.slice(index, index + term.length)}</mark>{goal.slice(index + term.length)}</>;
}

export function MissionHistory({ missions, repo, selected, attention, disabled, onSelect }: HistoryProps) {
  // Repo fingerprint + stable mission IDs only. Handles change between desktop sessions.
  const key = repo ? "nice.history.pins.v1." + repo : "";
  const [pins, setPins] = useState(() => readPins(key));
  const [temporary, setTemporary] = useState(false);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<HistoryFilter>("all");
  const [today, setToday] = useState(() => new Date());
  const input = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const rows = useMemo(() => historyRows(missions, pins, query, filter, attention, today),
    [missions, pins, query, filter, attention, today]);
  const filtering = filter !== "all" || !!query.trim();
  const hiddenSelection = filtering && !!selected && !rows.some(row => row.mission.mission_handle === selected);
  const currentPin = rows.find(row => row.mission.mission_handle === selected)?.pin;

  useEffect(() => {
    const next = new Date(today);
    next.setHours(24, 0, 0, 0);
    const timer = window.setTimeout(() => setToday(new Date()), Math.max(0, next.getTime() - Date.now()));
    return () => window.clearTimeout(timer);
  }, [today]);

  useEffect(() => {
    function shortcut(event: KeyboardEvent) {
      if (!(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey || event.key.toLowerCase() !== "k" ||
          event.isComposing || event.defaultPrevented || document.querySelector("dialog[open]") || !input.current) return;
      event.preventDefault();
      input.current.focus();
      input.current.select();
    }
    window.addEventListener("keydown", shortcut);
    return () => window.removeEventListener("keydown", shortcut);
  }, []);

  useLayoutEffect(() => {
    if (list.current) list.current.scrollTop = 0;
  }, [filter, query]);
  useLayoutEffect(() => {
    if (!filtering) list.current?.querySelector('[aria-current="page"]')?.scrollIntoView({ block: "nearest" });
  }, [selected, currentPin, filtering]);

  function togglePin(id: string) {
    const next = new Set(pins);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    setPins(next);
    try {
      if (key) {
        if (next.size) localStorage.setItem(key, JSON.stringify([...next]));
        else localStorage.removeItem(key);
      }
      setTemporary(!key);
    } catch { setTemporary(true); }
    if (next.has(id) && list.current) list.current.scrollTop = 0;
  }

  function reset() {
    setFilter("all");
    setQuery("");
    input.current?.focus();
  }

  return <section className="sidebar-section sidebar-missions" aria-label="最近任务">
    <div className="sidebar-section-head">
      <h2 className="sidebar-heading">最近任务{missions.length > 0 &&
        <span className="history-count" title="当前仓库已载入的任务">{filtering ? rows.length + "/" : ""}{missions.length}</span>}
      </h2>
      {!!missions.length && <label className="history-filter" data-active={filter !== "all"}>
        {historyFilters[filter]}<NiceIcon icon={ChevronDown} />
        <select aria-label="按任务状态筛选" value={filter} onChange={e => setFilter(e.target.value as HistoryFilter)}>
          {Object.entries(historyFilters).map(([value, name]) => <option key={value} value={value}>{name}</option>)}
        </select>
      </label>}
    </div>
    {!missions.length ? <p className="history-empty"><NiceIcon icon={Clock} />暂无历史任务</p> : <>
      <div className="history-search">
        <NiceIcon icon={Search} />
        <input ref={input} type="text" placeholder="搜索任务" value={query} aria-label="搜索已载入的任务、分支或任务 ID"
          aria-keyshortcuts="Control+K Meta+K" onChange={e => setQuery(e.target.value)}
          onKeyDown={event => {
            if (event.nativeEvent.isComposing || event.keyCode === 229) return;
            if (event.key === "Escape") reset();
            if (event.key === "Enter" && !event.repeat && !disabled && query.trim() && rows.length === 1) {
              event.preventDefault();
              void onSelect(rows[0].mission.mission_handle);
            }
            if (event.key === "ArrowDown" && rows.length) {
              event.preventDefault();
              list.current?.querySelector<HTMLButtonElement>(".mission-list-item:enabled")?.focus();
            }
          }} />
        {query ? <button type="button" aria-label="清空搜索" onClick={() => { setQuery(""); input.current?.focus(); }}>
          <NiceIcon icon={X} /></button> : <kbd aria-hidden="true">Ctrl K</kbd>}
      </div>
      {temporary && <span className="history-note" role="status">置顶设置仅在本次查看时有效</span>}
      {hiddenSelection && rows.length > 0 && <button type="button" className="history-return" onClick={reset}>
        清除筛选，显示当前任务</button>}
      {!rows.length ? <div className="history-no-results" role="status">
        没有匹配的任务<button type="button" className="history-return" onClick={reset}>清除筛选</button>
      </div> : <div className="mission-list" ref={list} aria-label="历史协作任务" role="list"
        onKeyDown={event => {
          if (event.nativeEvent.isComposing || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
          const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>(".mission-list-item:enabled"));
          const index = buttons.indexOf(event.target as HTMLButtonElement);
          if (index < 0) return;
          event.preventDefault();
          if (event.key === "ArrowUp" && index === 0) input.current?.focus();
          else buttons[index + (event.key === "ArrowUp" ? -1 : 1)]?.focus();
        }}>
        {rows.map(({ mission, goal, stamp, pin, tone, label, section }, i) =>
          <Fragment key={mission.mission_handle}>
            {section !== rows[i - 1]?.section && <div className="history-group">{section}</div>}
            <div role="listitem" className="history-entry">
              <button type="button" className="mission-list-item" disabled={disabled}
                aria-current={selected === mission.mission_handle ? "page" : undefined}
                title={goal + "\n" + mission.target_branch + " · " + mission.mission_id}
                onClick={() => void onSelect(mission.mission_handle)}>
                <span className={"status-dot is-" + tone} aria-hidden="true" />
                <span className="mission-list-content">
                  <span className="mission-list-goal">{highlight(goal, query)}</span>
                  <span className="mission-list-meta">
                    <span>{label}</span>
                    <time dateTime={mission.updated_at}>{stamp}</time>
                  </span>
                </span>
              </button>
              <button type="button" className="history-pin" aria-pressed={pin}
                aria-label={(pin ? "取消置顶 " : "置顶 ") + goal} title={pin ? "取消置顶" : "置顶任务"}
                onClick={() => togglePin(mission.mission_id)}>
                <NiceIcon icon={PinTack} />
              </button>
            </div>
          </Fragment>)}
      </div>}
    </>}
  </section>;
}
