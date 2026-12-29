import { lazy, Suspense } from "react";
import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { getProfile } from "@/lib/api";
import { getWearableStatus } from "@/lib/healthApi";
import { HEALTH_CONFIG_QUERY_KEY } from "@/lib/query";
import MemoryPreviewCard from "./MemoryPreviewCard";
import ProfileFields from "./ProfileFields";

const SleepCard = lazy(() => import("@/features/health/SleepCard"));

export default function ProfilePage() {
  const profile = useQuery({ queryKey: ["profile"], queryFn: ({ signal }) => getProfile(signal) });
  const wearable = useQuery({
    queryKey: HEALTH_CONFIG_QUERY_KEY,
    queryFn: ({ signal }) => getWearableStatus(signal),
  });
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto w-full max-w-4xl space-y-6 px-6 py-10">
        {profile.isError && <p role="alert" className="mb-4 text-sm text-destructive">{profile.error.message}</p>}
        {profile.data !== undefined && (
          <Card>
            <CardHeader>
              <CardTitle>个人画像</CardTitle>
              {profile.data.version === null && <CardDescription>尚未建档</CardDescription>}
            </CardHeader>
            {profile.data.content !== null && (
              <CardContent className="@container"><ProfileFields content={profile.data.content} /></CardContent>
            )}
          </Card>
        )}
        <MemoryPreviewCard />
        {wearable.data?.enabled && (
          <Suspense fallback={null}>
            <SleepCard />
          </Suspense>
        )}
      </div>
    </div>
  );
}
