import type { ReactNode } from "react";
import { Add, Trash } from "reicon-react";
import { NiceIcon } from "../ui/NiceIcon";

interface GateCommandEditorProps {
  baseId: string;
  commands: string[][];
  onChange: (commands: string[][]) => void;
  disabled: boolean;
  toolbar?: ReactNode;
  children?: ReactNode;
}

export function GateCommandEditor({ baseId, commands, onChange, disabled, toolbar, children }: GateCommandEditorProps) {
  const addGateCommandRow = () => {
    onChange([...commands, [""]]);
  };

  const removeGateCommandRow = (rowIndex: number) => {
    onChange(commands.filter((_, idx) => idx !== rowIndex));
  };

  const updateGateArg = (rowIndex: number, argIndex: number, value: string) => {
    onChange(
      commands.map((row, rIdx) =>
        rIdx === rowIndex ? row.map((arg, aIdx) => (aIdx === argIndex ? value : arg)) : row,
      ),
    );
  };

  const addGateArg = (rowIndex: number) => {
    onChange(commands.map((row, rIdx) => (rIdx === rowIndex ? [...row, ""] : row)));
  };

  const removeGateArg = (rowIndex: number, argIndex: number) => {
    onChange(
      commands.map((row, rIdx) =>
        rIdx === rowIndex && row.length > 1 ? row.filter((_, aIdx) => aIdx !== argIndex) : row,
      ),
    );
  };

  return (
    <>
      <div className="gate-toolbar">
        {toolbar}
        <button type="button" className="btn-ghost" disabled={disabled || commands.length >= 20} onClick={addGateCommandRow}>
          <NiceIcon icon={Add} />
          <span>手动添加命令</span>
        </button>
      </div>
      {children}
      {commands.length > 0 && (
        <div className="gate-rows">
          {commands.map((row, rowIndex) => (
            <div className="gate-argv-row" key={`gate-row-${rowIndex}`}>
              <span className="mono tabular-nums text-muted">#{rowIndex}</span>
              <div className="gate-argv-cells">
                {row.map((arg, argIndex) => {
                  const argInputId = `${baseId}-gate-${rowIndex}-arg-${argIndex}`;
                  return (
                    <div className="gate-arg-cell" key={`arg-${rowIndex}-${argIndex}`}>
                      <label htmlFor={argInputId} className="visually-hidden">
                        门禁 #{rowIndex} 参数 {argIndex}
                      </label>
                      <input
                        id={argInputId}
                        type="text"
                        disabled={disabled}
                        spellCheck={false}
                        autoCorrect="off"
                        autoCapitalize="off"
                        className="nice-input mono gate-arg-input"
                        placeholder={argIndex === 0 ? "命令" : "参数"}
                        value={arg}
                        onChange={(e) => updateGateArg(rowIndex, argIndex, e.target.value)}
                      />
                      {row.length > 1 && (
                        <button
                          type="button"
                          className="btn-arg-remove"
                          disabled={disabled}
                          aria-label="移除参数"
                          onClick={() => removeGateArg(rowIndex, argIndex)}
                        >
                          ×
                        </button>
                      )}
                    </div>
                  );
                })}
                <button type="button" className="btn-ghost" disabled={disabled || row.length >= 64} onClick={() => addGateArg(rowIndex)}>
                  + 参数
                </button>
                <button
                  type="button"
                  className="btn-icon-only"
                  disabled={disabled}
                  aria-label="删除门禁命令"
                  onClick={() => removeGateCommandRow(rowIndex)}
                >
                  <NiceIcon icon={Trash} />
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
