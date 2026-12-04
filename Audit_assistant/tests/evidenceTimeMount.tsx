import { createRoot } from "react-dom/client";
import { MemoryRouter, Outlet, Route, Routes } from "react-router-dom";
import { TaskOutputDetailPage } from "../src/features/task-outputs/TaskOutputDetailPage";

export function mountEvidenceTime(host: HTMLElement, initialEntry = "/tasks/time-preview/123") {
  createRoot(host).render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <Routes><Route element={<Outlet context={{ openProfileInvestigation() {} }} />}><Route path="/tasks/:taskId/:outputId" element={<TaskOutputDetailPage />} /></Route></Routes>
    </MemoryRouter>
  );
}
