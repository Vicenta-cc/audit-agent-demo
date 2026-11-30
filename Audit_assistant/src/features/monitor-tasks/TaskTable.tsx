import { Fragment } from "react";
import { ChevronDown, ChevronRight, Layers } from "lucide-react";
import type { MonitorTaskGroup } from "./taskGroups";
import type { MonitorTask } from "../../types/jobs";
import { TaskRow } from "./TaskRow";

interface TaskTableProps {
  groups: MonitorTaskGroup[];
  expandedGroups: Set<string>;
  onToggleGroup: (id: string) => void;
  openMenuId: string | null;
  onMenuChange: (taskId: string | null) => void;
  onOpenDetail: (task: MonitorTask, mode?: "detail" | "outputs") => void;
  onControl: (task: MonitorTask, action: string, label: string) => Promise<void>;
  onDelete: (task: MonitorTask) => void;
}

export function TaskTable({
  groups,
  expandedGroups,
  onToggleGroup,
  openMenuId,
  onMenuChange,
  onOpenDetail,
  onControl,
  onDelete
}: TaskTableProps) {
  return (
    <div className="task-table" role="table" aria-label="任务运行列表">
      <div className="task-table-head" role="row">
        <span className="task-table-head-cell task-info-head" role="columnheader">
          任务信息
        </span>
        <span className="task-table-head-cell task-run-head" role="columnheader">
          运行概览
        </span>
        <span className="task-table-head-cell task-update-head" role="columnheader">
          最近更新
        </span>
        <span className="task-table-head-cell task-action-head" role="columnheader">
          操作
        </span>
      </div>
      {groups.map((group) => {
        const rows = group.tasks.map((task) => (
          <TaskRow key={task.id} task={task}
            menuOpen={openMenuId === task.id}
            onMenuToggle={() => onMenuChange(openMenuId === task.id ? null : task.id)}
            onMenuClose={() => onMenuChange(null)} onOpenDetail={onOpenDetail}
            onControl={onControl} onDelete={onDelete} />
        ));
        if (!group.workspaceId || group.totalTasks < 2) return <Fragment key={group.id}>{rows}</Fragment>;
        const expanded = expandedGroups.has(group.id);
        const childrenId = `task-group-${encodeURIComponent(group.id)}`;
        return <Fragment key={group.id}>
          <div className="task-session-header" role="row">
            <div role="cell" aria-colspan={6}>
              <button type="button" className="task-session-toggle" aria-expanded={expanded}
                aria-controls={childrenId} onClick={() => onToggleGroup(group.id)}>
                {expanded ? <ChevronDown size={18} /> : <ChevronRight size={18} />}
                <Layers size={20} aria-hidden="true" />
                <strong>{group.title}</strong>
                <span>{group.tasks.length === group.totalTasks ? `${group.totalTasks} 个子调查`
                  : `匹配 ${group.tasks.length} / ${group.totalTasks} 个子调查`}</span>
                <span className="task-session-toggle-hint">{expanded ? "收起" : "展开"}</span>
              </button>
            </div>
          </div>
          <div id={childrenId} role="rowgroup" className="task-session-children" hidden={!expanded}>
            {rows}
          </div>
        </Fragment>;
      })}
    </div>
  );
}
