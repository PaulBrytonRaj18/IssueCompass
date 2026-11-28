import NextAuth, { NextAuthOptions } from "next-auth";
import type { JWT } from "next-auth/jwt";
import GithubProvider from "next-auth/providers/github";

// Server-to-server URL of the FastAPI backend. Inside docker-compose the
// browser-facing NEXT_PUBLIC_API_URL (localhost) is not reachable from this
// container, so API_INTERNAL_URL can point at the backend service instead.
const BACKEND_URL =
  process.env.API_INTERNAL_URL ||
  process.env.NEXT_PUBLIC_API_URL ||
  "https://openissue-backend.onrender.com";

// Refresh a minute before the backend access token expires.
const REFRESH_MARGIN_SECONDS = 60;

type BackendSession = { accessToken: string; refreshToken: string; expiresAt: number };

async function postBackend(path: string, body: unknown): Promise<Response> {
  return fetch(`${BACKEND_URL}/api/v1${path}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
    cache: "no-store",
  });
}

async function readSession(resp: Response, what: string): Promise<BackendSession | null> {
  if (!resp.ok) {
    console.error(`Backend ${what} failed: HTTP ${resp.status}`);
    return null;
  }
  const data = await resp.json();
  return {
    accessToken: data.access_token,
    refreshToken: data.refresh_token,
    expiresAt: Math.floor(Date.now() / 1000) + Number(data.expires_in ?? 0),
  };
}

/**
 * Exchange the GitHub OAuth token for an IssueCompass session. The backend
 * verifies the token with GitHub, so identity is never taken from the client.
 */
async function exchangeWithBackend(githubAccessToken: string): Promise<BackendSession | null> {
  try {
    return await readSession(
      await postBackend("/auth/github/callback", { github_access_token: githubAccessToken }),
      "sign-in"
    );
  } catch (err) {
    console.error("Backend sign-in failed:", err);
    return null;
  }
}

/** Rotate the refresh token: one use each; the backend returns a new pair. */
async function refreshWithBackend(refreshToken: string): Promise<BackendSession | null> {
  try {
    return await readSession(await postBackend("/auth/refresh", { refresh_token: refreshToken }), "refresh");
  } catch (err) {
    console.error("Backend refresh failed:", err);
    return null;
  }
}

function storeBackendSession(token: JWT, backend: BackendSession | null): void {
  token.backendToken = backend?.accessToken;
  token.backendRefreshToken = backend?.refreshToken;
  token.backendTokenExpiresAt = backend?.expiresAt;
}

const authOptions: NextAuthOptions = {
  providers: [
    GithubProvider({
      clientId: process.env.OAUTH_GITHUB_CLIENT_ID!,
      clientSecret: process.env.OAUTH_GITHUB_CLIENT_SECRET!,
      // read:user is all the backend needs to identify the user.
      authorization: { params: { scope: "read:user user:email" } },
    }),
  ],
  callbacks: {
    async jwt({ token, account, profile }): Promise<JWT> {
      if (account && profile) {
        // Kept only inside NextAuth's encrypted, HttpOnly session cookie;
        // never copied into the session object the browser can read.
        token.githubAccessToken = account.access_token;
        token.githubId = (profile as { id: number }).id;
        token.username = (profile as { login: string }).login;
        token.avatarUrl = (profile as { avatar_url: string }).avatar_url;
        token.bio = (profile as { bio: string }).bio;
        token.publicRepos = (profile as { public_repos: number }).public_repos;
        token.followers = (profile as { followers: number }).followers;
        storeBackendSession(token, null);
      }

      const now = Math.floor(Date.now() / 1000);
      const expiresAt = (token.backendTokenExpiresAt as number | undefined) ?? 0;
      if (token.backendToken && expiresAt - REFRESH_MARGIN_SECONDS > now) {
        return token; // still valid
      }
      // Access tokens last 15 minutes: refresh with the rotating refresh
      // token, and if the backend session is gone (logout elsewhere, reuse
      // detected, expiry) sign in again with the GitHub token, which never
      // leaves this server.
      let backend: BackendSession | null = null;
      if (token.backendRefreshToken) {
        backend = await refreshWithBackend(token.backendRefreshToken as string);
      }
      if (!backend && token.githubAccessToken) {
        backend = await exchangeWithBackend(token.githubAccessToken as string);
      }
      storeBackendSession(token, backend);
      return token;
    },
    async session({ session, token }) {
      session.user = {
        ...session.user,
        githubId: token.githubId as number,
        username: token.username as string,
        avatarUrl: token.avatarUrl as string,
        bio: token.bio as string,
        publicRepos: token.publicRepos as number,
        followers: token.followers as number,
      } as typeof session.user & {
        githubId: number;
        username: string;
        avatarUrl: string;
        bio: string;
        publicRepos: number;
        followers: number;
      };
      // IssueCompass API token (not the GitHub token). Undefined if the
      // backend could not be reached at sign-in; it is retried on the next
      // session refresh.
      (session as typeof session & { backendToken?: string }).backendToken =
        token.backendToken as string | undefined;
      return session;
    },
  },
  events: {
    // End the backend session too, so its tokens stop working immediately.
    async signOut({ token }) {
      const refreshToken = (token as JWT | null)?.backendRefreshToken as string | undefined;
      if (!refreshToken) return;
      try {
        await postBackend("/auth/logout", { refresh_token: refreshToken });
      } catch (err) {
        console.error("Backend logout failed:", err);
      }
    },
  },
  pages: {
    signIn: "/",
    error: "/",
  },
  secret: process.env.NEXTAUTH_SECRET,
};

const handler = NextAuth(authOptions);
export { handler as GET, handler as POST };
