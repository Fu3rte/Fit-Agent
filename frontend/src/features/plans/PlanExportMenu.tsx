import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Download } from "lucide-react";
import { toast } from "sonner";
import { Button } from "@/components/ui/button";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { getExerciseEquipment } from "@/lib/api";
import type { PlanContentWire } from "@/lib/contract";
import { EXERCISE_EQUIPMENT_QUERY_KEY } from "@/lib/query";
import { downloadTextFile, exportPlanContent, type PlanExportFormat } from "./planExport";

const EXPORT_ACTIONS: readonly { format: PlanExportFormat; label: string }[] = [
  { format: "json", label: "导出 JSON" },
  { format: "md", label: "导出 Markdown" },
  { format: "html", label: "导出 HTML" },
];

export default function PlanExportMenu({
  planId,
  createdAt,
  content,
}: {
  planId: string;
  createdAt: number | null;
  content: PlanContentWire;
}) {
  const [open, setOpen] = useState(false);
  const equipment = useQuery({
    queryKey: EXERCISE_EQUIPMENT_QUERY_KEY,
    queryFn: ({ signal }) => getExerciseEquipment(signal),
    retry: false,
  });

  const handleExport = (format: PlanExportFormat) => {
    try {
      const { filename, data, mimeType } = exportPlanContent(format, {
        planId,
        createdAt,
        content,
        equipment: equipment.data,
      });
      downloadTextFile(filename, data, mimeType);
      setOpen(false);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "导出失败。");
    }
  };

  return (
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <Button type="button" variant="outline" size="sm">
          <Download aria-hidden />
          <span>导出</span>
        </Button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-40 p-1">
        <div className="flex flex-col">
          {EXPORT_ACTIONS.map(({ format, label }) => (
            <Button
              key={format}
              type="button"
              variant="ghost"
              size="sm"
              className="w-full justify-start rounded-sm"
              disabled={format !== "json" && equipment.data === undefined}
              onClick={() => handleExport(format)}
            >
              {label}
            </Button>
          ))}
        </div>
      </PopoverContent>
    </Popover>
  );
}
