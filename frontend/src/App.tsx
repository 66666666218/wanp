import { Route, Routes } from "react-router-dom";
import AuthGate from "./components/AuthGate";
import ErrorBoundary from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import { AccountProvider } from "./hooks/useAccount";
import { JobProvider } from "./hooks/useJobs";
import Dashboard from "./pages/Dashboard";
import Alerts from "./pages/Alerts";
import Decide from "./pages/Decide";
import Candidates from "./pages/Candidates";
import Nurture from "./pages/Nurture";
import Tasks from "./pages/Tasks";
import Publish from "./pages/Publish";
import Settings from "./pages/Settings";
import Automation from "./pages/Automation";
import MpAccounts from "./pages/MpAccounts";
import MpIdentity from "./pages/MpIdentity";
import MpProxy from "./pages/MpProxy";
import Onboarding from "./pages/Onboarding";
import Team from "./pages/Team";
import Backup from "./pages/Backup";
import CloudLicense from "./pages/CloudLicense";

export default function App() {
  return (
    <AuthGate>
      {/* 账号/任务 Provider 必须放在登录之后：否则未登录时先拉一次 401，
          登录成功后数据也不会自动重拉 */}
      <AccountProvider>
        <JobProvider>
          <Layout>
            <ErrorBoundary>
              <Routes>
                <Route path="/" element={<Dashboard />} />
                <Route path="/mp/accounts" element={<MpAccounts />} />
                <Route path="/mp/identity" element={<MpIdentity />} />
                <Route path="/mp/proxies" element={<MpProxy />} />
                <Route path="/alerts" element={<Alerts />} />
                <Route path="/onboarding" element={<Onboarding />} />
                <Route path="/decide" element={<Decide />} />
                <Route path="/candidates" element={<Candidates />} />
                <Route path="/tasks" element={<Tasks />} />
                <Route path="/publish" element={<Publish />} />
                <Route path="/automation" element={<Automation />} />
                <Route path="/nurture" element={<Nurture />} />
                <Route path="/team" element={<Team />} />
                <Route path="/license" element={<CloudLicense />} />
                <Route path="/backups" element={<Backup />} />
                <Route path="/settings" element={<Settings />} />
                <Route path="*" element={<Dashboard />} />
              </Routes>
            </ErrorBoundary>
          </Layout>
        </JobProvider>
      </AccountProvider>
    </AuthGate>
  );
}
