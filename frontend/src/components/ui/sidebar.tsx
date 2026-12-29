import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";
import { PanelLeft } from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";

const SIDEBAR_WIDTH = "14rem";
type SidebarContextProps = { state: "expanded" | "collapsed"; open: boolean; setOpen: (open: boolean) => void; toggleSidebar: () => void };
const SidebarContext = React.createContext<SidebarContextProps | null>(null);

function useSidebar(): SidebarContextProps {
  const ctx = React.useContext(SidebarContext);
  if (!ctx) throw new Error("useSidebar must be used within a SidebarProvider.");
  return ctx;
}

function SidebarProvider({ defaultOpen = true, open: openProp, onOpenChange, className, style, children, ...props }: React.ComponentProps<"div"> & {
  defaultOpen?: boolean; open?: boolean; onOpenChange?: (open: boolean) => void;
}) {
  const [openState, setOpenState] = React.useState(defaultOpen);
  const open = openProp ?? openState;
  const setOpen = React.useCallback((value: boolean | ((v: boolean) => boolean)) => {
    const next = typeof value === "function" ? value(open) : value;
    if (onOpenChange) onOpenChange(next); else setOpenState(next);
  }, [onOpenChange, open]);
  const toggleSidebar = React.useCallback(() => setOpen((v) => !v), [setOpen]);

  // 快捷键：cmd/ctrl + B
  React.useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === "b" && (e.metaKey || e.ctrlKey)) { e.preventDefault(); toggleSidebar(); }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [toggleSidebar]);

  const value = React.useMemo<SidebarContextProps>(() => ({ state: open ? "expanded" : "collapsed", open, setOpen, toggleSidebar }), [open, setOpen, toggleSidebar]);
  return (
    <SidebarContext.Provider value={value}>
      <div style={{ "--sidebar-width": SIDEBAR_WIDTH, ...style } as React.CSSProperties} className={cn("group/sidebar-wrapper flex w-full", className)} {...props}>
        {children}
      </div>
    </SidebarContext.Provider>
  );
}

function Sidebar({ className, children, ...props }: React.ComponentProps<"div">) {
  const { state } = useSidebar();
  return (
    <div className="group peer text-sidebar-foreground" data-state={state} data-collapsible={state === "collapsed" ? "offcanvas" : ""}>
      <div className="relative w-(--sidebar-width) bg-transparent transition-[width] duration-200 ease-linear group-data-[collapsible=offcanvas]:w-0 max-md:w-0 motion-reduce:transition-none" />
      <div id="app-sidebar" className={cn(
        "fixed inset-y-0 left-0 z-10 flex h-dvh w-(--sidebar-width) border-r border-sidebar-border transition-[translate,visibility] duration-200 ease-linear group-data-[collapsible=offcanvas]:-translate-x-full group-data-[collapsible=offcanvas]:invisible",
        className,
      )} {...props}>
        <div data-sidebar="sidebar" className="flex h-full w-full flex-col bg-sidebar">{children}</div>
      </div>
    </div>
  );
}

function SidebarTrigger({ className, onClick, ...props }: React.ComponentProps<typeof Button>) {
  const { open, toggleSidebar } = useSidebar();
  return (
    <Button data-sidebar="trigger" variant="ghost" size="icon" aria-expanded={open} aria-controls="app-sidebar" className={cn("size-8 hover:bg-foreground/10 active:bg-foreground/15", className)}
      onClick={(e) => { onClick?.(e); toggleSidebar(); }} {...props}>
      <PanelLeft aria-hidden /><span className="sr-only">切换侧边栏</span>
    </Button>
  );
}

const SidebarHeader = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-sidebar="header" className={cn("flex shrink-0 flex-col gap-2", className)} {...props} />
);
const SidebarContent = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-sidebar="content" className={cn("flex min-h-0 min-w-0 flex-1 flex-col gap-2 overflow-x-hidden overflow-y-auto overscroll-contain", className)} {...props} />
);
const SidebarFooter = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-sidebar="footer" className={cn("flex shrink-0 flex-col gap-2", className)} {...props} />
);
const SidebarGroup = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-sidebar="group" className={cn("relative flex w-full min-w-0 flex-col", className)} {...props} />
);
const SidebarGroupContent = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-sidebar="group-content" className={cn("w-full text-sm", className)} {...props} />
);
const SidebarMenu = ({ className, ...props }: React.ComponentProps<"ul">) => (
  <ul data-sidebar="menu" className={cn("flex w-full min-w-0 flex-col gap-1", className)} {...props} />
);
const SidebarMenuItem = ({ className, ...props }: React.ComponentProps<"li">) => (
  <li data-sidebar="menu-item" className={cn("group/menu-item relative", className)} {...props} />
);

const sidebarMenuButtonVariants = cva(
  "peer/menu-button flex w-full items-center gap-2 overflow-hidden rounded-lg p-2 text-left text-sm outline-none ring-sidebar-ring transition-[width,height,padding] hover:bg-sidebar-accent hover:text-sidebar-accent-foreground focus-visible:ring-2 active:bg-sidebar-accent disabled:pointer-events-none disabled:opacity-50 [&>span:last-child]:truncate [&>svg]:size-4 [&>svg]:shrink-0",
  { variants: { size: { default: "h-8 text-sm" } }, defaultVariants: { size: "default" } },
);

const SidebarMenuButton = ({ className, size, ...props }: React.ComponentProps<"button"> & VariantProps<typeof sidebarMenuButtonVariants>) => (
  <button data-sidebar="menu-button" data-size={size} className={cn(sidebarMenuButtonVariants({ size }), className)} {...props} />
);

export {
  SidebarProvider, Sidebar, SidebarTrigger, SidebarHeader, SidebarContent, SidebarFooter,
  SidebarGroup, SidebarGroupContent, SidebarMenu, SidebarMenuItem, SidebarMenuButton,
  sidebarMenuButtonVariants, useSidebar,
};
