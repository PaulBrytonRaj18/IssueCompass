"use client";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { authApi, setAuthToken } from "@/lib/api";
import { queryKeys } from "@/lib/query-keys";

/**
 * Activate the IssueCompass API token that NextAuth obtained server-side
 * (the backend verified the GitHub sign-in itself) and load the profile.
 */
export function useSyncUserToBackend() {
  const queryClient = useQueryClient();

  return useMutation({
    mutationFn: async (backendToken: string | undefined) => {
      if (!backendToken) {
        throw new Error("Sign-in with the IssueCompass API did not complete. Please sign in again.");
      }
      setAuthToken(backendToken);
      return authApi.getMe().then((r) => r.data);
    },
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: queryKeys.auth.all });
      queryClient.invalidateQueries({ queryKey: queryKeys.github.all });
      queryClient.invalidateQueries({
        queryKey: queryKeys.issues.matches(),
      });
    },
    retry: 1,
  });
}
