import type { AttentionItem } from "../../state/missionAttention";
import "./attentionInbox.css";

export function AttentionInbox({ items, disabled, onOpen }: {
  items: AttentionItem[];
  disabled: boolean;
  onOpen: (item: AttentionItem) => void;
}) {
  return (
    <section className="sidebar-section attention-inbox" aria-label="待你处理">
      <div className="sidebar-section-head">
        <h2 className="sidebar-heading">待你处理</h2>
        <span className="text-muted tabular-nums">{items.length} 项</span>
      </div>
      <p className="text-muted">已载入任务的暂停与授权；节点和候选细节仅来自当前任务。</p>
      {items.length === 0 ? <p>这批记录里暂未发现待办。</p> : (
        <div className="attention-items">
          {items.map(item => (
            <details className="attention-item" key={item.key}>
              <summary><strong>{item.label}</strong><span>{item.goal || item.missionId}</span></summary>
              <dl>
                <dt>为什么停在这里</dt><dd>{item.why}</dd>
                <dt>需要你决定</dt><dd>{item.decision}</dd>
                <dt>决定之后</dt><dd>{item.next}</dd>
              </dl>
              <button type="button" className="btn-secondary" disabled={disabled} onClick={() => onOpen(item)}>
                {item.target.kind === "approval" ? "查看授权请求" : item.target.kind === "candidate" ? "查看候选与合并" : item.target.kind === "node" ? "查看节点" : "查看任务"}
              </button>
            </details>
          ))}
        </div>
      )}
    </section>
  );
}
