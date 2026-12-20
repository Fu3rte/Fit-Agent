import { useQuery } from "@tanstack/react-query";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { getProfile } from "@/lib/api";
import ProfileFields from "./ProfileFields";

export default function ProfilePage() {
  const profile = useQuery({ queryKey: ["profile"], queryFn: ({ signal }) => getProfile(signal) });
  return (
    <div className="h-full overflow-y-auto">
      <div className="mx-auto w-full max-w-4xl px-6 py-10">
        {profile.isError && <p role="alert" className="mb-4 text-sm text-destructive">{profile.error.message}</p>}
        {profile.data !== undefined && (
          <Card>
            <CardHeader>
              <CardTitle>个人画像</CardTitle>
              {profile.data.version === null && <CardDescription>尚未建档</CardDescription>}
            </CardHeader>
            {profile.data.content !== null && (
              <CardContent><ProfileFields content={profile.data.content} /></CardContent>
            )}
          </Card>
        )}
      </div>
    </div>
  );
}
