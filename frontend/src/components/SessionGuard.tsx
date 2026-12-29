import { Outlet } from "react-router-dom";

export function UnauthorizedRedirect() {
  return null;
}

export function RequireSession() {
  return <Outlet />;
}
