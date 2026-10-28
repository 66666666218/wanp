import { Route, Routes } from "react-router-dom";
import ErrorBoundary from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import Dashboard from "./pages/Dashboard";
import Decide from "./pages/Decide";
import Candidates from "./pages/Candidates";
import Nurture from "./pages/Nurture";
import Tasks from "./pages/Tasks";
import Settings from "./pages/Settings";
import MpAccounts from "./pages/MpAccounts";
import MpIdentity from "./pages/MpIdentity";
import MpProxy from "./pages/MpProxy";
import Onboarding from "./pages/Onboarding";

export default function App() {
  return (
    <Layout>
      <ErrorBoundary>
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/mp/accounts" element={<MpAccounts />} />
          <Route path="/mp/identity" element={<MpIdentity />} />
          <Route path="/mp/proxies" element={<MpProxy />} />
          <Route path="/onboarding" element={<Onboarding />} />
          <Route path="/decide" element={<Decide />} />
          <Route path="/candidates" element={<Candidates />} />
          <Route path="/tasks" element={<Tasks />} />
          <Route path="/nurture" element={<Nurture />} />
          <Route path="/settings" element={<Settings />} />
          <Route path="*" element={<Dashboard />} />
        </Routes>
      </ErrorBoundary>
    </Layout>
  );
}
