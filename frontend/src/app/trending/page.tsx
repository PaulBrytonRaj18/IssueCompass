"use client";
import { useEffect, useState } from "react";
import { useSession } from "next-auth/react";
import { useRouter } from "next/navigation";
import { TrendingUp, Flame, RefreshCw } from "lucide-react";
import { Navbar } from "@/components/Navbar";
import { IssueCard } from "@/components/IssueCard";
import { EmptyState } from "@/components/EmptyState";
import { PageLoader } from "@/components/Spinner";
import { SkeletonCard } from "@/components/SkeletonCard";
import { useTrending } from "@/lib/hooks/use-issues";
import type { MatchedIssue } from "@/lib/types";

const LANGUAGES = ["All", "Python", "JavaScript", "TypeScript", "Go", "Rust", "Java"];

export default function TrendingPage() {
  const { data: session, status } = useSession();
  const router = useRouter();

  const [language, setLanguage] = useState("All");

  const trendingParams = {
    ...(language !== "All" && { language }),
    limit: 30,
  };

  const {
    data: trendingData,
    isLoading,
    refetch,
  } = useTrending(trendingParams);

  useEffect(() => {
    if (status === "unauthenticated") {
      router.push("/");
    }
  }, [status, router]);

  if (status === "loading") {
    return (
      <>
        <Navbar />
        <PageLoader />
      </>
    );
  }

  const matches = trendingData?.matches ?? [];

  return (
    <>
      <Navbar />
      <div className="max-w-4xl mx-auto px-4 py-8">
        <div className="flex items-center justify-between mb-5">
          <div>
            <h1 className="font-display text-xl font-bold text-[var(--foreground)]">
              Trending Issues
            </h1>
            <p className="text-sm text-[var(--muted)]">
              Popular good-first-issues from active repositories across GitHub.
            </p>
          </div>
          <button
            onClick={() => refetch()}
            disabled={isLoading}
            className="flex items-center gap-1.5 px-3 py-1.5 rounded-md border border-[var(--border)] text-xs text-[var(--muted)] hover:text-[var(--foreground)] hover:border-[var(--border-bright)] transition-colors disabled:opacity-50"
          >
            <RefreshCw size={11} className={isLoading ? "animate-spin" : ""} />
            Refresh
          </button>
        </div>

        <div className="flex items-center gap-2 mb-5">
          <TrendingUp size={12} className="text-[var(--muted)]" />
          <div className="flex items-center gap-1 flex-wrap">
            {LANGUAGES.map((lang) => (
              <button
                key={lang}
                onClick={() => setLanguage(lang)}
                className={`px-2.5 py-1 rounded-md text-2xs font-mono transition-colors ${
                  language === lang
                    ? "bg-[var(--accent-dim)] text-[var(--accent)]"
                    : "border border-[var(--border)] text-[var(--muted)] hover:text-[var(--foreground)]"
                }`}
              >
                {lang}
              </button>
            ))}
          </div>
        </div>

        {isLoading && (
          <div className="space-y-3">
            {[1, 2, 3, 4].map((i) => <SkeletonCard key={i} />)}
          </div>
        )}

        {!isLoading && matches.length === 0 && (
          <EmptyState
            icon={<Flame size={20} />}
            title="No trending issues"
            description="No trending issues found for this language right now. Try another language or check back later."
          />
        )}

        {!isLoading && matches.length > 0 && (
          <div className="space-y-3">
            {matches.map((match: MatchedIssue, i: number) => (
              <IssueCard key={`${match.issue.github_id}-${i}`} match={match} index={i} />
            ))}
          </div>
        )}
      </div>
    </>
  );
}
