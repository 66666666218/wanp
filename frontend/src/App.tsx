import { Route, Routes } from "react-router-dom";
import ErrorBoundary from "./components/ErrorBoundary";
import Layout from "./components/Layout";
import Dashboard from "./pages/Dashboard";
import Decide from "./pages/Decide";
import Candidates from "./pages/Candidates";
import Nurture from "./pages/Nurture";
import Tasks from "./pages/Tasks";
import Settings from "./pages/Settings";

export default function App() {
  return (
    <Layout>
      <ErrorBoundary>
        <Routes>
          <Route path="/" element={<Dashboard />} />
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
