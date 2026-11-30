"use client";

import { useCallback, type ReactNode } from "react";
import { RuntimeFrame } from "./runtime-shell";
import { Notice } from "@/components/ui/feedback";
import { createHttpTransport } from "@/lib/http-transport";
import { recordsConnection } from "./records-connection";
import { RuntimeProvider, useRuntimeView } from "./runtime-provider";

function RecordsFrame({ children }: { children: ReactNode }) {
  const view = useRuntimeView();
  const connection = recordsConnection(view);
  const failure = view.failedRead?.kind === "api-error" ? view.failedRead.error : undefined;
  return <RuntimeFrame fixtureEnabled={false} modeLabel={connection.label}>
    {failure?.code === "STORAGE_UNAVAILABLE" &&
      <Notice title="Cannot access saved records" role="alert" tone="danger">{failure.message}</Notice>}
    {children}
  </RuntimeFrame>;
}

export function RecordsShell({ backendBaseUrl, children }: { backendBaseUrl: string; children: ReactNode }) {
  const openTransport = useCallback(async () => ({ transport: createHttpTransport(backendBaseUrl) }), [backendBaseUrl]);
  return <RuntimeProvider openTransport={openTransport} recordsMode>
    <RecordsFrame>{children}</RecordsFrame>
  </RuntimeProvider>;
}
