import { useLayoutEffect, useRef, useState } from "react";
import { matchPath, NavLink, Navigate, useLocation, useNavigate } from "react-router-dom";
import { Toaster, useSonner } from "sonner";
import { Dumbbell, ListChecks, Moon, Plus, Settings, Sun, UserRound, Watch } from "lucide-react";
import { cn } from "@/lib/utils";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  Sidebar, SidebarContent, SidebarFooter, SidebarGroup, SidebarGroupContent,
  SidebarHeader, SidebarMenu, SidebarMenuButton, SidebarMenuItem, SidebarProvider, SidebarTrigger, useSidebar,
} from "@/components/ui/sidebar";
import ChatPage from "@/features/chat/ChatPage";
import SessionList, { navLinkClass } from "@/features/chat/components/SessionList";
import ProfilePage from "@/features/profile/ProfilePage";
import PlansPage from "@/features/plans/PlansPage";
import WorkoutRecordsPage from "@/features/workout/WorkoutRecordsPage";
import { ProviderDialog } from "@/features/provider/ProviderDialog";
import { WearableDialog } from "@/features/health/WearableDialog";
import { ensureDraft, loadChatStore, startNewSession } from "@/features/chat/utils/reactAgent";

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const NAV_ITEMS = [
  ["/profile", "个人画像", UserRound],
  ["/plans", "训练计划", ListChecks],
  ["/workouts", "训练记录", Dumbbell],
] as const;

function GlobalToaster() {
  const layer = useRef<HTMLDivElement>(null);
  const ids = useSonner().toasts.map((item) => item.id).join("|");
  useLayoutEffect(() => {
    const node = layer.current;
    if (node === null) return;
    if (node.matches(":popover-open")) node.hidePopover();
    node.showPopover();
  }, [ids]);
  return (
    <div ref={layer} popover="manual" className="pointer-events-none fixed inset-0 m-0 size-auto max-h-none max-w-none overflow-visible border-0 bg-transparent p-0 **:data-sonner-toaster:pointer-events-auto">
      <Toaster position="top-center" richColors />
    </div>
  );
}

type Theme = "light" | "dark";
const THEME_STORAGE_KEY = "fitagent-theme";
const getTheme = (): Theme => (localStorage.getItem(THEME_STORAGE_KEY) === "dark" ? "dark" : "light");
const initTheme = (): void => { document.documentElement.classList.toggle("dark", getTheme() === "dark"); };
const setTheme = (theme: Theme): void => {
  localStorage.setItem(THEME_STORAGE_KEY, theme);
  document.documentElement.classList.toggle("dark", theme === "dark");
};
initTheme();

function ThemeToggle() {
  const [theme, setThemeState] = useState<Theme>(getTheme());
  return (
    <SidebarMenuButton className="cursor-pointer" onClick={() => { const next = theme === "light" ? "dark" : "light"; setTheme(next); setThemeState(next); }}>
      {theme === "light" ? <Moon aria-hidden /> : <Sun aria-hidden />}
      <span>{theme === "light" ? "切换暗色" : "切换浅色"}</span>
    </SidebarMenuButton>
  );
}

function SidebarToggle() {
  const { state } = useSidebar();
  return (
    <div className={cn("absolute top-8 z-20 transition-[left] duration-200 ease-linear motion-reduce:transition-none", state === "collapsed" ? "left-6" : "left-[calc(var(--sidebar-width)-3.5rem)]")}>
      <SidebarTrigger className="cursor-pointer" />
    </div>
  );
}

function ChatHost() {
  const { pathname } = useLocation();
  const urlSessionId = matchPath("/sessions/:sessionId", pathname)?.params.sessionId ?? null;
  if (urlSessionId === null && pathname !== "/") return <Navigate to="/" replace />;
  const store = loadChatStore();
  if (urlSessionId === null) {
    if (store.selected_session_id !== null) return <Navigate to={`/sessions/${store.selected_session_id}`} replace />;
    const draftId = (store.draft ?? ensureDraft().draft!).session_id;
    return <ChatPage key={draftId} sessionId={draftId} isDraft />;
  }
  if (!UUID_PATTERN.test(urlSessionId)) return <Navigate to="/" replace />;
  return <ChatPage key={urlSessionId} sessionId={urlSessionId} isDraft={false} />;
}

function PageHost() {
  const { pathname } = useLocation();
  if (pathname === "/profile") return <ProfilePage />;
  if (pathname === "/plans") return <PlansPage />;
  if (pathname === "/workouts") return <WorkoutRecordsPage />;
  return <ChatHost />;
}

export default function App() {
  const navigate = useNavigate();
  const [providerOpen, setProviderOpen] = useState(false);
  const [wearableOpen, setWearableOpen] = useState(false);
  return (
    <TooltipProvider>
      <GlobalToaster />
      <SidebarProvider className="relative h-dvh">
        <Sidebar>
          <SidebarHeader className="px-6 pt-8 pb-6">
            <h1 className="font-display text-2xl font-light tracking-tight">Fit-Agent</h1>
          </SidebarHeader>
          <SidebarContent>
            <SidebarGroup className="px-3">
              <SidebarGroupContent>
                <SidebarMenu>
                  <SidebarMenuItem>
                    <SidebarMenuButton className="cursor-pointer" onClick={() => { startNewSession(); navigate("/"); }}>
                      <Plus aria-hidden />
                      <span>新建会话</span>
                    </SidebarMenuButton>
                  </SidebarMenuItem>
                  {NAV_ITEMS.map(([to, label, Icon]) => (
                    <SidebarMenuItem key={to}>
                      <NavLink to={to} className={navLinkClass}>
                        <Icon aria-hidden />
                        <span>{label}</span>
                      </NavLink>
                    </SidebarMenuItem>
                  ))}
                </SidebarMenu>
              </SidebarGroupContent>
            </SidebarGroup>
            <SessionList />
          </SidebarContent>
          <SidebarFooter className="px-3 pb-4">
            <SidebarMenuButton className="cursor-pointer" onClick={() => setWearableOpen(true)}>
              <Watch aria-hidden />
              <span>手环同步</span>
            </SidebarMenuButton>
            <SidebarMenuButton className="cursor-pointer" onClick={() => setProviderOpen(true)}>
              <Settings aria-hidden />
              <span>模型配置</span>
            </SidebarMenuButton>
            <ThemeToggle />
          </SidebarFooter>
        </Sidebar>
        <main className="relative min-h-0 flex-1 overflow-hidden">
          <div className="h-full"><PageHost /></div>
        </main>
        <SidebarToggle />
        {wearableOpen && <WearableDialog onClose={() => setWearableOpen(false)} />}
        {providerOpen && <ProviderDialog onClose={() => setProviderOpen(false)} />}
      </SidebarProvider>
    </TooltipProvider>
  );
}
