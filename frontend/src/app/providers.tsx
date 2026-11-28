"use client";
import { useEffect, useState } from "react";
import { AnimatePresence } from "framer-motion";
import { QueryClientProvider } from "@tanstack/react-query";
import { ReactQueryDevtools } from "@tanstack/react-query-devtools";
import { SessionProvider, useSession } from "next-auth/react";
import { setAuthToken } from "@/lib/api";
import { ErrorBoundary } from "@/components/ErrorBoundary";
import { ToastProvider } from "@/components/Toast";
import { ThemeProvider } from "@/components/ThemeProvider";
import { makeQueryClient } from "@/lib/query-client";

let browserQueryClient: ReturnType<typeof makeQueryClient> | undefined;

function getQueryClient() {
  if (typeof window === "undefined") return makeQueryClient();
  if (!browserQueryClient) browserQueryClient = makeQueryClient();
  return browserQueryClient;
}

/** Keep the API client's bearer token in step with the NextAuth session. */
function BackendTokenSync() {
  const { data: session, status } = useSession();
  const token = (session as { backendToken?: string } | null)?.backendToken;
  useEffect(() => {
    if (status === "loading") return;
    // Clear the token when there is no session or the session has no
    // backend token, so a previous user's token is never reused.
    setAuthToken(status === "authenticated" && token ? token : null);
  }, [status, token]);
  return null;
}

export function Providers({ children }: { children: React.ReactNode }) {
  const [queryClient] = useState(getQueryClient);

  return (
    <ErrorBoundary>
      <ThemeProvider>
        <QueryClientProvider client={queryClient}>
          {/* Refetch every 4 minutes so the 15-minute API token is refreshed
              server-side before it expires. */}
          <SessionProvider refetchInterval={4 * 60} refetchOnWindowFocus>
            <BackendTokenSync />
            <ToastProvider>
              <AnimatePresence mode="wait">
                {children}
              </AnimatePresence>
            </ToastProvider>
          </SessionProvider>
          <ReactQueryDevtools
            initialIsOpen={false}
            buttonPosition="bottom-left"
          />
        </QueryClientProvider>
      </ThemeProvider>
    </ErrorBoundary>
  );
}
