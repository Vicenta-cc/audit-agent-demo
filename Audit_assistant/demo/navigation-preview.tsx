import { createRoot } from "react-dom/client";
import { MemoryRouter } from "react-router-dom";
import { AppRouter } from "../src/app/router";
import { AuthBoundary } from "../src/features/auth/AuthBoundary";
import { RuleAssistantWorkspaceProvider } from "../src/features/rule-assistant/RuleAssistantWorkspaceContext";
import { installPreviewApi, seedPreviewInvestigations } from "./navigation-preview-data";
import "../src/styles/tokens.css";
import "../src/styles/global.css";
import "../src/styles/focus-users.css";
import "../src/styles/monitor-tasks.css";
import "../src/styles/create-task.css";
import "../src/styles/risk-workbench.css";
import "../src/styles/task-outputs.css";
import "../src/styles/config-center.css";
import "../src/styles/crawler-accounts.css";
import "../src/styles/conversational-create.css";
import "../src/styles/investigation-workspace.css";
import "../src/styles/rule-assistant.css";

// The real application owns every component, route and style. Only data is simulated.
installPreviewApi({ failWorkspaceCreationOnce: new URLSearchParams(window.location.search).get("createFailure") === "once" });
void seedPreviewInvestigations().then(workspaceId => {
  const requestedEntry = new URLSearchParams(window.location.search).get("entry");
  const allowedEntries = new Set(["/investigation", "/tasks", "/risk", "/users", "/crawler-accounts", "/config"].flatMap(path => [path, `${path}/`]));
  const initialEntry = requestedEntry && allowedEntries.has(requestedEntry)
    ? requestedEntry
    : `/investigation/${encodeURIComponent(workspaceId)}`;
  createRoot(document.getElementById("root")!).render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <AuthBoundary>
        <RuleAssistantWorkspaceProvider>
          <AppRouter />
        </RuleAssistantWorkspaceProvider>
      </AuthBoundary>
    </MemoryRouter>
  );
});
