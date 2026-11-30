import type { MonitorTask } from "../../types/jobs";

export interface MonitorTaskGroup {
  id: string;
  workspaceId?: string;
  title: string;
  tasks: MonitorTask[];
  totalTasks: number;
}

// Membership comes only from the authorized server projection, never a shared title.
export function groupMonitorTasks(tasks: MonitorTask[], allTasks = tasks): MonitorTaskGroup[] {
  const totals = new Map<string, number>();
  for (const task of allTasks) {
    const id = task.raw.investigation?.workspace_session_id;
    if (id) totals.set(id, (totals.get(id) ?? 0) + 1);
  }
  const groups = new Map<string, MonitorTaskGroup>();
  for (const task of tasks) {
    const metadata = task.raw.investigation;
    const workspaceId = metadata?.workspace_session_id || undefined;
    const id = workspaceId ? `workspace:${workspaceId}` : `job:${task.id}`;
    let group = groups.get(id);
    if (!group) {
      group = { id, workspaceId, title: metadata?.workspace_title || task.name,
        tasks: [], totalTasks: workspaceId ? totals.get(workspaceId) ?? 1 : 1 };
      groups.set(id, group);
    }
    group.tasks.push(task);
  }
  for (const group of groups.values()) {
    group.tasks.sort((a, b) => (a.raw.investigation?.round_number ?? 0) - (b.raw.investigation?.round_number ?? 0));
  }
  return [...groups.values()];
}
