import type * as React from "react";
import { cn } from "@/lib/utils";

const Field = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div role="group" data-slot="field" className={cn("flex w-full flex-col gap-3", className)} {...props} />
);
const FieldTitle = ({ className, ...props }: React.ComponentProps<"div">) => (
  <div data-slot="field-title" className={cn("flex w-fit gap-2 text-sm font-medium leading-snug", className)} {...props} />
);

export { Field, FieldTitle };
