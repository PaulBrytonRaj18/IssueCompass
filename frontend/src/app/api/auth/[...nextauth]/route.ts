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

// Re-exchange a minute before the backend token expires.
const REFRESH_MARGIN_SECONDS = 60;

type BackendSession = { accessToken: string; expiresAt: number };

function decodeExp(jwt: string): number {
  try {
    const payload = JSON.parse(
      Buffer.from(jwt.split(".")[1], "base64url").toString("utf8")
    );
    return typeof payload.exp === "number" ? payload.exp : 0;
  } catch {
    return 0;
  }
}

/**
 * Exchange the GitHub OAuth token for an IssueCompass session. The backend
 * verifies the token with GitHub, so identity is never taken from the client.
 */
async function exchangeWithBackend(githubAccessToken: string): Promise<BackendSession | null> {
  try {
    const resp = await fetch(`${BACKEND_URL}/api/v1/auth/github/callback`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ github_access_token: githubAccessToken }),
      cache: "no-store",
    });
    if (!resp.ok) {
      console.error(`Backend sign-in failed: HTTP ${resp.status}`);
      return null;
    }
    const data = await resp.json();
    return { accessToken: data.access_token, expiresAt: decodeExp(data.access_token) };
  } catch (err) {
    console.error("Backend sign-in failed:", err);
    return null;
  }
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
        token.backendToken = undefined;
      }

      const now = Math.floor(Date.now() / 1000);
      const expiresAt = (token.backendTokenExpiresAt as number | undefined) ?? 0;
      if (
        token.githubAccessToken &&
        (!token.backendToken || expiresAt - REFRESH_MARGIN_SECONDS < now)
      ) {
        const backend = await exchangeWithBackend(token.githubAccessToken as string);
        token.backendToken = backend?.accessToken;
        token.backendTokenExpiresAt = backend?.expiresAt;
      }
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
  pages: {
    signIn: "/",
    error: "/",
  },
  secret: process.env.NEXTAUTH_SECRET,
};

const handler = NextAuth(authOptions);
export { handler as GET, handler as POST };
