import { createContext, useContext } from "react";
import type { RoutePath } from "../types";

export interface NavigateOptions {
  hash?: string;
  search?: string;
}

export interface NavigationContextValue {
  route: RoutePath;
  navigate: (route: RoutePath, options?: NavigateOptions) => void;
  debugControlsEnabled: boolean;
  setDebugControlsEnabled: (enabled: boolean) => void;
  openApiHelp: () => void;
  openDeviceHelp: () => void;
}

export const NavigationContext = createContext<NavigationContextValue>({
  route: "/",
  navigate: (nextRoute, options) => {
    const suffix = `${options?.search || ""}${options?.hash || ""}`;
    window.location.assign(`${nextRoute}${suffix}`);
  },
  debugControlsEnabled: false,
  setDebugControlsEnabled: () => {},
  openApiHelp: () => {},
  openDeviceHelp: () => {},
});

export function useNavigation() {
  return useContext(NavigationContext);
}
