import { BrowserRouter } from "react-router-dom";
import { RuleAssistantWorkspaceProvider } from "../features/rule-assistant/RuleAssistantWorkspaceContext";
import { AppRouter } from "./router";
import { EnvironmentBoundary } from './EnvironmentBoundary';
import { AuthBoundary } from "../features/auth/AuthBoundary";

export default function App() {
  return (
    <BrowserRouter><AuthBoundary><EnvironmentBoundary>
      <RuleAssistantWorkspaceProvider>
        <AppRouter />
      </RuleAssistantWorkspaceProvider>
    </EnvironmentBoundary></AuthBoundary></BrowserRouter>
  );
}
