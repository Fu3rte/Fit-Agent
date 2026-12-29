import type * as React from "react";
import * as DialogPrimitive from "@radix-ui/react-dialog";
import { cn } from "@/lib/utils";

const Sheet = DialogPrimitive.Root;
const SheetClose = DialogPrimitive.Close;
const SIDE_CLASSES: Record<"top" | "right" | "bottom" | "left", string> = {
  top: "inset-x-0 top-0 h-auto border-b",
  right: "inset-y-0 right-0 h-full w-3/4 border-l",
  bottom: "inset-x-0 bottom-0 h-auto border-t",
  left: "inset-y-0 left-0 h-full w-3/4 border-r",
};

const SheetContent = ({ className, children, side = "right", ...props }: React.ComponentProps<typeof DialogPrimitive.Content> & { side?: "top" | "right" | "bottom" | "left" }) => (
  <DialogPrimitive.Portal>
    <DialogPrimitive.Overlay className="fixed inset-0 z-50 bg-black/60 data-[state=open]:animate-sheet-fade-in data-[state=closed]:animate-sheet-fade-out motion-reduce:data-[state=open]:animate-none motion-reduce:data-[state=closed]:animate-none" />
    <DialogPrimitive.Content className={cn(
      "fixed z-50 flex flex-col gap-4 bg-background text-sm text-foreground shadow-lg data-[state=open]:animate-sheet-in-right data-[state=closed]:animate-sheet-out-right motion-reduce:data-[state=open]:animate-none motion-reduce:data-[state=closed]:animate-none",
      SIDE_CLASSES[side], className,
    )} {...props}>{children}</DialogPrimitive.Content>
  </DialogPrimitive.Portal>
);
const SheetHeader = ({ className, ...props }: React.ComponentProps<"div">) => <div className={cn("flex flex-col gap-1.5 p-4", className)} {...props} />;
const SheetFooter = ({ className, ...props }: React.ComponentProps<"div">) => <div className={cn("mt-auto flex flex-col gap-2 p-4", className)} {...props} />;
const SheetTitle = ({ className, ...props }: React.ComponentProps<typeof DialogPrimitive.Title>) => (
  <DialogPrimitive.Title className={cn("font-display text-lg font-light leading-none tracking-tight", className)} {...props} />
);
const SheetDescription = ({ className, ...props }: React.ComponentProps<typeof DialogPrimitive.Description>) => (
  <DialogPrimitive.Description className={cn("text-sm text-muted-foreground", className)} {...props} />
);

export { Sheet, SheetClose, SheetContent, SheetHeader, SheetFooter, SheetTitle, SheetDescription };
