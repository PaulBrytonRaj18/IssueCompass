import { NextResponse } from "next/server";
import type { NextRequest } from "next/server";

const protectedRoutes = [
  "/dashboard",
  "/profile",
  "/trending",
  "/saved",
];

// NextAuth v4 stores its session in this cookie (non-HTTPS) or
// __Secure-next-auth.session-token (HTTPS). Check both.
const NEXTAUTH_COOKIE_HTTP = "next-auth.session-token";
const NEXTAUTH_COOKIE_HTTPS = "__Secure-next-auth.session-token";

export function middleware(request: NextRequest) {
  const { pathname } = request.nextUrl;

  const isProtected = protectedRoutes.some(
    (route) => pathname === route || pathname.startsWith(route + "/")
  );

  if (!isProtected) {
    return NextResponse.next();
  }

  // Signed-in users have a NextAuth session cookie. (Pages still verify the
  // session; this only spares anonymous visitors a blank protected page.)
  const nextAuthSession =
    request.cookies.get(NEXTAUTH_COOKIE_HTTP)?.value ||
    request.cookies.get(NEXTAUTH_COOKIE_HTTPS)?.value;
  if (nextAuthSession) {
    return NextResponse.next();
  }

  const loginUrl = new URL("/", request.url);
  loginUrl.searchParams.set("redirect", pathname);
  return NextResponse.redirect(loginUrl);
}

export const config = {
  matcher: [
    "/((?!_next/static|_next/image|favicon.ico|icon.svg).*)",
  ],
};
