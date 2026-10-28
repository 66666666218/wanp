import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import App from "./App";
import { AccountProvider } from "./hooks/useAccount";
import { JobProvider } from "./hooks/useJobs";
import "./styles.css";

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <BrowserRouter>
      <AccountProvider>
        <JobProvider>
          <App />
        </JobProvider>
      </AccountProvider>
    </BrowserRouter>
  </StrictMode>,
);
