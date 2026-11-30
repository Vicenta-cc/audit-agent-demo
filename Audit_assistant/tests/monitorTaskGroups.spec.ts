import { expect, test } from "@playwright/test";
import { groupMonitorTasks } from "../src/features/monitor-tasks/taskGroups";
import { computeTaskStats, mapJobsToMonitorTasks, readCachedJobsSnapshot, writeCachedJobsSnapshot } from "../src/services/jobs";
import type { RawJob } from "../src/types/jobs";

function job(id: string, workspace?: string, round = 1): RawJob {
  return { id, status: "completed", display_name: "相同调查标题", investigation: workspace ? {
    workspace_session_id: workspace, workspace_title: "相同会话标题", round_number: round, round_title: `第${round}轮主题`
  } : undefined };
}

test("groups by authorized session identity, never by equal titles", () => {
  const tasks = mapJobsToMonitorTasks([job("a2", "a", 2), job("b1", "b"), job("a1", "a"), job("standalone"), job("another")], []);
  const groups = groupMonitorTasks(tasks);
  expect(groups).toHaveLength(4);
  expect(groups[0].tasks.map(task => task.id)).toEqual(["a1", "a2"]);
  expect(groups[0].totalTasks).toBe(2);
  expect(groups.slice(1).map(group => group.tasks[0].id)).toEqual(["b1", "standalone", "another"]);
});

test("filtered children retain their parent and original round number", () => {
  const tasks = mapJobsToMonitorTasks([job("a1", "a"), job("a3", "a", 3), job("other", "b")], []);
  const [group] = groupMonitorTasks([tasks[1]], tasks);
  expect(group.totalTasks).toBe(2);
  expect(group.tasks.map(task => task.raw.investigation?.round_number)).toEqual([3]);
  expect(group.workspaceId).toBe("a");
});

test("group pagination does not split the children of one conversation", () => {
  const raw = Array.from({ length: 20 }, (_, index) => job(`a${index}`, "a", index + 1));
  raw.push(job("b", "b"));
  const groups = groupMonitorTasks(mapJobsToMonitorTasks(raw, []));
  expect(groups.slice(0, 1)[0].tasks).toHaveLength(20);
  expect(groups.slice(1, 2)[0].tasks[0].id).toBe("b");
  expect(groups.reduce((total, group) => total + group.tasks.length, 0)).toBe(21);
});

test("cached jobs retain grouping metadata", () => {
  const previousWindow = Object.getOwnPropertyDescriptor(globalThis, "window");
  const values = new Map<string, string>();
  Object.defineProperty(globalThis, "window", { configurable: true, value: {
    sessionStorage: { getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value) }
  } });
  try {
    const jobs = [job("a1", "a"), job("a2", "a", 2)];
    const tasks = mapJobsToMonitorTasks(jobs, []);
    writeCachedJobsSnapshot({ jobs, tasks, auditResults: [], stats: computeTaskStats(tasks) });
    const cached = readCachedJobsSnapshot();
    expect(groupMonitorTasks(cached!.snapshot.tasks)[0].tasks).toHaveLength(2);
    expect(cached!.snapshot.tasks[1].raw.investigation).toEqual(jobs[1].investigation);
  } finally {
    if (previousWindow) Object.defineProperty(globalThis, "window", previousWindow);
    else Reflect.deleteProperty(globalThis, "window");
  }
});
