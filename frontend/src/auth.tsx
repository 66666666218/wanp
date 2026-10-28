import { createContext, useContext } from "react";
import type { AuthStatus } from "./types";

export interface AuthContextValue {
  status: AuthStatus | null;
  refresh: () => Promise<void>;
  logout: () => Promise<void>;
}

export const AuthContext = createContext<AuthContextValue>({
  status: null,
  refresh: async () => {},
  logout: async () => {},
});

export function useAuth(): AuthContextValue {
  return useContext(AuthContext);
}
